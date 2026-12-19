"""Delete selected history records and their explicitly requested local originals."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import errno
import logging
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any

from .history import HistoryStore
from .artwork_files import delete_open_file, verified_file
from .artwork_originals import check_local_owner, require_original, require_reference, verify_environment
from . import image_location
from .image_location import ImageLocationError
from .persistence import StorageReadOnlyError
from .workflow import WorkflowError


logger = logging.getLogger(__name__)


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
    def __init__(self, history: HistoryStore, thumbnails: Any | None = None, *, client: Any = None,
                 exporting: Callable[[int, str], bool] | None = None):
        self.history = history
        self.client = client
        self.exporting = exporting
        self.thumbnails = thumbnails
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

    async def _discard_thumbnail(self, result: dict[str, Any]) -> None:
        if self.thumbnails is not None and (result["record_deleted"] or result["code"] == "already_missing"):
            try:
                await self.thumbnails.discard(result["id"])
            except Exception:
                warning = "记录已删除，缩略图缓存清理失败，将在后续维护时重试"
                result["warning"] = f"{result['warning']}。{warning}" if result.get("warning") else warning

    async def _delete_checked(self, image_id: int, mode: str, stats: dict, reference: str | None) -> dict:
        self.history.ensure_writable()
        try:
            record = await self.history.get_image_file(image_id)
        except KeyError:
            return _result(image_id, code="already_missing")
        try:
            require_reference(record, reference)
            if mode == "file":
                image_location._record_parts(record)
                await verify_environment(self.client, require_original(record)["environment_id"])
                if self.exporting and self.exporting(image_id, record["artwork_ref"]):
                    raise ImageLocationError("作品正在导出，完成或取消后再删除原图", code="original_in_use")
            return await self.history._call(self._delete, image_id, mode, stats, reference)
        except ImageLocationError as error:
            return _result(image_id, code=error.code, error=str(error))

    async def _run(self, image_id: int, mode: str, stats: dict[str, Any], comfy_url: str,
                   reference: str | None) -> dict[str, Any]:
        async with self._lock:
            if mode == "file":
                try:
                    await self._verify_file_mode(stats, comfy_url)
                except ImageLocationError as error:
                    return self._payload(mode, [_result(image_id, code=error.code, error=str(error))])
            result = await self._delete_checked(image_id, mode, stats, reference)
            await self._discard_thumbnail(result)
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
                await self._discard_thumbnail(result)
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

    def _delete(self, image_id: int, mode: str, stats: dict[str, Any], reference: str) -> dict[str, Any]:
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

        try:
            record = self.history._get_image_file(image_id)
            require_reference(record, reference)
            path = self._path(record, stats)
        except KeyError:
            return _result(image_id, code="already_missing")
        except ImageLocationError as error:
            return _result(image_id, code=error.code, error=str(error))
        key = os.path.normcase(str(path))
        deleted_file = missing_file = False
        try:
            self.history.ensure_writable()
            connection.execute("BEGIN IMMEDIATE")
            # Re-read the record under the write lock before using its file.
            try:
                record = self.history._get_image_file(image_id)
            except KeyError:
                self._rollback()
                return _result(image_id, code="already_missing")
            if record["artwork_ref"] != reference or os.path.normcase(str(self._path(record, stats))) != key:
                self._rollback()
                return _result(image_id, code="record_changed", error="作品记录已变化，请刷新后重试")
            # A different record may reference the same original through a
            # filename alias or directory junction. Resolve every reference.
            shared = []
            for row in connection.execute("SELECT id, filename, subfolder, file_type FROM images WHERE id != ?", (image_id,)):
                try:
                    candidate = self._path(dict(row), stats)
                except ImageLocationError as error:
                    # Invalid paths cannot be addressed as originals. An unreadable
                    # directory, however, may hide an alias of the selected file.
                    if error.code == "invalid_image_location":
                        continue
                    raise ImageLocationError("无法核实其他作品对原图的引用，未删除文件或记录",
                                             code="file_references_unavailable") from error
                if os.path.normcase(str(candidate)) == key:
                    shared.append(row["id"])
            if shared:
                self._rollback()
                return _result(image_id, code="file_shared", shared_ids=sorted(shared),
                               error="原文件仍被其他历史记录引用，未删除原文件或记录")
            connection.execute("DELETE FROM images WHERE id = ?", (image_id,))
            # Reject a junction changed after either earlier resolution.
            confirmed = self._path(record, stats)
            if os.path.normcase(str(confirmed)) != key:
                raise ImageLocationError("原图路径已变化，请刷新后重试", code="image_location_changed")
            root = image_location.comfy_image_directory(stats, record.get("file_type") or "output")
            expected = Path(root).resolve(strict=True).joinpath(*image_location._record_parts(record))
            if confirmed != expected:
                raise ImageLocationError("原图路径包含重定向，未删除文件或记录", code="image_location_changed")
            try:
                with verified_file(confirmed, record, deleting=True) as stream:
                    check_local_owner(self.client, record)
                    self.history.check_identity()
                    delete_open_file(confirmed, stream)
                deleted_file = True
            except FileNotFoundError:
                check_local_owner(self.client, record)
                if image_location.verified_legacy_output(record, stats) is not None:
                    raise ImageLocationError(
                        "原图位于只读的旧输出目录，已保留文件和记录。可选择「只删除记录」。",
                        code="legacy_output_read_only",
                    )
                missing_file = True
                self.history.check_identity()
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

        result = _result(image_id, record_deleted=True, file_deleted=deleted_file,
                         file_missing=missing_file, code="deleted")
        if deleted_file:
            warning = _remove_empty_image_folder(confirmed.parent, stats, record.get("file_type") or "output")
            if warning:
                result["warning"] = warning
        return result
