"""Legacy local creative documents are converted while both data stores are stopped."""
from __future__ import annotations

from contextlib import closing
import json
import shutil
import sqlite3

import pytest

from anima_webui import catalog, data_pair
from anima_webui.catalog_natural_text import CatalogNaturalTextStore
from anima_webui.creative import DATABASE, CreativeStore
from anima_webui.creative_pools import PoolDocuments
from test_server import _write_fake_tools
from tests.test_data_pair import _files, _old, _switch
from tests.test_pair_reconciliation import _both, _pointer


@pytest.mark.parametrize("name", ["custom_prompts", "catalog_natural_text", "krea_motifs", "favorite_extensions"])
def test_newer_legacy_creative_document_is_rejected_before_publication(tmp_path, name):
    _old(tmp_path)
    (tmp_path / f"{name}.json").write_text('{"version":999,"items":[]}', encoding="utf8")
    before = _files(tmp_path)
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert not _pointer(tmp_path).exists()
    assert _files(tmp_path) == before


def _legacy_documents(root):
    raw = {
        "custom_prompts": {"version": 5, "groups": {}, "items": [
            {"id": "custom:lake", "section": "expression", "title": "湖面", "prompt": "quiet lake", "groupIds": []}]},
        "catalog_natural_text": {"version": 1, "items": {"clothing:missing": "Blue paint."}},
        "krea_motifs": {"version": 1,
                        "groups": [{"id": "user_group", "name": "河岸"}],
                        "items": [{"id": "user_entry", "title": "旧作", "text": "An original landscape.",
                                   "group_ids": ["user_group"], "favorite": True}]},
        "favorite_extensions": {"version": 1, "expression": {
            "groups": [{"id": "f", "name": "自然"}],
            "items": [{"id": "custom:lake", "groupIds": ["f"], "nickname": "青色"}]}},
    }
    for name, document in raw.items():
        (root / f"{name}.json").write_text(json.dumps(document, ensure_ascii=False), encoding="utf8")


def _contents(active):
    with closing(sqlite3.connect((active / DATABASE).as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        return {name: json.loads(body) for name, body in db.execute("SELECT name,content FROM pool_documents")}


def test_legacy_sources_are_read_once_offline_before_the_only_switch(tmp_path, monkeypatch):
    _both(tmp_path)
    _legacy_documents(tmp_path)
    before = _files(tmp_path)

    def no_discovery(*args, **kwargs):
        pytest.fail("转换时不能自动寻找插件来源")

    monkeypatch.setattr(catalog, "discover_tools", no_discovery)
    active = _switch(tmp_path)
    saved = _contents(active)
    assert set(saved) == {"custom", "adaptations", "favorites", "krea_motifs"}
    assert [(row["id"], row["prompt"]) for row in saved["custom"]["items"]] == [("custom:lake", "quiet lake")]
    assert saved["adaptations"]["items"] == {"clothing:missing": "Blue paint."}
    assert saved["favorites"]["expression"]["items"][0]["groupIds"] == ["f"]
    assert saved["favorites"]["expression"]["items"][0]["nickname"] == "青色"
    personal = [row for row in saved["krea_motifs"]["library"]["items"] if row["id"] == "user_entry"]
    assert len(personal) == 1 and personal[0]["favorite"] and personal[0]["group_ids"] == ["user_group"]
    assert _switch(tmp_path) == active and _contents(active) == saved
    assert _files(tmp_path) == before
    # A second generation of the same data must keep the existing SQL revisions.
    restored = tmp_path / "independent-copy"
    shutil.copytree(active, restored, ignore=shutil.ignore_patterns(".atelier.lock"))
    (restored / "custom_prompts.json").write_text('{"version":999}', encoding="utf8")
    assert _contents(_switch(restored)) == saved


def test_untrusted_plugin_journal_is_retained_but_never_applied(tmp_path):
    _both(tmp_path)
    _legacy_documents(tmp_path)
    journal = tmp_path / "favorites-lifecycle-anima.json"
    journal.write_bytes(b'{"version":1,"environment":null,"pending":true}')
    before = _files(tmp_path)
    active = _switch(tmp_path)
    saved = _contents(active)
    assert saved["favorites"]["expression"]["items"] == []
    assert (active / journal.name).read_bytes() == before[journal.relative_to(tmp_path)]
    assert (active / "favorite_extensions.json").read_bytes() == (tmp_path / "favorite_extensions.json").read_bytes()
    record = json.loads((active.parent / "verification.json").read_bytes())
    assert record["local_sources"]["plugin_journal"] == "isolated"
    assert record["local_sources"]["deferred_expression"] is True
    assert _files(tmp_path) == before


def test_incomplete_sql_pool_never_reseeds_itself_from_an_older_file(tmp_path):
    _both(tmp_path)
    _legacy_documents(tmp_path)
    with closing(sqlite3.connect(tmp_path / DATABASE)) as db, db:
        db.execute("CREATE TABLE pool_schema(version INTEGER, documents TEXT)")
        db.execute("INSERT INTO pool_schema VALUES (1, '[\"custom\"]')")
    before = _files(tmp_path)
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert not _pointer(tmp_path).exists()
    assert _files(tmp_path) == before


def test_an_offline_import_keeps_a_personalized_native_entry_on_first_recognition(tmp_path):
    library = tmp_path / "library"
    _both(library)
    name = "catalog_natural_text.json"
    (library / name).write_text('{"version":1,"items":{"clothing:coat":"A rain coat."}}', encoding="utf8")
    original = _write_fake_tools(tmp_path / "original")
    replacement = _write_fake_tools(tmp_path / "another")
    active = _switch(library)
    identity = json.loads(_pointer(library).read_bytes())["library_id"]

    def open_catalog(tools):
        creative = CreativeStore(active, library_id=identity)
        try:
            entries = catalog.PromptCatalog(active, tools, builtin_pools=False, character_tagger_paths=())
            documents = PoolDocuments(creative, entries)
            store = CatalogNaturalTextStore(active / name, entries, documents=documents)
            store.ensure_writable()
            return entries.selected_records("clothing", {"mode": "all"})
        finally:
            creative.close_unstarted()

    old, = open_catalog(original)
    assert old["natural_text"] == "A rain coat."
    items = open_catalog(replacement)
    assert len(items) == 2
    kept, = [item for item in items if item.get("retained")]
    new, = [item for item in items if not item.get("retained")]
    assert kept["source_id"] == old["source_id"] and kept["natural_text"] == "A rain coat."
    assert new["source_id"] != old["source_id"] and not new.get("natural_text")
    again, = open_catalog(original)
    assert again["id"] == old["id"] and again["natural_text"] == old["natural_text"]
