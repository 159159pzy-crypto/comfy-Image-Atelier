"""Choose a software generation's workbench without upgrading the old program's files.

The launcher always passes the logical root. A pre-pairing executable sees only
its original paths there. The new executable follows one atomic pointer, under
the root lock. No path in the pointer is accepted from outside this layout.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .history import HistoryMigrationError, _inspect_history
from .creative import DATABASE as CREATIVE, MARKER as CREATIVE_MARKER, CreativeStore, inspect_creative
from .creative_assets import index_existing
from .pair_history import convert_history, verify_converted
from .persistence import StorageReadOnlyError, atomic_write_bytes
from .workbench_directory import directory_writer

PAIRS = ".atelier-pairs"
HISTORY = "history.sqlite3"
MARKER = ".history.sqlite3.atelier"
FORMAT = 1
SQLITE_FILES = tuple(name + suffix for name in (HISTORY, CREATIVE) for suffix in ("", "-shm", "-wal", "-journal"))
DATABASE_FILES = (*SQLITE_FILES, MARKER, CREATIVE_MARKER)


class PairError(RuntimeError):
    """The requested generation was not verified. Do not try another directory."""


@dataclass(frozen=True)
class DataPair:
    root: Path
    storage: Path
    active: str
    library_id: str | None
    creative_id: str | None = None
    verification: str | None = None

    def description(self) -> dict:
        return {"format": FORMAT, "active": self.active, "data_dir": str(self.root),
                "active_data_dir": str(self.storage), "library_id": self.library_id, "creative_id": self.creative_id}

    def confirms_current(self) -> bool:
        """Recheck activation before retirement without opening any rollback database."""
        managed, slot = self.root / PAIRS, self.storage.parent
        if self.active != "current" or slot.parent != managed or self.storage.name != "current":
            return False
        try:
            for folder in (self.root, managed, slot, self.storage, slot / "source"):
                _ordinary(folder, directory=True)
            # Any other slot, recovery marker or interrupted installation
            # leaves uncertainty about which generation still uses the file.
            if {p.name for p in managed.iterdir()} != {"pair.json", slot.name}:
                return False
            if {p.name for p in slot.iterdir()} != {"source", "current", "activated", "verification.json"}:
                return False
            _ordinary(slot / "verification.json")
            activated = slot / "activated"
            record = _read(managed / "pair.json")
            return (record["active"] == self.active and record["slot"] == slot.name
                    and record["library_id"] == self.library_id and record["creative_id"] == self.creative_id
                    and record["verification"] == self.verification and _ordinary(activated).st_size <= 2048
                    and json.loads(activated.read_bytes()) == {"slot": slot.name})
        except (PairError, OSError, ValueError, RecursionError):
            return False


def check_root(root: Path) -> None:
    if PAIRS in (part.casefold() for part in root.resolve().parts):
        raise PairError("请指定原资料根目录，不能单独打开配对子目录")
    if root.resolve().parent == root.resolve():
        raise PairError("请指定单独的工作台资料目录")


def _ordinary(path: Path, *, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PairError(f"资料含有链接或异常文件，无法确认归属：{path.name}")
    return info


def _inventory(directory: Path, *, root: bool = False) -> dict[str, int]:
    files = {}

    def scan(folder: Path):
        for item in folder.iterdir():
            if folder == directory and root and item.name in (PAIRS, ".atelier.lock"):
                continue
            if item.is_dir():
                _ordinary(item, directory=True)
                scan(item)
            else:
                files[item.relative_to(directory).as_posix()] = _ordinary(item).st_size

    scan(directory)
    return files


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fingerprints(directory: Path, files: dict) -> dict:
    return {name: [size, _sha(directory / name)] for name, size in sorted(files.items())}


def _copy(source: Path, target: Path, files: dict) -> None:
    for name in files:
        dest = target / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        with (source / name).open("rb") as reader, dest.open("xb") as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())


@contextmanager
def _deny_legacy_write(path: Path, *, reserve: bool = False):
    """Do not trust an older program to know about the new .atelier.lock."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes as win

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = (win.LPCWSTR, win.DWORD, win.DWORD, win.LPVOID, win.DWORD, win.DWORD, win.HANDLE)
            create.restype = win.HANDLE
            kernel.CloseHandle.argtypes = (win.HANDLE,)
            kernel.CloseHandle.restype = win.BOOL
            # FILE_SHARE_READ excludes *existing* writers as well as new writers and replacements.
            # When upgrading an empty root, reserve the absent legacy name with
            # CREATE_NEW + DELETE_ON_CLOSE. Never truncate or remove an existing file.
            handle = (create(str(path), 0x80010000, 0, None, 1, 0x04000000, None) if reserve else
                      create(str(path), 0x80000000, 1, None, 3, 0, None))
            if handle == win.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            import fcntl
            stream = path.open("xb") if reserve else path.open("rb")
            try:
                # A process lock is lost when *any* descriptor of the same file
                # is closed. Use a separate open-file description on Linux.
                offset = 120 if path.name.endswith("-shm") else 0x40000001
                if hasattr(fcntl, "F_OFD_SETLK"):
                    import struct
                    lock = struct.pack("hhqqi", fcntl.F_WRLCK if reserve else fcntl.F_RDLCK, 0, offset, 1, 0)
                    fcntl.fcntl(stream.fileno(), fcntl.F_OFD_SETLK, lock)
                else:
                    flag = fcntl.LOCK_EX if reserve else fcntl.LOCK_SH
                    fcntl.lockf(stream, flag | fcntl.LOCK_NB, 1, offset)
            except BaseException:
                stream.close()
                raise
    except OSError as exc:
        raise PairError(f"无法确认旧资料已停写，请关闭旧工作台：{path.name}") from exc
    try:
        yield
    finally:
        if os.name == "nt":
            kernel.CloseHandle(handle)
        else:
            try:
                if reserve and os.path.samestat(path.lstat(), os.fstat(stream.fileno())) and path.stat().st_size == 0:
                    path.unlink()
            finally:
                stream.close()


