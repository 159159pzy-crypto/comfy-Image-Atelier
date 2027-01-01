import pytest

from anima_webui.animadex_directory import AnimaDexDirectory
from anima_webui.catalog import PromptCatalog


CHARACTERS = (
    "character,copyright,trigger,core_tags,count,url\n"
    'hatsune_miku,vocaloid,"Hatsune Miku, Vocaloid","1girl, aqua eyes, blue hair, long hair",103500,https://example.test/miku\n'
    'ganyu,genshin_impact,"Ganyu, Genshin Impact","1girl, purple eyes, blue hair, long hair",17983,https://example.test/ganyu\n'
)
ARTISTS = (
    "artist,trigger,count,url,score,categories\n"
    "a1,artist a1,1250,https://example.test/a1,0.72,Anime Coloring\n"
    "b2,artist b2,720,https://example.test/b2,0.31,Unique\n"
    "c3,artist c3,350,https://example.test/c3,,\n"
)
INDEX = {"chars": {"hatsune_miku": 7, "ganyu": 8}, "artists": {"a1": 4, "b2": 2, "c3": 0}}


def test_authenticated_export_records_are_normalized_for_existing_character_pool(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-42", prefixes={
        "char_thumb": "https://blobs.animadex.net/Outputs/thumbs",
        "artist_thumb": "https://blobs.animadex.net/ArtistOutputs/thumbs",
    })

    characters = {item["raw_id"]: item for item in store.character_items()}
    miku = characters["hatsune_miku"]
    assert miku["id"] == "animadex:hatsune_miku"
    assert miku["title"] == "Hatsune Miku"
    assert miku["copyright"] == "vocaloid"
    assert miku["gender"] == "1girl"
    assert miku["hair"] == "blue hair"
    assert miku["hair_length"] == "long hair"
    assert miku["eye"] == "aqua eyes"
    assert miku["post_count"] == 103500
    assert "Hatsune Miku, Vocaloid" in miku["prompt"]
    assert miku["preview_url"].endswith("Hatsune%20Miku%2C%20Vocaloid.webp?v=7")


def test_artist_query_supports_category_score_sort_selected_and_nullable_metrics(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-42", prefixes={})

    result = store.query_artists(categories=["Anime Coloring"], score_bucket="5", sort="score",
                                 selected_names=["artist a1"], page=1, limit=36)
    assert result["total"] == 1
    assert result["selected_total"] == 1
    assert result["items"][0]["slug"] == "a1"
    assert result["items"][0]["count"] == 1250
    assert result["items"][0]["score"] == 0.72
    assert result["items"][0]["fav_count"] is None
    assert result["items"][0]["categories"] == ["Anime Coloring"]

    unscored = store.query_artists(query="c3")["items"][0]
    assert unscored["score"] is None
    assert unscored["fav_count"] is None


def test_export_replace_is_atomic_and_keeps_previous_snapshot_on_invalid_rows(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-42", prefixes={})

    with pytest.raises(ValueError):
        store.apply_export("character,copyright\n,\n", ARTISTS, INDEX, "catalog-bad", prefixes={})

    assert store.snapshot_version() == "catalog-42"
    assert len(store.character_items()) == 2
    assert len(store.query_artists()["items"]) == 3


def test_artist_community_metrics_are_cached_without_replacing_export_metadata(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-42", prefixes={})
    store.cache_artist_metrics({"a1": {"fav_count": 179, "rating": {"up": 27, "down": 7}}})

    result = store.query_artists(query="a1")["items"][0]
    assert result["fav_count"] == 179
    assert result["rating"] == {"up": 27, "down": 7}
    assert result["count"] == 1250
    assert result["score"] == 0.72


def test_partial_artist_metric_updates_keep_last_available_values(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-42", prefixes={})
    store.cache_artist_metrics({"a1": {"fav_count": 179, "rating": {"up": 27, "down": 7}}})
    store.cache_artist_metrics({"a1": {"fav_count": 183}})

    item = store.query_artists(query="a1")["items"][0]
    assert item["fav_count"] == 183
    assert item["rating"] == {"up": 27, "down": 7}


def test_snapshot_refresh_keeps_recent_community_metrics_for_surviving_artists(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-42", prefixes={})
    store.cache_artist_metrics({"a1": {"fav_count": 179, "rating": {"up": 27, "down": 7}}},
                               updated_at="cached-before-refresh")

    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-43", prefixes={})

    item = store.query_artists(query="a1")["items"][0]
    assert item["fav_count"] == 179
    assert item["rating"] == {"up": 27, "down": 7}


def test_legacy_character_ids_survive_matching_and_unmatched_items_remain_usable(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    store.preserve_legacy_characters([
        {"id": "plugin:old-miku", "origin": "plugin", "section": "character",
         "title": "Hatsune Miku", "subtitle": "Vocaloid", "copyright": "vocaloid", "prompt": "miku old"},
        {"id": "plugin:missing", "origin": "plugin", "section": "character",
         "title": "Unpublished Friend", "subtitle": "Old Game", "copyright": "old_game",
         "prompt": "unpublished friend"},
    ])
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-42", prefixes={})
    store.preserve_legacy_characters([])

    characters = {item["title"]: item for item in store.character_items()}
    assert characters["Hatsune Miku"]["id"] == "plugin:old-miku"
    assert characters["Hatsune Miku"]["animaDexId"] == "hatsune_miku"
    unmatched = store.unmatched_legacy_characters()
    assert [item["id"] for item in unmatched] == ["plugin:missing"]
    assert unmatched[0]["legacy_retained"] is True


def test_ambiguous_or_duplicate_legacy_character_ids_remain_local_without_failing(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-42", prefixes={})
    first = {"id": "plugin:old-miku-a", "origin": "plugin", "title": "Hatsune Miku",
             "subtitle": "Vocaloid", "copyright": "vocaloid", "prompt": "miku"}
    second = {**first, "id": "plugin:old-miku-b"}

    store.preserve_legacy_characters([first, second])
    local = store.unmatched_legacy_characters()

    assert len(local) == 1
    assert local[0]["id"] == "plugin:old-miku-b"
    assert {item["id"] for item in store.character_items() if item["title"] == "Hatsune Miku"} == {"plugin:old-miku-a"}


def test_catalog_uses_anime_dex_characters_and_exposes_hair_length_filter(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    store.apply_export(CHARACTERS, ARTISTS, INDEX, "catalog-42", prefixes={})
    catalog = PromptCatalog(tmp_path, builtin_pools=False, discover_plugins=False)
    catalog.use_animadex_characters(store.character_items(), [
        {"id": "legacy:unmatched", "section": "character", "title": "Local Retained",
         "prompt": "local retained", "gender": "1girl", "hair_length": "long hair",
         "origin": "legacy", "builtin": True}
    ])

    result = catalog.search("character", hair_length="long hair")

    assert result["pool_total"] == 3
    assert {item["id"] for item in result["items"]} == {"animadex:hatsune_miku", "animadex:ganyu", "legacy:unmatched"}
    assert {value["value"] for value in result["facets"]["hair_length"]} == {"long hair"}


def test_artist_custom_metadata_is_upserted_by_normalized_name(tmp_path):
    store = AnimaDexDirectory(tmp_path / "animadex.sqlite3")
    first = store.save_custom_artist({"name": "Local Artist", "nickname": "Alias"})
    updated = store.save_custom_artist({"name": "local artist", "nickname": "New Alias"})

    assert updated["id"] == first["id"]
    assert updated["nickname"] == "New Alias"
    assert store.query_artists(query="Local Artist")["items"][0]["origin"] == "custom"
