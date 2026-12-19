"""Both databases and all retained files must agree before a copy can become active."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from anima_webui import data_pair
from anima_webui.creative import CreativeStore, DATABASE
from anima_webui.history import HistoryStore
from tests.test_data_pair import _files, _old, _switch


def _both(root):
    root.mkdir(exist_ok=True)
    history = HistoryStore(root / data_pair.HISTORY, recover=False)
    try:
        history.ensure_writable()
        creative = CreativeStore(root, library_id=history.library_id)
        try:
            creative.ensure_writable()

            def seed(db):
                db.execute("CREATE TABLE local_notes(id INTEGER PRIMARY KEY, body, optional, extra)")
                db.execute("INSERT INTO local_notes VALUES (0,'',NULL,x'0041')")

            creative.initialize(seed)
        finally:
            creative.close_unstarted()
    finally:
        history.close_unstarted()


def _wal(root):
    code = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
db.execute("PRAGMA wal_autocheckpoint=0")
db.execute("INSERT INTO local_notes VALUES (1,'只在创作库日志',0,x'00')")
db.commit()
os._exit(0)
"""
    subprocess.run([sys.executable, "-B", "-c", code, str(root / DATABASE)], check=True, timeout=20)
    assert (root / (DATABASE + "-wal")).stat().st_size > 32


def _backup_files(slot):
    source = slot / "source"
    return {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}


def _pointer(root):
    return root / data_pair.PAIRS / "pair.json"


def test_creative_wal_is_settled_only_on_the_copy_and_survives_rollback(tmp_path):
    _both(tmp_path)
    _wal(tmp_path)
    before = _files(tmp_path)
    active = _switch(tmp_path)
    assert _files(tmp_path) == before == _backup_files(active.parent)
    with closing(sqlite3.connect(active / DATABASE)) as db:
        assert db.execute("SELECT * FROM local_notes ORDER BY id").fetchall() == [
            (0, "", None, b"\x00A"), (1, "只在创作库日志", 0, b"\0")]
    assert not (active / (DATABASE + "-wal")).exists()
    assert _switch(tmp_path, "legacy") == tmp_path.resolve()
    assert _files(tmp_path) == before
    assert _switch(tmp_path) == active
    assert _files(tmp_path) == before


@pytest.mark.parametrize("defect", ["partial", "newer", "missing"])
def test_unreadable_creative_sidecar_never_publishes_a_replacement(tmp_path, defect):
    _both(tmp_path)
    _wal(tmp_path)
    wal = tmp_path / (DATABASE + "-wal")
    if defect == "partial":
        wal.write_bytes(wal.read_bytes()[:-1])
    elif defect == "newer":
        db = tmp_path / DATABASE
        header = bytearray(db.read_bytes())
        header[60:64] = (999).to_bytes(4, "big")
        db.write_bytes(header)
    else:
        (tmp_path / DATABASE).unlink()
    before = _files(tmp_path)
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert not _pointer(tmp_path).exists()
    assert _files(tmp_path) == before


@pytest.mark.parametrize("mutation", [
    "UPDATE local_notes SET body=0", "UPDATE local_notes SET optional=''", "DELETE FROM local_notes",
])
def test_creative_conversion_cannot_silently_lose_or_coerce_an_existing_value(tmp_path, monkeypatch, mutation):
    _both(tmp_path)
    before = _files(tmp_path)
    close = CreativeStore.close_unstarted

    def damaged(store):
        if store.path.parent.name == "current" and store.available:
            store.initialize(lambda db: db.execute(mutation))
        close(store)

    monkeypatch.setattr(CreativeStore, "close_unstarted", damaged)
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert not _pointer(tmp_path).exists()
    assert _files(tmp_path) == before


@pytest.mark.parametrize("target", ["history", "creative", "cover", "settings"])
def test_interrupted_publication_rechecks_all_converted_data_before_activation(tmp_path, monkeypatch, target):
    _old(tmp_path)
    before = _files(tmp_path)
    write = data_pair._write

    def cut_power(path, record):
        if path.name == "activated":
            raise OSError("模拟指针落盘后停电")
        write(path, record)

    with monkeypatch.context() as patch:
        patch.setattr(data_pair, "_write", cut_power)
        with pytest.raises(data_pair.PairError):
            _switch(tmp_path)
    pointer = _pointer(tmp_path)
    original_pointer = pointer.read_bytes()
    slot = pointer.parent / json.loads(original_pointer)["slot"]
    candidate = slot / "current"
    if target == "history":
        with closing(sqlite3.connect(candidate / data_pair.HISTORY)) as db, db:
            db.execute("UPDATE images SET sample_seed=555 WHERE id=1")
    elif target == "creative":
        with closing(sqlite3.connect(candidate / DATABASE)) as db, db:
            db.execute("INSERT INTO assets VALUES('input','other','wrong','wrong','unknown')")
    elif target == "cover":
        (candidate / "style-preset-covers/old.png").write_bytes(b"other")
    else:
        (candidate / "ai/config.json").unlink()
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert not (slot / "activated").exists()
    assert pointer.read_bytes() == original_pointer
    assert _files(tmp_path) == before == _backup_files(slot)


def _long_root(tmp_path_factory, length):
    base = tmp_path_factory.mktemp("long")
    assert 0 < length - len(str(base)) < 240
    path = base / ("d" * (length - len(str(base)) - 1))
    path.mkdir()
    return path


