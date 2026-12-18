"""Checks performed on a private copy, never on a potentially live legacy database."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
from contextlib import closing
from pathlib import Path

from . import history_search
from .history import HistoryMigrationError, HistoryStore, _inspect_history


def _rollback_pages(journal: Path, page_size: int) -> dict[int, bytes]:
    """Check every record before SQLite can discard a damaged suffix.

    See https://www.sqlite.org/fileformat2.html#the_rollback_journal .
    A final reserved, unsynced header contains no committed page records.
    """
    length = journal.stat().st_size
    pages: dict[int, bytes] = {}
    layout = None
    with journal.open("rb") as stream:
        while stream.tell() < length:
            start = stream.tell()
            header = stream.read(28)
            if len(header) != 28:
                raise HistoryMigrationError("回滚日志页头不完整")
            count, seed, initial, sector, page = struct.unpack(">5I", header[8:])
            if (sector < 512 or sector > 65536 or sector & (sector - 1) or page != page_size
                    or layout and (initial, sector) != layout):
                raise HistoryMigrationError("回滚日志页布局不一致")
            if pages and not count and header[:8] == bytes(8) and length == start + sector:
                break
            layout = initial, sector
            if header[:8] != bytes.fromhex("d9d505f920a163d7"):
                raise HistoryMigrationError("回滚日志格式不明")
            stream.seek(start + sector)
            if count == 0xFFFFFFFF and not start:
                count = (length - sector) // (8 + page)
            if not 0 < count <= initial or length < stream.tell() + count * (8 + page):
                raise HistoryMigrationError("回滚日志不完整，不能确认所有页面")
            for _ in range(count):
                number = int.from_bytes(stream.read(4), "big")
                content = stream.read(page)
                check = int.from_bytes(stream.read(4), "big")
                if (number in pages or not 0 < number <= initial or len(content) != page
                        or (seed + sum(content[-200::-200])) & 0xFFFFFFFF != check):
                    raise HistoryMigrationError("回滚日志页校验失败")
                pages[number] = hashlib.sha256(content).digest()
            padding = min(-stream.tell() % sector, length - stream.tell())
            if any(stream.read(padding)):
                raise HistoryMigrationError("存在未核对的回滚日志内容")
    return pages


def _settle_sidecars(path: Path) -> None:
    """Only SQLite may apply a recognised hot journal, and only to the copy."""
    journal, wal, shm = (path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
    if not any(p.exists() for p in (journal, wal, shm)):
        return
    if not path.exists() or journal.exists() and wal.exists() or shm.exists() and not wal.exists():
        raise HistoryMigrationError("无法确认数据库旁文件归属")
    with path.open("rb") as stream:
        header = stream.read(100)
    if not header.startswith(b"SQLite format 3\x00") or header[60:64] != bytes(4):
        raise HistoryMigrationError("无法确认历史库版本")
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        page_size = 65536
    if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
        raise HistoryMigrationError("历史库页大小不受支持")
    rollback = _rollback_pages(journal, page_size) if journal.exists() else {}
    physical_frames = 0
    if wal.exists() and wal.stat().st_size:
        with wal.open("rb") as stream:
            prefix = stream.read(32)
        if len(prefix) != 32 or prefix[:4] not in (b"7\x7f\x06\x82", b"7\x7f\x06\x83"):
            raise HistoryMigrationError("预写日志格式不明")
        physical_frames, remainder = divmod(wal.stat().st_size - 32, page_size + 24)
        if remainder or not physical_frames or int.from_bytes(prefix[8:12], "big") != page_size:
            raise HistoryMigrationError("预写日志页不完整")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
        if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise HistoryMigrationError("副本未通过完整性检查")
        if physical_frames:
            busy, frames, settled = db.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
            # SQLite can legitimately stop at an incomplete or invalid suffix.
            # That is not sufficient evidence for an irreversible version choice.
            if busy or frames != physical_frames or frames != settled:
                raise HistoryMigrationError("预写日志未完整归并，可能仍有未核对的记录")
        db.execute("PRAGMA journal_mode=DELETE")
    if rollback:
        with path.open("rb") as stream:
            for number, digest in rollback.items():
                stream.seek((number - 1) * page_size)
                if hashlib.sha256(stream.read(page_size)).digest() != digest:
                    raise HistoryMigrationError("回滚后未能恢复全部原始页")
    if journal.exists() and journal.stat().st_size == 0:
        journal.unlink()  # SQLite TRUNCATE mode leaves an empty file. Source and backup are untouched.


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _original_columns(db: sqlite3.Connection) -> dict[str, tuple[str, ...]]:
    # Derived search tables are checked separately after their index is rebuilt.
    result = {}
    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        if table.startswith("sqlite_") or table in history_search.TABLES:
            continue
        columns = tuple(row[1] for row in db.execute(f"PRAGMA table_info({_quote(table)})"))
        result[table] = columns
    return result


def _expected_settings(row: dict) -> None:
    """Account for the one legacy transform allowed to change existing columns."""
    try:
        raw = json.loads(row["settings_json"])
        bound = json.loads(row.get("bound_resources_json", "{}"))
        if any(not isinstance(v, dict) or "model_profile" in v for v in (raw, bound)):
            return
        settings = HistoryStore._canonical_settings(row["settings_json"])
    except (TypeError, ValueError):
        return
    row["settings_json"] = json.dumps(settings, ensure_ascii=False, separators=(",", ":"))
    if "bound_resources_json" in row:
        resources = HistoryStore._canonical_bound_resources(row["bound_resources_json"], settings)
        row["bound_resources_json"] = json.dumps(resources, ensure_ascii=False, separators=(",", ":"))


def _facts(db: sqlite3.Connection, columns: dict, *, legacy: bool) -> dict:
    result = {}
    for table, names in columns.items():
        quoted = _quote(table)
        keys = sorted((row[5], row[1]) for row in db.execute(f"PRAGMA table_info({quoted})") if row[5])
        order = ",".join(_quote(name) for _, name in keys) or "rowid"
        select = ",".join(map(_quote, names))
        digest = hashlib.sha256()
        count = 0
        for values in db.execute(f"SELECT {select} FROM {quoted} ORDER BY {order}"):
            row = dict(zip(names, values))
            if legacy and table in ("batches", "images"):
                _expected_settings(row)
            # A tuple of SQLite scalar values distinguishes NULL, 0, an empty string and a blob.
            digest.update(repr(tuple(row.values())).encode("utf8") + b"\n")
            count += 1
        result[table] = {"rows": count, "digest": digest.hexdigest()}
    return result


def _check_reopened(db: sqlite3.Connection, columns: dict, expected: dict) -> None:
    if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute(
        "SELECT 1 FROM images i LEFT JOIN batches b ON b.id=i.batch_id WHERE b.id IS NULL LIMIT 1"
    ).fetchone() or db.execute(
        "SELECT 1 FROM artwork_memberships m LEFT JOIN images i ON m.image_id=i.id "
        "LEFT JOIN artwork_folders f ON m.folder_id=f.id WHERE f.id IS NULL OR i.id IS NULL LIMIT 1"
    ).fetchone():
        raise HistoryMigrationError("历史库有未能核对的引用")
    if _facts(db, columns, legacy=False) != expected:
        raise HistoryMigrationError("迁移后历史条数或内容摘要不一致")
    if db.execute(
        "SELECT 1 FROM images i LEFT JOIN history_search_documents d ON i.id=d.image_id "
        "WHERE d.image_id IS NULL OR d.index_version!=? LIMIT 1", (history_search.INDEX_VERSION,),
    ).fetchone():
        raise HistoryMigrationError("检索索引缺少作品")
    for image_id, text in db.execute(
        "SELECT id,positive_prompt FROM images WHERE positive_prompt != '' ORDER BY id DESC LIMIT 5"
    ).fetchall():
        clauses, params = history_search.query_conditions(text)
        if clauses and not db.execute("SELECT 1 FROM images WHERE id=? AND " + " AND ".join(clauses),
                                      (image_id, *params)).fetchone():
            raise HistoryMigrationError("作品检索复核未通过")


def convert_history(directory: Path) -> tuple[str, dict, dict]:
    path = directory / "history.sqlite3"
    marker = directory / ".history.sqlite3.atelier"
    _settle_sidecars(path)
    _inspect_history(path, marker)
    columns, expected = {}, {}
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            columns = _original_columns(db)
            expected = _facts(db, columns, legacy=True)
    store = HistoryStore(path, recover=False)
    try:
        if not store.available or not store.library_id:
            raise HistoryMigrationError(store.read_only_reason or "没有可验证的历史库")
        identity = store.library_id
    finally:
        store.close_unstarted()
    # The old cache's absolute paths and private owner still belong to the
    # rollback program. Archive the registrations on the private copy only.
    # The leases remain live. Recheck all original values under their new names.
    archive = ("prompt_image_cache_state", "prompt_image_cache_files")
    if any(table in columns for table in archive):
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for table in archive:
                if table not in columns:
                    continue
                saved = "before_pair_" + table
                db.execute(f"ALTER TABLE {_quote(table)} RENAME TO {_quote(saved)}")
                columns[saved] = columns.pop(table)
                expected[saved] = expected.pop(table)
    return identity, columns, expected


def verify_converted(directory: Path, identity: str, columns: dict, expected: dict) -> None:
    path = directory / "history.sqlite3"
    if _inspect_history(path, directory / ".history.sqlite3.atelier") != identity:
        raise HistoryMigrationError("重开后历史库身份变化")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        _check_reopened(db, columns, expected)
