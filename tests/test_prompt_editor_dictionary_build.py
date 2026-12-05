import csv
import gzip
import json
import sqlite3
from contextlib import closing

import pytest

from anima_webui import prompt_editor
from scripts import build_prompt_editor_dictionary as builder


@pytest.fixture
def built_assets(tmp_path, monkeypatch):
    ff = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(ff)) as db, db:
        db.execute("CREATE TABLE tags(name, cn_name, category, post_count)")
        db.executemany("INSERT INTO tags VALUES (?,?,?,?)", [
            ("samus_aran", "萨姆斯", 4, 8354),
            ("naked_mole_rat", "裸鼹鼠", 0, 16),
            ("nsfw_placeholder", "分级占位符", 5, 5000),
        ])
    tc = tmp_path / "source.csv"
    with tc.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows([
            ("samus_aran", 0, 6209, "samus,samus_aran,samus,"),
            ("nightwing", 4, 50, "dick_grayson,nsfw_placeholder,placeholder_neighbor"),
            ("", 4, 1, ""),
        ])

    def fixture_source(source, cache, *, license=False):
        if license:
            return builder.ASSETS / source["license_file"]
        return ff if source["source_file"] == "tag.sqlite" else tc

    monkeypatch.setattr(builder, "fetch", fixture_source)
    output = tmp_path / "output"
    builder.build(tmp_path / "cache", output)
    return output


def test_build_keeps_source_names_counts_and_distinct_aliases(built_assets, tmp_path):
    index = tmp_path / "built.sqlite"
    index.write_bytes(gzip.decompress((built_assets / "tags.sqlite.gz").read_bytes()))
    with closing(sqlite3.connect(index)) as db:
        rows = db.execute("SELECT name,zh,category,count,aliases FROM tags WHERE anima_only=0 ORDER BY name")
        assert [(n, zh, cat, count, json.loads(aliases)) for n, zh, cat, count, aliases in rows] == [
            ("naked_mole_rat", "裸鼹鼠", 0, 16, []),
            ("nightwing", "", 4, 50, ["dick_grayson", "nsfw_placeholder", "placeholder_neighbor"]),
            ("nsfw_placeholder", "分级占位符", 5, 5000, []),
            ("samus_aran", "萨姆斯", 4, 8354, ["samus"]),
        ]
        assert db.execute("SELECT alias FROM aliases ORDER BY alias").fetchall() == [
            ("dick_grayson",), ("nsfw_placeholder",), ("placeholder_neighbor",), ("samus",),
        ]
    manifest = json.loads((built_assets / "manifest.json").read_bytes())
    assert manifest["source_union_count"] == 4


def test_local_search_returns_every_bundled_row_and_alias(built_assets, tmp_path, monkeypatch):
    monkeypatch.setattr(prompt_editor, "ASSETS", built_assets)
    editor = prompt_editor.PromptEditorDictionary(tmp_path)
    results = editor.search("placeholder")
    assert {result["name"] for result in results} == {"nightwing", "nsfw_placeholder"}
    nightwing = next(result for result in results if result["name"] == "nightwing")
    assert nightwing["alias"] == "nsfw_placeholder"
    assert editor.accept("nightwing") and editor.accept("nsfw_placeholder")
