"""Server-owned, bounded artwork exports served by the browser's download manager."""
from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import shutil
import stat
import time
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote

from aiohttp import web

from .artwork_originals import artwork_references, check_content, require_original, require_reference, verify_environment
from .comfy import ComfyImageReadError
from .export_clean import CleanImageError, CleanOutputLimitError, clean_image
from .history import HistoryStore
from .image_location import ImageLocationError, reserved_windows_name
from .workflow import WorkflowError


logger = logging.getLogger(__name__)
ACTIVE = {"queued", "running", "cancelling"}
MANIFEST = "失败清单.json"
MAX_BATCH = 500
CHUNK = 256 * 1024


class ItemFailure(Exception):
    def __init__(self, reason: str, retryable: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


class ArchiveFailure(Exception):
    """The ZIP itself cannot be published, including any previously written entry."""


def safe_filename(name: str, image_id: int) -> str:
    value = unicodedata.normalize("NFC", str(name or "").replace("\\", "/").rsplit("/", 1)[-1])
    value = "".join("_" if c in '<>:"|?*' or unicodedata.category(c).startswith("C") else c for c in value)
    value = value.strip().rstrip(". ")
    if not value or value in {".", ".."}:
        return f"作品-{image_id}"
    if reserved_windows_name(value):
        value = "_" + value
    return _short_name(value, "")


def _short_name(name: str, suffix: str) -> str:
    stem, ext = os.path.splitext(name)
    if len((name + suffix).encode("utf-8")) <= 240:
        return stem + suffix + ext
    stem, ext = stem[:240], ext[:16]
    # Leave room for the largest UTF-8 character and avoid splitting Unicode.
    while len((stem + suffix + ext).encode("utf-8")) > 240:
        stem = stem[:-1]
    return stem + suffix + ext


def _entry_name(name: str, image_id: int, names: set[str]) -> str:
    candidate = name
    sequence = 1
    while candidate.casefold() in names:
        suffix = f"-{image_id}" if sequence == 1 else f"-{image_id}-{sequence}"
        candidate = _short_name(name, suffix)
        sequence += 1
    return candidate


def _original_check(path: Path, expected_size: int, expected_hash: bytes, filename: str) -> str:
    with path.open("rb") as stream:
        header = stream.read(128)
        stream.seek(0)
        if (not expected_size or os.fstat(stream.fileno()).st_size != expected_size
                or hashlib.file_digest(stream, "sha256").digest() != expected_hash):
            raise ItemFailure("原图传输或落盘不完整", True)
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header.lstrip().lower().startswith((b"<!doctype html", b"<html", b'{"error"')):
        raise ItemFailure("上游没有返回原图", True)
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def _lease(stream) -> bool:
    """Acquire a process-lifetime advisory lock, released by the OS on crash."""
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0)
                                             & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _open_workspace(root: Path, directory: Path):
    root.mkdir(parents=True, exist_ok=True)
    if _is_link(root):
        raise OSError("导出临时目录必须是工作台专属目录")
    # A stable root lock serializes the tiny interval between creating a run
    # token and locking it. This also makes orphan-token cleanup safe on Windows.
    guard_path = root / ".workspace.lock"
    if guard_path.is_symlink() or (guard_path.exists() and _is_link(guard_path)):
        raise OSError("导出目录锁无效")
    with guard_path.open("a+b") as guard:
        deadline = time.monotonic() + 5
        while not _lease(guard):
            if time.monotonic() >= deadline:
                raise OSError("导出临时目录正由其他工作台清理")
            time.sleep(0.05)
        return _claim_workspace(root, directory)


def _claim_workspace(root: Path, directory: Path):
    for candidate in root.iterdir():
        match = re.fullmatch(r"(run-[a-f0-9]{32})(?:\.lock)?", candidate.name)
        if not match:
            continue
        old_directory = root / match.group(1)
        token = old_directory.with_suffix(".lock")
        try:
            if ((token.exists() or token.is_symlink()) and _is_link(token)
                    or (old_directory.exists() or old_directory.is_symlink())
                    and (_is_link(old_directory) or not old_directory.is_dir())):
                continue
            if not old_directory.exists() and not token.exists():
                continue
            with token.open("a+b") as owner:
                if not _lease(owner):
                    continue
                if old_directory.exists():
                    shutil.rmtree(old_directory)
            token.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
    token = directory.with_suffix(".lock")
    owner = token.open("x+b")
    try:
        owner.write(b"1")
        owner.flush()
        if not _lease(owner):
            raise OSError("无法锁定导出临时目录")
        directory.mkdir(mode=0o700)
    except BaseException:
        owner.close()
        token.unlink(missing_ok=True)
        raise
    return owner


