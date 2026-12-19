"""A generation attempt is a dispatch decision, not a successful image or a retry token."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import uuid
import zlib
from dataclasses import dataclass
from typing import Any

from .batch_requests import BatchConflict, BatchRequests, RESUMABLE_VERSIONS, _checksum
from .entry_identity import digest
from .history_models import require_original
from .model_load import executable_graph
from .submission_models import validate_attempt_model


_GRAPH_DIGEST = re.compile(r"[0-9a-f]{64}")
_REMOTE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_MIN_PACKED_BYTES = 4 * 1024
_MAX_PACKED_BYTES = 2 * 1024 * 1024
_MIN_SAVING = 1024


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


_DRAW_TEXT = frozenset(("positive_prompt", "negative_prompt", "resolved_prompt"))
_DRAW_OBJECTS = frozenset(("settings", "resolved_selection", "bound_resources"))
_DRAW_OPTIONAL = frozenset(("prompt_assembly", "single_runtime", "lora_runtime", "execution_context"))
_DRAW_FIELDS = _DRAW_TEXT | _DRAW_OBJECTS | _DRAW_OPTIONAL


def _valid_draw(details, *, legacy=False) -> bool:
    # Legacy snapshots can omit the nullable _insert_image arguments. For a
    # complete draw, replacement must have its own selection and bindings.
    if not isinstance(details, dict) or not details.keys() <= _DRAW_FIELDS:
        return False
    required = {"positive_prompt", "negative_prompt", "settings"} if legacy else _DRAW_TEXT | _DRAW_OBJECTS
    if not required <= details.keys():
        return False
    for key, value in details.items():
        if legacy and value is None and key not in required and key not in _DRAW_TEXT:
            continue
        if not isinstance(value, str if key in _DRAW_TEXT else dict):
            return False
    return True


def _encode_evidence(evidence: dict) -> str:
    # Freeze one independent draw. Its prompts, resource bindings and assembly
    # share much of the settings, so complete draws use a single stream (v3).
    # Smaller, partial records can still use the settings-only envelope (v2).
    details = evidence["details"]
    complete = _valid_draw(details)
    value = details if complete else details.get("settings")
    if isinstance(value, dict):
        raw = _json(value).encode("utf-8")
        if _MIN_PACKED_BYTES <= len(raw) <= _MAX_PACKED_BYTES:
            packed = {"bytes": len(raw), "zlib_b64": base64.b64encode(zlib.compress(raw)).decode("ascii")}
            if len(_json(packed)) + _MIN_SAVING <= len(raw):
                if complete:
                    return _json({**evidence, "version": 3, "details": packed})
                return _json({**evidence, "version": 2, "details": {**details, "settings": packed}})
    return _json(evidence)


def _unpack_object(value) -> dict:
    if not isinstance(value, dict) or value.keys() != {"bytes", "zlib_b64"}:
        raise ValueError("无效的派发记录")
    size, text = value["bytes"], value["zlib_b64"]
    if (type(size) is not int or not _MIN_PACKED_BYTES <= size <= _MAX_PACKED_BYTES
            or not isinstance(text, str) or len(text) > size - _MIN_SAVING):
        raise ValueError("派发记录长度不符")
    compressed = base64.b64decode(text, validate=True)
    if base64.b64encode(compressed).decode("ascii") != text:
        raise ValueError("派发记录编码不符")
    # Do not flush an untrusted stream without a bound. One spare byte detects overruns.
    stream = zlib.decompressobj()
    raw = stream.decompress(compressed, size + 1)
    if len(raw) != size or not stream.eof or stream.unconsumed_tail or stream.unused_data:
        raise ValueError("派发记录未完整读取")
    obj = json.loads(raw.decode("utf-8"))
    # Require the original canonical bytes, including unique keys and finite numbers.
    if not isinstance(obj, dict) or _json(obj).encode("utf-8") != raw:
        raise ValueError("派发记录内容不符")
    return obj


def valid_prompt_id(value: Any) -> bool:
    return isinstance(value, str) and _REMOTE_ID.fullmatch(value) is not None


def check_reply(entry: dict, prompt_id: str, attempt_id: str) -> None:
    """Some older responses omit prompt metadata. Explicit mismatches never belong to us."""
    prompt = entry.get("prompt")
    if prompt is None:
        return
    if not isinstance(prompt, (tuple, list)) or len(prompt) < 2 or str(prompt[1]) != prompt_id:
        raise BatchConflict("远端记录与任务编号不符，结果待核对")
    if len(prompt) > 3 and isinstance(prompt[3], dict):
        extra = prompt[3]
        png = extra.get("extra_pnginfo")
        metadata = png.get("anima_random_webui") if isinstance(png, dict) else None
        if (extra.get("atelier_attempt_id", attempt_id) != attempt_id
                or (isinstance(metadata, dict) and metadata.get("attempt_id", attempt_id) != attempt_id)):
            raise BatchConflict("远端记录与本次派发不符，结果待核对")


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    batch_id: str
    sequence: int
    environment_id: str
    input_digest: str
    sample_seed: int
    prompt_seed: int
    evidence_json: str
    evidence_digest: str
    original_plan: dict | None = None
    unverified_selection: dict | None = None

    @classmethod
    def prepare(cls, *, batch_id: str, sequence: int, environment_id: str, input_digest: str,
                sample_seed: int, prompt_seed: int, prefix: str, payload: dict, details: dict,
                use_history_positive: bool, resources: list, replacement_for: str | None = None,
                attempt_id: str | None = None) -> Attempt:
        # Do not retain a copy of the graph, credentials or the client's private configuration.
        key = attempt_id or uuid.uuid4().hex
        evidence = {
            "version": 1, "attempt_id": key, "batch_id": batch_id, "sequence": sequence,
            "input_digest": input_digest, "environment_id": environment_id, "output_prefix": prefix,
            "graph_digest": digest(payload.get("prompt", {})), "resources": resources,
            "sample_seed": sample_seed, "prompt_seed": prompt_seed,
            "details": details, "use_history_positive": use_history_positive,
            **({"replacement_for": replacement_for} if replacement_for else {}),
        }
        if attempt_id:
            evidence["checked_graph_digest"] = digest(executable_graph(payload["prompt"]))
        raw = _encode_evidence(evidence)
        plan = ((details.get("bound_resources") or {}).get("resource_resolution") or {}).get("model_load") or {}
        return cls(key, batch_id, sequence, environment_id, input_digest, sample_seed, prompt_seed,
                   raw, _checksum(raw), plan if plan.get("original") else None,
                   plan["selection"] if plan.get("status") == "unverified" else None)


def linked_attempts(db, keys, *, with_load=False):
    """Read only the selected, still-linked dispatches. Corrupt TEXT must not lose an entire page."""
    placeholders = ",".join("?" for _ in keys)
    fields = "a.error,a.created_at,a.updated_at"
    join = ""
    if with_load:
        fields = """CASE WHEN typeof(m.proof_json)='text' THEN CAST(m.proof_json AS BLOB) END AS proof_json,
                    m.proof_digest"""
        join = "JOIN attempt_model_load m ON m.attempt_id=a.attempt_id AND a.status='completed'"
    encoding = db.execute("PRAGMA encoding").fetchone()[0]
    rows = db.execute(f"""SELECT a.attempt_id,a.batch_id,a.sequence,a.environment_id,a.input_digest,
            a.sample_seed,a.prompt_seed,a.prompt_id,a.status,a.cancel_requested,a.evidence_digest,
            CASE WHEN typeof(a.evidence_json)='text' THEN CAST(a.evidence_json AS BLOB) END AS evidence_json,
            {fields} FROM batch_attempts a
        JOIN batch_requests r ON r.batch_id=a.batch_id AND r.environment_id=a.environment_id
            AND r.input_digest=a.input_digest
        JOIN batches b ON b.id=r.batch_id AND b.request_key=r.request_id
        {join} WHERE a.attempt_id IN ({placeholders})""", tuple(keys))
    for row in rows:
        result = dict(row)
        # SQLite returns the database encoding for TEXT cast to BLOB. The
        # ledger always digests UTF-8, including for an older UTF-16 database.
        if encoding != "UTF-8":
            for key in ("evidence_json", "proof_json"):
                if result.get(key) is not None:
                    try:
                        result[key] = result[key].decode(encoding).encode("utf-8")
                    except UnicodeError:
                        result[key] = None
        yield result


def intact_evidence(row) -> bool:
    encoded = row["evidence_json"]
    return encoded is not None and hashlib.sha256(encoded).hexdigest() == row["evidence_digest"]


def _unique_fields(pairs) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("派发依据中有重复字段")
    return fields


def _details(row: dict) -> dict:
    if not intact_evidence(row):
        raise BatchConflict("尝试依据已变化，无法核对远端结果")
    try:
        evidence = json.loads(row.pop("evidence_json"), object_pairs_hook=_unique_fields)
        version = evidence.get("version") if isinstance(evidence, dict) else None
        if type(version) is not int or version not in (1, 2, 3):
            raise ValueError("未知派发依据版本")
        if type(evidence["use_history_positive"]) is not bool or not _GRAPH_DIGEST.fullmatch(evidence["graph_digest"]):
            raise ValueError("派发图依据不完整")
        if "checked_graph_digest" in evidence and not _GRAPH_DIGEST.fullmatch(evidence["checked_graph_digest"]):
            raise ValueError("采样图依据不完整")
        details = evidence["details"]
        if version == 2:
            details["settings"] = _unpack_object(details["settings"])
        elif version == 3:
            details = evidence["details"] = _unpack_object(details)
        if not _valid_draw(details, legacy=version < 3):
            raise ValueError("派发明细与作品不符")
        validate_attempt_model(evidence)
    except (KeyError, TypeError, ValueError, RecursionError, zlib.error) as error:
        raise BatchConflict("尝试依据无法读取，无法核对远端结果") from error
    if any(type(evidence.get(key)) is not type(row[key]) or evidence[key] != row[key] for key in
            ("attempt_id", "batch_id", "sequence", "environment_id", "input_digest", "sample_seed", "prompt_seed")):
        raise BatchConflict("尝试依据与批次不符，无法核对远端结果")
    return {**row, "evidence": evidence}


class BatchAttempts:
    def __init__(self, requests: BatchRequests):
        self.requests = requests
        self.history = requests.history

    async def read(self, attempt_id: str) -> dict:
        row = await self.requests._call(self._read, attempt_id)
        return await asyncio.to_thread(_details, row)

    def _read(self, attempt_id: str) -> dict:
        self.history.check_identity()
        row = next(linked_attempts(self.history.connection, [attempt_id]), None)
        if row is None:
            raise BatchConflict("找不到与原环境匹配的派发尝试")
        return row

    async def grant(self, attempt: Attempt, record: tuple[str, str], previous: tuple[str, str],
                    *, replacement_for: str | None = None) -> None:
        await self.requests._call(self._grant, attempt, record, previous, replacement_for)

    def _grant(self, attempt: Attempt, record: tuple[str, str], previous: tuple[str, str], replacement_for):
        with self.requests.transition([attempt.batch_id]) as db:
            if attempt.original_plan:
                require_original(self.history, attempt.original_plan)
            if attempt.unverified_selection is not None:
                self.requests.model_consent.require_current(db, attempt.unverified_selection)
            if replacement_for:
                # A supplement consumes no further draw. A result arriving just before
                # this transaction takes precedence over the replacement request.
                source = self._read(replacement_for)
                if (source["status"] != "unknown" or source["cancel_requested"]
                        or any(source[key] != getattr(attempt, key) for key in
                               ("batch_id", "sequence", "input_digest", "environment_id", "sample_seed", "prompt_seed"))
                        or not db.execute("""SELECT 1 FROM batches b JOIN batch_progress p ON b.id=p.batch_id
                            WHERE b.id=? AND b.status='running' AND p.state_json=? AND p.state_digest=?
                            AND NOT EXISTS(SELECT 1 FROM batch_attempts a WHERE a.batch_id=b.id AND a.sequence=?
                                AND a.status IN ('completed','sending','submitted'))""",
                            (attempt.batch_id, *previous, attempt.sequence)).fetchone()):
                    raise BatchConflict("原结果已找回或状态已变化，未派发补图")
            elif not db.execute("""UPDATE batch_progress SET sequence=?,state_json=?,state_digest=?
                    WHERE batch_id=? AND sequence=? AND state_json=? AND state_digest=?
                    AND EXISTS(SELECT 1 FROM batches b JOIN batch_requests r
                        ON b.id=r.batch_id AND b.request_key=r.request_id
                        WHERE b.id=? AND b.status='running' AND b.total>=? AND r.input_version IN (?,?)
                        AND r.environment_id=? AND r.input_digest=?)""",
                    (attempt.sequence, *record, attempt.batch_id, attempt.sequence - 1, *previous,
                     attempt.batch_id, attempt.sequence, *RESUMABLE_VERSIONS, attempt.environment_id,
                     attempt.input_digest)).rowcount:
                raise BatchConflict("批次状态、原环境或抽取进度已变化，已停止派发")
            db.execute("""INSERT INTO batch_attempts
                (attempt_id,batch_id,sequence,environment_id,input_digest,sample_seed,prompt_seed,
                 evidence_json,evidence_digest,status) VALUES (?,?,?,?,?,?,?,?,?,'sending')""",
                (attempt.attempt_id, attempt.batch_id, attempt.sequence, attempt.environment_id,
                 attempt.input_digest, attempt.sample_seed, attempt.prompt_seed, attempt.evidence_json,
                 attempt.evidence_digest))
            self.history.check_identity()

    async def acknowledge(self, attempt_id: str, prompt_id: str) -> None:
        if not valid_prompt_id(prompt_id):
            raise BatchConflict("远端未返回有效任务编号，结果待核对")
        await self.requests._call(self._acknowledge, attempt_id, prompt_id)

    def _acknowledge(self, attempt_id: str, prompt_id: str):
        self.history.ensure_writable()
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            self.history.check_identity()
            if not db.execute("""UPDATE batch_attempts SET prompt_id=?, status='submitted', updated_at=CURRENT_TIMESTAMP
                    WHERE attempt_id=? AND status='sending' AND prompt_id IS NULL""",
                    (prompt_id, attempt_id)).rowcount:
                raise BatchConflict("无法将远端编号关联到原派发尝试，结果待核对")

    async def settle(self, attempt_id: str, status: str, error: str = "", *, prompt_id: str | None = None) -> None:
        if status not in {"completed", "failed", "cancelled", "unknown"}:
            raise ValueError("尝试状态无效")
        if prompt_id is not None and not valid_prompt_id(prompt_id):
            raise BatchConflict("远端任务编号无效")
        await self.requests._call(self._settle, attempt_id, status, error, prompt_id)

    def _settle(self, attempt_id: str, status: str, error: str, prompt_id: str | None):
        self.history.ensure_writable()
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            self.history.check_identity()
            if not db.execute("""UPDATE batch_attempts SET status=?,error=?,
                    prompt_id=COALESCE(prompt_id,?),updated_at=CURRENT_TIMESTAMP
                    WHERE attempt_id=? AND status IN ('sending','submitted')
                    AND (prompt_id IS NULL OR ? IS NULL OR prompt_id=?)""",
                    (status, error, prompt_id, attempt_id, prompt_id, prompt_id)).rowcount:
                raise BatchConflict("派发尝试已结束或缺失，请先重新核对")
