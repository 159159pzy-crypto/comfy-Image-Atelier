"""Delete selected history records and their explicitly requested local originals."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
import errno
import logging
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any, BinaryIO

from .history import HistoryStore
from .legacy_preview_source import LocalOriginal
from .artwork_files import delete_open_file, verified_file
from .artwork_originals import check_local_owner, require_original, require_reference, verify_environment
from . import image_location
from .image_location import ImageLocationError
from .persistence import StorageReadOnlyError
from .workflow import WorkflowError


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _PinnedOriginal:
    path: Path
    references: tuple[sqlite3.Row, ...]
    stream: BinaryIO | None
    shared_ids: tuple[int, ...] = ()
    legacy: LocalOriginal | None = None


def deletion_image_path(directory: Path, record: dict[str, Any]) -> Path:
    """Permit a missing leaf, but never interpret an unavailable root as absence."""
    parts = image_location._record_parts(record)
    try:
        root = directory.resolve(strict=True)
        if not root.is_dir():
            raise OSError("not a directory")
    except (OSError, RuntimeError, ValueError):
        raise ImageLocationError("无法访问 ComfyUI 图片目录，未删除记录", code="image_directory_unavailable") from None
    try:
        target = root.joinpath(*parts).resolve(strict=False)
        if not target.is_relative_to(root) or target == root:
            raise ImageLocationError("图片路径超出 ComfyUI 文件目录", code="invalid_image_location", status=400)
        try:
            info = target.stat()
        except FileNotFoundError:
            return target
        if not stat.S_ISREG(info.st_mode):
            raise ImageLocationError("原图路径不是普通文件", code="invalid_image_location", status=400)
        return target
    except ImageLocationError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise ImageLocationError("无法访问原图文件，请检查目录与文件权限", code="image_file_unavailable") from None


def _result(image_id: int, **values: Any) -> dict[str, Any]:
    return {"id": image_id, "record_deleted": False, "file_deleted": False,
            "file_missing": False, "code": "", "error": "", **values}


def _remove_empty_image_folder(folder: Path, stats: dict[str, Any], file_type: str) -> str | None:
    try:
        root = Path(image_location.comfy_image_directory(stats, file_type)).resolve(strict=True)
        if folder == root:
            return None
        if root not in folder.parents or folder.resolve(strict=True) != folder:
            return "原图目录路径已变化，已跳过空文件夹清理"
        # Custom input, output and temp roots may be nested inside one another.
        for other_type in image_location._FILE_TYPES - {file_type}:
            other_root = image_location.comfy_image_directory(stats, other_type)
            if folder == Path(other_root).resolve():
                return None
        folder.rmdir()
    except FileNotFoundError:
        pass
    except OSError as error:
        if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            return "原图和记录已删除，文件夹清理失败，请检查文件夹占用或权限"
    except (ImageLocationError, RuntimeError, ValueError):
        return "无法核实原图目录路径，已跳过空文件夹清理"
    return None


class ArtworkDeletionService:
    def __init__(self, history: HistoryStore, thumbnails: Any | None = None, *, client: Any = None, previews: Any = None,
                 exporting: Callable[[int, str], bool] | None = None):
        self.history = history
        self.client = client
        self.exporting = exporting
        self.thumbnails = thumbnails
        self.previews = previews
        self._lock = asyncio.Lock()

    async def delete(self, image_id: int, mode: str = "record", *,
                     stats: dict[str, Any] | None = None, comfy_url: str = "",
                     references: dict[int, str] | None = None) -> dict[str, Any]:
        if type(image_id) is not int or not 1 <= image_id <= 2**63 - 1:
            raise WorkflowError("作品 ID 必须为正整数")
        if not isinstance(mode, str) or mode not in {"record", "file"}:
            raise WorkflowError("删除模式必须为 record 或 file")
        self.history.ensure_writable()
        return await self._finish(asyncio.create_task(self._run(image_id, mode, stats or {}, comfy_url,
                                                                 (references or {}).get(image_id))))

    async def delete_many(self, image_ids: list[int], mode: str, *,
                          stats: dict[str, Any] | None = None, comfy_url: str = "",
                          references: dict[int, str] | None = None) -> dict[str, Any]:
        ids = self.history.artwork_image_ids(image_ids)
        if not isinstance(mode, str) or mode not in {"record", "file"}:
            raise WorkflowError("删除模式必须为 record 或 file")
        self.history.ensure_writable()
        return await self._finish(asyncio.create_task(self._run_many(ids, mode, stats or {}, comfy_url,
                                                                      dict(references or {}))))

    @staticmethod
    async def _finish(task: asyncio.Task) -> dict[str, Any]:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # A worker may have unlinked or committed already. Finish derived
            # cleanup even if the HTTP caller is cancelled more than once.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise

    async def _verify_file_mode(self, stats: dict[str, Any], comfy_url: str) -> None:
        if not image_location.IS_WINDOWS:
            raise ImageLocationError("删除原文件仅支持本机 Windows ComfyUI", code="image_delete_unsupported")
        await asyncio.to_thread(image_location.verify_local_comfy, comfy_url, stats)

    async def _retire_assets(self, result: dict[str, Any], reference: str | None) -> None:
        if self.thumbnails is not None and (result["record_deleted"] or result["code"] == "already_missing"):
            try:
                await self.thumbnails.discard(result["id"])
            except Exception:
                warning = "记录已删除，缩略图缓存清理失败，将在后续维护时重试"
                result["warning"] = f"{result['warning']}。{warning}" if result.get("warning") else warning
        if self.previews and result["record_deleted"] and reference:
            try:
                await self.previews.retire(reference)
            except Exception:
                logger.exception("作品记录已删除，无法确认长期预览清理结果")
                warning = "记录已删除，长期预览需另行核对"
                result["warning"] = f"{result['warning']}。{warning}" if result.get("warning") else warning

    async def _delete_checked(self, image_id: int, mode: str, stats: dict, reference: str | None) -> dict:
        self.history.ensure_writable()
        try:
            record = await self.history.get_image_file(image_id)
        except KeyError:
            return _result(image_id, code="already_missing")
        try:
            require_reference(record, reference)
            if mode == "record":
                return await self.history._call(self._delete, image_id, mode, stats, reference)
            image_location._record_parts(record)
            legacy = None
            if record.get("legacy_access") and self.previews:
                legacy = await self.previews.legacy.resolve(record)
            else:
                await verify_environment(self.client, require_original(record)["environment_id"])
            if self.exporting and self.exporting(image_id, record["artwork_ref"]):
                raise ImageLocationError("作品正在导出，完成或取消后再删除原图", code="original_in_use")
            others = await self.history._call(self._references, image_id)
            # Hashing and directory walks may take seconds. Keep the history
            # worker free and the verified handle pinned until the commit.
            with ExitStack() as handles:
                original = await asyncio.to_thread(self._pin, handles, record, stats, others, legacy)
                if original.shared_ids:
                    return _result(image_id, code="file_shared", shared_ids=list(original.shared_ids),
                                   error="原文件仍被其他历史记录引用，未删除原文件或记录")
                if self.exporting and self.exporting(image_id, record["artwork_ref"]):
                    raise ImageLocationError("作品正在导出，完成或取消后再删除原图", code="original_in_use")
                result = await self.history._call(self._delete, image_id, mode, stats, reference, original)
            if result["file_deleted"] and result["record_deleted"] and not (legacy and legacy.external):
                warning = await asyncio.to_thread(_remove_empty_image_folder, original.path.parent, stats,
                                                  record.get("file_type") or "output")
                if warning:
                    result["warning"] = warning
            return result
        except ImageLocationError as error:
            return _result(image_id, code=error.code, error=str(error))
        except OSError:
            return _result(image_id, code="image_delete_failed", error="无法删除原文件，请检查文件占用或目录权限")

    async def _run(self, image_id: int, mode: str, stats: dict[str, Any], comfy_url: str,
                   reference: str | None) -> dict[str, Any]:
        async with self._lock:
            if mode == "file":
                try:
                    await self._verify_file_mode(stats, comfy_url)
                except ImageLocationError as error:
                    return self._payload(mode, [_result(image_id, code=error.code, error=str(error))])
            result = await self._delete_checked(image_id, mode, stats, reference)
            await self._retire_assets(result, reference)
            return self._payload(mode, [result])

    async def _run_many(self, image_ids: list[int], mode: str, stats: dict[str, Any], comfy_url: str,
                        references: dict[int, str]) -> dict[str, Any]:
        async with self._lock:
            # Protection may have changed while another deletion owned the lock.
            self.history.ensure_writable()
            if mode == "file":
                try:
                    await self._verify_file_mode(stats, comfy_url)
                except ImageLocationError as error:
                    return self._payload(mode, [_result(image_id, code=error.code, error=str(error)) for image_id in image_ids])
            results = []
            for index, image_id in enumerate(image_ids):
                try:
                    result = await self._delete_checked(image_id, mode, stats, references.get(image_id))
                except StorageReadOnlyError as error:
                    if not results:
                        raise
                    # Never hide already committed results behind a top-level 503.
                    results.extend(_result(pending_id, code=error.code, error=str(error))
                                   for pending_id in image_ids[index:])
                    break
                except Exception:
                    logger.exception("作品 %s 批量删除失败", image_id)
                    result = _result(image_id, code="deletion_error", error="无法确认删除结果，请刷新后重试")
                await self._retire_assets(result, references.get(image_id))
                results.append(result)
            return self._payload(mode, results)

    @staticmethod
    def _payload(mode: str, results: list[dict[str, Any]]) -> dict[str, Any]:
        # Keep the single-delete HTTP response compatible with existing clients.
        success = sum(bool(result["record_deleted"] or result["code"] == "already_missing") for result in results)
        return {"mode": mode, "results": results, "deleted_count": sum(result["record_deleted"] for result in results),
                "success_count": success, "failed_count": len(results) - success,
                "file_deleted_count": sum(result["file_deleted"] for result in results)}

    def _rollback(self) -> None:
        try:
            if self.history.connection.in_transaction:
                self.history.connection.rollback()
        except sqlite3.Error as error:
            self.history._protect_storage(f"历史数据库事务回滚失败({error})")

    @staticmethod
    def _path(record: dict[str, Any], stats: dict[str, Any]) -> Path:
        directory = image_location.comfy_image_directory(stats, record.get("file_type") or "output")
        return deletion_image_path(Path(directory), record)

    def _references(self, image_id: int) -> tuple[sqlite3.Row, ...]:
        return tuple(self.history.connection.execute(
            "SELECT id, work_id, filename, subfolder, file_type FROM images WHERE id != ? ORDER BY id", (image_id,)
        ))

    @staticmethod
    def _reject_redirect(path: Path, record: dict, stats: dict) -> None:
        root = image_location.comfy_image_directory(stats, record.get("file_type") or "output")
        expected = Path(root).resolve(strict=True).joinpath(*image_location._record_parts(record))
        if path != expected:
            raise ImageLocationError("原图路径包含重定向，未删除文件或记录", code="image_location_changed")

    def _pin(self, handles: ExitStack, record: dict, stats: dict, others: tuple[sqlite3.Row, ...],
             legacy: LocalOriginal | None = None) -> _PinnedOriginal:
        path = legacy.path if legacy else self._path(record, stats)
        shared = []
        for row in others:
            try:
                if legacy and legacy.external and row["file_type"] == "output":
                    candidate = deletion_image_path(legacy.output, dict(row))
                else:
                    candidate = self._path(dict(row), stats)
            except ImageLocationError as error:
                # Legacy spellings such as "./file.png" can alias a valid
                # output even though they themselves cannot be opened.
                raise ImageLocationError(f"无法核实作品 #{row['id']} 对原图的引用，未删除文件或记录",
                                         code="file_references_unavailable") from error
            if os.path.normcase(str(candidate)) == os.path.normcase(str(path)):
                shared.append(row["id"])
        if shared:
            return _PinnedOriginal(path, others, None, tuple(shared))
        if legacy:
            legacy.check(self.client, record)
            source = handles.enter_context(verified_file(path, record, deleting=True, legacy=legacy))
            return _PinnedOriginal(path, others, source, legacy=legacy)
        self._reject_redirect(path, record, stats)
        try:
            source = handles.enter_context(verified_file(path, record, deleting=True))
        except FileNotFoundError:
            if image_location.verified_legacy_output(record, stats) is not None:
                raise ImageLocationError(
                    "原图位于只读的旧输出目录，已保留文件和记录。可选择「只删除记录」。",
                    code="legacy_output_read_only",
                ) from None
            source = None
        return _PinnedOriginal(path, others, source)

    def _delete(self, image_id: int, mode: str, stats: dict[str, Any], reference: str,
                original: _PinnedOriginal | None = None) -> dict[str, Any]:
        self.history.ensure_writable()
        connection = self.history.connection
        if mode == "record":
            try:
                connection.execute("BEGIN IMMEDIATE")
                require_reference(self.history._get_image_file(image_id), reference)
                deleted = connection.execute("DELETE FROM images WHERE id = ?", (image_id,)).rowcount > 0
                connection.commit()
                return _result(image_id, record_deleted=deleted, code="deleted" if deleted else "already_missing")
            except KeyError:
                self._rollback()
                return _result(image_id, code="already_missing")
            except ImageLocationError as error:
                self._rollback()
                return _result(image_id, code=error.code, error=str(error))
            except sqlite3.Error:
                self._rollback()
                return _result(image_id, code="database_error", error="历史记录写入失败，记录未删除")

        if original is None:
            raise ImageLocationError("未取得原件核对结果", code="original_unverified")
        deleted_file = missing_file = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            # Check the locator and the complete reference snapshot again.
            # Do not rescan other directories under SQLite's write lock.
            try:
                record = self.history._get_image_file(image_id)
            except KeyError:
                self._rollback()
                return _result(image_id, code="already_missing")
            legacy = original.legacy
            if legacy:
                match = record.get("legacy_match")
                if (not match or match["directory_id"] != legacy.directory_id or match["sha256"] != legacy.sha256
                        or match["size"] != len(legacy.body) or match["environment_id"] != legacy.binding.identity):
                    raise ImageLocationError("原图匹配信息已变化", code="record_changed")
            if record["artwork_ref"] != reference or (not legacy and self._path(record, stats) != original.path):
                raise ImageLocationError("作品记录已变化，请刷新后重试", code="record_changed")
            if self._references(image_id) != original.references:
                raise ImageLocationError("原图引用已变化，请刷新后重试", code="file_references_changed")
            connection.execute("DELETE FROM images WHERE id = ?", (image_id,))
            # Reject a junction changed after either earlier resolution.
            if legacy:
                legacy.check(self.client, record)
                confirmed = legacy.path
            else:
                confirmed = self._path(record, stats)
                if confirmed != original.path:
                    raise ImageLocationError("原图路径已变化，请刷新后重试", code="image_location_changed")
                self._reject_redirect(confirmed, record, stats)
                check_local_owner(self.client, record)
            self.history.check_identity()
            if original.stream is not None:
                delete_open_file(confirmed, original.stream)
                deleted_file = True
            else:
                try:
                    confirmed.stat()
                except FileNotFoundError:
                    missing_file = True
                else:
                    raise ImageLocationError("原图路径中出现了文件，已停止删除", code="image_location_changed")
            connection.commit()
        except ImageLocationError as error:
            self._rollback()
            return _result(image_id, code=error.code, error=str(error))
        except (sqlite3.Error, StorageReadOnlyError):
            self._rollback()
            message = "原文件已删除，但记录写入失败；记录仍保留，请重试删除记录" if deleted_file else "历史记录写入失败，记录未删除"
            return _result(image_id, file_deleted=deleted_file, file_missing=missing_file,
                           code="database_error", error=message)
        except OSError:
            self._rollback()
            return _result(image_id, code="image_delete_failed", error="无法删除原文件，请检查文件占用或目录权限")

        return _result(image_id, record_deleted=True, file_deleted=deleted_file,
                       file_missing=missing_file, code="deleted")
