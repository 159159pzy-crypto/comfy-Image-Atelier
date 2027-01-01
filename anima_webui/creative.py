"""The local creative library has its own connection, writer and failure boundary."""
from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
from typing import Callable, TypeVar

from .persistence import StorageProtection, StorageReadOnlyError, atomic_write_bytes

T = TypeVar("T")
VERSION = 1
DATABASE = "creative.sqlite3"
MARKER = ".creative.sqlite3.atelier"
_IDENTITY = re.compile(rb"v1:([0-9a-f]{32}):([0-9a-f]{32})")
_SCHEMA = """
CREATE TABLE library (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    library_id TEXT NOT NULL, database_id TEXT NOT NULL
);
CREATE TABLE assets (
    kind TEXT NOT NULL, asset_id TEXT NOT NULL, sha256 TEXT NOT NULL,
    metadata_sha256 TEXT NOT NULL, origin TEXT NOT NULL,
    PRIMARY KEY (kind, asset_id)
);
CREATE TABLE asset_references (
    owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
    kind TEXT NOT NULL, asset_id TEXT NOT NULL,
    PRIMARY KEY (owner_kind, owner_id, kind, asset_id)
);
CREATE INDEX references_by_asset ON asset_references(kind, asset_id);
"""


def replace_asset_references(db: sqlite3.Connection, owner_kind: str, owner_id: str,
                             references: Iterable[tuple[str, str]]) -> None:
    """Call in the same transaction as the owning draft, recovery candidate or entry.

    Missing files are still references. A later repair must not lose its association.
    """
    if not owner_kind or not owner_id:
        raise ValueError("需要明确的引用来源")
    values = set(references)
    if any(not kind or not identity for kind, identity in values):
        raise ValueError("无效的资产引用")
    db.execute("DELETE FROM asset_references WHERE owner_kind=? AND owner_id=?", (owner_kind, owner_id))
    db.executemany("INSERT INTO asset_references VALUES(?,?,?,?)",
                   [(owner_kind, owner_id, kind, identity) for kind, identity in values])


def inspect_creative(path: Path, library_id: str | None, expected: str | None = None) -> tuple[str, str] | None:
    """Never open an unknown or missing library in SQLite's create mode."""
    marker = path.with_name(MARKER)
    for item in (path, marker):
        if os.path.lexists(item) and (item.is_symlink() or not item.is_file() or item.stat().st_nlink != 1):
            raise ValueError("创作库或资料标记含有异常链接")
    if any(os.path.lexists(path.with_name(path.name + suffix)) for suffix in ("-journal", "-wal", "-shm")):
        raise ValueError("创作库有待核对的旁文件，请保留完整目录")
    if not path.exists():
        if expected or marker.exists() or not library_id:
            raise ValueError("创作库缺失或无法认回所属资料")
        return None
    if not marker.exists() or marker.stat().st_size != 68:
        raise ValueError("创作库资料标记丢失或损坏")
    match = _IDENTITY.fullmatch(marker.read_bytes())
    if not match:
        raise ValueError("创作库标记版本不受支持")
    owner, identity = (s.decode("ascii") for s in match.groups())
    if (library_id and library_id != owner) or (expected and expected != identity):
        raise ValueError("创作库与本机资料不匹配")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA user_version").fetchone() != (VERSION,):
            raise ValueError("创作库版本不受支持")
        if db.execute("SELECT library_id,database_id FROM library LIMIT 2").fetchall() != [(owner, identity)]:
            raise ValueError("创作库与资料标记不匹配")
        db.execute("SELECT kind,asset_id,sha256,metadata_sha256,origin FROM assets LIMIT 0")
        db.execute("SELECT owner_kind,owner_id,kind,asset_id FROM asset_references LIMIT 0")
        if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise ValueError("创作库完整性核对失败")
    return owner, identity


