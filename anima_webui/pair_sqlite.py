"""Reconcile both databases on the private upgrade copy, never on the live source."""
from __future__ import annotations

import hashlib
import sqlite3
import struct
from contextlib import closing
from pathlib import Path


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
                raise ValueError("回滚日志页头不完整")
            count, seed, initial, sector, page = struct.unpack(">5I", header[8:])
            if (sector < 512 or sector > 65536 or sector & (sector - 1) or page != page_size
                    or layout and (initial, sector) != layout):
                raise ValueError("回滚日志页布局不一致")
            if pages and not count and header[:8] == bytes(8) and length == start + sector:
                break
            layout = initial, sector
            if header[:8] != bytes.fromhex("d9d505f920a163d7"):
                raise ValueError("回滚日志格式不明")
            stream.seek(start + sector)
            if count == 0xFFFFFFFF and not start:
                count = (length - sector) // (8 + page)
            if not 0 < count <= initial or length < stream.tell() + count * (8 + page):
                raise ValueError("回滚日志不完整，不能确认所有页面")
            for _ in range(count):
                number = int.from_bytes(stream.read(4), "big")
                content = stream.read(page)
                check = int.from_bytes(stream.read(4), "big")
                if (number in pages or not 0 < number <= initial or len(content) != page
                        or (seed + sum(content[-200::-200])) & 0xFFFFFFFF != check):
                    raise ValueError("回滚日志页校验失败")
                pages[number] = hashlib.sha256(content).digest()
            padding = min(-stream.tell() % sector, length - stream.tell())
            if any(stream.read(padding)):
                raise ValueError("存在未核对的回滚日志内容")
    return pages


def _wal_owner(db: sqlite3.Connection, path: Path) -> tuple | None:
    """Compare the main file and the recovered view before checking their external marker."""
    if path.name == "creative.sqlite3":
        rows = db.execute("SELECT library_id,database_id FROM library LIMIT 2").fetchall()
    else:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='atelier_library'").fetchone():
            return None  # Old histories predate the library identity.
        rows = db.execute("SELECT id,version FROM atelier_library LIMIT 2").fetchall()
    if len(rows) != 1:
        raise ValueError("无法确认预写日志对应的资料库身份")
    return rows[0]


def _check_wal_index(shm: Path, wal: Path, prefix: bytes, page: int, frames: int) -> None:
    """Look for contradictory evidence before SQLite rebuilds this optional index.

    https://www.sqlite.org/walformat.html#the_wal_index_header
    A matching index cannot establish provenance: the WAL stores page images,
    not the database identity. Always copy a stopped database and its journals together.
    """
    if not shm.exists():
        return
    with shm.open("rb") as stream:
        index = stream.read(96)
    if not any(index):
        return
    if len(index) != 96 or index[:48] != index[48:] or index[12] != 1:
        raise ValueError("预写日志索引头不完整或不一致")
    # SHM integers use the writer's byte order, except the verbatim WAL salt.
    order = "<" if int.from_bytes(index[:4], "little") == 3007000 else ">"
    if struct.unpack_from(order + "I", index)[0] != 3007000:
        raise ValueError("预写日志索引版本不支持")
    size, committed, pages, first, second = struct.unpack_from(order + "H4I", index, 14)
    if not committed:
        return
    if committed > frames or (65536 if size == 1 else size) != page or index[32:40] != prefix[16:24]:
        raise ValueError("预写日志与索引冲突，可能缺少已提交的记录")
    # A crash may leave a valid older prefix in SHM. Check its last commit,
    # then let SQLite validate all frames, including any newer transactions.
    with wal.open("rb") as stream:
        stream.seek(32 + (committed - 1) * (page + 24))
        frame = stream.read(24)
    if not pages or len(frame) != 24 or struct.unpack_from(">I8xII", frame, 4) != (pages, first, second):
        raise ValueError("预写日志与索引中的提交页数或校验值不符")


def settle_sidecars(path: Path, *, version: int) -> None:
    """Only SQLite may apply a recognised hot journal, and only to the copy."""
    journal, wal, shm = (path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm"))
    if not any(p.exists() for p in (journal, wal, shm)):
        return
    if not path.exists() or journal.exists() and wal.exists() or shm.exists() and not wal.exists():
        raise ValueError("无法确认数据库旁文件归属")
    with path.open("rb") as stream:
        header = stream.read(100)
    if not header.startswith(b"SQLite format 3\x00") or int.from_bytes(header[60:64], "big") != version:
        raise ValueError("无法确认数据库版本")
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        page_size = 65536
    if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
        raise ValueError("数据库页大小不受支持")
    rollback = _rollback_pages(journal, page_size) if journal.exists() else {}
    prefix, physical_frames = b"", 0
    if wal.exists() and wal.stat().st_size:
        with wal.open("rb") as stream:
            prefix = stream.read(32)
        if (header[18:20] != b"\x02\x02" or len(prefix) != 32
                or prefix[:4] not in (b"7\x7f\x06\x82", b"7\x7f\x06\x83")
                or int.from_bytes(prefix[4:8], "big") != 3007000):
            raise ValueError("预写日志格式不明")
        physical_frames, remainder = divmod(wal.stat().st_size - 32, page_size + 24)
        if remainder or not physical_frames or int.from_bytes(prefix[8:12], "big") != page_size:
            raise ValueError("预写日志页不完整")
    _check_wal_index(shm, wal, prefix, page_size, physical_frames)
    if physical_frames:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as base:
            owner = _wal_owner(base, path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as db:
        if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise ValueError("副本未通过完整性检查")
        if physical_frames:
            if _wal_owner(db, path) != owner:
                raise ValueError("资料库身份在合并预写日志后发生变化")
            busy, frames, settled = db.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
            # SQLite can legitimately stop at an incomplete or invalid suffix.
            # That is not sufficient evidence for an irreversible version choice.
            if busy or frames != physical_frames or frames != settled:
                raise ValueError("预写日志未完整归并，可能仍有未核对的记录")
        db.execute("PRAGMA journal_mode=DELETE")
    if rollback:
        with path.open("rb") as stream:
            for number, digest in rollback.items():
                stream.seek((number - 1) * page_size)
                if hashlib.sha256(stream.read(page_size)).digest() != digest:
                    raise ValueError("回滚后未能恢复全部原始页")
    if journal.exists() and journal.stat().st_size == 0:
        journal.unlink()  # SQLite TRUNCATE mode leaves an empty file. Source and backup are untouched.


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def table_columns(db: sqlite3.Connection, *, exclude=()) -> dict[str, tuple[str, ...]]:
    result = {}
    for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        if table.startswith("sqlite_") or table in exclude:
            continue
        columns = tuple(row[1] for row in db.execute(f"PRAGMA table_info({_quote(table)})"))
        result[table] = columns
    return result


def table_facts(db: sqlite3.Connection, columns: dict, *, normalize=None) -> dict:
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
            if normalize:
                normalize(table, row)
            # A tuple of SQLite scalar values distinguishes NULL, 0, an empty string and a blob.
            digest.update(repr(tuple(row.values())).encode("utf8") + b"\n")
            count += 1
        result[table] = {"rows": count, "digest": digest.hexdigest()}
    return result