def _write(path: Path, record: dict) -> None:
    atomic_write_bytes(path, json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf8"))
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _read(path: Path) -> dict:
    if _ordinary(path).st_size > 16384:
        raise PairError("配对记录异常")
    record = json.loads(path.read_bytes())
    if (not isinstance(record, dict) or type(record.get("format")) is not int or record["format"] != FORMAT
            or record.get("active") not in ("current", "legacy")
            or any(not isinstance(record.get(key), str) or not re.fullmatch(r"[0-9a-f]{32}", record[key])
                   for key in ("slot", "library_id", "creative_id"))
            or type(record.get("had_history")) is not bool or not isinstance(record.get("verification"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["verification"])):
        raise PairError("资料配对记录损坏或版本不兼容")
    return record


def _legacy_stamp(root: Path) -> dict:
    return {name: _sha(root / name) for name in DATABASE_FILES if (root / name).exists()}


def _prepare(root: Path, managed: Path, guard: ExitStack, locked: set[str]) -> dict:
    files = _inventory(root, root=True)
    if locked != set(SQLITE_FILES).intersection(files):
        raise PairError("无法确认旧资料已停写，数据库文件集合已变化")
    # The available space check precedes all copies. Leave room for the SQLite
    # transaction, the pre-migration backup and the derived search index.
    required = 2 * sum(files.values()) + 3 * (files.get(HISTORY, 0) + files.get(CREATIVE, 0)) + 8 * 1024 * 1024
    if shutil.disk_usage(root).free < required:
        raise PairError(f"资料转换空间不足，至少需要 {required:,} 字节可用空间")
    if not set(SQLITE_FILES[1:4]).intersection(files):
        library_id = _inspect_history(root / HISTORY, root / MARKER)
        if CREATIVE in files or CREATIVE_MARKER in files:
            if not library_id:
                raise PairError("未配对的创作库，请核对原资料和程序版本")
            inspect_creative(root / CREATIVE, library_id)
    if os.name == "nt":
        for name in files.keys() - set(SQLITE_FILES):
            guard.enter_context(_deny_legacy_write(root / name))
    ident = uuid.uuid4().hex
    slot = managed / ident
    backup, candidate = slot / "source", slot / "current"
    managed.mkdir(exist_ok=True)
    # A stage is never opened by the application. If interrupted, retry into
    # another private directory. A lost pointer without this evidence fails shut.
    _write(managed / "preparing.json", {"format": FORMAT, "slot": ident})
    slot.mkdir()
    backup.mkdir()
    candidate.mkdir()
    original = _fingerprints(root, files)
    _copy(root, backup, files)
    if _fingerprints(backup, _inventory(backup)) != original:
        raise PairError("升级前备份文件或摘要不一致")
    _copy(backup, candidate, files)
    if _fingerprints(candidate, _inventory(candidate)) != original:
        raise PairError("待转换资料与备份不一致")
    identity, columns, facts = convert_history(candidate)
    creative = CreativeStore(candidate, library_id=identity)
    try:
        creative.ensure_writable()
        index_existing(candidate, creative, rollback=True)
        creative_id = creative.database_id
    finally:
        creative.close_unstarted()
    if not creative_id or inspect_creative(candidate / CREATIVE, identity, creative_id) is None:
        raise PairError("无法重开配套的创作库")
    for name, (_, digest) in original.items():
        if name not in DATABASE_FILES:
            if _sha(candidate / name) != digest:
                raise PairError(f"资料转换后资产校验失败：{name}")
    _write(slot / "verification.json", {"format": FORMAT, "files": original, "history": facts})
    verify_converted(candidate, identity, columns, facts)
    return {"format": FORMAT, "slot": ident, "active": "current", "library_id": identity,
            "creative_id": creative_id,
            "had_history": HISTORY in original, "verification": _sha(slot / "verification.json"),
            "legacy": {name: original[name][1] for name in DATABASE_FILES if name in original}}


def _verify_legacy(root: Path, slot: Path, record: dict) -> None:
    if record["active"] == "current" and _legacy_stamp(root) != record.get("legacy"):
        raise PairError("升级前的历史资料已被替换或修改，不能交给旧版写入")
    if record["had_history"] and not (root / HISTORY).is_file():
        raise PairError("升级前的历史库已丢失，不能启动旧版")
    if any((root / name).exists() for name in SQLITE_FILES[1:4]):
        # A previous successful conversion proves exactly one database + sidecar set.
        # Do not open the original to check it: even a read can trigger journal recovery.
        original = json.loads((slot / "verification.json").read_bytes())["files"]
        for name in DATABASE_FILES:
            path = root / name
            actual = [_ordinary(path).st_size, _sha(path)] if os.path.lexists(path) else None
            if actual != original.get(name):
                raise PairError("升级前资料或数据库旁文件已变化，请在完整副本中核对")
    else:
        _inspect_history(root / HISTORY, root / MARKER)


def _validate_pending(managed: Path, pending: Path) -> None:
    if not managed.exists() or not any(managed.iterdir()):
        return
    if not pending.is_file() or _ordinary(pending).st_size > 2048:
        raise PairError("配对记录缺失，不能用旧资料覆盖新版")
    state = json.loads(pending.read_bytes())
    if (not isinstance(state, dict) or state.get("format") != FORMAT or
            not re.fullmatch(r"[0-9a-f]{32}", str(state.get("slot"))) or
            any((p / "activated").exists() for p in managed.iterdir() if p.is_dir())):
        raise PairError("资料配对中断，无法确认原生效位置")


def _verified_backup(slot: Path, record: dict) -> dict:
    _ordinary(slot / "source", directory=True)
    _ordinary(slot / "verification.json")
    if _sha(slot / "verification.json") != record["verification"]:
        raise PairError("配对资料核对记录已变化")
    original = json.loads((slot / "verification.json").read_bytes())["files"]
    if _fingerprints(slot / "source", _inventory(slot / "source")) != original:
        raise PairError("升级前资料留底缺失或被替换")
    return original


@contextmanager
def paired_directory(root: Path, target: str = "current", *, verify: bool = False) -> Iterator[DataPair]:
    """Called inside directory_writer(root). Hold both locks for the full service lifetime."""
    check_root(root)
    if target not in ("current", "legacy"):
        raise PairError("未知资料版本")
    root = root.resolve()
    managed = root / PAIRS
    pointer = managed / "pair.json"
    pending = managed / "preparing.json"
    with ExitStack() as stack:
        guard = stack.enter_context(ExitStack())
        try:
            if os.path.lexists(managed):
                _ordinary(managed, directory=True)
            locked = set()
            for name in SQLITE_FILES:
                file = root / name
                if os.path.lexists(file):
                    _ordinary(file)
                    stack.enter_context(_deny_legacy_write(file))
                    locked.add(name)
            create = not os.path.lexists(pointer)
            if create:
                _validate_pending(managed, pending)
                if target == "legacy":
                    _inspect_history(root / HISTORY, root / MARKER)
                    yield DataPair(root, root, target, None)
                    return
                record = _prepare(root, managed, guard, locked)
            else:
                record = _read(pointer)
            slot = managed / record["slot"]
            current = slot / "current"
            _ordinary(slot, directory=True)
            _ordinary(current, directory=True)
            stack.enter_context(directory_writer(current))
            switching = create or target != record["active"]
            finishing = not create and not os.path.lexists(slot / "activated")
            if finishing:
                if (record["active"] != "current" or _ordinary(pending).st_size > 2048
                        or json.loads(pending.read_bytes()) != {"format": FORMAT, "slot": record["slot"]}):
                    raise PairError("无法认回中断的资料配对")
            if not create:
                _ordinary(slot / "verification.json")
                if not finishing:
                    _ordinary(slot / "activated")
            if switching or verify or finishing:
                original = _verified_backup(slot, record)
                _inventory(current)
                if finishing:
                    if (_inspect_history(current / HISTORY, current / MARKER) != record["library_id"]
                            or _fingerprints(root, _inventory(root, root=True)) != original):
                        raise PairError("中断后资料不一致，请核对原件和升级副本")
                    _write(slot / "activated", {"slot": record["slot"]})
                if target == "legacy":
                    _verify_legacy(root, slot, record)
                elif _inspect_history(current / HISTORY, current / MARKER) != record["library_id"]:
                    raise PairError("新版历史库与资料配对记录不一致，请一起恢复同一份备份")
                else:
                    inspect_creative(current / CREATIVE, record["library_id"], record["creative_id"])
            if create and _fingerprints(root, _inventory(root, root=True)) != original:
                raise PairError("无法确认旧资料已停写，升级期间源目录发生变化")
            if switching and target == "current" and not create:
                _verify_legacy(root, slot, record)
                record["legacy"] = _legacy_stamp(root)
                record["had_history"] = HISTORY in record["legacy"]
            if switching and locked != {name for name in SQLITE_FILES if os.path.lexists(root / name)}:
                raise PairError("无法确认旧资料已停写，配对时数据库文件集合已变化")
            if target == "current" and HISTORY not in locked and (switching or not record["had_history"]):
                stack.enter_context(_deny_legacy_write(root / HISTORY, reserve=True))
            if switching:
                record["active"] = target
                try:
                    _write(pointer, record)
                finally:
                    if create and pointer.is_file():
                        _write(slot / "activated", {"slot": record["slot"]})
            if pending.exists():
                _ordinary(pending)
                pending.unlink()
            if target == "current":
                if (not (current / MARKER).is_file()
                        or (current / MARKER).read_bytes() != ("v1:" + record["library_id"]).encode("ascii")):
                    raise PairError("配对资料标记丢失或被替换")
                selected = DataPair(root, current, target, record["library_id"], record["creative_id"],
                                    record["verification"])
            else:
                selected = DataPair(root, root, target, None)
        except (HistoryMigrationError, StorageReadOnlyError, OSError, sqlite3.Error, ValueError, KeyError) as error:
            raise PairError(f"资料核对未通过：{error}") from error
        guard.close()
        yield selected
