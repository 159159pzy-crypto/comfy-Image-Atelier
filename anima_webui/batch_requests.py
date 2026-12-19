"""Durable generation receipts share the history writer with the batch they identify."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any

from . import krea_cast
from .entry_identity import digest, revision
from .workflow import WorkflowError


MAX_QUEUE = 20
INPUT_VERSION = 1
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

    @classmethod
    def take(cls, body: dict, origin: str) -> BatchRequest:
        """Fingerprint the submitted values before defaults or live data change them."""
        key = body.pop("request_id", uuid.uuid4().hex)
        if not isinstance(key, str) or not _REQUEST_ID.fullmatch(key):
            raise WorkflowError("request_id 必须是 1–128 个字母、数字或 ._:-")
        content = digest([origin, body])
        expected = body.pop("input_revision", {})
        if (not isinstance(expected, dict) or set(expected) - {"entries"} or
                not isinstance(expected.get("entries", {}), dict)):
            raise WorkflowError("input_revision 必须包含有效的词条修订")
        entries = expected.get("entries", {})
        if any(not isinstance(k, str) or not k or len(k) > 512 or
               not isinstance(v, str) or not _SHA256.fullmatch(v) for k, v in entries.items()):
            raise WorkflowError("请求中的词条修订无效")
        return cls(key, content, origin, dict(entries))

    def validate(self, catalog) -> None:
        for key, expected in self.entries.items():
            record = catalog.get(key) if catalog else None
            if not record or revision(record) != expected:
                raise BatchConflict("词条或关联资料已变化，请保留当前编辑并重新核对")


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


def initialize(db: sqlite3.Connection) -> None:
    # Either table on its own is evidence of a partial restore. Never treat
    # missing receipts as an empty workbench and silently accept the same ID.
    if _has_keys(db):
        return
    tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_master WHERE type='table'
                                          AND name IN ('batch_protocol','batch_requests')""")}
    if tables and (len(tables) != 2 or [r[0] for r in db.execute("SELECT version FROM batch_protocol LIMIT 2")] != [1]):
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        _attach_keys(db, existing=bool(tables))
        if tables:
            return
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


