import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta

from anima_webui.prompt_editor import ASSETS, PromptEditorDictionary, Tag, insertion, suitable


def publish(editor, dictionaries):
    folder = editor.root / "custom"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = []
    for file, kind, rows in dictionaries:
        (folder / file).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        manifest.append({"file": "custom/" + file, "kind": kind})
    tmp = editor.root / "next.json"
    tmp.write_text(json.dumps({"schema_version": 1, "dictionaries": manifest}), encoding="utf-8")
    tmp.replace(editor.root / "dictionaries.json")


def test_pinned_full_dictionary_offline(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        raise AssertionError("A local dictionary attempted to access the network")
    monkeypatch.setattr("socket.socket.connect", offline)
    editor = PromptEditorDictionary(tmp_path)
    assert not editor.root.exists()
    info = editor.manifest
    assert info["ffdkj_count"] == 339981
    assert info["source_added_count"] == 3095
    assert info["source_union_count"] == 343076
    assert info["entry_count"] == info["source_union_count"] + 146
    for src in info["sources"]:
        assert "Permission is hereby granted" in (ASSETS / src["license_file"]).read_text("utf-8")
    with (ASSETS / "tags.sqlite.gz").open("rb") as source:
        assert hashlib.file_digest(source, "sha256").hexdigest() == info["compressed_sha256"]
    query = editor.search("蓝发", show_chinese=False)
    assert query[0]["name"] == "blue_hair" and query[0]["zh"] == ""
    assert query[0]["insert_text"] == "blue hair"
    assert editor.search("nekomimi")[0]["alias"] == "nekomimi"
    assert "cat_ears" not in {r["name"] for r in editor.search("nekomimi", aliases=False)}
    # A right-hand word in a compound can outrank a less common stand-alone name.
    assert "blue_sky" in {r["name"] for r in editor.search("sky")}
    assert editor.search("蓝发", model="moss_image")[0]["insert_text"] == "blue_hair"
    assert editor.search("蓝发", model="krea2")[0]["insert_text"] == "blue hair"
    assert editor.search("score_7")[0]["insert_text"] == "score_7"
    assert editor.search("score_7", model="moss_image") == []
    assert editor.search("@shirow_masamune")[0]["insert_text"] == "@shirou masamune"
    assert editor.search("@shirou_masamune")[0]["name"] == "shirow_masamune"
    assert insertion(Tag("star_(sky)", "星", 0, 1), "anima") == r"star \(sky\)"
    assert all(r["category"] == 1 for r in editor.search("水", artist=True))
    assert editor.search("year_2025")[0]["insert_text"] == "year 2025"
    # 10 is the lowest ordinary-tag post count present in these pinned upstreams.
    rare = editor.search("red-eyed_tree_frog")[0]
    assert (rare["name"], rare["zh"], rare["category"], rare["count"]) == (
        "red-eyed_tree_frog", "红眼树蛙", 0, 10,
    )
    for partial, name, count in (("dick_gray", "dick_grayson", 1138),
                                 ("naked_mol", "naked_mole_rat", 16),
                                 ("samus", "samus_aran", 8354)):
        result = editor.search(partial)[0]
        assert (result["name"], result["count"], result["count_exact"]) == (name, count, str(count))
        assert editor.accept(name)


def test_custom_aliases_and_translation_removal(tmp_path):
    editor = PromptEditorDictionary(tmp_path)
    tags = ("tags.json", "tags", [
        {"tag": "atelierx_morning", "zh": "明媚晨光", "aliases": ["sunnyatelier", "sharedatelier"],
         "count": 1},
        {"tag": "atelierx_evening", "aliases": ["sharedatelier"], "count": 5},
    ])
    first = ("first.json", "translations", [{"tag": "sunnyatelier", "zh": "私人甲译"},
                                            {"tag": "nekomimi", "zh": "家猫双耳"}])
    second = ("second.json", "translations", [{"tag": "atelierx_morning", "zh": "私人乙译"}])
    publish(editor, [tags, first, second])
    assert editor.search("私人乙译")[0]["name"] == "atelierx_morning"
    assert editor.search("私人甲译") == []
    assert editor.search("家猫双耳")[0]["name"] == "cat_ears"
    assert [r["name"] for r in editor.search("sharedatelier")] == ["atelierx_evening", "atelierx_morning"]
    assert not editor.search("sharedatelier", aliases=False)
    publish(editor, [tags, first])
    assert editor.search("私人甲译")[0]["name"] == "atelierx_morning"
    publish(editor, [tags])
    assert editor.search("sunnyatelier")[0]["zh"] == "明媚晨光"
    assert editor.search("nekomimi")[0]["zh"] == "猫耳"
    marker = editor.root / ".reset-pending"
    marker.touch()
    assert not editor.search("sharedatelier")
    marker.unlink()
    assert len(editor.search("sharedatelier")) == 2
    early = ("early.json", "translations", [{"tag": "shared-evening", "zh": "别名先行"}])
    later = ("late.json", "tags", [{"tag": "atelierx_evening", "aliases": ["shared-evening"]}])
    publish(editor, [early, later])
    assert editor.search("别名先行")[0]["name"] == "atelierx_evening"
    later[2][0]["zh"] = "后来释义"
    publish(editor, [early, later])
    assert not editor.search("别名先行") and editor.search("后来释义")[0]["name"] == "atelierx_evening"
    publish(editor, [])
    assert not editor.search("sharedatelier")


def test_eye_color_chinese_forms_keep_dictionary_display_and_competing_matches(tmp_path):
    editor = PromptEditorDictionary(tmp_path)
    examples = {"蓝眼": "blue_eyes", "蓝眼睛": "blue_eyes", "蓝色眼睛": "blue_eyes",
                "藍色的眼睛": "blue_eyes", "棕色眼睛": "brown_eyes", "紫眼睛": "purple_eyes",
                "粉红色的眼睛": "pink_eyes", "灰色瞳孔": "grey_eyes"}
    for query, name in examples.items():
        assert editor.search(query, aliases=False)[0]["name"] == name
    hits = editor.search("蓝眼睛")
    assert hits[0]["zh"] == "蓝瞳" and hits[0]["insert_text"] == "blue eyes"
    assert hits[0]["match_type"] == "zh" and "blue_eyes_(manga)" in {r["name"] for r in hits}
    assert editor.search("蓝眼睛", show_chinese=False)[0]["zh"] == ""
    publish(editor, [("eyes.json", "tags", [
        {"tag": "atelierx_blue", "aliases": ["蓝眼睛"], "count": 4000000},
        {"tag": "blue_eyes", "zh": "自定义蓝瞳"},
    ])])
    hits = editor.search("蓝眼睛")
    assert hits[0]["name"] == "atelierx_blue" and hits[0]["alias"] == "蓝眼睛"
    assert hits[1]["name"] == "blue_eyes" and hits[1]["zh"] == "自定义蓝瞳"
    assert editor.search("蓝眼睛", aliases=False)[0]["name"] == "blue_eyes"


def test_shared_alias_translation_updates_each_target_and_rolls_back(tmp_path):
    editor = PromptEditorDictionary(tmp_path)
    # The pinned TagComplete input uses animal_tails for two canonical tags.
    shared = ("shared.json", "translations", [{"tag": "animal_tails", "zh": "试用尾形"}])
    override = ("specific.json", "translations", [{"tag": "MULTIPLE_TAILS", "zh": "试用多条尾巴"}])
    custom = ("new.json", "tags", [{"tag": "ＡＴＥＬＩＥＲＸ_tail", "aliases": ["ANIMAL_TAILS"]}])
    publish(editor, [shared, custom])
    expected = ["tail", "multiple_tails", "atelierx_tail"]
    assert [r["name"] for r in editor.search("试用尾形", aliases=False)] == expected
    assert editor.accept("ＡＴＥＬＩＥＲＸ_tail")
    with closing(sqlite3.connect(editor.root / "usage.sqlite")) as db:
        assert db.execute("SELECT name FROM usage").fetchone() == ("atelierx_tail",)
    publish(editor, [shared, custom, override])
    assert [r["name"] for r in editor.search("试用尾形")] == ["tail", "atelierx_tail"]
    assert editor.search("试用多条尾巴")[0]["name"] == "multiple_tails"
    publish(editor, [shared, custom])
    assert [r["name"] for r in editor.search("试用尾形")] == expected
    publish(editor, [])
    assert editor.search("试用尾形") == [] and editor.search("试用多条尾巴") == []
    assert editor.search("animal_tails")[0]["zh"] == "尾巴"


def test_general_creation_filter_and_custom_alias_safety(tmp_path):
    for term in ("grape", "landscape", "葡萄", "晴朗天空", "classic", "canal", "glass", "分析图"):
        assert suitable(term)
    for term in ("nsfw_picture", "explicit_scene_(series)", "色情作品", "adult_only", "gory_scene",
                 "dick_grayson_(explicit)", "naked_mole_rat_gory_scene"):
        assert not suitable(term)
    editor = PromptEditorDictionary(tmp_path)
    publish(editor, [("filter.json", "tags", [
        {"tag": "atelierx_sun", "zh": "阳光", "aliases": ["daylightatelier", "nsfw_alias", "atelieralias_nsfw"]},
        {"tag": "atelierx_fog", "zh": "色情作品", "count": 999},
        {"tag": "atelierx_rain", "count": 1},
    ])])
    assert [r["name"] for r in editor.search("atelierx", limit=2)] == ["atelierx_rain", "atelierx_sun"]
    assert editor.search("daylightatelier")[0]["name"] == "atelierx_sun"
    assert not editor.search("nsfw") and not editor.accept("atelierx_fog")
    assert editor.search("atelieralias") == []
    assert editor.search("grape") and editor.search("天空")


def test_local_filter_applies_to_bundled_and_previous_usage(tmp_path):
    editor = PromptEditorDictionary(tmp_path)
    blocked = "guro"
    with closing(editor._open()) as db:
        assert db.execute("SELECT 1 FROM tags WHERE name=?", (blocked,)).fetchone()
    publish(editor, [("overlay.json", "tags", [
        {"tag": blocked, "zh": "测试占位", "aliases": ["atelier_old_alias"]},
        {"tag": "atelier_local", "count": 9223372036854775807},
    ])])
    assert editor.accept("atelier_local")
    with closing(sqlite3.connect(editor.root / "usage.sqlite")) as db, db:
        db.execute("INSERT INTO usage VALUES (?,0,?,20)", (blocked, date.today().isoformat()))
    for query in (blocked, "atelier_old_alias", "测试占位"):
        assert blocked not in {row["name"] for row in editor.search(query, limit=30)}
    assert not editor.accept(blocked)
    local = editor.search("atelier_local")[0]
    assert local["count_exact"] == "9223372036854775807"


def test_usage_ranking_threshold_expiry_limit_and_polarity(tmp_path):
    editor = PromptEditorDictionary(tmp_path)
    publish(editor, [("ranking.json", "tags", [
        {"tag": "atelierx_a", "count": 8}, {"tag": "atelierx_b", "count": 3}
    ])])
    def names(negative=False):
        return [r["name"] for r in editor.search("atelierx", limit=1, negative=negative)]
    assert names() == ["atelierx_a"]
    for _ in range(2):
        assert editor.accept("atelierx_b")
    assert names() == ["atelierx_a"]
    assert editor.accept("atelierx_b")
    assert names() == ["atelierx_b"] and names(True) == ["atelierx_a"]
    assert editor.search("atelierx", limit=1)[0]["count"] == 3
    assert not editor.accept("missing-from-every-dictionary")
    restarted = PromptEditorDictionary(tmp_path)
    assert restarted.search("atelierx", limit=1)[0]["name"] == "atelierx_b"
    with closing(sqlite3.connect(editor.root / "usage.sqlite")) as db, db:
        db.execute("UPDATE usage SET day=?", ((date.today() - timedelta(days=30)).isoformat(),))
    assert names() == ["atelierx_a"]

    publish(editor, [("many.json", "tags", [
        {"tag": f"atelierx_{i:02}", "count": 10} for i in range(11)
    ] + [{"tag": "atelierx_base", "count": 35}])])
    for i in range(11):
        for _ in range(3):
            editor.accept(f"atelierx_{i:02}")
    ranking = [r["name"] for r in editor.search("atelierx", limit=30)]
    assert ranking.index("atelierx_base") == 10
