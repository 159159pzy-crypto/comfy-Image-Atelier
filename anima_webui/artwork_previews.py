"""One bounded preview worker. SQLite, not an in-memory queue, owns every obligation."""
from __future__ import annotations

import asyncio
from collections import Counter, deque
from dataclasses import astuple, dataclass
import io
import logging
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING, Any
import uuid

from . import preview_files
from .artwork_originals import read_original, require_original, require_reference
from .async_utils import finish_mutation
from .comfy import ComfyError
from .image_location import ImageLocationError
from .legacy_originals import LegacyOriginals
from .persistence import StorageReadOnlyError
from .preview_files import PreviewError, PreviewFile
from .preview_retirement import PreviewRetirement
from .workflow import WorkflowError

if TYPE_CHECKING:
    from .creative import CreativeStore
    from .data_pair import DataPair
    from .history import HistoryStore


logger = logging.getLogger(__name__)
_INTERNAL = object()
_REASONS = {
    "pending": "正在后台准备本地预览",
    "publishing": "正在核对本地预览文件",
    "unverified": "缺少原图归属证据，不能从同名文件补图",
    "identity": "作品身份损坏，不能生成预览，请核对资料库备份",
    "environment": "原生成环境不可用，请连接原环境后重试",
    "changed": "原图内容或作品版本已变化，请核对原件后重试",
    "missing": "原图缺失或读取失败，请恢复原件并连接原环境后重试",
    "oversize": "文件或解码尺寸超过预览处理上限",
    "invalid": "原图损坏或格式不支持，无法生成本地预览",
    "disk": "本地预览写入失败，请检查磁盘空间与目录权限后重试",
    "damaged": "本地预览缺失或校验失败，可连接原环境从已核实的原件补齐",
}


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS artwork_previews (
        image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
        status TEXT NOT NULL DEFAULT 'pending'
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS preview_jobs ON artwork_previews(status, image_id)")
    # Keep ownership evidence after record removal. A file with no live
    # history row may still be referenced by a draft or rollback snapshot.
    db.execute("""CREATE TABLE IF NOT EXISTS artwork_preview_files (
        token TEXT PRIMARY KEY, image_id INTEGER UNIQUE REFERENCES images(id) ON DELETE SET NULL,
        artwork_ref TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
        source_width INTEGER NOT NULL, source_height INTEGER NOT NULL
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS preview_versions ON artwork_preview_files(artwork_ref)")
    db.execute("""INSERT INTO artwork_previews(image_id, status)
        SELECT id, CASE WHEN original_json = '{}' THEN 'unverified' ELSE 'pending' END
        FROM images i WHERE NOT EXISTS (SELECT 1 FROM artwork_previews p WHERE p.image_id=i.id)""")


def _description(record: dict, status: str, receipt: PreviewFile | None) -> dict:
    if status == "ready":
        if receipt and receipt.artwork_ref == record["artwork_ref"]:
            return {"status": "ready", "retryable": False,
                    "source_width": receipt.source_width, "source_height": receipt.source_height}
        status = "changed"
    if record["original"]["status"] != "verified" and not record.get("legacy_access"):
        status = "unverified"
    queued = status in ("pending", "publishing")
    return {"status": "pending" if queued else "missing", "code": status,
            "reason": _REASONS.get(status, "预览状态未知，请核对资料库版本"),
            "retryable": status in _REASONS and not queued and status not in ("unverified", "identity")}


def attach(db: sqlite3.Connection, records: list[dict]) -> None:
    if not records:
        return
    items = {row["id"]: row for row in records}
    placeholders = ",".join("?" for _ in items)
    for item in db.execute(f"""SELECT p.image_id AS id,p.status,f.*
            FROM artwork_previews p LEFT JOIN artwork_preview_files f ON f.image_id=p.image_id
            WHERE p.image_id IN ({placeholders})""", tuple(items)):
        record = items[item["id"]]
        receipt = PreviewFile(*item[2:]) if item["token"] else None
        record["preview"] = _description(record, item["status"], receipt)


@dataclass(frozen=True, slots=True)
class _Job:
    record: dict
    status: str
    file: PreviewFile | None

    @property
    def description(self) -> dict:
        return _description(self.record, self.status, self.file)


class _Source:
    """One event-loop-only buffer, charged until discarded or encoding finishes."""

    def __init__(self, owner: PreviewSources):
        self.owner = owner
        self._buffer = io.BytesIO()
        self.body = b""
        self.reference: str | None = None
        self.proof: dict | None = None
        self.expiry = asyncio.get_running_loop().call_later(owner.LIFETIME, self.release)

    @property
    def size(self) -> int:
        return len(self.body) if self._buffer.closed else self._buffer.tell()

    def append(self, chunk: bytes) -> None:
        if self._buffer.closed:
            return
        if (type(chunk) is not bytes or self.size + len(chunk) > self.owner.MAX_IMAGE
                or sum(s.size for s in self.owner.slots) + len(chunk) > self.owner.MAX_TOTAL):
            self.release()
            return
        try:
            self._buffer.write(chunk)
        except MemoryError:
            self.release()

    def seal(self, proof: dict) -> None:
        if self._buffer.closed or proof["status"] != "verified" or self.size != proof["size"]:
            self.release()
            return
        # Freeze exactly the immutable chunks hashed at intake. No writable
        # buffer or shared receipt is retained by the consumer.
        try:
            self.body = self._buffer.getvalue()
            self.proof = proof.copy()
        except MemoryError:
            self.release()
        finally:
            self._buffer.close()

    def release(self) -> None:
        self.expiry.cancel()
        self.owner.slots.discard(self)
        self._buffer.close()
        self.body = b""


class PreviewSources:
    """Transient verified input for one preview service. Never a source for original operations."""

    MAX_IMAGE = 8 * 1024**2
    MAX_TOTAL = 32 * 1024**2
    MAX_COUNT = 8
    LIFETIME = 30

    def __init__(self):
        self.slots: set[_Source] = set()
        self.misses = 0
        self._recent_misses: deque[str] = deque(maxlen=self.MAX_COUNT)

    def reserve(self) -> _Source | None:
        if len(self.slots) >= self.MAX_COUNT:
            return None
        source = _Source(self)
        self.slots.add(source)
        return source

    def offer_legacy(self, body: bytes, proof: dict) -> None:
        """Reuse immutable bytes already checked for this historical preview."""
        if len(body) > self.MAX_IMAGE or sum(s.size for s in self.slots) + len(body) > self.MAX_TOTAL:
            return
        source = self.reserve()
        if source is not None:
            source._buffer.close()
            source.body = body
            source.proof = proof
            source.reference = proof["artwork_ref"]

    def take(self, reference: str, proof: dict) -> _Source | None:
        source = next((s for s in self.slots if s.reference == reference), None)
        if source is not None:
            if source.proof == proof and len(source.body) == proof["size"]:
                source.reference = None
                source.expiry.cancel()
                return source
            source.release()
        self.misses += 1
        self._recent_misses.append(reference)
        return None

    def offer(self, source: _Source, reference: str, since: int) -> None:
        # A wake-up can reach the worker before the commit returns here. Only
        # drop the work already fetched, unless the bounded log has wrapped.
        if (source in self.slots and self.misses - since <= len(self._recent_misses)
                and reference not in self._recent_misses):
            source.reference = reference

    def clear(self, *, offered_only: bool = False) -> None:
        for source in tuple(self.slots):
            if not offered_only or source.reference is not None:
                source.release()


class ArtworkPreviews:
    def __init__(self, directory: Path, history: HistoryStore, client: Any, *,
                 creative: CreativeStore | None = None, pair: DataPair | None = None):
        self.directory = directory.parent.resolve(strict=True) / directory.name
        self.history = history
        self.client = client
        self.legacy = LegacyOriginals(history, client)
        self._session = uuid.uuid4().hex
        self._retirement = PreviewRetirement(self.directory, history, creative, pair) if creative else None
        self._reading: Counter[str] = Counter()
        self._readers = asyncio.Semaphore(4)
        self._wake = asyncio.Event()
        self._idle = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._fetch: asyncio.Task | None = None
        self._active: tuple[str, asyncio.Event] | None = None
        self._closed = False
        self._sources = PreviewSources()

    def _signal(self) -> None:
        self._idle.clear()
        self._wake.set()

    async def start(self) -> None:
        if self._worker or self._closed or not self.history.available:
            return
        loop = asyncio.get_running_loop()
        self.history.notify_previews = lambda: loop.call_soon_threadsafe(self._signal)
        self.history.preview_sources = self._sources
        self._worker = asyncio.create_task(self._run(), name="artwork-previews")
        self._signal()

    async def idle(self) -> None:
        if self._worker and not self._closed:
            await self._idle.wait()

    async def close(self) -> None:
        self._closed = True
        if self.history.preview_sources is self._sources:
            self.history.notify_previews = None
            self.history.preview_sources = None
        self._sources.clear()
        self._wake.set()
        if self._fetch is not None:
            self._fetch.cancel()
        if self._worker is not None:
            await asyncio.shield(self._worker)

    def _lookup(self, image_id: int, reference: Any = _INTERNAL, *, read_only: bool = False) -> _Job:
        record = self.history._get_image_file(image_id, read_only=read_only)
        if reference is not _INTERNAL:
            require_reference(record, reference)
        row = self.history.connection.execute("""SELECT p.status, f.* FROM artwork_previews p
            LEFT JOIN artwork_preview_files f ON p.image_id=f.image_id WHERE p.image_id=?""", (image_id,)).fetchone()
        if row is None:
            raise KeyError(image_id)
        return _Job(record, row["status"], PreviewFile(*row[1:]) if row["token"] else None)

    def _next(self) -> _Job | None:
        for status in ("publishing", "pending"):
            row = self.history.connection.execute(
                "SELECT image_id FROM artwork_previews JOIN images ON id=image_id "
                "WHERE status=? ORDER BY image_id LIMIT 1", (status,)
            ).fetchone()
            if row:
                return self._lookup(row[0])
        return None

    def _transition(self, job: _Job, status: str, file: PreviewFile | None = None) -> _Job:
        image_id = job.record["id"]
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                current = self._lookup(image_id)
            except KeyError as error:
                raise ImageLocationError("作品已移除，请刷新作品列表", code="preview_changed") from error
            if (current.record["artwork_ref"] != job.record["artwork_ref"]
                    or (current.status, current.file) != (job.status, job.file)):
                raise ImageLocationError("本地预览状态已变化，请刷新作品", code="preview_changed")
            if file:
                db.execute("UPDATE artwork_preview_files SET image_id=NULL WHERE image_id=?", (image_id,))
                db.execute("INSERT INTO artwork_preview_files VALUES(?,?,?,?,?,?,?)", astuple(file))
            db.execute("UPDATE artwork_previews SET status=? WHERE image_id=?", (status, image_id))
            self.history.check_identity()
        return _Job(job.record, status, file or job.file)

    async def _run(self) -> None:
        while not self._closed:
            await self._wake.wait()
            self._wake.clear()
            try:
                while not self._closed:
                    job = await self.history._call(self._next)
                    if not job or self._closed:
                        break
                    finished = asyncio.Event()
                    self._active = (job.record["artwork_ref"], finished)
                    try:
                        await self._process(job)
                    except ImageLocationError:
                        # Deletion or another version won the race. Never
                        # apply the old job's result to a new row.
                        continue
                    finally:
                        self._active = None
                        finished.set()
            except (StorageReadOnlyError, sqlite3.Error, OSError) as error:
                logger.warning("本地预览暂时无法更新，已保留待办记录 (%s)", error)
            finally:
                if not self._wake.is_set() or self._closed:
                    # A deleted or replaced work may have left an unclaimed offer.
                    self._sources.clear(offered_only=True)
                    self._idle.set()

    async def _make(self, job: _Job) -> tuple[PreviewFile, bytes]:
        try:
            proof = job.record.get("legacy_match") or require_original(job.record)
            if proof["size"] > preview_files.MAX_SOURCE_BYTES:
                raise PreviewError("oversize")
            source = self._sources.take(job.record["artwork_ref"], proof) if job.file is None else None
            if source is not None:
                body = source.body
            else:
                fetch = (self.legacy.read(job.record) if job.record.get("legacy_match") else
                         read_original(self.client, job.record, max_bytes=preview_files.MAX_SOURCE_BYTES))
                self._fetch = asyncio.create_task(fetch)
                body, _ = await asyncio.wait_for(self._fetch, timeout=30)
        except ImageLocationError as error:
            code = {"original_changed": "changed", "original_environment": "environment",
                    "original_unverified": "unverified"}.get(error.code, "missing")
            raise PreviewError(code) from error
        except (ComfyError, OSError, KeyError) as error:
            raise PreviewError("missing") from error
        finally:
            self._fetch = None
        try:
            return await asyncio.to_thread(preview_files.encode, job.record, body, self._session)
        finally:
            if source is not None:
                source.release()

    async def _process(self, job: _Job) -> None:
        try:
            require_reference(job.record, job.record["artwork_ref"])
        except ImageLocationError:
            await self.history._call(self._transition, job, "identity")
            return
        try:
            if job.status == "publishing":
                # Crash after publication but before marking ready. Only the
                # recorded version, digest, format and dimensions can recover.
                if not job.file or job.file.artwork_ref != job.record["artwork_ref"]:
                    raise PreviewError("changed")
                await asyncio.to_thread(preview_files.read, self.directory, job.file)
            else:
                file, body = await self._make(job)
                job = await self.history._call(self._transition, job, "publishing", file)
                await asyncio.to_thread(preview_files.publish, self.directory, file, body)
        except asyncio.CancelledError:
            if not self._closed:
                raise
            return
        except PreviewError as error:
            await self.history._call(self._transition, job, error.code)
            return
        except (OSError, WorkflowError):
            await self.history._call(self._transition, job, "disk")
            return
        await self.history._call(self._transition, job, "ready")

    async def read(self, image_id: int, reference: str) -> bytes:
        self._reading[reference] += 1
        try:
            return await self._read(image_id, reference)
        finally:
            self._reading[reference] -= 1
            if not self._reading[reference]:
                del self._reading[reference]

    async def retire(self, reference: str) -> bool:
        if (not self._retirement or self._closed or self._reading[reference]
                or (self._active and self._active[0] == reference)):
            return False
        return await finish_mutation(self._retirement.retire(reference, self._session))

    async def _read(self, image_id: int, reference: str) -> bytes:
        async with self._readers:
            job = await self.history._call(self._lookup, image_id, reference, read_only=True)
            if not job.file or job.description["status"] != "ready":
                raise ImageLocationError(job.description["reason"], code="preview_unavailable")
            try:
                # Cancellation does not stop an OS read. Keep the usage
                # lease and the reader slot until the file has been released.
                body = await finish_mutation(asyncio.to_thread(preview_files.read, self.directory, job.file))
            except PreviewError as error:
                if not self.history.read_only_reason:
                    await self.history._call(self._transition, job, error.code)
                raise ImageLocationError(_REASONS[error.code], code="preview_unavailable") from error
            current = await self.history._call(self._lookup, image_id, reference, read_only=True)
            if current.file != job.file or current.status != "ready":
                raise ImageLocationError("预览版本已变化，请刷新作品", code="preview_changed")
            return body

    def display(self, record: dict, info: dict) -> dict:
        # This is only a display preference. Every original-only action still
        # independently verifies the environment and exact file.
        if info["status"] == "ready" and (self.history.read_only_reason or getattr(self.client, "local_only_reason", None)
                or (not record.get("legacy_access") and
                    record["original"].get("environment_id") != getattr(self.client, "environment_id", None))):
            return {**info, "prefer_local": True}
        return info

    async def status(self, image_id: int, reference: str) -> dict:
        job = await self.history._call(self._lookup, image_id, reference, read_only=True)
        return self.display(job.record, job.description)

    async def thumbnail_source(self, record: dict) -> bytes | None:
        image_id, reference = record["id"], record["artwork_ref"]
        info = await self.status(image_id, reference)
        # Join a publication already underway for this exact artwork. Never
        # block a requested thumbnail on the rest of the background backlog.
        active = self._active
        if info["status"] == "pending" and active and active[0] == reference:
            await active[1].wait()
            info = await self.status(image_id, reference)
        if info["status"] == "ready":
            return await self.read(image_id, reference)
        # Only a pinned local preview can bypass the normal original check.
        if self._closed:
            raise ComfyError("预览服务正在关闭")
        self.history.ensure_writable()
        return None

    async def retry(self, image_id: int, reference: str) -> dict:
        job = await self.history._call(self._lookup, image_id, reference)
        if not job.record.get("legacy_match"):
            require_original(job.record)
        if job.description["retryable"]:
            job = await self.history._call(self._transition, job, "pending")
        if job.description["status"] == "pending":
            self._signal()
        return job.description
