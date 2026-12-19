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
import sys
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .asset_files import native_file_path
from .history import HistoryMigrationError, _inspect_history
from .creative import DATABASE as CREATIVE, MARKER as CREATIVE_MARKER, inspect_creative
from .pair_creative import convert_creative
from .pair_history import convert_history, verify_converted
from .pair_references import reconcile
from .persistence import StorageReadOnlyError, atomic_write_bytes
from .workbench_directory import directory_writer

PAIRS = ".atelier-pairs"
HISTORY = "history.sqlite3"
MARKER = ".history.sqlite3.atelier"
FORMAT = 1
SQLITE_FILES = tuple(name + suffix for name in (HISTORY, CREATIVE) for suffix in ("", "-shm", "-wal", "-journal"))
DATABASE_FILES = (*SQLITE_FILES, MARKER, CREATIVE_MARKER)
SIDECARS = set(SQLITE_FILES) - {HISTORY, CREATIVE}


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
                    and _metadata(activated) == {"slot": slot.name})
        except (PairError, OSError, ValueError, RecursionError):
            return False


def check_root(root: Path) -> None:
    if PAIRS in (part.casefold() for part in root.resolve().parts):
        raise PairError("请指定原资料根目录，不能单独打开配对子目录")
    if root.resolve().parent == root.resolve():
        raise PairError("请指定单独的工作台资料目录")


def _ordinary(path: Path, *, directory: bool = False) -> os.stat_result:
    info = native_file_path(path).lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PairError(f"资料含有链接或异常文件，无法确认归属：{path.name}")
    return info


def _inventory(directory: Path, *, root: bool = False) -> dict[str, int]:
    files = {}

    def scan(folder: Path):
        for child in native_file_path(folder).iterdir():
            item = folder / child.name
            if folder == directory and root and item.name in (PAIRS, ".atelier.lock"):
                continue
            if stat.S_ISDIR(native_file_path(item).lstat().st_mode):
                _ordinary(item, directory=True)
                scan(item)
            else:
                files[item.relative_to(directory).as_posix()] = _ordinary(item).st_size

    scan(directory)
    return files


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with native_file_path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fingerprints(directory: Path, files: dict) -> dict:
    return {name: [size, _sha(directory / name)] for name, size in sorted(files.items())}


def _copy_digest(files: dict) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf8")).hexdigest()


def _copy(source: Path, target: Path, files: dict) -> None:
    for name in files:
        dest = native_file_path(target / name)
        dest.parent.mkdir(exist_ok=True, parents=True)
        with native_file_path(source / name).open("rb") as reader, dest.open("xb") as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())


@contextmanager
def _desktop_handover(root: Path) -> Iterator[None]:
    """The Windows launcher saves settings under byte 1. Byte 0 belongs to directory_writer."""
    import msvcrt

    lock = root / ".atelier.lock"
    _ordinary(lock)
    with lock.open("r+b") as handle:
        handle.seek(1)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise PairError("启动器正在保存工作台设置，请完成后再重试资料核对") from error
        try:
            yield
        finally:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


# SQLite's PENDING, RESERVED and SHARED range. A WAL connection also
# takes SHARED on the database before creating its own -wal and -shm files.
# https://github.com/sqlite/sqlite/blob/master/src/os.h
_SQLITE_LOCK_OFFSET = 0x40000000
_SQLITE_LOCK_LENGTH = 512