async def _disk(function, *args, **kwargs):
    # A cancelled coroutine cannot close or delete a file still used by a thread.
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
        finally:
            if task.done() and not task.cancelled():
                task.exception()
        raise


@dataclass
class ExportTask:
    kind: str
    mode: str
    ids: tuple[int, ...]
    references: dict[int, str]
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "queued"
    succeeded: int = 0
    failures: list[dict] = field(default_factory=list)
    names: dict[int, str] = field(default_factory=dict)
    filename: str = ""
    mime: str = "application/octet-stream"
    artifact: Path | None = None
    expires: float = 0
    finished: float = 0
    transfers: int = 0
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task | None = None

    def snapshot(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "mode": self.mode, "status": self.status,
            "total": len(self.ids), "processed": self.succeeded + len(self.failures),
            "succeeded": self.succeeded, "failed": len(self.failures), "failures": list(self.failures),
            "image_id": self.ids[0] if self.kind == "single" else None, "filename": self.filename,
            "download_url": f"/api/exports/{self.id}/download" if self.status == "ready" else None,
            "expires_at": datetime.fromtimestamp(self.expires, timezone.utc).isoformat() if self.expires else None,
        }


class ArtworkExportService:
    def __init__(self, storage: Path, history, client, manager, *, legacy=None):
        self.legacy = legacy
        self.root = Path(storage) / "artwork-exports"
        self.directory = self.root / f"run-{uuid.uuid4().hex}"
        self.history, self.client, self.manager = history, client, manager
        self.max_image_bytes = 128 * 1024**2
        self.max_pixels = 40_000_000
        self.max_temp_bytes = 4 * 1024**3
        self.timeout = 120
        self.ttl = 30 * 60
        self.jobs: dict[str, ExportTask] = {}
        self._sizes: dict[Path, int] = {}
        self._used = 0
        self._garbage: set[Path] = set()
        self._clean_slot = asyncio.Lock()
        self._single_slot = asyncio.Semaphore(1)
        self._owner = None
        self._init_task: asyncio.Task | None = None
        self._storage_error = ""
        self._maintenance: asyncio.Task | None = None
        self._closing = False
        self._transfer_count = 0
        self._transfers_done = asyncio.Event()
        self._transfers_done.set()

    async def start(self):
        if self._owner or self._closing:
            return
        if self._init_task is None or self._init_task.done():
            self._init_task = asyncio.create_task(self._initialize())
        # A request retrying initialization can disconnect while the thread owns a lock.
        await asyncio.shield(self._init_task)

    async def _initialize(self):
        try:
            self._owner = await _disk(_open_workspace, self.root, self.directory)
        except OSError as error:
            if error.errno in {errno.EACCES, errno.EPERM}:
                self._storage_error = "无法访问导出临时目录，请检查工作台数据目录权限"
            elif _no_space(error):
                self._storage_error = "导出临时目录磁盘空间不足"
            else:
                self._storage_error = "导出临时目录不可用，请检查工作台数据目录后重试"
            logger.warning("导出临时目录初始化失败", exc_info=True)
        else:
            self._storage_error = ""
            if not self._closing:
                self._maintenance = asyncio.create_task(self._maintain())

    def busy(self) -> bool:
        return bool(self._transfer_count or any(job.status in ACTIVE for job in self.jobs.values()))

    def using_original(self, image_id: int, reference: str) -> bool:
        return any(job.status in ACTIVE and job.references.get(image_id) == reference for job in self.jobs.values())

    def _reserve(self, path: Path, size: int):
        previous = self._sizes.get(path, 0)
        if self._used + size - previous > self.max_temp_bytes:
            raise ItemFailure(f"导出临时文件合计超过 {self._size_label(self.max_temp_bytes)}", True)
        self._used += size - previous
        self._sizes[path] = size

    @staticmethod
    def _size_label(size: int) -> str:
        if size >= 1024**3 and size % 1024**3 == 0:
            return f"{size // 1024**3} GiB"
        if size >= 1024**2 and size % 1024**2 == 0:
            return f"{size // 1024**2} MiB"
        return f"{size} 字节"

    async def _remove(self, path: Path):
        try:
            await _disk(path.unlink, missing_ok=True)
        except OSError:
            if path not in self._garbage:
                logger.warning("导出临时文件删除延后", exc_info=True)
            self._garbage.add(path)
        else:
            self._garbage.discard(path)
            self._used -= self._sizes.pop(path, 0)

    def _lookup(self, key: str) -> ExportTask:
        job = self.jobs.get(key)
        if not job:
            raise web.HTTPNotFound(reason="导出任务不存在或已清理")
        self._mark_expired(job)
        return job

    @staticmethod
    def _mark_expired(job: ExportTask):
        if job.status == "ready" and time.time() >= job.expires:
            job.status = "expired"

    def list(self) -> dict:
        for job in self.jobs.values():
            self._mark_expired(job)
        return {"tasks": [j.snapshot() for j in reversed(self.jobs.values())]}

    async def create(self, kind: str, mode: str, image_ids, *, artworks=None) -> ExportTask:
        if kind not in ("batch", "single") or mode not in ("original", "clean"):
            raise WorkflowError("导出类型或模式无效")
        ids = HistoryStore.artwork_image_ids(image_ids)
        if len(ids) > MAX_BATCH:
            raise WorkflowError(f"每批最多导出 {MAX_BATCH} 张作品")
        if kind == "single" and len(ids) != 1:
            raise WorkflowError("单张导出只接受一个作品 ID")
        if not self._owner and not self._closing:
            await self.start()
            if self._storage_error:
                raise web.HTTPServiceUnavailable(reason=self._storage_error)
        async with self.manager._start_lock:
            if self.manager.shutting_down or self._closing:
                raise web.HTTPConflict(reason="服务正在关闭，无法接受新导出")
            if kind == "batch" and any(j.kind == "batch" and j.status in ACTIVE for j in self.jobs.values()):
                raise web.HTTPConflict(reason="已有批量导出任务正在打包")
            job = ExportTask(kind, mode, tuple(ids), artwork_references(ids, artworks))
            self.jobs[job.id] = job
            job.worker = asyncio.create_task(self._run(job))
            return job

    async def retry(self, key: str) -> ExportTask:
        job = self._lookup(key)
        if job.status not in {"ready", "failed", "expired"}:
            raise web.HTTPConflict(reason="当前任务不能重试")
        ids = [failure["image_id"] for failure in job.failures if failure["retryable"]]
        if not ids:
            raise web.HTTPConflict(reason="没有可重试的失败项")
        return await self.create(job.kind, job.mode, ids, artworks={str(i): job.references[i] for i in ids})

    def cancel(self, key: str) -> ExportTask:
        job = self._lookup(key)
        if job.status in ACTIVE:
            job.status = "cancelling"
            job.cancel.set()
        elif job.status != "cancelled":
            raise web.HTTPConflict(reason="任务已结束")
        return job

    async def _run(self, job: ExportTask):
        async def prepare():
            slot = self._single_slot if job.kind == "single" else contextlib.nullcontext()
            async with slot:
                if job.cancel.is_set():
                    return
                job.status = "running"
                await self._prepare(job)

        work = asyncio.create_task(prepare())
        cancellation = asyncio.create_task(job.cancel.wait())
        outcome = "failed"
        try:
            await asyncio.wait((work, cancellation), return_when=asyncio.FIRST_COMPLETED)
            if job.cancel.is_set():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                outcome = "cancelled"
            else:
                await work
                outcome = "ready" if job.artifact else "failed"
        except Exception as error:
            if not isinstance(error, (ArchiveFailure, OSError, ItemFailure)):
                logger.exception("导出任务失败")
            reason = str(error) if isinstance(error, (ItemFailure, ArchiveFailure)) else _disk_reason(error)
            previous = {f["image_id"]: f for f in job.failures}
            job.failures = [previous.get(i) or _failure(i, job.names.get(i, ""),
                                                       ItemFailure(reason, True)) for i in job.ids]
            job.succeeded = 0
        finally:
            cancellation.cancel()
            await asyncio.gather(cancellation, return_exceptions=True)
            for path in list(self._sizes):
                if path.name.startswith(job.id + ".") and not (outcome == "ready" and path == job.artifact):
                    await self._remove(path)
            await self._drain_garbage(job)
            if job.cancel.is_set():
                outcome = "cancelled"
            if outcome != "ready":
                if job.artifact and job.artifact in self._sizes:
                    await self._remove(job.artifact)
                    await self._drain_garbage(job)
                job.artifact = None
            job.finished = time.time()
            if outcome == "ready":
                job.expires = job.finished + self.ttl
            job.status = outcome

    async def _drain_garbage(self, job: ExportTask):
        # On Windows a virus scanner can briefly retain a just-closed handle.
        # Report the terminal state only once the owned scratch files are gone.
        while not self._closing:
            pending = [p for p in self._garbage if p.name.startswith(job.id + ".")]
            if not pending:
                return
            await asyncio.sleep(0.25)
            for path in pending:
                await self._remove(path)

    async def _prepare(self, job: ExportTask):
        archive = self.directory / (job.id + ".zip")
        names = {MANIFEST.casefold()}
        entries = []
        archive_size = 22  # ZIP end-of-central-directory record
        zf = None
        try:
            for index, image_id in enumerate(job.ids):
                src = self.directory / f"{job.id}.{image_id}.source"
                clean = self.directory / f"{job.id}.{image_id}.clean"
                name = ""
                try:
                    record = await self.history.get_image_file(image_id)
                    require_reference(record, job.references[image_id])
                    name = safe_filename(record["filename"], image_id)
                    job.names[image_id] = name
                    if job.kind == "single":
                        job.filename = name
                    try:
                        mime = await self._fetch(record, src, name)
                        require_reference(await self.history.get_image_file(image_id), job.references[image_id])
                        artifact = src
                        if job.mode == "clean":
                            mime = await self._clean(src, clean)
                            await self._remove(src)
                            artifact = clean
                    except OSError as error:
                        raise ItemFailure(_disk_reason(error), True) from error
                    if job.kind == "single":
                        job.artifact, job.mime = artifact, mime
                    else:
                        entry = _entry_name(name, image_id, names)
                        start = zf.start_dir if zf else 0
                        size = self._sizes[artifact]
                        next_size = archive_size + _zip_growth(entry, size, start)
                        remaining = len(job.ids) - index - 1
                        reserve = 0
                        if remaining or job.failures:
                            # Each compact controlled error record has a <=240-byte name.
                            # Keep room for failures even when other exports fill the disk.
                            report_budget = len(_manifest(job.failures)) + 512 * remaining
                            reserve = _zip_growth(MANIFEST, report_budget, start + size + 30 + len(entry.encode()))
                        self._reserve(archive, next_size + reserve)
                        if zf is None:
                            zf = zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED)
                        await _disk(_write_entry, zf, artifact, entry)
                        archive_size = next_size
                        entries.append(entry)
                        names.add(entry.casefold())
                    job.succeeded += 1
                except KeyError:
                    job.failures.append(_failure(image_id, name, ItemFailure("历史记录不存在")))
                except ImageLocationError as error:
                    failure = ItemFailure(str(error), retryable=error.code == "original_environment")
                    job.failures.append(_failure(image_id, name, failure))
                except (ItemFailure, ComfyImageReadError) as error:
                    job.failures.append(_failure(image_id, name, error))
                except CleanImageError as error:
                    job.failures.append(_failure(image_id, name, ItemFailure(str(error))))
                finally:
                    for path in (src, clean):
                        if path != job.artifact and path in self._sizes:
                            await self._remove(path)
            if zf:
                if job.failures:
                    content = _manifest(job.failures)
                    self._reserve(archive, archive_size + _zip_growth(MANIFEST, len(content), zf.start_dir))
                    await _disk(zf.writestr, MANIFEST, content)
                    entries.append(MANIFEST)
                await _disk(zf.close)
                zf = None
                await _disk(_check_archive, archive, entries)
                self._reserve(archive, archive.stat().st_size)
                job.artifact, job.mime, job.filename = archive, "application/zip", f"作品导出-{job.id[:8]}.zip"
        finally:
            if zf:
                await _disk(zf.close)

    async def _fetch(self, record, path: Path, filename: str) -> str:
        if self.legacy and record.get("legacy_access"):
            try:
                source = await asyncio.wait_for(self.legacy.resolve(record), self.timeout)
            except TimeoutError as error:
                raise ItemFailure("读取历史原图超时", True) from error
            except ImageLocationError as error:
                if error.code in {"original_unverified", "original_changed", "preview_pending"}:
                    raise ItemFailure(str(error), retryable=True) from error
                raise
            size = len(source.body)
            if size > self.max_image_bytes:
                raise ItemFailure(f"原图超过单图 {self._size_label(self.max_image_bytes)} 限制")
            self._reserve(path, size)
            await _disk(path.write_bytes, source.body)
            return await _disk(_original_check, path, size, bytes.fromhex(source.sha256), filename)
        expected = require_original(record)["environment_id"]
        await verify_environment(self.client, expected)
        digest = hashlib.sha256()
        size = 0
        self._reserve(path, 0)
        with path.open("wb") as output:
            async with contextlib.aclosing(self.client.stream_image(
                record, max_bytes=self.max_image_bytes, timeout=self.timeout
            )) as upstream:
                async for chunk in upstream:
                    size += len(chunk)
                    if size > self.max_image_bytes:
                        raise ItemFailure(f"原图超过单图 {self._size_label(self.max_image_bytes)} 限制")
                    self._reserve(path, size)
                    await _disk(output.write, chunk)
                    digest.update(chunk)
            await _disk(output.flush)
        await verify_environment(self.client, expected)
        check_content(record, size, digest.hexdigest())
        return await _disk(_original_check, path, size, digest.digest(), filename)

    async def _clean(self, src: Path, dest: Path):
        async with self._clean_slot:
            available = min(self.max_image_bytes, self.max_temp_bytes - self._used)
            if available <= 0:
                raise ItemFailure(f"导出临时文件合计超过 {self._size_label(self.max_temp_bytes)}", True)
            self._reserve(dest, available)
            try:
                mime = await _disk(clean_image, src, dest, max_bytes=available, max_pixels=self.max_pixels)
            except CleanOutputLimitError as error:
                if available < self.max_image_bytes:
                    raise ItemFailure(f"导出临时文件合计超过 {self._size_label(self.max_temp_bytes)}", True) from error
                raise ItemFailure(f"清洁副本超过单图 {self._size_label(self.max_image_bytes)} 限制") from error
            self._reserve(dest, dest.stat().st_size)
            return mime

    async def download(self, request: web.Request):
        async with self.manager._start_lock:
            if self.manager.shutting_down or self._closing:
                raise web.HTTPConflict(reason="服务正在关闭")
            job = self._lookup(request.match_info["id"])
            if job.status == "expired":
                raise web.HTTPGone(reason="导出文件已过期")
            if job.status != "ready" or not job.artifact:
                raise web.HTTPConflict(reason="导出文件尚不可用")
            job.transfers += 1
            self._transfer_count += 1
            self._transfers_done.clear()
        try:
            with job.artifact.open("rb") as stream:
                fallback = "artwork.zip" if job.kind == "batch" else f"artwork-{job.ids[0]}"
                response = web.StreamResponse(headers={
                    "Content-Type": job.mime, "Content-Length": str(os.fstat(stream.fileno()).st_size),
                    "Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''" + quote(job.filename, safe=""),
                    "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                    "X-Frame-Options": "DENY",
                })
                try:
                    await response.prepare(request)
                    while chunk := await _disk(stream.read, CHUNK):
                        await response.write(chunk)
                    await response.write_eof()
                except (ConnectionResetError, BrokenPipeError):
                    response.force_close()
                return response
        finally:
            job.transfers -= 1
            self._transfer_count -= 1
            if not self._transfer_count:
                self._transfers_done.set()
            self._mark_expired(job)
            if job.status == "expired" and not job.transfers:
                await self._discard_artifact(job)

    async def _discard_artifact(self, job: ExportTask):
        path, job.artifact = job.artifact, None
        if path:
            await self._remove(path)

    async def reap(self):
        for job in list(self.jobs.values()):
            self._mark_expired(job)
            if job.status == "expired" and not job.transfers:
                await self._discard_artifact(job)
            threshold = max(job.expires, job.finished) + self.ttl
            if job.finished and time.time() >= threshold and not job.transfers and not job.artifact:
                self.jobs.pop(job.id, None)
        for path in list(self._garbage):
            await self._remove(path)

    async def _maintain(self):
        while True:
            await asyncio.sleep(5)
            await self.reap()

    async def close(self):
        self._closing = True
        if self._init_task:
            await asyncio.shield(self._init_task)
        if self._maintenance:
            self._maintenance.cancel()
            await asyncio.gather(self._maintenance, return_exceptions=True)
        for job in self.jobs.values():
            if job.status in ACTIVE:
                job.cancel.set()
        await asyncio.gather(*(j.worker for j in self.jobs.values() if j.worker), return_exceptions=True)
        await self._transfers_done.wait()
        if self._owner:
            try:
                await _disk(shutil.rmtree, self.directory)
            except OSError:
                logger.warning("关闭服务时导出临时文件被占用，将在下次启动清理", exc_info=True)
            finally:
                self._owner.close()
                self._owner = None
                try:
                    self.directory.with_suffix(".lock").unlink(missing_ok=True)
                except OSError:
                    logger.warning("关闭服务时导出目录锁被占用，将在下次启动清理", exc_info=True)
        self._sizes.clear()
        self._used = 0


