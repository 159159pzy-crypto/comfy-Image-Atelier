"""A generation attempt is a dispatch decision, not a successful image or a retry token."""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

from .batch_requests import BatchConflict, BatchRequests, INPUT_VERSION, _checksum
from .entry_identity import digest
from .model_load import executable_graph


_REMOTE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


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
        raw = json.dumps(evidence, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return cls(key, batch_id, sequence, environment_id, input_digest, sample_seed, prompt_seed, raw, _checksum(raw))


def _details(row: dict) -> dict:
    encoded = row.pop("evidence_json")
    if _checksum(encoded) != row["evidence_digest"]:
        raise BatchConflict("尝试依据已变化，无法核对远端结果")
    evidence = json.loads(encoded)
    if evidence.get("version") != 1 or any(evidence.get(key) != row[key] for key in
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
        row = self.history.connection.execute("""SELECT a.* FROM batch_attempts a
            JOIN batch_requests r ON r.batch_id=a.batch_id AND r.environment_id=a.environment_id
                AND r.input_digest=a.input_digest
            JOIN batches b ON b.id=r.batch_id AND b.request_key=r.request_id
            WHERE a.attempt_id=?""", (attempt_id,)).fetchone()
        if row is None:
            raise BatchConflict("找不到与原环境匹配的派发尝试")
        return dict(row)

    async def grant(self, attempt: Attempt, record: tuple[str, str], previous: tuple[str, str],
                    *, replacement_for: str | None = None) -> None:
        await self.requests._call(self._grant, attempt, record, previous, replacement_for)

    def _grant(self, attempt: Attempt, record: tuple[str, str], previous: tuple[str, str], replacement_for):
        with self.requests.transition([attempt.batch_id]) as db:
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
                        WHERE b.id=? AND b.status='running' AND b.total>=? AND r.input_version=?
                        AND r.environment_id=? AND r.input_digest=?)""",
                    (attempt.sequence, *record, attempt.batch_id, attempt.sequence - 1, *previous,
                     attempt.batch_id, attempt.sequence, INPUT_VERSION, attempt.environment_id,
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
