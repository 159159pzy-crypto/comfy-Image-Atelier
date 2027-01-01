"""Exercise the exported, previously cached and legacy sources together."""
import pytest

from anima_webui.animadex_directory import AnimaDexDirectory
from anima_webui.catalog import PromptCatalog


@pytest.fixture()
def directory(tmp_path):
    store = AnimaDexDirectory(tmp_path / "anima.sqlite3")
    store.apply_export(
        "character,copyright,trigger,core_tags,count,url\n"
        'fujimaru_ritsuka_(female),fate_(series),"fujimaru ritsuka (female), fate (series)",'
        '"1girl, hair between eyes, orange eyes, yellow eyes, antenna hair, orange hair, short hair",99,\n'
        'hu_tao_(genshin_impact),genshin_impact,"hu tao (genshin impact), genshin impact",'
        '"1girl, brown hair, red eyes, very long hair",90,\n'
        'pikachu,pokemon,"pikachu, pokemon",no humans,40,\n'
        'mystery,fire_emblem,"mystery, fire emblem","1other, floating hair, extra eyes",30,\n'
        'kousaka_honoka,love_live!,"kousaka honoka, love live!",,20,\n'
        'unlisted,rare_series,"unlisted, rare series",,1,\n',
        "artist,trigger,count,url\na1,artist a1,1250,\n",
        {"chars": {"fujimaru_ritsuka_(female)": 7}}, "fixture",
        prefixes={"char_thumb": "https://blobs.animadex.net/Outputs/thumbs"})
    # Old installations already wrote incorrect derived columns. Do not rely on a new sync.
    with store._connect() as db:
        db.execute("UPDATE characters SET hair='antenna hair', eye='hair between eyes' WHERE post_count=99")
    store.preserve_legacy_characters([{
        "id": "plugin:old", "origin": "plugin", "section": "character", "title": "unlisted",
        "subtitle": "rare series", "title_zh": "旧译名", "subtitle_zh": "旧作品", "favorite_key": "old-key",
    }])
    catalog = PromptCatalog(tmp_path, builtin_pools=False, discover_plugins=False)
    catalog.use_animadex_characters(store.character_items(), [{
        "id": "legacy:unmatched", "section": "character", "title": "Old local", "gender": "1boy",
        "copyright": "genshin impact", "hair": "brown", "eye": "red", "origin": "legacy", "builtin": True,
    }])
    return catalog


def test_old_snapshot_uses_real_colors_and_preserves_raw_prompt(directory):
    page = directory.search("character", query="藤丸立香", hair="orange", eye="orange eyes", hair_length="short hair")
    assert page["total"] == 1
    item = page["items"][0]
    assert (item["hair"], item["eye"], item["hair_length"]) == ("orange hair", "orange eyes", "short hair")
    assert item["image_version"] == 7 and item["preview"].endswith("?v=7")
    assert item["prompt"].startswith("fujimaru ritsuka (female), fate (series), 1girl, hair between eyes")
    assert item["tags"][3] == "yellow eyes"
    assert {row["label_zh"] for row in page["facets"]["hair"]} == {"橙发", "棕发"}
    assert {row["label_zh"] for row in page["facets"]["eye"]} == {"橙瞳", "红瞳"}
    assert {row["label_zh"] for row in page["facets"]["gender"]} == {"其他", "无人", "女性", "男性", "未标注"}


def test_legacy_keys_normalize_for_search_facets_and_bulk_selection(directory):
    for series in ("genshin impact", "genshin_impact"):
        page = directory.search("character", query="原神", series=series, hair="brown", eye="red eyes")
        assert page["total"] == 2
        bulk = directory.search("character", series=series, hair="brown hair", eye="red", ids_only=True)
        assert bulk["ids"] == [item["id"] for item in page["items"]]
        works = {row["value"]: row for row in page["facets"]["series"]}
        assert works["genshin_impact"]["count"] == 2
        assert works["fire_emblem"]["label_zh"] == "火焰之纹章"
    item = directory.search("character", query="旧作品")["items"][0]
    assert (item["title_zh"], item["id"], item["favorite_key"]) == ("旧译名", "plugin:old", "old-key")


@pytest.mark.parametrize(("query", "name"), [
    ("胡桃", "胡桃"), ("hu_tao", "胡桃"), ("红瞳", "胡桃"), ("皮卡丘", "皮卡丘"),
    ("pocket monsters", "皮卡丘"), ("高坂穗乃果", "高坂穗乃果"), ("kosaka_honoka", "高坂穗乃果"),
])
def test_search_works_for_chinese_names_attributes_and_unambiguous_aliases(directory, query, name):
    assert directory.search("character", query=query)["items"][0]["title_zh"] == name


def test_series_has_no_popularity_cutoff_and_search_index_updates(tmp_path):
    catalog = PromptCatalog(tmp_path, builtin_pools=False, discover_plugins=False)
    catalog.use_animadex_characters([
        {"id": str(i), "title": "Hero", "copyright": f"story_{i}", "section": "character", "builtin": True}
        for i in range(125)
    ])
    assert len(catalog.facets("character")["series"]) == 125
    assert catalog.search("character", series="story 124")["total"] == 1
    catalog.use_animadex_characters([])
    assert catalog.search("character", query="Hero")["total"] == 0
    assert not catalog.facets("character")["series"]