def _failure(image_id, filename, error):
    return {"image_id": image_id, "filename": filename, "reason": error.reason, "retryable": error.retryable}


def _disk_reason(error):
    if _no_space(error):
        return "导出临时目录磁盘空间不足"
    return "导出临时文件读写失败"


def _no_space(error):
    return isinstance(error, OSError) and (error.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", -1)}
                                           or getattr(error, "winerror", None) == 112)


def _manifest(failures):
    report = [{k: v for k, v in failure.items() if k != "retryable"} for failure in failures]
    return json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode()


def _zip_growth(name: str, size: int, start: int) -> int:
    name_bytes = len(name.encode())
    growth = size + 76 + 2 * name_bytes  # stored data, local header and central directory
    if start > zipfile.ZIP64_LIMIT:
        growth += 12  # ZIP64 central extra field for header_offset
    if start <= zipfile.ZIP64_LIMIT < start + size + 30 + name_bytes:
        growth += 76  # ZIP64 end record and locator
    return growth


def _check_archive(path: Path, entries: list[str]):
    try:
        with zipfile.ZipFile(path) as reopened:
            if reopened.namelist() != entries or reopened.testzip() is not None:
                raise ArchiveFailure("ZIP 成品未通过完整性校验")
    except zipfile.BadZipFile as error:
        raise ArchiveFailure("ZIP 成品未通过完整性校验") from error


