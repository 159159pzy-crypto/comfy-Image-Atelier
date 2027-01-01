import asyncio
import json
import threading

from anima_webui.animadex_directory import AnimaDexDirectory
from anima_webui.animadex_sync import AnimaDexSync


CHARACTERS = "character,copyright,trigger,core_tags,count,url\nmiku,vocaloid, Miku,1girl,10,\n"
ARTISTS = "artist,trigger,count,url,score\na1,Artist A1,8,,0.8\n"
INDEX = {"chars": {"miku": 1}, "artists": {"a1": 2}}


class FakeTransport:
    def __init__(self):
        self.calls = []
        self.data = {
            "https://animadex.net/api/export/manifest?full=1": json.dumps({
                "version": "v1", "r2_base": "https://blobs.animadex.net",
                "csv": {"characters": "https://blobs.animadex.net/characters.csv",
                        "artists": "https://blobs.animadex.net/artists.csv"},
                "index_url": "https://blobs.animadex.net/index.json",
                "prefixes": {"char_thumb": "characters/thumbs", "artist_thumb": "artists/thumbs"},
            }).encode(),
            "https://animadex.net/api/export/manifest": json.dumps({
                "version": "v2", "r2_base": "https://blobs.animadex.net",
                "csv": {"characters": "https://blobs.animadex.net/characters.csv",
                        "artists": "https://blobs.animadex.net/artists.csv"},
                "index_url": "https://blobs.animadex.net/index.json",
                "prefixes": {"char_thumb": "characters/thumbs", "artist_thumb": "artists/thumbs"},
            }).encode(),
            "https://blobs.animadex.net/characters.csv": CHARACTERS.encode(),
            "https://blobs.animadex.net/artists.csv": ARTISTS.encode(),
            "https://blobs.animadex.net/index.json": json.dumps(INDEX).encode(),
            "https://animadex.net/api/artists/facets": json.dumps({
                "facets": {"category": {"total": 1, "values": [{"value": "Anime Coloring", "count": 1}]}}
            }).encode(),
            "https://animadex.net/api/artists/search?category=Anime+Coloring&page=1": json.dumps({
                "total": 1, "page": 1, "pages": 1,
                "results": [{"slug": "a1", "fav_count": 42, "rating": {"up": 12, "down": 3}}]
            }).encode(),
        }

    def get(self, url, headers, timeout):
        self.calls.append((url, dict(headers)))
        return self.data[url]


def test_startup_uses_authenticated_manifest_then_stores_offline_metadata(tmp_path):
    store = AnimaDexDirectory(tmp_path / "catalog.sqlite3")
    transport = FakeTransport()
    sync = AnimaDexSync(store, transport=transport.get)

    result = asyncio.run(sync.sync_once("test-secret"))

    assert result == {"characters": 1, "artists": 1, "version": "v1"}
    assert store.has_snapshot()
    assert store.character_items()[0]["raw_id"] == "miku"
    assert transport.calls[0][0].endswith("?full=1")
    assert transport.calls[0][1]["X-Export-Token"] == "test-secret"
    assert all("X-Export-Token" not in headers for _, headers in transport.calls[1:])
    assert "test-secret" not in store.path.read_bytes().decode("utf-8", errors="ignore")
    artist = store.query_artists(query="a1")["items"][0]
    assert artist["categories"] == ["Anime Coloring"]
    assert artist["fav_count"] == 42
    assert artist["rating"] == {"up": 12, "down": 3}


def test_missing_community_metrics_keep_the_last_cached_values(tmp_path):
    store = AnimaDexDirectory(tmp_path / "catalog.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "v0", prefixes={})
    store.cache_artist_metrics({"a1": {"fav_count": 17, "rating": {"up": 8, "down": 2}}}, updated_at="old")
    transport = FakeTransport()
    transport.data["https://animadex.net/api/artists/search?category=Anime+Coloring&page=1"] = json.dumps({
        "total": 1, "page": 1, "pages": 1, "results": [{"slug": "a1"}],
    }).encode()
    sync = AnimaDexSync(store, transport=transport.get)

    asyncio.run(sync.sync_once("test-secret"))

    artist = store.query_artists(query="a1")["items"][0]
    assert artist["fav_count"] == 17
    assert artist["rating"] == {"up": 8, "down": 2}


def test_later_startup_requests_delta_and_keeps_metadata_offline(tmp_path):
    store = AnimaDexDirectory(tmp_path / "catalog.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "v0", prefixes={})
    transport = FakeTransport()
    sync = AnimaDexSync(store, transport=transport.get)

    asyncio.run(sync.sync_once("test-secret"))

    assert transport.calls[0][0] == "https://animadex.net/api/export/manifest"
    assert store.snapshot_version() == "v2"


def test_unchanged_manifest_skips_full_csv_downloads(tmp_path):
    store = AnimaDexDirectory(tmp_path / "catalog.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "v2", prefixes={})
    transport = FakeTransport()
    sync = AnimaDexSync(store, transport=transport.get)

    result = asyncio.run(sync.sync_once("test-secret"))

    assert result["unchanged"] is True
    assert store.snapshot_version() == "v2"
    assert not any(".csv" in url or url.endswith("index.json") for url, _ in transport.calls)


def test_incomplete_artist_category_response_keeps_last_complete_snapshot(tmp_path):
    store = AnimaDexDirectory(tmp_path / "catalog.sqlite3")
    artists = ARTISTS + "b2,Artist B2,5,,0.4\n"
    store.apply_export(CHARACTERS, artists, INDEX, "v2", prefixes={})
    store.replace_artist_categories({"a1": ["Anime Coloring"], "b2": ["Unique"]})
    transport = FakeTransport()
    transport.data["https://animadex.net/api/artists/facets"] = json.dumps({"facets": {}}).encode()
    sync = AnimaDexSync(store, transport=transport.get)

    asyncio.run(sync.sync_once("test-secret"))

    assert store.query_artists(query="a1")["items"][0]["categories"] == ["Anime Coloring"]
    assert store.query_artists(query="b2")["items"][0]["categories"] == ["Unique"]


def test_missing_token_does_not_change_an_existing_snapshot(tmp_path):
    store = AnimaDexDirectory(tmp_path / "catalog.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "v0", prefixes={})
    sync = AnimaDexSync(store, transport=FakeTransport().get)

    result = asyncio.run(sync.sync_once(""))

    assert result is None
    assert store.snapshot_version() == "v0"


def test_startup_sync_can_be_cancelled_before_releasing_workbench_storage(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    fake = FakeTransport()

    def transport(url, headers, timeout):
        if url.endswith("manifest?full=1"):
            entered.set()
            release.wait(2)
        return fake.get(url, headers, timeout)

    store = AnimaDexDirectory(tmp_path / "catalog.sqlite3")
    sync = AnimaDexSync(store, transport=transport)

    async def run():
        task = asyncio.create_task(sync.start_on_startup("test-secret"))
        assert await asyncio.to_thread(entered.wait, 1)
        sync.cancel()
        release.set()
        await asyncio.wait_for(task, 1)

    asyncio.run(run())
    assert not store.has_snapshot()
