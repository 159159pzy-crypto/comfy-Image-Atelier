"""A cold model load owns the precise object whose bytes it verifies.

Windows retains a read handle denying writes, even across lazy tensor reads.
Linux takes an anonymous, sealed snapshot. Neither path asks a tensor library to
look up the original filename again, including for reloads or delayed paging.
"""
from __future__ import annotations

import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import shutil
import stat
import sys
import uuid
import weakref

from .inspection_cache import file_identity, fingerprint
from .inspector import MAX_HEADER_BYTES, MAX_TENSORS
from .model_protocol import ModelTarget, validate_selection

_CATEGORY = "diffusion_models"
_TORCH_TYPES = {
    "F64": "float64", "F32": "float32", "F16": "float16", "BF16": "bfloat16",
    "F8_E4M3": "float8_e4m3fn", "F8_E5M2": "float8_e5m2", "BOOL": "bool",
    "I64": "int64", "I32": "int32", "I16": "int16", "I8": "int8",
    "U64": "uint64", "U32": "uint32", "U16": "uint16", "U8": "uint8", "C64": "complex64",
}


def protection_available() -> bool:
    if sys.byteorder != "little":
        return False
    if os.name == "nt":
        return True
    if hasattr(os, "memfd_create") and hasattr(os, "MFD_ALLOW_SEALING"):
        import fcntl
        return hasattr(fcntl, "F_ADD_SEALS")
    return False


def selected_file(folders, name: str, expected: str) -> Path:
    """Require a unique registered path, including roots hidden by first-match lookup."""
    validate_selection(name, expected)
    if name not in folders.get_filename_list(_CATEGORY):
        raise ValueError("主模型加载名称未注册")
    paths = set()
    for directory in folders.get_folder_paths(_CATEGORY):
        root = Path(directory).resolve()
        try:
            path = (root / name).resolve(strict=True)
        except FileNotFoundError:
            continue
        if not path.is_relative_to(root) or not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("主模型不在注册目录内或并非普通文件")
        paths.add(path)
    resolved = folders.get_full_path(_CATEGORY, name)
    if len(paths) != 1 or not resolved or Path(resolved).resolve(strict=True) not in paths:
        raise ValueError("主模型不存在或多个模型目录的加载目标不唯一")
    path = paths.pop()
    identity = file_identity(path)
    if not identity[1] or fingerprint(path, identity) != expected:
        raise ValueError("主模型文件已变化，请刷新后重新核对")
    return path


def _fixed_disk(path):
    from ctypes import wintypes
    from .inspection_cache import _kernel
    drive_type = _kernel.GetDriveTypeW
    drive_type.argtypes = [wintypes.LPCWSTR]
    drive_type.restype = wintypes.UINT
    return drive_type(path.anchor) == 3


