"""Small, rebuildable Comfy-host cache. It stores observations, never model data."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any


RULE_VERSION = 3
_lock = threading.RLock()
_stores: dict[Path | None, InspectionCache] = {}


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [(field, ctypes.c_longlong) for field in
                    ("created", "accessed", "written", "changed")] + [("attributes", wintypes.DWORD)]

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _open = _kernel.CreateFileW
    _open.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                      wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _open.restype = wintypes.HANDLE
    _info = _kernel.GetFileInformationByHandleEx
    _info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _info.restype = wintypes.BOOL
    _close = _kernel.CloseHandle
    _close.argtypes = (wintypes.HANDLE,)
    _close.restype = wintypes.BOOL


def file_identity(path: Path, stat=None) -> tuple[int, ...]:
    stat = stat if stat is not None else path.stat()
    changed = stat.st_ctime_ns
    if os.name == "nt":
        # Python's Windows st_ctime historically reports birth time. Request
        # the NT change time with attribute-only access (including shared writes).
        handle = _open(str(path), 0x80, 7, None, 3, 0, None)
        if handle not in (None, wintypes.HANDLE(-1).value):
            try:
                basic = _FileBasicInfo()
                if _info(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)):
                    changed = basic.changed
            finally:
                _close(handle)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, changed


def fingerprint(path: Path, identity: tuple[int, ...]) -> str:
    raw = json.dumps([str(path.resolve()), *identity], ensure_ascii=False).encode()
    return "v2:" + hashlib.sha256(raw).hexdigest()


class InspectionCache:
    def __init__(self, database: Path | None):
        self.database = database
        self.lock = threading.RLock()
        self.connection: sqlite3.Connection | None = None

    def _open(self) -> sqlite3.Connection:
        if self.connection is None:
            if self.database is not None:
                self.database.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.database or ":memory:", timeout=2, check_same_thread=False)
            try:
                db.execute("CREATE TABLE IF NOT EXISTS inspections (category TEXT, path TEXT, identity TEXT, "
                           "data TEXT, PRIMARY KEY(category, path))")
                db.commit()
            except sqlite3.Error:
                db.close()
                raise
            self.connection = db
        return self.connection

    def _operation(self, operation):
        with self.lock:
            for attempt in range(2):
                try:
                    return operation(self._open())
                except (OSError, sqlite3.Error) as error:
                    if self.connection is not None:
                        self.connection.close()
                        self.connection = None
                    code = getattr(error, "sqlite_errorcode", 0) & 255
                    if attempt == 0 and self.database and code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                        try:
                            self.database.replace(self.database.with_suffix(".corrupt"))
                            continue
                        except OSError:
                            pass
                    # A read-only cache directory should not force full hash
                    # calculations on every request. Continue in memory.
                    if attempt == 0 and self.database and (isinstance(error, OSError) or
                            code in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_FULL}):
                        self.database = None
                        continue
                    return None

    @staticmethod
    def _identity(category, value) -> str:
        version = 1 if category in {"sha256", "rgthree-file"} else RULE_VERSION
        return json.dumps([version, value], separators=(",", ":"))

    def get(self, category: str, path: Path, identity) -> dict[str, Any] | None:
        row = self._operation(lambda db: db.execute(
            "SELECT data FROM inspections WHERE category=? AND path=? AND identity=?",
            (category, str(path), self._identity(category, identity))).fetchone())
        if row:
            try:
                item = json.loads(row[0])
                if isinstance(item, dict):
                    return item
            except (ValueError, TypeError, RecursionError):
                pass
        return None

    def put(self, category: str, path: Path, identity, result: dict[str, Any]) -> None:
        data = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        def write(db):
            with db:
                db.execute("INSERT OR REPLACE INTO inspections VALUES (?,?,?,?)",
                           (category, str(path), self._identity(category, identity), data))
        self._operation(write)

    def sha256(self, path: Path, identity: tuple[int, ...]) -> str:
        with self.lock:
            if file_identity(path) != identity:
                raise ValueError("模型文件已变化，请刷新重试")
            cached = self.get("sha256", path, identity)
            if cached and isinstance(cached.get("sha256"), str) and len(cached["sha256"]) == 64:
                return cached["sha256"]
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if file_identity(path) != identity:
                raise ValueError("计算 SHA-256 期间文件发生变化")
            self.put("sha256", path, identity, {"sha256": digest})
            return digest

    def close(self):
        with self.lock:
            if self.connection is not None:
                self.connection.close()
                self.connection = None


def cache_for(folder_paths=None) -> InspectionCache:
    user_directory = getattr(folder_paths, "get_user_directory", None)
    database = Path(user_directory()) / ".cache" / "atelier" / "inspections.sqlite3" if user_directory else None
    with _lock:
        if database not in _stores:
            _stores[database] = InspectionCache(database)
        return _stores[database]
