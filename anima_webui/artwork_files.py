"""Pin the local file while verifying a reveal or removing that exact object."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING, Any, BinaryIO, Iterator

if TYPE_CHECKING:
    from .legacy_preview_source import LocalOriginal

from . import image_location
from .artwork_originals import check_local_owner, require_original
from .image_location import ImageLocationError


if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _create = _kernel.CreateFileW
    _create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _create.restype = wintypes.HANDLE
    _close = _kernel.CloseHandle
    _close.argtypes = (wintypes.HANDLE,)
    _close.restype = wintypes.BOOL
    _set_info = _kernel.SetFileInformationByHandle
    _set_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _set_info.restype = wintypes.BOOL


def _open(path: Path, deleting: bool) -> BinaryIO:
    if os.name != "nt":
        return path.open("rb")
    # OPEN_EXISTING, FILE_SHARE_READ only. Nobody can write, rename or
    # replace this file between hashing it and acting on the same handle.
    access = 0x80000000 | (0x10000 if deleting else 0)  # GENERIC_READ | DELETE
    handle = _create(str(path), access, 1, None, 3, 0x00200000, None)  # OPEN_REPARSE_POINT
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close(handle)
        raise
    return os.fdopen(descriptor, "rb")


@contextmanager
def verified_file(path: Path, record: dict, *, deleting: bool = False,
                  legacy: LocalOriginal | None = None) -> Iterator[BinaryIO]:
    if legacy is not None and path != legacy.path:
        raise ImageLocationError("原图位置已变化", code="image_location_changed")
    proof = {"size": len(legacy.body), "sha256": legacy.sha256} if legacy else require_original(record)
    with _open(path, deleting) as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or path.is_symlink()
                or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ImageLocationError("原图必须为普通文件", code="invalid_image_location")
        if deleting and before.st_nlink != 1:
            raise ImageLocationError("原图还有其他文件链接，未删除原图或记录", code="file_shared")
        if before.st_size != proof["size"]:
            raise ImageLocationError("原图大小与作品记录不符", code="original_changed")
        if hashlib.file_digest(stream, "sha256").hexdigest() != proof["sha256"]:
            raise ImageLocationError("同路径文件与原作品内容不符，已停止原图操作", code="original_changed")
        try:
            current = path.stat()
            if (not os.path.samestat(before, current) or current.st_size != before.st_size
                    or current.st_mtime_ns != before.st_mtime_ns or path.resolve(strict=True) != path):
                raise ImageLocationError("核对期间原图已变化", code="image_location_changed")
        except (OSError, RuntimeError) as error:
            raise ImageLocationError("核对期间原图路径已变化", code="image_location_changed") from error
        yield stream


def delete_open_file(path: Path, stream: BinaryIO) -> None:
    pinned = os.fstat(stream.fileno())
    if not os.path.samestat(pinned, path.stat()):
        raise ImageLocationError("核对期间原图已更换", code="image_location_changed")
    if pinned.st_nlink != 1:
        raise ImageLocationError("原图还有其他文件链接，未删除原图或记录", code="file_shared")
    if os.name == "nt":
        disposition = wintypes.BOOLEAN(1)
        if not _set_info(msvcrt.get_osfhandle(stream.fileno()), 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        # The product exposes physical deletion only on local Windows.
        path.unlink()


def reveal_image(record: dict, stats: dict, comfy_url: str, client: Any,
                 legacy: LocalOriginal | None = None) -> None:
    path = image_location.reveal_path(record, stats, comfy_url)
    try:
        with verified_file(path, record, legacy=legacy):
            if legacy:
                legacy.check(client, record)
            else:
                check_local_owner(client, record)
            image_location._select_file(path)
    except OSError as error:
        raise ImageLocationError("无法核对原图，请检查文件是否被移动、占用或删除",
                                 code="image_file_unavailable") from error