def _protected_stream(path, expected):
    if os.name == "nt":
        from ctypes import wintypes
        import msvcrt
        from .inspection_cache import _open, _close
        # Only local, fixed volumes. File sharing denies all other write
        # handles while allowing the user to rename or move the object.
        if not _fixed_disk(path):
            raise ValueError("受保护的主模型加载仅支持本地固定磁盘")
        handle = _open(str(path), 0x80000000, 1 | 4, None, 3, 0, None)
        if handle in (None, wintypes.HANDLE(-1).value):
            raise ValueError("主模型无法取得受保护的只读句柄，请检查文件是否正在写入")
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            _close(handle)
            raise
        return os.fdopen(descriptor, "rb")
    if not protection_available():
        raise ValueError("当前系统不支持受保护的主模型读取")
    import fcntl
    descriptor = os.memfd_create("atelier-model", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    snapshot = os.fdopen(descriptor, "w+b")
    try:
        with path.open("rb") as source:
            before = os.fstat(source.fileno())
            if fingerprint(path, file_identity(path, before)) != expected:
                raise ValueError("主模型在打开时已被替换")
            shutil.copyfileobj(source, snapshot, length=1024 * 1024)
            if fingerprint(path, file_identity(path, os.fstat(source.fileno()))) != expected:
                raise ValueError("主模型在读取时已变化")
        snapshot.seek(0)
        fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
        return snapshot
    except BaseException:
        snapshot.close()
        raise


def _check_buffer_location(handle, expected: Path):
    import ctypes
    from ctypes import wintypes
    from .inspection_cache import _kernel

    # Recheck the actual handle before copying any bytes, including when a
    # directory was redirected between validation and CREATE_NEW.
    final_name = _kernel.GetFinalPathNameByHandleW
    final_name.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    final_name.restype = wintypes.DWORD
    path = ctypes.create_unicode_buffer(32768)
    size = final_name(handle, path, len(path), 0)
    if not 0 < size < len(path) or Path(path.value.removeprefix("\\\\?\\")) != Path(str(expected).removeprefix("\\\\?\\")):
        raise ValueError("主模型临时目录已变更，已取消加载")


def _private_tensor_file(root: Path, size: int):
    """Create a Windows disk buffer that other processes cannot open or retain."""
    from ctypes import wintypes
    import msvcrt
    from .inspection_cache import _open, _close

    if (not root.is_absolute() or not _fixed_disk(root) or not root.is_dir()
            or root.resolve(strict=True) != root
            or any(p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT for p in (root, *root.parents))):
        raise ValueError("主模型临时目录须是本地固定磁盘上已存在的绝对目录，不能通过链接访问")
    if shutil.disk_usage(root).free < size + (512 << 20):
        raise ValueError("主模型临时目录空间不足，除权重大小外还需保留 512 MiB")
    name = root / f"atelier-{uuid.uuid4().hex}.tmp"
    # GENERIC_READ | GENERIC_WRITE | DELETE, no sharing, CREATE_NEW.
    # FILE_FLAG_DELETE_ON_CLOSE covers abnormal exits and the mapping's duplicated handle.
    handle = _open(str(name), 0xC0010000, 0, None, 1, 0x04000000 | 0x2000, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ValueError("无法在主模型临时目录独占创建工作文件，请检查目录权限和可用空间")
    try:
        _check_buffer_location(handle, name)
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        _close(handle)
        raise
    return os.fdopen(fd, "w+b")


class _WeightMap(mmap.mmap):
    """Torch retains the buffer for lazy reads. Keep its write exclusion too."""

    def __new__(cls, proof):
        root = os.environ.get("ATELIER_MODEL_SCRATCH_DIR") if os.name == "nt" else None
        if root:
            view = cls._disk_buffer(proof, Path(root))
        else:
            try:
                view = super().__new__(cls, proof.stream.fileno(), 0, access=mmap.ACCESS_COPY)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1455:
                    raise ValueError("主模型加载时 Windows 提交额度不足。可释放内存，或为 ComfyUI 指定 "
                                     "ATELIER_MODEL_SCRATCH_DIR 临时目录后重新启动。") from exc
                raise
        view.proof = proof
        return view

    @classmethod
    def _disk_buffer(cls, proof, root):
        # A Windows copy-on-write view reserves commit for the entire file.
        # Read the protected object, never its filename. Give each rebuild its
        # own writable tensor storage, so in-place operations cannot taint a reload.
        try:
            with mmap.mmap(proof.stream.fileno(), 0, access=mmap.ACCESS_READ) as source:
                with _private_tensor_file(root, len(source)) as scratch:
                    shutil.copyfileobj(source, scratch, length=1 << 20)
                    scratch.flush()
                    os.fsync(scratch.fileno())
                    scratch.seek(0)
                    if hashlib.file_digest(scratch, "sha256").hexdigest() != proof.target.sha256:
                        raise ValueError("主模型临时副本与已核验原件不一致，已取消加载")
                    return super().__new__(cls, scratch.fileno(), 0, access=mmap.ACCESS_WRITE)
        except OSError as exc:
            raise ValueError("主模型临时存储不可用，请核对目录权限、磁盘空间和文件状态") from exc


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("主模型文件头包含重复字段")
    return result


class ModelProof:
    def __init__(self, folders, unet_name: str, expected: str):
        path = selected_file(folders, unet_name, expected)
        self.stream = _protected_stream(path, expected)
        weakref.finalize(self, self.stream.close)
        if os.name == "nt" and not os.path.samestat(path.stat(), os.fstat(self.stream.fileno())):
            raise ValueError("主模型在打开时已被替换")
        digest = hashlib.file_digest(self.stream, "sha256").hexdigest()
        self.target = ModelTarget(unet_name, expected, digest)
        self.check(folders)

    def check(self, folders):
        path = selected_file(folders, self.target.unet_name, self.target.fingerprint)
        if self.stream.closed or (os.name == "nt" and not os.path.samestat(path.stat(), os.fstat(self.stream.fileno()))):
            raise ValueError("主模型的受保护对象已变化或凭据丢失")

    def state_dict(self, torch):
        """Validate the safetensors layout before exposing any byte range to torch."""
        # Linux can reject even a read-only shared mapping after F_SEAL_WRITE.
        fd = self.stream.fileno()
        header = (mmap.mmap(fd, 0, access=mmap.ACCESS_READ) if os.name == "nt" else
                  mmap.mmap(fd, 0, flags=mmap.MAP_PRIVATE, prot=mmap.PROT_READ))
        with header as source:
            offset, ranges, metadata = _tensor_layout(source, torch)
        # Release the parent views even if an exception retains its traceback.
        # Torch owns the individual slices that back successfully loaded tensors.
        with memoryview(_WeightMap(self)) as contents, contents[offset:] as data:
            state = {name: (torch.frombuffer(data[start:end], dtype=dtype).view(shape)
                            if start != end else torch.empty(shape, dtype=dtype))
                     for start, end, name, dtype, shape in ranges}
        return state, metadata


def _tensor_layout(contents, torch):
    size = int.from_bytes(contents[:8], "little")
    if not 2 <= size <= MAX_HEADER_BYTES or size + 8 > len(contents):
        raise ValueError("主模型头长度无效")
    header = json.loads(contents[8:8 + size].decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(header, dict) or len(header) > MAX_TENSORS:
        raise ValueError("主模型头格式无效")
    metadata = header.pop("__metadata__", {})
    if not isinstance(metadata, dict) or not all(isinstance(v, str) for v in metadata.values()):
        raise ValueError("主模型元数据格式无效")
    data_size = len(contents) - 8 - size
    ranges = []
    for name, spec in header.items():
        if not isinstance(spec, dict):
            raise ValueError("主模型张量格式无效")
        shape, offsets, code = spec.get("shape"), spec.get("data_offsets"), spec.get("dtype")
        if (not isinstance(shape, list) or len(shape) > 64 or
                any(type(d) is not int or not 0 <= d <= data_size for d in shape) or
                not isinstance(offsets, list) or len(offsets) != 2 or any(type(n) is not int for n in offsets)):
            raise ValueError("主模型张量形状或范围无效")
        dtype = getattr(torch, _TORCH_TYPES.get(code, ""), None) if isinstance(code, str) else None
        start, end = offsets
        if not dtype or not 0 <= start <= end <= data_size or math.prod(shape) * dtype.itemsize != end - start:
            raise ValueError("主模型张量类型、大小或偏移无效")
        ranges.append((start, end, name, dtype, shape))
    position = 0
    for start, end, *_ in sorted(ranges):
        if start != position:
            raise ValueError("主模型张量数据重叠或缺失")
        position = end
    if not ranges or position != data_size:
        raise ValueError("主模型数据不完整")
    return 8 + size, ranges, metadata