def _lock_posix(stream, database: bool, shm: bool) -> None:
    """Keep the lock even when a hasher or immutable reader closes the same file."""
    import fcntl
    import struct

    # POSIX process locks (lockf) silently vanish on *any* close. Some
    # standalone Python builds omit F_OFD_SETLK even on modern kernels.
    flag = fcntl.F_WRLCK if database else fcntl.F_RDLCK
    start, length = (_SQLITE_LOCK_OFFSET, _SQLITE_LOCK_LENGTH) if database else (120 if shm else 0, 1)
    if sys.platform == "linux" and struct.calcsize("P") == 8:
        # https://github.com/torvalds/linux/blob/master/include/uapi/asm-generic/fcntl.h
        command = getattr(fcntl, "F_OFD_SETLK", 37)
        lock = struct.pack("hhqqi4x", flag, os.SEEK_SET, start, length, 0)
    elif sys.platform == "darwin":
        # https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/fcntl.h
        command = getattr(fcntl, "F_OFD_SETLK", 90)
        lock = struct.pack("qqihh", start, length, 0, flag, os.SEEK_SET)
    else:
        raise PairError("当前系统无法可靠保持数据库文件锁，未切换资料")
    fcntl.fcntl(stream.fileno(), command, lock)


def _guard_windows_database(path: Path, lifetime: ExitStack) -> None:
    """Deny even a read-only SQLite fallback that could recreate WAL sidecars."""
    import msvcrt

    try:
        stream = lifetime.enter_context(native_file_path(path).open("rb"))
        stream.seek(_SQLITE_LOCK_OFFSET)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, _SQLITE_LOCK_LENGTH)
    except OSError as error:
        raise PairError(f"无法确认旧资料已停写，请关闭旧工作台：{path.name}") from error


def _reserve_legacy_name(path: Path):
    """Publish an already locked empty file, without replacing an intervening database."""
    private = path.parent / PAIRS / (".reserve-" + uuid.uuid4().hex)
    stream = private.open("xb")
    try:
        try:
            _lock_posix(stream, True, False)
            os.link(private, path)
        finally:
            if os.path.samestat(private.lstat(), os.fstat(stream.fileno())):
                private.unlink()
    except BaseException:
        stream.close()
        raise
    return stream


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
            path = native_file_path(path)
            handle = (create(str(path), 0x80010000, 0, None, 1, 0x04000000, None) if reserve else
                      create(str(path), 0x80000000, 1, None, 3, 0, None))
            if handle == win.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
        elif reserve:
            stream = _reserve_legacy_name(path)
        else:
            database = path.name in (HISTORY, CREATIVE)
            stream = path.open("r+b" if database else "rb")
            try:
                _lock_posix(stream, database, path.name.endswith("-shm"))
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


def _metadata(path: Path) -> dict:
    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise PairError("配对资料存在重复字段")
        return fields

    try:
        value = json.loads(path.read_text(encoding="utf8"), object_pairs_hook=unique)
    except RecursionError as error:
        raise PairError("配对资料嵌套过深") from error
    if not isinstance(value, dict):
        raise PairError("配对资料格式异常")
    return value