class CreativeStore(StorageProtection):
    store_name = "creative"

    def __init__(self, directory: Path, *, library_id: str | None, expected: str | None = None):
        self.path = directory / DATABASE
        self.library_id = library_id
        self.database_id = None
        self.load_warnings: list[str] = []
        self.read_only_reason = None
        self.available = False
        self.write_guard = asyncio.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="atelier-creative")
        self._connection: sqlite3.Connection | None = None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            existing = inspect_creative(self.path, library_id, expected)
            if existing is None:
                self._create()
                existing = inspect_creative(self.path, library_id)
            if not existing:
                raise ValueError("未能重开创作库")
            self.library_id, self.database_id = existing
            self._identity = self.path.stat()
            db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0.25,
                                 check_same_thread=False, isolation_level=None)
            self._connection = db
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            self.available = True
        except (sqlite3.Error, OSError, ValueError) as error:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
            self._protect_storage(f"无法打开创作库，已保留原资料 ({error})")

    def _create(self) -> None:
        identity = uuid.uuid4().hex
        # Exclusive file creation prevents a newly appeared file being initialized.
        with self.path.open("xb"):
            pass
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            db.execute("INSERT INTO library VALUES(1, ?, ?)", (self.library_id, identity))
            db.execute(f"PRAGMA user_version={VERSION}")
        atomic_write_bytes(self.path.with_name(MARKER), f"v1:{self.library_id}:{identity}".encode("ascii"))

    def storage_status(self) -> dict:
        return {**super().storage_status(), "available": self.available, "database_id": self.database_id}

    def _validate_identity(self) -> None:
        marker = self.path.with_name(MARKER)
        expected = f"v1:{self.library_id}:{self.database_id}".encode("ascii")
        try:
            current = self.path.lstat()
            if (not os.path.samestat(self._identity, current) or current.st_nlink != 1
                    or marker.is_symlink() or not marker.is_file() or marker.stat().st_nlink != 1
                    or marker.stat().st_size != len(expected) or marker.read_bytes() != expected):
                raise ValueError("创作库或标记已替换")
        except (OSError, ValueError) as error:
            self.available = False
            self._protect_storage(f"创作库身份核对失败 ({error})")
            raise StorageReadOnlyError(self.path, self.store_name, self.read_only_reason) from error

    def _validate_library(self, db: sqlite3.Connection) -> None:
        # The inode and sidecar alone cannot detect an upgrade or an in-place
        # replacement of the database contents while the service is running.
        if (db.execute("PRAGMA user_version").fetchone()[0] != VERSION or
                [tuple(row) for row in db.execute("SELECT library_id,database_id FROM library LIMIT 2")]
                != [(self.library_id, self.database_id)]):
            self.available = False
            self._protect_storage("创作库版本或身份在使用期间发生变化，请保留原件")
            raise StorageReadOnlyError(self.path, self.store_name, self.read_only_reason)

    @contextmanager
    def reserve_references(self):
        """For the history worker under exclusive_writer, never across an await.

        A dedicated reservation keeps other SQLite clients from adding references
        through the final check and file move. Only the history connection writes.
        """
        self.ensure_writable()
        if not self.available or not self.write_guard.locked():
            raise StorageReadOnlyError(self.path, self.store_name, "不能核对创作库引用")
        self._validate_identity()
        uri = self.path.resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA query_only=ON")
            self._validate_identity()
            self._validate_library(db)
            yield db
            self._validate_identity()
            # Closing rolls back this read-only reservation, including on failure.

    def _execute(self, operation: Callable[[sqlite3.Connection], T], write: bool) -> T:
        db = self._connection
        if db is None or not self.available:
            raise StorageReadOnlyError(self.path, self.store_name, self.read_only_reason or "创作库已关闭")
        if write:
            self.ensure_writable()
        self._validate_identity()
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
            try:
                self._validate_library(db)
                result = operation(db)
                if write:
                    self._validate_identity()
                    self._validate_library(db)
                db.commit()
                return result
            except BaseException:
                db.rollback()
                raise
            finally:
                if not write:
                    db.execute("PRAGMA query_only=OFF")
        except sqlite3.Error as error:
            # A busy writer or full volume can recover without restarting. No
            # acknowledgement is sent until the transaction has committed.
            raise StorageReadOnlyError(self.path, self.store_name, f"创作库操作失败，请保留当前输入后重试 ({error})") from error

    async def read(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._executor, self._execute, operation, False)

    async def write(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        async with self.exclusive_writer() as write:
            return await write(operation)

    async def write_with_catalog(self, path: Path, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Commit a catalog edit and its favorite document under one SQLite journal."""
        def run():
            db = self._connection
            if db is None:
                raise StorageReadOnlyError(self.path, self.store_name, "创作库已关闭")
            db.execute("ATTACH DATABASE ? AS directory", (path.resolve().as_uri() + "?mode=rw",))
            try:
                # SQLite's multi-file commit guarantee requires on-disk rollback journals.
                for schema in ("main", "directory"):
                    if db.execute(f"PRAGMA {schema}.journal_mode").fetchone()[0] not in {"delete", "persist", "truncate"}:
                        raise StorageReadOnlyError(path, self.store_name, "画师目录不支持本次跨库提交")
                return self._execute(operation, True)
            finally:
                db.execute("DETACH DATABASE directory")
        async with self.write_guard:
            return await asyncio.get_running_loop().run_in_executor(self._executor, run)

    @asynccontextmanager
    async def exclusive_writer(self):
        """Serialize local writers, including cleanup that also reserves external references."""
        async def transaction(operation: Callable[[sqlite3.Connection], T]) -> T:
            return await asyncio.get_running_loop().run_in_executor(self._executor, self._execute, operation, True)

        async with self.write_guard:
            yield transaction

    def initialize(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Only for constructing a workbench before its asynchronous services start."""
        return self._executor.submit(self._execute, operation, True).result()

    def close_unstarted(self) -> None:
        self._executor.shutdown(wait=True)
        self.available = False
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    async def close(self) -> None:
        await asyncio.to_thread(self.close_unstarted)
