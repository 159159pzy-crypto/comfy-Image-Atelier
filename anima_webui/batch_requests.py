"""Durable generation receipts share the history writer with the batch they identify."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any

from . import batch_inputs, persistence, submission_models
from .batch_witness import Discontinuous, DispatchWitness
from .draw import DrawSession
from .entry_identity import digest, revision
from .history_models import require_original
from .workflow import WorkflowError


MAX_QUEUE = 20
INPUT_VERSION = 2
DETACHED_VERSION = 3
RESUMABLE_VERSIONS = (INPUT_VERSION, DETACHED_VERSION)
_REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class BatchConflict(RuntimeError):
    pass


class BatchUnavailable(RuntimeError):
    """Temporary contention must not turn the entire history UI read-only."""


@dataclass(frozen=True)
class BatchRequest:
    request_id: str
    content_digest: str
    origin: str
    entries: dict[str, str]
    motifs: dict[str, str]
    previous_digest: str | None = None

    @classmethod
    def take(cls, body: dict, origin: str) -> BatchRequest:
        """Fingerprint the submitted values before defaults or live data change them."""
        key = body.pop("request_id", uuid.uuid4().hex)
        if not isinstance(key, str) or not _REQUEST_ID.fullmatch(key):
            raise WorkflowError("request_id 必须是 1–128 个字母、数字或 ._:-")
        # A server restart or a cancelled switch rotates the auxiliary-file
        # approval. It authorizes a new draw, but cannot change an accepted one.
        # Keep the original body intact for require_confirmation at admission.
        previous = None
        content = digest([origin, body])
        if origin.startswith("regenerate:") and "resource_confirmation" in body:
            previous = content  # Earlier receipts included the exact approval.
            content = digest([origin, {k: v for k, v in body.items() if k != "resource_confirmation"}])
        expected = body.pop("input_revision", {})
        if not isinstance(expected, dict) or set(expected) - {"entries", "motifs"}:
            raise WorkflowError("input_revision 必须包含有效的词条修订")
        for records in expected.values():
            if not isinstance(records, dict) or any(
                    not isinstance(k, str) or not k or len(k) > 512 or
                    not isinstance(v, str) or not _SHA256.fullmatch(v) for k, v in records.items()):
                raise WorkflowError("请求中的词条修订无效")
        return cls(key, content, origin, dict(expected.get("entries", {})), dict(expected.get("motifs", {})), previous)

    def validate(self, catalog, motifs=None) -> None:
        for key, expected in self.entries.items():
            record = catalog.get(key) if catalog else None
            if not record or revision(record) != expected:
                raise BatchConflict("词条或关联资料已变化，请保留当前编辑并重新核对")
        if self.motifs and (not motifs or not motifs.matches_revisions(self.motifs)):
            raise BatchConflict("母题已变化，请保留当前编辑并重新核对母题库")


def _has_keys(db: sqlite3.Connection) -> bool:
    return any(row[1] == "request_key" for row in db.execute("PRAGMA table_info(batches)"))


def _attach_keys(db: sqlite3.Connection, *, existing: bool) -> None:
    # The batch side also identifies an accepted request. Otherwise loss of
    # one receipt (or all receipt tables) looks exactly like a new request.
    db.execute("ALTER TABLE batches ADD COLUMN request_key TEXT")
    if existing:
        db.execute("""UPDATE batches SET request_key = (
            SELECT request_id FROM batch_requests WHERE batch_id=batches.id
        ) WHERE id IN (SELECT batch_id FROM batch_requests)""")
    db.execute("CREATE UNIQUE INDEX batch_request_keys ON batches(request_key) WHERE request_key IS NOT NULL")


def _has_columns(db: sqlite3.Connection, table: str, names: str) -> bool:
    return set(names.split()).issubset(row[1] for row in db.execute(f"PRAGMA table_info({table})"))


def _protocol(db: sqlite3.Connection) -> int | None:
    tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_master WHERE type='table'
                        AND name IN ('batch_protocol','batch_requests','batch_progress','batch_attempts','attempt_outputs')""")}
    if not tables:
        return None if _has_keys(db) else 0
    if (not {"batch_protocol", "batch_requests"} <= tables
            or not _has_columns(db, "batch_protocol", "version")
            or not _has_columns(db, "batch_requests",
                                "admission_order request_id content_digest origin batch_id queue_id environment_id "
                                "input_version input_json input_digest asset_refs_json refs_digest output_folder")):
        return None
    versions = [r[0] for r in db.execute("SELECT version FROM batch_protocol LIMIT 2")]
    if versions == [1] and len(tables) == 2:
        return 1
    if ("batch_progress" not in tables or not _has_keys(db)
            or not _has_columns(db, "batch_progress", "batch_id sequence state_json state_digest")
            or not any(row[1] == "batch_request_keys" and row[2] for row in db.execute("PRAGMA index_list(batches)"))):
        return None
    if versions == [2] and len(tables) == 3:
        return 2
    if "batch_attempts" not in tables or not _has_columns(db, "batch_attempts",
            "attempt_id batch_id sequence environment_id input_digest sample_seed prompt_seed evidence_json "
            "evidence_digest status prompt_id cancel_requested error created_at updated_at"):
        return None
    if versions == [3] and "attempt_outputs" not in tables:
        return 3
    if (versions == [4] and "attempt_outputs" in tables and _has_columns(db, "attempt_outputs",
            "attempt_id node_id position receipt_digest image_id work_id")):
        return 4
    return None


