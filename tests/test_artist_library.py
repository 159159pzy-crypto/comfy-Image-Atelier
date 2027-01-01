import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anima_webui.artist_library import ArtistLibrary, ThumbnailCache, register_artist_routes


WEBP = b"RIFF" + b"0000" + b"WEBP" + b"x" * 24


def test_favorite_thumbnail_priority_is_reversible_and_protected(tmp_path: Path):
    cache = ThumbnailCache(tmp_path / "thumbs", quota_bytes=len(WEBP) + 4,
                           transport=lambda _url, _timeout: WEBP)
    favorite = cache.get("artist", "favorite", 1, "https://example.invalid/favorite.webp", favorite=True)
    assert favorite.is_file()
    cache.set_favorite_artists(set())
    with cache._connect() as db:
        assert db.execute("SELECT favorite FROM entries WHERE slug='favorite'").fetchone()[0] == 0

    cache.set_favorite_artists({"favorite"})
    with pytest.raises(ValueError, match="收藏画师缩略图优先保留"):
        cache.get("artist", "ordinary", 1, "https://example.invalid/ordinary.webp", favorite=False)
    with cache._connect() as db:
        assert db.execute("SELECT slug FROM entries").fetchall()[0][0] == "favorite"

    cache.set_favorite_artists(set())
    cache.get("artist", "ordinary", 1, "https://example.invalid/ordinary.webp", favorite=False)
    with cache._connect() as db:
        assert [row[0] for row in db.execute("SELECT slug FROM entries")] == ["ordinary"]


def test_cache_hits_batch_lru_writes_but_eviction_sees_latest_access(tmp_path):
    cache = ThumbnailCache(tmp_path, quota_bytes=len(WEBP) * 2, transport=lambda *_: WEBP)
    a = cache.get("character", "a", 1, "a")
    b = cache.get("character", "b", 1, "b")
    with cache._connect() as db:
        db.execute("UPDATE entries SET accessed=CASE WHEN slug='a' THEN 1 ELSE 2 END")
    for _ in range(8):
        assert cache.get("character", "a", 1, "a") == a
    with cache._connect() as db:
        assert db.execute("SELECT accessed FROM entries WHERE slug='a'").fetchone()[0] == 1
    cache.get("character", "c", 1, "c")
    assert a.exists() and not b.exists()
    cache.get("character", "c", 1, "c")
    assert cache.clear()["count"] == 2
    assert cache.stats()["used_bytes"] == 0


def test_failed_new_version_never_replaces_previous_preview(tmp_path):
    cache = ThumbnailCache(tmp_path, transport=lambda *_: WEBP)
    original = cache.get("character", "a", 1, "a")
    cache.transport = lambda *_: b"broken"
    with pytest.raises(ValueError, match="无效"):
        cache.get("character", "a", 2, "a")
    assert cache.get("character", "a", 1, "a").read_bytes() == WEBP
    cache.transport = lambda *_: WEBP + b"new"
    assert cache.get("character", "a", 2, "a").read_bytes() == WEBP + b"new"
    assert cache.stats()["used_bytes"] == len(WEBP) + 3
    assert original.is_file()


def test_previews_reuse_http_and_do_not_block_queries_on_slow_download(tmp_path):
    async def exercise():
        entered, finish = asyncio.Event(), asyncio.Event()
        peers, paths = set(), []

        async def preview(request):
            paths.append(request.path)
            peers.add(request.transport)
            if request.path == "/slow":
                entered.set()
                await finish.wait()
            return web.Response(body=WEBP, content_type="image/webp")

        app = web.Application()
        app.router.add_get("/{slug}", preview)
        async with TestServer(app) as remote:
            def source(kind, slug):
                return str(remote.make_url("/" + slug)), 1

            library = ArtistLibrary(SimpleNamespace(thumbnail_source=source, has_snapshot=lambda: True), None,
                                    SimpleNamespace(_lock=asyncio.Lock()), None, tmp_path)
            studio = web.Application()
            register_artist_routes(studio, library, None, None)
            async with TestClient(TestServer(studio)) as client:
                async def load(slug):
                    response = await client.get(f"/api/animadex/thumb/character/{slug}?v=1")
                    assert await response.read() == WEBP

                asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
                slow = asyncio.create_task(load("slow"))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    # Directory and cache hits also need the default executor.
                    await asyncio.wait_for(asyncio.to_thread(lambda: True), 1)
                finally:
                    finish.set()
                    await slow
                await asyncio.gather(load("fast"), load("fast"))
                await load("slow")
                assert paths == ["/slow", "/fast"]
                assert len(peers) == 1
                await library.close()

    with patch("urllib.request.getproxies", return_value={}):
        asyncio.run(exercise())


def test_leaving_a_page_releases_slow_upstream_preview_and_allows_retry(tmp_path):
    async def exercise():
        entered, disconnected, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def preview(request):
            if not entered.is_set():
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    disconnected.set()
                    raise
            return web.Response(body=WEBP, content_type="image/webp")

        app = web.Application()
        app.router.add_get("/slow", preview)
        async with TestServer(app) as remote:
            directory = SimpleNamespace(has_snapshot=lambda: True,
                                        thumbnail_source=lambda *_: (str(remote.make_url("/slow")), 1))
            library = ArtistLibrary(directory, None, SimpleNamespace(_lock=asyncio.Lock()), None, tmp_path)
            studio = web.Application()
            register_artist_routes(studio, library, None, None)
            async with TestClient(TestServer(studio)) as client:
                # Match Studio's web.run_app default. TestServer would otherwise
                # cancel the whole handler and hide a missing disconnect check.
                client.server.runner.server.handler_cancellation = False
                path = "/api/animadex/thumb/artist/slow?v=1"
                request = asyncio.create_task(client.get(path))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
                    await asyncio.wait_for(disconnected.wait(), 2)
                    assert library.cache.stats()["count"] == 0
                    response = await client.get(path)
                    assert await response.read() == WEBP
                    assert library.cache.stats()["count"] == 1
                finally:
                    release.set()
                    await library.close()

    with patch("urllib.request.getproxies", return_value={}):
        asyncio.run(exercise())
