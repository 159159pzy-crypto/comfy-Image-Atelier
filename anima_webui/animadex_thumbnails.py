"""Bounded WebP cache and HTTP transport shared by character and artist previews."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import aiohttp
from aiohttp import web

from .async_utils import finish_mutation


DEFAULT_THUMBNAIL_QUOTA = 2 * 1024 * 1024 * 1024
MAX_REMOTE_THUMBNAIL_BYTES = 16 * 1024 * 1024
USER_AGENT = "AnimaRandomStudio/AnimaDexPreview"


class ThumbnailCache:
    """Per-workbench LRU cache. Favorite previews are evicted after ordinary previews."""

    def __init__(self, root: str | Path, *, quota_bytes: int = DEFAULT_THUMBNAIL_QUOTA,
                 transport: Callable[[str, int], bytes] | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "index.sqlite3"
        self.quota_bytes = int(quota_bytes)
        self.transport = transport
        self._lock = threading.RLock()
        self._key_locks = WeakValueDictionary()
        self._request_locks = WeakValueDictionary()
        self._session: aiohttp.ClientSession | None = None
        self._touches: dict[str, float] = {}
        self._favorite_slugs: set[str] | None = None
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS entries (
                cache_key TEXT PRIMARY KEY, kind TEXT NOT NULL, slug TEXT NOT NULL,
                version INTEGER NOT NULL, filename TEXT NOT NULL, size INTEGER NOT NULL,
                accessed REAL NOT NULL, favorite INTEGER NOT NULL DEFAULT 0
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS ix_entries_lru ON entries(favorite,accessed)")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=15000")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def request_lock(self, kind: str, slug: str) -> asyncio.Lock:
        # Resolve the version under the same lock as the fetch. Repeated
        # requests for one slug should never compete to replace its file.
        return self._request_locks.setdefault((kind, slug), asyncio.Lock())

    @staticmethod
    def _proxy(url: str) -> str | None:
        # Match urllib's system/environment proxies without sending .netrc
        # credentials or retaining upstream cookies for other requests.
        target = urlsplit(url)
        proxy = urllib.request.getproxies().get(target.scheme)
        if not proxy or urllib.request.proxy_bypass(target.netloc):
            return None
        return proxy if "://" in proxy else f"http://{proxy}"

    async def _download(self, url: str) -> bytes:
        if self.transport is not None:
            return await asyncio.to_thread(self.transport, url, 45)
        if self._session is None:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=8),
                timeout=aiohttp.ClientTimeout(total=45),
                headers={"User-Agent": USER_AGENT},
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        try:
            proxy = await asyncio.to_thread(self._proxy, url)
            async with self._session.get(url, proxy=proxy, raise_for_status=True) as response:
                if not response.content_type.startswith("image/"):
                    raise ValueError("AnimaDex 缩略图响应不是图片")
                body = bytearray()
                async for chunk in response.content.iter_chunked(128 * 1024):
                    if len(body) + len(chunk) > MAX_REMOTE_THUMBNAIL_BYTES:
                        raise ValueError("AnimaDex 缩略图超过大小限制")
                    body.extend(chunk)
                self._validate(body)
                return bytes(body)
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            raise web.HTTPBadGateway(reason="AnimaDex 缩略图暂不可用") from error

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
        await asyncio.to_thread(self._flush_touches)

    @staticmethod
    def _cache_key(kind: str, slug: str) -> str:
        return hashlib.sha256(f"{kind}\0{slug}".encode("utf-8")).hexdigest()

    @staticmethod
    def _validate(body: bytes | bytearray) -> None:
        if not 16 <= len(body) <= MAX_REMOTE_THUMBNAIL_BYTES or body[:4] != b"RIFF" or body[8:12] != b"WEBP":
            raise ValueError("AnimaDex 缩略图无效或超过大小限制")

    def _write_touches(self, db: sqlite3.Connection) -> None:
        db.executemany("UPDATE entries SET accessed=? WHERE cache_key=?",
                       ((ts, key) for key, ts in self._touches.items()))

    def _flush_touches(self) -> None:
        with self._lock:
            if self._touches:
                with self._connect() as db:
                    self._write_touches(db)
                self._touches.clear()

    def _lookup(self, key: str, version: int, favorite: bool | None = None) -> Path | None:
        with self._lock:
            with self._connect() as db:
                row = db.execute("SELECT version,filename,favorite FROM entries WHERE cache_key=?", (key,)).fetchone()
                if row and favorite is not None and self._favorite_slugs is None and favorite != bool(row["favorite"]):
                    db.execute("UPDATE entries SET favorite=? WHERE cache_key=?", (int(favorite), key))
            if row and int(row["version"]) == int(version):
                path = self.root / str(row["filename"])
                if path.is_file():
                    # A page of hits should not require a disk commit per card.
                    self._touches[key] = time.time()
                    if len(self._touches) >= 64:
                        self._flush_touches()
                    return path
        return None

    async def fetch(self, kind: str, slug: str, version: int, url: str) -> Path:
        key = self._cache_key(kind, slug)
        hit = await asyncio.to_thread(self._lookup, key, version)
        if hit is not None:
            return hit
        body = await self._download(url)
        # Downloads can be abandoned. Once publication starts, keep the slug
        # locked until the file and its version have both been committed.
        return await finish_mutation(asyncio.to_thread(self._store, kind, slug, version, body, False))

    def get(self, kind: str, slug: str, version: int, url: str, *, favorite: bool = False) -> Path:
        """Synchronous entry point for callers outside the Studio event loop."""
        key = self._cache_key(kind, slug)
        with self._lock:
            lock = self._key_locks.setdefault(key, threading.Lock())
        with lock:
            hit = self._lookup(key, version, favorite)
            if hit is not None:
                return hit
            if self.transport is not None:
                body = self.transport(url, 45)
            else:
                request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(request, timeout=45) as response:
                    if not response.headers.get_content_type().startswith("image/"):
                        raise ValueError("AnimaDex 缩略图响应不是图片")
                    body = response.read(MAX_REMOTE_THUMBNAIL_BYTES + 1)
            return self._store(kind, slug, version, body, favorite)

    def _store(self, kind: str, slug: str, version: int, body: bytes, favorite: bool) -> Path:
        needed = len(body)
        self._validate(body)
        if needed > self.quota_bytes:
            raise ValueError("单张缩略图超过缓存空间上限")
        key = self._cache_key(kind, slug)
        filename = f"{key}.webp"
        target = self.root / filename
        fd, temporary_name = tempfile.mkstemp(prefix=".animadex-", suffix=".tmp", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            with self._lock:
                if self._favorite_slugs is not None:
                    favorite = kind == "artist" and slug in self._favorite_slugs
                with self._connect() as db:
                    db.execute("DELETE FROM entries WHERE cache_key=?", (key,))
                    total = int(db.execute("SELECT COALESCE(SUM(size),0) FROM entries").fetchone()[0])
                    evicted = total + needed > self.quota_bytes
                    if evicted:
                        self._write_touches(db)
                        evict = []
                        for old in db.execute("""SELECT cache_key,filename,size FROM entries WHERE favorite<=?
                                                ORDER BY favorite ASC,accessed ASC""", (int(favorite),)):
                            evict.append(old)
                            total -= int(old["size"])
                            if total + needed <= self.quota_bytes:
                                break
                        if total + needed > self.quota_bytes:
                            raise ValueError("预览缓存已满，收藏画师缩略图优先保留")
                        for old in evict:
                            (self.root / str(old["filename"])).unlink(missing_ok=True)
                            db.execute("DELETE FROM entries WHERE cache_key=?", (old["cache_key"],))
                    os.replace(temporary_name, target)
                    db.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?,?,?)",
                               (key, kind, slug, int(version), filename, needed, time.time(), int(favorite)))
                if evicted:
                    self._touches.clear()
                else:
                    self._touches.pop(key, None)
            return target
        finally:
            Path(temporary_name).unlink(missing_ok=True)

    def stats(self) -> dict[str, int]:
        with self._connect() as db:
            row = db.execute("SELECT COALESCE(SUM(size),0) AS used,COUNT(*) AS count FROM entries").fetchone()
            return {"used_bytes": int(row["used"]), "quota_bytes": self.quota_bytes, "count": int(row["count"])}

    def set_favorite_artists(self, slugs: set[str]) -> None:
        """Keep eviction priority synchronized in both directions with Studio favorites."""
        with self._lock:
            with self._connect() as db:
                db.execute("UPDATE entries SET favorite=0 WHERE kind='artist' AND favorite=1")
                db.executemany("UPDATE entries SET favorite=1 WHERE cache_key=?",
                               [(self._cache_key("artist", slug),) for slug in slugs])
            self._favorite_slugs = set(slugs)

    def clear(self) -> dict[str, int]:
        with self._lock, self._connect() as db:
            before = self.stats()
            self._touches.clear()
            rows = db.execute("SELECT filename FROM entries").fetchall()
            db.execute("DELETE FROM entries")
            for row in rows:
                (self.root / str(row["filename"])).unlink(missing_ok=True)
        return before