def _enable_sources(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS batch_sources (
        batch_id TEXT PRIMARY KEY REFERENCES batch_requests(batch_id) ON DELETE CASCADE,
        body TEXT NOT NULL
    )""")


def initialize(db: sqlite3.Connection) -> None:
    # Partial restores and future protocol versions stay readable and never dispatch.
    current = _protocol(db)
    if current == 4:
        _enable_sources(db)
        return
    if current not in (0, 1, 2, 3):
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not _has_keys(db):
            _attach_keys(db, existing=current == 1)
        if current == 0:
            db.execute("CREATE TABLE batch_protocol(version INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO batch_protocol VALUES(1)")
            db.execute("""CREATE TABLE batch_requests (
                admission_order INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id TEXT NOT NULL UNIQUE, content_digest TEXT NOT NULL, origin TEXT NOT NULL,
                batch_id TEXT NOT NULL UNIQUE REFERENCES batches(id),
                queue_id TEXT NOT NULL UNIQUE, environment_id TEXT NOT NULL,
                input_version INTEGER NOT NULL, input_json TEXT NOT NULL, input_digest TEXT NOT NULL,
                asset_refs_json TEXT NOT NULL, refs_digest TEXT NOT NULL,
                output_folder TEXT
            )""")
        # Existing snapshots identified as v1 lack the actual pool candidates.
        # They keep their receipts and references without gaining a fictitious cursor.
        if current < 2:
            db.execute("""CREATE TABLE batch_progress (
                batch_id TEXT PRIMARY KEY REFERENCES batch_requests(batch_id),
                sequence INTEGER NOT NULL DEFAULT 0,
                state_json TEXT, state_digest TEXT
            )""")
        if current < 3:
            db.execute("""CREATE TABLE batch_attempts (
                attempt_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batch_requests(batch_id),
                sequence INTEGER NOT NULL CHECK(sequence>0), environment_id TEXT NOT NULL,
                input_digest TEXT NOT NULL, sample_seed INTEGER NOT NULL, prompt_seed INTEGER NOT NULL,
                evidence_json TEXT NOT NULL, evidence_digest TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('sending','submitted','completed','failed','cancelled','unknown')),
                prompt_id TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            db.execute("CREATE INDEX attempt_history ON batch_attempts(batch_id,sequence)")
        # Deleting a work removes the mutable link while retaining the slot
        # and work identity. A delayed duplicate can never recreate it.
        db.execute("""CREATE TABLE attempt_outputs (
            attempt_id TEXT NOT NULL REFERENCES batch_attempts(attempt_id), node_id TEXT NOT NULL,
            position INTEGER NOT NULL CHECK(position>=0), receipt_digest TEXT NOT NULL,
            image_id INTEGER UNIQUE REFERENCES images(id) ON DELETE SET NULL,
            work_id TEXT UNIQUE NOT NULL, PRIMARY KEY(attempt_id,node_id,position)
        )""")
        _enable_sources(db)
        db.execute("UPDATE batch_protocol SET version=4")


def supported(db: sqlite3.Connection) -> bool:
    return _protocol(db) == 4


# Cancelling a continuation or failing a later slot retires future grants.
# Earlier unresolved sends still need their source references and a check action.
_TERMINAL_UNKNOWN = """(b.status IN ('stopped','cancelled','error') AND EXISTS(
    SELECT 1 FROM batch_attempts a WHERE a.batch_id=b.id AND a.status='unknown'))"""


def active_asset_ids(db: sqlite3.Connection) -> set[str]:
    """Read only the compact reference list, never parse the whole frozen corpus."""
    if not supported(db):
        raise WorkflowError("批次回执不完整，已保留反推缓存")
    ids = set()
    for version, raw, expected, status in db.execute(f"""SELECT r.input_version,r.asset_refs_json,r.refs_digest,b.status
            FROM batches b LEFT JOIN batch_requests r ON b.id=r.batch_id AND b.request_key=r.request_id
            WHERE b.status IN ('queued','paused') OR (b.status NOT IN ('completed','error','cancelled','stopped')
                AND (b.request_key IS NOT NULL OR EXISTS(SELECT 1 FROM batch_requests rr WHERE rr.batch_id=b.id)))
                OR {_TERMINAL_UNKNOWN}"""):
        if version not in (1, *RESUMABLE_VERSIONS) or status not in (
                "queued", "running", "stopping", "paused", "interrupted", "unknown", "stopped", "cancelled", "error"):
            raise WorkflowError("批次等待记录格式不明，已保留反推缓存")
        if _checksum(raw) != expected:
            raise WorkflowError("批次参考图关联发生变化，已保留缓存")
        refs = json.loads(raw)
        if not isinstance(refs, list):
            raise WorkflowError("批次参考图关联无法核对，已保留缓存")
        for ref in refs:
            if (not isinstance(ref, list) or len(ref) != 2 or ref[0] not in ("input", "prompt")
                    or not isinstance(ref[1], str) or not _SHA256.fullmatch(ref[1])):
                raise WorkflowError("批次参考图关联无法核对，已保留缓存")
            ids.add(ref[1])
    return ids


def _checksum(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _restore(entry: dict, encoded: str) -> dict:
    if _checksum(encoded) != entry["input_digest"]:
        raise BatchConflict("排队时保存的批次输入已变化，已暂停派发")
    try:
        sources = entry.pop("sources", None)
        return {**entry, **batch_inputs.decode(encoded, sources)}
    except WorkflowError as error:
        raise BatchConflict(str(error)) from error
    except (TypeError, AttributeError, KeyError, ValueError) as error:
        raise BatchConflict("保存的批次输入不完整，无法可靠续抽") from error


def _draw_record(batch_id: str, sequence: int, session: DrawSession | None) -> tuple[str, str]:
    state = session.checkpoint() if session is not None else None
    raw = json.dumps([batch_id, sequence, state], ensure_ascii=False, separators=(",", ":"))
    return raw, _checksum(raw)


def _restore_draw(batch_id: str, sequence: int, encoded: str | None, checksum: str | None):
    if sequence == 0 and encoded is None and checksum is None:
        return 0, None  # Still waiting for this batch's initial recent selections.
    try:
        if not isinstance(encoded, str) or _checksum(encoded) != checksum:
            raise ValueError("进度记录不完整")
        key, cursor, state = json.loads(encoded)
        if key != batch_id or cursor != sequence:
            raise ValueError("进度与批次不符")
        return sequence, DrawSession.restore(state) if state is not None else None
    except (TypeError, ValueError) as error:
        raise BatchConflict(f"无法可靠续抽：{error}") from error


# A cursor only represents a contiguous prefix of grants from this environment.
# Later explicit retries can share a sequence, but must never fill a different slot.
_COMPLETE_PROGRESS = """p.sequence BETWEEN 0 AND b.total
    AND p.sequence=(SELECT COUNT(DISTINCT a.sequence) FROM batch_attempts a
        WHERE a.batch_id=r.batch_id AND a.sequence BETWEEN 1 AND p.sequence
        AND a.input_digest=r.input_digest AND a.environment_id=r.environment_id)
    AND NOT EXISTS(SELECT 1 FROM batch_attempts a WHERE a.batch_id=r.batch_id
        AND (a.sequence>p.sequence OR a.input_digest<>r.input_digest OR a.environment_id<>r.environment_id))"""


class BatchRequests:
    def __init__(self, history):
        self.history = history
        self.admission = asyncio.Lock()
        self.model_consent = submission_models.ModelConsent(self)
        self.witness: DispatchWitness | None = None

    @contextmanager
    def transition(self, batch_ids, *, retire=False):
        """Commit an external fence first. Losing the following COMMIT may only prevent a resume."""
        self.history.ensure_writable()
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            self.history.check_identity()
            guard = self.witness.advance(db, batch_ids, retire=retire) if self.witness else nullcontext()
            with guard:
                yield db
            self.history.check_identity()

    async def _call(self, function, *args, require_batches=True):
        def checked():
            if require_batches and not supported(self.history.connection):
                raise BatchUnavailable("批次回执缺失或版本不支持，请先核对完整的历史库")
            return function(*args)

        try:
            return await self.history._call(checked)
        except Discontinuous as error:
            raise BatchConflict(str(error)) from error
        except (sqlite3.Error, OSError) as error:
            raise BatchUnavailable(f"批次记录暂时无法核对或提交，请保留请求标识后重试 ({error})") from error

    async def lookup(self, request: BatchRequest) -> dict | None:
        return await self._call(self._lookup, request)

    def _lookup(self, request: BatchRequest) -> dict | None:
        self.history.check_identity()
        row = self.history.connection.execute("""SELECT r.request_id,r.content_digest,r.queue_id,r.admission_order,
            b.id,b.total,b.status,b.completed,b.error FROM batch_requests r LEFT JOIN batches b
            ON b.id=r.batch_id AND b.request_key=r.request_id
            WHERE r.request_id=?""", (request.request_id,)).fetchone()
        if row is None:
            if self.history.connection.execute("SELECT 1 FROM batches WHERE request_key=?", (request.request_id,)).fetchone():
                raise BatchUnavailable("原批次的入队回执缺失，请核对完整历史库")
            return None
        receipt = dict(row)
        if receipt["id"] is None:
            raise BatchUnavailable("原批次缺失，请核对完整历史库")
        stored = receipt.pop("content_digest")
        if stored != request.content_digest and (request.previous_digest is None or stored != request.previous_digest):
            raise BatchConflict("此请求标识已用于另一份内容，请先核对原批次")
        return {**receipt, "kind": "generation", "count": receipt["total"]}

    async def encode_input(self, request: BatchRequest, entry: dict) -> batch_inputs.StoredInput:
        return await asyncio.to_thread(batch_inputs.for_storage, entry, request.entries, request.motifs)

    async def accept(self, request: BatchRequest, entry: dict, *, queued: bool,
                     folder: str | None, encoded: batch_inputs.StoredInput) -> dict:
        return await self._call(self._accept, request, entry, encoded, queued, folder)

    def _accept(self, request, entry, stored, queued, folder):
        history = self.history
        history.ensure_writable()
        batch_id = uuid.uuid4().hex[:12]
        queue_id = "queue_" + uuid.uuid4().hex
        settings = entry["settings"]
        version = INPUT_VERSION if stored.sources is None else DETACHED_VERSION
        with history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            # A preflight lookup can precede another writer's committed receipt.
            # Re-read inside the transaction before reserving a batch or folder.
            existing = self._lookup(request)
            if existing is not None:
                return {**existing, "recalled": True}
            if queued and db.execute("SELECT COUNT(*) FROM batches WHERE status='queued'").fetchone()[0] >= MAX_QUEUE:
                raise BatchConflict(f"队列已满(最多 {MAX_QUEUE} 个)")
            if request.origin.startswith("regenerate:"):
                plan = (entry.get("resource_resolution") or {}).get("model_load") or {}
                if not plan.get("original") or plan.get("status") != "required":
                    raise BatchConflict("无法核实原主模型，请载入设置后另作新图")
                require_original(history, plan)
            history._insert_batch(batch_id, settings["count"], settings)
            db.execute("UPDATE batches SET request_key=? WHERE id=?", (request.request_id, batch_id))
            if queued:
                db.execute("UPDATE batches SET status='queued' WHERE id=?", (batch_id,))
            elif settings["workbench"] == "random":
                folder = history._reserve_random_folder(batch_id, folder)
            cursor = db.execute("""INSERT INTO batch_requests
                (request_id,content_digest,origin,batch_id,queue_id,environment_id,input_version,input_json,input_digest,
                 asset_refs_json,refs_digest,output_folder) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (
                request.request_id, request.content_digest, request.origin, batch_id, queue_id,
                entry["environment_id"], version, stored.encoded, stored.checksum, stored.refs, _checksum(stored.refs), folder))
            if stored.sources is not None:
                db.execute("INSERT INTO batch_sources(batch_id,body) VALUES(?,?)", (batch_id, stored.sources))
            db.execute("INSERT INTO batch_progress(batch_id) VALUES(?)", (batch_id,))
            self.model_consent.accept_selection(db, entry)
            if self.witness:
                self.witness.register(db, batch_id)
            history.check_identity()
            return {"id": batch_id, "queue_id": queue_id, "request_id": request.request_id,
                    "admission_order": cursor.lastrowid, "output_folder": folder, "input_digest": stored.checksum}

    async def waiting_input(self, entry: dict) -> dict:
        restored = await self.resume_input(entry["id"], expected=entry)
        if "continuation" in entry:
            restored["continuation"] = entry["continuation"]
        return restored

    async def resume_input(self, batch_id: str, *, expected: dict | None = None) -> dict:
        row = await self._call(self._read_input, batch_id)
        if expected and any(row[name] != expected[name] for name in ("queue_id", "input_digest", "environment_id")):
            raise BatchConflict("排队记录或原环境已变化，已停止派发")
        encoded = row.pop("input_json")
        return await asyncio.to_thread(_restore, row, encoded)

    async def verification_environment(self, batch_id: str) -> str:
        # Rechecking a receipt never draws a new candidate. A retired source
        # must not prevent output verification or change the original peer.
        row = await self._call(self._read_input, batch_id, False)
        if await asyncio.to_thread(_checksum, row["input_json"]) != row["input_digest"]:
            raise BatchConflict("排队时保存的批次输入已变化，无法核对")
        return row["environment_id"]

    def has_sources(self, batch_id: str) -> bool:
        return bool(self.history.connection.execute(
            "SELECT 1 FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone())

    async def release_completed(self, batch_id: str) -> None:
        """Optional post-commit cleanup must not roll back a confirmed receipt."""
        try:
            await self._call(self._release_completed, batch_id)
        except (BatchUnavailable, persistence.StorageReadOnlyError) as error:
            logging.getLogger(__name__).warning("批次 %s 候选副本未清理，已保留原记录。%s", batch_id, error)

    def _release_completed(self, batch_id: str):
        self.history.check_identity()
        if not self.has_sources(batch_id):
            return
        # A manual replacement may have filled a slot while an earlier grant
        # for that same sequence is still outstanding. Require both proofs.
        with self.history.connection as db:
            db.execute("""DELETE FROM batch_sources WHERE batch_id=? AND EXISTS (
                SELECT 1 FROM batches b JOIN batch_requests r ON r.batch_id=b.id AND r.request_id=b.request_key
                JOIN batch_progress p ON p.batch_id=b.id WHERE b.id=batch_sources.batch_id
                AND r.input_version=? AND b.status='completed' AND b.completed=b.total AND p.sequence=b.total
                AND NOT EXISTS (SELECT 1 FROM batch_attempts a WHERE a.batch_id=b.id
                    AND a.status IN ('sending','submitted','unknown'))
                AND b.total=(SELECT COUNT(DISTINCT a.sequence) FROM batch_attempts a
                    JOIN attempt_outputs o ON o.attempt_id=a.attempt_id
                    WHERE a.batch_id=b.id AND a.status='completed')
                AND """ + _COMPLETE_PROGRESS + ")", (batch_id, DETACHED_VERSION))
            self.history.check_identity()

    def _read_input(self, batch_id: str, include_sources: bool = True):
        self.history.check_identity()
        row = self.history.connection.execute("""SELECT r.batch_id AS id,r.queue_id,r.request_id,r.admission_order,
            r.environment_id,r.input_version,r.input_digest,r.input_json,r.output_folder,b.status
            FROM batch_requests r JOIN batches b ON b.id=r.batch_id AND b.request_key=r.request_id
            JOIN batch_progress p ON p.batch_id=r.batch_id WHERE r.batch_id=?
            AND """ + _COMPLETE_PROGRESS, (batch_id,)).fetchone()
        if row is None or row["input_version"] not in RESUMABLE_VERSIONS:
            raise BatchConflict("缺少完整批次输入或版本不支持，无法可靠续抽")
        entry = {**dict(row), "kind": "generation"}
        status = entry.pop("status")
        if include_sources and row["input_version"] == DETACHED_VERSION:
            source = self.history.connection.execute("SELECT body FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()
            if source is None:
                if status == "completed":
                    raise BatchConflict("该批次已完成并已释放候选副本，可从作品查看实抽")
                raise BatchConflict("缺少入队时的候选正文，未派发任务")
            entry["sources"] = source[0]
        return entry

    async def begin(self, entry: dict, base_folder: str | None) -> str | None:
        return await self._call(self._begin, entry, base_folder)

    def _begin(self, entry, base_folder):
        with self.transition([entry["id"]]) as db:
            current = db.execute("""SELECT r.output_folder FROM batch_requests r
                JOIN batches b ON b.id=r.batch_id AND b.request_key=r.request_id
                JOIN batch_progress p ON p.batch_id=r.batch_id
                WHERE r.batch_id=? AND r.queue_id=? AND b.status='queued' AND r.environment_id=?
                AND r.input_version IN (?,?) AND r.input_digest=?
                AND (? OR (p.sequence=0 AND p.state_json IS NULL AND p.state_digest IS NULL))""", (
                entry["id"], entry["queue_id"], entry["environment_id"], *RESUMABLE_VERSIONS, entry["input_digest"],
                "continuation" in entry)).fetchone()
            if current is None:
                raise BatchConflict("排队记录或原环境已变化，已停止派发")
            folder = current[0]
            if base_folder is not None and folder is None:
                folder = self.history._reserve_random_folder(entry["id"], base_folder)
                db.execute("UPDATE batch_requests SET output_folder=? WHERE batch_id=?", (folder, entry["id"]))
            db.execute("UPDATE batches SET status='running' WHERE id=?", (entry["id"],))
            return folder

    async def progress(self, batch_id: str) -> tuple[int, DrawSession | None]:
        row = await self._call(self._read_progress, batch_id)
        return await asyncio.to_thread(_restore_draw, batch_id, *row)

    def _read_progress(self, batch_id):
        self.history.check_identity()
        row = self.history.connection.execute("""SELECT p.sequence,p.state_json,p.state_digest
            FROM batch_progress p JOIN batch_requests r ON r.batch_id=p.batch_id
            JOIN batches b ON b.id=r.batch_id AND b.request_key=r.request_id
            WHERE p.batch_id=? AND r.input_version IN (?,?) AND """ + _COMPLETE_PROGRESS,
            (batch_id, *RESUMABLE_VERSIONS)).fetchone()
        if row is None:
            raise BatchConflict("缺少抽取进度或当前版本无法可靠续抽")
        return tuple(row)

    async def prepare_draw(self, batch_id: str, sequence: int, session: DrawSession | None):
        return await asyncio.to_thread(_draw_record, batch_id, sequence, session)


    async def start_draw(self, batch_id: str, record: tuple[str, str]) -> None:
        await self._call(self._start_draw, batch_id, record)

    def _start_draw(self, batch_id, record):
        with self.transition([batch_id]) as db:
            if not db.execute("""UPDATE batch_progress SET state_json=?,state_digest=?
                    WHERE batch_id=? AND sequence=0 AND state_json IS NULL AND state_digest IS NULL
                    AND EXISTS(SELECT 1 FROM batches b JOIN batch_requests r
                        ON b.id=r.batch_id AND b.request_key=r.request_id
                        WHERE b.id=? AND b.status='running' AND r.input_version IN (?,?))
                    AND NOT EXISTS(SELECT 1 FROM batch_attempts WHERE batch_id=?)""",
                    (*record, batch_id, batch_id, *RESUMABLE_VERSIONS, batch_id)).rowcount:
                raise BatchConflict("批次状态或抽取进度已变化，已停止派发")

    async def remove(self, ids: list[str], *, stop_id: str | None = None,
                     stop_preview: bool = False, previews=(), pause: bool = False, reason: str = "") -> None:
        """Stop and clear share one durable decision, including queued local previews."""
        if ids or stop_id or previews:
            await self._call(self._remove, ids, stop_id, stop_preview, previews, pause, reason,
                             require_batches=bool(ids or (stop_id and not stop_preview)))

    def _remove(self, ids, stop_id, stop_preview, previews, pause, reason):
        retired = list(ids) if not pause else []
        if stop_id and not stop_preview:
            retired.append(stop_id)
        with self.transition(retired, retire=True) as db:
            if stop_id:
                if stop_preview:
                    db.execute("""UPDATE prompt_jobs SET status='stopping',updated_at=CURRENT_TIMESTAMP
                                  WHERE id=? AND status IN ('queued','running','stopping')""", (stop_id,))
                else:
                    if not db.execute("""UPDATE batches SET status='stopping',updated_at=CURRENT_TIMESTAMP
                            WHERE id=? AND status IN ('running','stopping') AND EXISTS(
                                SELECT 1 FROM batch_requests r WHERE r.batch_id=batches.id
                                AND r.request_id=batches.request_key)""", (stop_id,)).rowcount:
                        raise BatchConflict("当前批次状态已变化，请重新核对")
                    db.execute("""UPDATE batch_attempts SET cancel_requested=1,updated_at=CURRENT_TIMESTAMP
                                  WHERE batch_id=? AND status IN ('sending','submitted')""", (stop_id,))
            for job_id in previews:
                if not db.execute("""UPDATE prompt_jobs SET status='cancelled',error='队列已清空',
                        updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='queued'""", (job_id,)).rowcount:
                    raise BatchConflict("提示词等待任务已变化，请先刷新队列")
            for batch_id in ids:
                if not db.execute("""UPDATE batches SET status=?,error=?,updated_at=CURRENT_TIMESTAMP
                        WHERE id=? AND status='queued' AND EXISTS(SELECT 1 FROM batch_requests r
                            WHERE r.batch_id=batches.id AND r.request_id=batches.request_key)""",
                        ("paused" if pause else "cancelled",
                         (reason or "上个任务尚未确认停止，等待核对") if pause else "等待批次已取消", batch_id)).rowcount:
                    raise BatchConflict("排队记录已变化，请先刷新批次状态")
            self.history.check_identity()

    async def recovery(self) -> list[dict[str, Any]]:
        if not self.history.available:
            return []
        return await self._call(self._recovery)

    def _recovery(self, batch_id: str | None = None):
        return [{**dict(row), "kind": "generation", "can_resume": False,
                 **({"error": "旧批次缺少抽取进度，无法可靠续抽"} if row["input_version"] not in RESUMABLE_VERSIONS else {})}
                for row in self.history.connection.execute(f"""SELECT b.id,b.status,b.total,b.completed,b.error,
                    r.request_id,r.queue_id,r.admission_order,r.environment_id,r.input_version,
                    (SELECT COUNT(*) FROM attempt_outputs o JOIN batch_attempts a ON a.attempt_id=o.attempt_id
                        WHERE a.batch_id=b.id) AS output_count,
                    (SELECT COUNT(DISTINCT a.sequence) FROM batch_attempts a
                        WHERE a.batch_id=b.id AND a.status IN ('sending','submitted','unknown')) AS unknown_count
                    FROM batches b JOIN batch_requests r ON b.id=r.batch_id AND b.request_key=r.request_id
                    WHERE (b.status IN ('paused','interrupted','unknown') OR {_TERMINAL_UNKNOWN})
                        AND (? IS NULL OR b.id=?)
                    ORDER BY r.admission_order""", (batch_id, batch_id))]