def supported(db: sqlite3.Connection) -> bool:
    tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_master WHERE type='table'
                                          AND name IN ('batch_protocol','batch_requests')""")}
    return len(tables) == 2 and _has_keys(db) and [r[0] for r in db.execute("SELECT version FROM batch_protocol LIMIT 2")] == [1]


def active_asset_ids(db: sqlite3.Connection) -> set[str]:
    """Read only the compact reference list, never parse the whole frozen corpus."""
    if not supported(db):
        raise WorkflowError("批次回执不完整，已保留反推缓存")
    ids = set()
    for version, raw, expected, status in db.execute("""SELECT r.input_version,r.asset_refs_json,r.refs_digest,b.status
            FROM batches b LEFT JOIN batch_requests r ON b.id=r.batch_id AND b.request_key=r.request_id
            WHERE b.status IN ('queued','paused') OR (b.request_key IS NOT NULL AND
                  b.status NOT IN ('completed','error','cancelled','stopped'))"""):
        if version != INPUT_VERSION or status not in ("queued", "running", "stopping", "paused", "interrupted", "unknown"):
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


def _encode(entry: dict, request: BatchRequest) -> tuple[str, str]:
    rules = entry["rules"]
    inputs = {name: entry[name] for name in ("settings", "seeds", "regeneration", "binding_snapshot",
                                             "cast_sources", "resource_resolution")}
    inputs["rules"] = None if rules is None else {
        profile: {**values, "disabledBuiltins": sorted(values["disabledBuiltins"])}
        for profile, values in rules.profiles.items()
    }
    inputs["input_revision"] = {"entries": request.entries}
    settings = inputs["settings"]
    refs = []
    if settings.get("workbench") == "single" and settings.get("generation_mode") == "img2img":
        refs.append(["input", settings["single"]["input_image_id"]])
    return (json.dumps(inputs, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            json.dumps(refs, separators=(",", ":")))


def _restore(entry: dict, encoded: str) -> dict:
    if _checksum(encoded) != entry["input_digest"]:
        raise BatchConflict("排队时保存的批次输入已变化，已暂停派发")
    inputs = json.loads(encoded)
    rules = inputs["rules"]
    if rules is not None:
        frozen = copy.copy(entry["rules"])
        for values in rules.values():
            values["disabledBuiltins"] = set(values["disabledBuiltins"])
        frozen.profiles = rules
        inputs["rules"] = frozen
    if inputs["cast_sources"] is not None:
        inputs["cast_sources"] = krea_cast.restore_sources(
            inputs["cast_sources"], inputs["settings"], inputs["rules"])
    return {**entry, **inputs}


class BatchRequests:
    def __init__(self, history):
        self.history = history
        self.admission = asyncio.Lock()

    async def _call(self, function, *args):
        def checked():
            if not supported(self.history.connection):
                raise BatchUnavailable("批次回执缺失或版本不支持，请先核对完整的历史库")
            return function(*args)

        try:
            return await self.history._call(checked)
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
        if receipt.pop("content_digest") != request.content_digest:
            raise BatchConflict("此请求标识已用于另一份内容，请先核对原批次")
        return {**receipt, "kind": "generation", "count": receipt["total"]}

    async def accept(self, request: BatchRequest, entry: dict, *, queued: bool, folder: str | None) -> dict:
        encoded, refs = await asyncio.to_thread(_encode, entry, request)
        return await self._call(self._accept, request, entry, encoded, refs, queued, folder)

    def _accept(self, request, entry, encoded, refs, queued, folder):
        history = self.history
        history.ensure_writable()
        batch_id = uuid.uuid4().hex[:12]
        queue_id = "queue_" + uuid.uuid4().hex
        settings = entry["settings"]
        checksum = _checksum(encoded)
        with history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            # A preflight lookup can precede another writer's committed receipt.
            # Re-read inside the transaction before reserving a batch or folder.
            existing = self._lookup(request)
            if existing is not None:
                return {**existing, "recalled": True}
            if queued and db.execute("SELECT COUNT(*) FROM batches WHERE status='queued'").fetchone()[0] >= MAX_QUEUE:
                raise BatchConflict(f"队列已满(最多 {MAX_QUEUE} 个)")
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
                entry["environment_id"], INPUT_VERSION, encoded, checksum, refs, _checksum(refs), folder))
            history.check_identity()
            return {"id": batch_id, "queue_id": queue_id, "request_id": request.request_id,
                    "admission_order": cursor.lastrowid, "output_folder": folder, "input_digest": checksum}

    async def waiting_input(self, entry: dict) -> dict:
        encoded = await self._call(self._waiting_input, entry)
        return await asyncio.to_thread(_restore, entry, encoded)

    def _waiting_input(self, entry):
        self.history.check_identity()
        row = self.history.connection.execute("""SELECT input_json FROM batch_requests
            WHERE batch_id=? AND queue_id=? AND input_version=? AND input_digest=?""",
            (entry["id"], entry["queue_id"], INPUT_VERSION, entry["input_digest"])).fetchone()
        if row is None:
            raise BatchConflict("排队记录缺失或版本不支持，已停止派发")
        return row[0]

    async def begin(self, entry: dict, base_folder: str | None) -> str | None:
        return await self._call(self._begin, entry, base_folder)

    def _begin(self, entry, base_folder):
        self.history.ensure_writable()
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            self.history.check_identity()
            current = db.execute("""SELECT r.output_folder FROM batch_requests r JOIN batches b ON b.id=r.batch_id
                WHERE r.batch_id=? AND r.queue_id=? AND b.status='queued' AND r.environment_id=?
                AND r.input_version=? AND r.input_digest=?""", (
                entry["id"], entry["queue_id"], entry["environment_id"], INPUT_VERSION, entry["input_digest"])).fetchone()
            if current is None:
                raise BatchConflict("排队记录或原环境已变化，已停止派发")
            folder = current[0]
            if base_folder is not None:
                folder = self.history._reserve_random_folder(entry["id"], base_folder)
                db.execute("UPDATE batch_requests SET output_folder=? WHERE batch_id=?", (folder, entry["id"]))
            db.execute("UPDATE batches SET status='running' WHERE id=?", (entry["id"],))
            return folder

    async def remove(self, ids: list[str]) -> None:
        if ids:
            await self._call(self._remove, ids)

    def _remove(self, ids):
        self.history.ensure_writable()
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            self.history.check_identity()
            for batch_id in ids:
                if not db.execute("""UPDATE batches SET status='cancelled',error='等待批次已取消'
                                     WHERE id=? AND status='queued'""", (batch_id,)).rowcount:
                    raise BatchConflict("排队记录已变化，请先刷新批次状态")

    async def recovery(self) -> list[dict[str, Any]]:
        if not self.history.available:
            return []
        return await self._call(self._recovery)

    def _recovery(self):
        return [{**dict(row), "kind": "generation", "can_resume": False}
                for row in self.history.connection.execute("""SELECT b.id,b.status,b.total,b.completed,b.error,
                    r.request_id,r.queue_id,r.admission_order,r.environment_id
                    FROM batches b JOIN batch_requests r ON b.id=r.batch_id
                    WHERE b.status IN ('paused','interrupted','unknown') ORDER BY r.admission_order""")]
