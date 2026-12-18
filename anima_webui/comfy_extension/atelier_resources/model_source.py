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


def _protected_stream(path, expected):
    if os.name == "nt":
        from ctypes import wintypes
        import msvcrt
        from .inspection_cache import _kernel, _open, _close
        # Only local, fixed volumes. File sharing denies all other write
        # handles while allowing the user to rename or move the object.
        drive_type = _kernel.GetDriveTypeW
        drive_type.argtypes = [wintypes.LPCWSTR]
        drive_type.restype = wintypes.UINT
        if drive_type(path.anchor) != 3:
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


class _WeightMap(mmap.mmap):
    """Torch retains the buffer for lazy reads. Keep its write exclusion too."""

    def __new__(cls, proof):
        view = super().__new__(cls, proof.stream.fileno(), 0, access=mmap.ACCESS_COPY)
        view.proof = proof
        return view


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
        contents = memoryview(_WeightMap(self))
        size = int.from_bytes(contents[:8], "little")
        if not 2 <= size <= MAX_HEADER_BYTES or size + 8 > len(contents):
            raise ValueError("主模型头长度无效")
        header = json.loads(bytes(contents[8:8 + size]).decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(header, dict) or len(header) > MAX_TENSORS:
            raise ValueError("主模型头格式无效")
        metadata = header.pop("__metadata__", {})
        if not isinstance(metadata, dict) or not all(isinstance(v, str) for v in metadata.values()):
            raise ValueError("主模型元数据格式无效")
        data = contents[8 + size:]
        ranges = []
        for name, spec in header.items():
            if not isinstance(spec, dict):
                raise ValueError("主模型张量格式无效")
            shape, offsets, code = spec.get("shape"), spec.get("data_offsets"), spec.get("dtype")
            if (not isinstance(shape, list) or len(shape) > 64 or
                    any(type(d) is not int or not 0 <= d <= len(data) for d in shape) or
                    not isinstance(offsets, list) or len(offsets) != 2 or any(type(n) is not int for n in offsets)):
                raise ValueError("主模型张量形状或范围无效")
            dtype = getattr(torch, _TORCH_TYPES.get(code, ""), None) if isinstance(code, str) else None
            start, end = offsets
            if not dtype or not 0 <= start <= end <= len(data) or math.prod(shape) * dtype.itemsize != end - start:
                raise ValueError("主模型张量类型、大小或偏移无效")
            ranges.append((start, end, name, dtype, shape))
        position = 0
        for start, end, *_ in sorted(ranges):
            if start != position:
                raise ValueError("主模型张量数据重叠或缺失")
            position = end
        if not ranges or position != len(data):
            raise ValueError("主模型数据不完整")
        state = {name: (torch.frombuffer(data[start:end], dtype=dtype).view(shape)
                        if start != end else torch.empty(shape, dtype=dtype))
                 for start, end, name, dtype, shape in ranges}
        return state, metadata