@pytest.mark.skipif(os.name != "nt", reason="Windows native path boundary")
def test_long_database_path_explains_the_limit_and_does_not_publish_an_unusable_copy(tmp_path_factory):
    root = _long_root(tmp_path_factory, 190)
    _old(root)
    before = _files(root)
    with pytest.raises(data_pair.PairError, match="路径过长.*较短"):
        _switch(root)
    assert _files(root) == before and not _pointer(root).exists()
    assert _switch(root, "legacy") == root


def test_repeating_conversion_keeps_both_generations_of_cache_ownership(tmp_path_factory):
    old = tmp_path_factory.mktemp("first")
    _both(old)

    def register(directory, owner):
        with closing(sqlite3.connect(directory / data_pair.HISTORY)) as db, db:
            db.execute("""CREATE TABLE prompt_image_cache_state(
                id INTEGER PRIMARY KEY CHECK(id=1), owner TEXT NOT NULL, local_root TEXT NOT NULL)""")
            db.execute("INSERT INTO prompt_image_cache_state VALUES(1,?,?)", (owner, str(directory)))

    register(old, "first")
    first = _switch(old)
    register(first, "next")
    clone = tmp_path_factory.mktemp("next")
    shutil.copytree(first, clone, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".atelier.lock"))
    before = _files(clone)
    second = _switch(clone)
    with closing(sqlite3.connect(second / data_pair.HISTORY)) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                 if row[0].startswith("before_pair_prompt_image_cache_state")}
        assert len(names) == 2
        assert {db.execute(f'SELECT owner FROM "{name}"').fetchone()[0] for name in names} == {"first", "next"}
    assert _switch(clone, "legacy") == clone and _switch(clone) == second
    assert _files(clone) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows native path boundary")
def test_long_consumer_file_must_open_without_the_private_copy_prefix(tmp_path_factory):
    root = _long_root(tmp_path_factory, 136)
    _old(root)
    relative = "plugin/" + "asset" * 18 + ".txt"
    item = root / relative
    item.parent.mkdir()
    item.write_bytes(b"local record")
    before = _files(root)
    probe = _long_root(tmp_path_factory, len(str(root / data_pair.PAIRS / ("a" * 32) / "current"))) / relative
    extended = data_pair.native_file_path(probe)
    extended.parent.mkdir(parents=True)
    extended.write_bytes(b"probe")
    try:
        probe.stat()
    except OSError:
        with pytest.raises(data_pair.PairError, match="路径过长.*较短"):
            _switch(root)
        assert not _pointer(root).exists()
    else:
        active = _switch(root)
        assert len(str(active / relative)) >= 260
        assert (active / relative).read_bytes() == b"local record"
    assert _switch(root, "legacy") == root and _files(root) == before


@pytest.mark.parametrize("target", ["current", "legacy"])
@pytest.mark.parametrize("defect", ["missing", "broken", "replaced"])
def test_old_side_cannot_claim_a_missing_or_substituted_library_after_rollback(tmp_path_factory, target, defect):
    root = tmp_path_factory.mktemp("pair")
    _both(root)
    active = _switch(root)
    assert _switch(root, "legacy") == root
    if defect == "missing":
        (root / DATABASE).unlink()
        (root / data_pair.CREATIVE_MARKER).unlink()
    elif defect == "broken":
        (root / DATABASE).write_bytes(b"retain this content")
    else:
        alternate = tmp_path_factory.mktemp("other")
        _both(alternate)
        for name in (DATABASE, data_pair.CREATIVE_MARKER, data_pair.HISTORY, data_pair.MARKER):
            shutil.copyfile(alternate / name, root / name)
    before = _files(root)
    pointer = _pointer(root).read_bytes()
    retained = (active / DATABASE).read_bytes()
    with pytest.raises(data_pair.PairError):
        _switch(root, target)
    assert _pointer(root).read_bytes() == pointer and _files(root) == before
    assert (active / DATABASE).read_bytes() == retained


def test_each_handover_preserves_legitimate_new_files_and_detects_an_idle_change(tmp_path):
    _both(tmp_path)
    current = _switch(tmp_path)
    new_file = current / "saved-notes.txt"
    old_file = tmp_path / "saved-notes.txt"
    new_file.write_text("first", encoding="utf8")
    _switch(tmp_path, "legacy")
    old_file.write_text("older", encoding="utf8")
    new_file.write_text("other", encoding="utf8")
    pointer = _pointer(tmp_path).read_bytes()
    with pytest.raises(data_pair.PairError, match="另一版本"):
        _switch(tmp_path)
    assert _pointer(tmp_path).read_bytes() == pointer
    new_file.write_text("first", encoding="utf8")
    assert _switch(tmp_path) == current
    assert old_file.read_text(encoding="utf8") == "older"
    new_file.write_text("second", encoding="utf8")
    assert _switch(tmp_path, "legacy") == tmp_path and _switch(tmp_path) == current
    assert new_file.read_text(encoding="utf8") == "second"


def test_two_existing_creative_libraries_keep_their_independent_changes(tmp_path):
    _both(tmp_path)
    active = _switch(tmp_path)
    with closing(sqlite3.connect(active / DATABASE)) as db, db:
        db.execute("UPDATE local_notes SET body='current'")
    assert _switch(tmp_path, "legacy") == tmp_path
    with closing(sqlite3.connect(tmp_path / DATABASE)) as db, db:
        db.execute("UPDATE local_notes SET body='old'")
    for target, expected in (("current", "current"), ("legacy", "old")):
        location = _switch(tmp_path, target)
        with closing(sqlite3.connect(location / DATABASE)) as db:
            assert db.execute("SELECT body FROM local_notes").fetchone() == (expected,)