def _read(path: Path) -> dict:
    if _ordinary(path).st_size > 16384:
        raise PairError("配对记录异常")
    record = _metadata(path)
    if (type(record.get("format")) is not int or record["format"] != FORMAT
            or record.get("active") not in ("current", "legacy")
            or any(not isinstance(record.get(key), str) or not re.fullmatch(r"[0-9a-f]{32}", record[key])
                   for key in ("slot", "library_id", "creative_id"))
            or type(record.get("had_history")) is not bool
            or not isinstance(record.get("legacy"), dict) or record["had_history"] != (HISTORY in record["legacy"])
            or any(name not in DATABASE_FILES or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                   for name, value in record["legacy"].items())
            or "inactive_digest" in record and (not isinstance(record["inactive_digest"], str)
                                                 or not re.fullmatch(r"[0-9a-f]{64}", record["inactive_digest"]))
            or not isinstance(record.get("verification"), str)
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
    required = 2 * sum(files.values()) + 3 * sum(files.get(name, 0) for name in SQLITE_FILES) + 8 * 1024 * 1024
    available = shutil.disk_usage(root).free
    if available < required:
        raise PairError(f"资料转换空间不足，原资料未切换。留底、转换副本和数据库临时文件"
                        f"预计至少需要 {required:,} 字节，当前可用 {available:,} 字节")
    if not set(SQLITE_FILES[1:4]).intersection(files):
        library_id = _inspect_history(root / HISTORY, root / MARKER)
        if CREATIVE in files or CREATIVE_MARKER in files:
            if not library_id:
                raise PairError("未配对的创作库，请核对原资料和程序版本")
            if not SIDECARS.intersection(files):
                inspect_creative(root / CREATIVE, library_id)
    if os.name == "nt":
        for name in files.keys() - set(SQLITE_FILES):
            guard.enter_context(_deny_legacy_write(root / name))
    ident = uuid.uuid4().hex
    slot = managed / ident
    backup, candidate = slot / "source", slot / "current"
    # SQLite and its journal use ordinary filenames, not the private paths
    # used while copying large trees. Do not publish a slot they cannot open.
    if os.name == "nt" and len(str(candidate / (CREATIVE + "-journal")).encode("utf-16-le")) >= 260 * 2:
        raise PairError("新版数据库路径过长，未切换。请保留完整原目录，改用较短的资料目录")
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
    if os.name == "nt":
        for name in files:
            path = candidate / name
            if not name.startswith("artwork-previews/") and native_file_path(path) != path:
                try:
                    path.stat()
                except OSError as error:
                    raise PairError("应用文件路径过长或不可用，未切换。请改用较短的资料目录") from error
    identity, columns, facts = convert_history(candidate)
    creative_id, creative_facts, sources = convert_creative(candidate, identity)
    converted = _fingerprints(candidate, _inventory(candidate))
    for name, fingerprint in original.items():
        if name not in DATABASE_FILES and converted.get(name) != fingerprint:
            raise PairError(f"资料转换后资产校验失败：{name}")
    _write(slot / "verification.json", {"format": FORMAT, "files": original, "history": facts,
                                        "creative": creative_facts, "local_sources": sources,
                                        "references": reconcile(candidate, identity, converted),
                                        "candidate": _copy_digest(converted)})
    verify_converted(candidate, identity, columns, facts)
    return {"format": FORMAT, "slot": ident, "active": "current", "library_id": identity,
            "creative_id": creative_id,
            "had_history": HISTORY in original, "verification": _sha(slot / "verification.json"),
            "inactive_digest": _copy_digest(original),
            "legacy": {name: original[name][1] for name in DATABASE_FILES if name in original}}


def _inspect_legacy(root: Path) -> None:
    identity = _inspect_history(root / HISTORY, root / MARKER)
    if any(os.path.lexists(root / name) for name in (CREATIVE, CREATIVE_MARKER)):
        if not identity:
            raise PairError("旧版创作库无法认回所属历史库，请核对完整资料")
        inspect_creative(root / CREATIVE, identity)


def _check_legacy_journals(root: Path, guard: ExitStack) -> None:
    # Old startup can replay an interrupted favorite write to whichever plugin
    # is connected, even if an environment_id is present. Only a bare v1
    # marker has no transaction. Empty patches can represent a deletion.
    for profile in ("anima", "krea2"):
        path = root / f"favorites-lifecycle-{profile}.json"
        message = (f"旧收藏恢复记录尚未核对，不能交给旧版：{path.name}。"
                   "请保留完整资料，在新版中核对原环境和收藏，或恢复已确认没有待处理记录的整套备份。")
        try:
            try:
                info = _ordinary(path)
            except FileNotFoundError:
                continue
            if os.name == "nt":
                guard.enter_context(_deny_legacy_write(path))
            if info.st_size <= 16384:
                marker = _metadata(path)
                if type(marker.get("version")) is int and marker == {"version": 1}:
                    continue
        except (OSError, PairError, ValueError) as error:
            raise PairError(message) from error
        raise PairError(message)


def _verify_legacy(root: Path, slot: Path, record: dict) -> None:
    prior = record["legacy"]
    if record["active"] == "current" and _legacy_stamp(root) != prior:
        raise PairError("升级前的历史资料已被替换或修改，不能交给旧版写入")
    if any(name in prior and not (root / name).is_file() for name in (HISTORY, CREATIVE)):
        raise PairError("升级前的资料库已丢失，不能重新配对")
    # New records written by a running legacy program are legitimate. A
    # different library with its own internally consistent marker is not.
    for name in (MARKER, CREATIVE_MARKER):
        if name in prior and (_ordinary(root / name).st_size > 128 or _sha(root / name) != prior[name]):
            raise PairError("升级前的资料库标记已更换，请核对原备份")
    if any((root / name).exists() for name in SIDECARS):
        # A previous successful conversion proves exactly one database + sidecar set.
        # Do not open the original to check it: even a read can trigger journal recovery.
        original = _metadata(slot / "verification.json")["files"]
        for name in DATABASE_FILES:
            path = root / name
            actual = [_ordinary(path).st_size, _sha(path)] if os.path.lexists(path) else None
            if actual != original.get(name):
                raise PairError("升级前资料或数据库旁文件已变化，请在完整副本中核对")
    else:
        _inspect_legacy(root)


def _validate_pending(managed: Path, pending: Path) -> None:
    if not managed.exists() or not any(managed.iterdir()):
        return
    if not pending.is_file() or _ordinary(pending).st_size > 2048:
        raise PairError("配对记录缺失，不能用旧资料覆盖新版")
    state = _metadata(pending)
    if (type(state.get("format")) is not int or state["format"] != FORMAT or
            not re.fullmatch(r"[0-9a-f]{32}", str(state.get("slot"))) or
            any((p / "activated").exists() for p in managed.iterdir() if p.is_dir())):
        raise PairError("资料配对中断，无法确认原生效位置")


def _verified_backup(slot: Path, record: dict) -> dict:
    _ordinary(slot / "source", directory=True)
    _ordinary(slot / "verification.json")
    if _sha(slot / "verification.json") != record["verification"]:
        raise PairError("配对资料核对记录已变化")
    original = _metadata(slot / "verification.json")["files"]
    if _fingerprints(slot / "source", _inventory(slot / "source")) != original:
        raise PairError("升级前资料留底缺失或被替换")
    return original


def _stopped_files(directory: Path, guard: ExitStack, *, legacy: bool) -> dict:
    """Hash only at an explicit check or handover. An inactive side cannot gain edits."""
    files = _inventory(directory, root=legacy)
    files.pop(".atelier.lock", None)
    if os.name == "nt":
        for name in files:
            # The original database files are locked for the entire session.
            if not legacy or name not in SQLITE_FILES:
                guard.enter_context(_deny_legacy_write(directory / name))
    result = _fingerprints(directory, files)
    after = _inventory(directory, root=legacy)
    after.pop(".atelier.lock", None)
    if files != after:
        raise PairError("资料文件在交接时发生变化，请先关闭两个版本")
    return result


def _handover(root: Path, slot: Path, record: dict, target: str, guard: ExitStack, original: dict) -> None:
    """Validate the receiving directory and atomically bind the one left behind.

    Changes on the active side are legitimate. The initial conversion manifest
    alone cannot identify additions made after the first rollback.
    """
    current = slot / "current"
    old_files = _stopped_files(root, guard, legacy=True)
    new_files = _stopped_files(current, guard, legacy=False)
    _verify_legacy(root, slot, record)
    if target == "current":
        received, frozen = new_files, old_files
        record["legacy"] = {name: old_files[name][1] for name in DATABASE_FILES if name in old_files}
        record["had_history"] = HISTORY in record["legacy"]
    else:
        received, frozen = old_files, new_files
    expected = record.get("inactive_digest")
    if not expected:
        # Earlier format-1 pointers had no handover stamp. In that case only
        # the independently verified, unmodified conversion can be certified.
        expected = (_copy_digest(original) if target == "legacy" else
                    _metadata(slot / "verification.json").get("candidate"))
    if _copy_digest(received) != expected:
        raise PairError("待启用的资料在另一版本使用期间发生变化，已保留两个目录，请核对完整备份")
    if target == "current":
        reconcile(current, record["library_id"], new_files)
    record["inactive_digest"] = _copy_digest(frozen)


@contextmanager
def paired_directory(root: Path, target: str = "current", *, verify: bool = False,
                     allow_degraded: bool = False) -> Iterator[DataPair]:
    """Hold both locks for the full service lifetime inside directory_writer(root).

    Only the workbench, which passes both expected IDs to its stores before
    opening either for writes, can serve one healthy side of an activated pair.
    Selection and interrupted conversion always require both libraries.
    """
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
            if os.name == "nt":
                guard.enter_context(_desktop_handover(root))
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
                    _check_legacy_journals(root, guard)
                    _inspect_legacy(root)
                    guard.close()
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
                        or _metadata(pending) != {"format": FORMAT, "slot": record["slot"]}):
                    raise PairError("无法认回中断的资料配对")
            if not create:
                _ordinary(slot / "verification.json")
                if not finishing:
                    activated = slot / "activated"
                    if (_ordinary(activated).st_size > 2048
                            or _metadata(activated) != {"slot": record["slot"]}):
                        raise PairError("资料配对启用记录与当前位置不符")
            if switching or verify or finishing:
                if not create and not switching and os.name == "nt":
                    for name in (MARKER, CREATIVE_MARKER):
                        if os.path.lexists(root / name):
                            _ordinary(root / name)
                            guard.enter_context(_deny_legacy_write(root / name))
                original = _verified_backup(slot, record)
                files = _inventory(current)
                if create or finishing:
                    # This is the only point at which the new copy must still
                    # match its initial contents. Later edits belong to it.
                    files.pop(".atelier.lock", None)
                    manifest = _metadata(slot / "verification.json")
                    if manifest.get("candidate") != _copy_digest(_fingerprints(current, files)):
                        raise PairError("启用前转换副本已变化或缺少完整核对依据，已保留原资料")
                if finishing:
                    if (_inspect_history(current / HISTORY, current / MARKER) != record["library_id"]
                            or _fingerprints(root, _inventory(root, root=True)) != original):
                        raise PairError("中断后资料不一致，请核对原件和升级副本")
                    inspect_creative(current / CREATIVE, record["library_id"], record["creative_id"])
                    _write(slot / "activated", {"slot": record["slot"]})
                if target == "legacy":
                    if not switching:
                        _verify_legacy(root, slot, record)
                elif _inspect_history(current / HISTORY, current / MARKER) != record["library_id"]:
                    raise PairError("新版历史库与资料配对记录不一致，请一起恢复同一份备份")
                else:
                    inspect_creative(current / CREATIVE, record["library_id"], record["creative_id"])
                    if not switching and not finishing:
                        reconcile(current, record["library_id"], _stopped_files(current, guard, legacy=False))
            if create and _fingerprints(root, _inventory(root, root=True)) != original:
                raise PairError("无法确认旧资料已停写，升级期间源目录发生变化")
            if target == "legacy":
                _check_legacy_journals(root, guard)
            if switching and not create:
                _handover(root, slot, record, target, guard, original)
            if os.name == "nt":
                # Keep deny-write sharing throughout. Add the byte range after
                # hashing, since raw reads of files >1 GiB cross the lock page.
                for name in (HISTORY, CREATIVE):
                    if name in locked:
                        _guard_windows_database(root / name, stack)
            if switching and locked != {name for name in SQLITE_FILES if os.path.lexists(root / name)}:
                raise PairError("无法确认旧资料已停写，配对时数据库文件集合已变化")
            if target == "current" and HISTORY not in locked and (switching or not record["had_history"]):
                stack.enter_context(_deny_legacy_write(root / HISTORY, reserve=True))
            if switching:
                record["active"] = target
                _write(pointer, record)
                if _read(pointer) != record:
                    raise PairError("配对记录写入后无法核对")
                if create:
                    _write(slot / "activated", {"slot": record["slot"]})
            if pending.exists():
                _ordinary(pending)
                pending.unlink()
            if target == "current":
                if switching or finishing or verify or not allow_degraded:
                    if (_ordinary(current / MARKER).st_size != 35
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