def _write_entry(archive: zipfile.ZipFile, path: Path, name: str):
    info = zipfile.ZipInfo(name)
    info.file_size = path.stat().st_size
    with path.open("rb") as source, archive.open(info, "w") as entry:
        shutil.copyfileobj(source, entry, CHUNK)


def register_export_routes(app, service, json_body):
    async def create(request):
        body = await json_body(request)
        if not set(body) <= {"kind", "mode", "image_ids", "artworks"}:
            raise WorkflowError("导出只接受作品编号、版本、类型和模式")
        job = await service.create(body.get("kind"), body.get("mode", "original"), body.get("image_ids"),
                                   artworks=body.get("artworks"))
        return web.json_response(job.snapshot(), status=202)

    async def listing(_):
        return web.json_response(service.list())

    async def status(request):
        return web.json_response(service._lookup(request.match_info["id"]).snapshot())

    async def action(request):
        if await json_body(request):
            raise WorkflowError("取消或重试无需其他参数")
        if request.match_info["action"] == "cancel":
            return web.json_response(service.cancel(request.match_info["id"]).snapshot())
        job = await service.retry(request.match_info["id"])
        return web.json_response(job.snapshot(), status=202)

    app.router.add_post("/api/exports", create)
    app.router.add_get("/api/exports", listing)
    app.router.add_get("/api/exports/{id}", status)
    app.router.add_post(r"/api/exports/{id}/{action:cancel|retry}", action)
    app.router.add_get("/api/exports/{id}/download", service.download, allow_head=False)
