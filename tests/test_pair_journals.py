"""Only a disposable snapshot may be opened for WAL recovery."""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing

import pytest

from anima_webui import data_pair, single_drafts
from anima_webui.creative import DATABASE
from test_single_drafts import draft
from tests.test_data_pair import _files, _old, _switch
from tests.test_pair_reconciliation import _both, _pointer


def _save(db, name, revision, label):
    text = f"{label} 湖 {revision}"
    if name == DATABASE:
        single_drafts._save_head(db, "anima", {
            "revision": revision, "operation": f"edit:{revision}", "draft": draft(text), "clocks": {}})
    else:
        db.execute("UPDATE images SET positive_prompt=? WHERE id=1", (text,))
    db.commit()


def _snapshot(root, name, *, label="A", mode="normal"):
    # Hold the sole connection open, idle between commits. Its last close
    # checkpoints only the original. No thread can write during the copy.
    source, copy = root / f"{label}-live", root / label
    (_both if name == DATABASE else _old)(source)
    with closing(sqlite3.connect(source / name)) as db:
        if name == DATABASE:
            single_drafts._initialize(db)
        _save(db, name, 1, label)
        if mode == "delete":
            return source
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("PRAGMA wal_autocheckpoint=0")
        _save(db, name, 2, label)
        first = (source / (name + "-wal")).read_bytes()
        earlier = (source / (name + "-shm")).read_bytes()
        _save(db, name, 3, label)
        if mode == "truncate":
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        shutil.copytree(source, copy)
    index, wal = copy / (name + "-shm"), copy / (name + "-wal")
    if mode == "missing":
        index.unlink()
    elif mode == "lagging":
        index.write_bytes(earlier)
    elif mode in ("cut", "empty"):
        assert wal.read_bytes().startswith(first) and wal.stat().st_size > len(first)
        wal.write_bytes(first if mode == "cut" else b"")
    return copy


def _refused(root):
    before = _files(root)
    with pytest.raises(data_pair.PairError):
        _switch(root)
    assert not _pointer(root).exists()
    assert _files(root) == before


@pytest.mark.parametrize("name", [DATABASE, data_pair.HISTORY])
@pytest.mark.parametrize("mode", ["missing", "lagging", "truncate"])
def test_optional_index_or_valid_earlier_prefix_does_not_lose_later_commits(tmp_path, name, mode):
    root = _snapshot(tmp_path, name, mode=mode)
    before = _files(root)
    active = _switch(root)
    with closing(sqlite3.connect(active / name)) as db:
        if name == DATABASE:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM single_drafts").fetchone()
            assert row["revision"] == 3
            text = single_drafts._decode(row)["draft"]["settings"]["single"]["positive_prompt"]
        else:
            text = db.execute("SELECT positive_prompt FROM images WHERE id=1").fetchone()[0]
        assert text == "A 湖 3"
    assert _files(root) == before


@pytest.mark.parametrize("name", [DATABASE, data_pair.HISTORY])
@pytest.mark.parametrize("mode", ["cut", "empty", "swap", "delete"])
def test_lost_whole_commits_and_mixed_wal_generations_block_activation(tmp_path, name, mode):
    root = _snapshot(tmp_path, name, mode=mode)
    if mode in ("swap", "delete"):
        other = _snapshot(tmp_path, name, label="B")
        for ext in (["-wal"] if mode == "swap" else ["-wal", "-shm"]):
            shutil.copyfile(other / (name + ext), root / (name + ext))
    _refused(root)


@pytest.mark.parametrize("defect", ["copies", "page-count", "frame-checksum"])
def test_matching_salt_is_insufficient_when_a_recorded_commit_disagrees(tmp_path, defect):
    root = _snapshot(tmp_path, DATABASE)
    index = root / (DATABASE + "-shm")
    header = bytearray(index.read_bytes())
    assert header[:48] == header[48:96]
    # Keep the salt and exact same number of frames. SQLite would discard
    # this contrary evidence on first open and recreate a clean index.
    offset = 20 if defect == "page-count" else 24
    header[offset] ^= 1
    if defect != "copies":
        header[offset + 48] ^= 1
    index.write_bytes(header)
    _refused(root)


@pytest.mark.parametrize("name", [DATABASE, data_pair.HISTORY])
def test_log_cannot_conceal_a_base_database_from_a_different_library(tmp_path, name):
    source, other, root = (tmp_path / key for key in ("source", "other", "copy"))
    for owner in (source, other):
        _both(owner)
    table, field = ("library", "database_id") if name == DATABASE else ("atelier_library", "id")
    with closing(sqlite3.connect(source / name)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        original, = db.execute(f"SELECT {field} FROM {table}").fetchone()
        for value in ("f" * 32, original):
            db.execute(f"UPDATE {table} SET {field}=?", (value,))
            db.commit()
        shutil.copytree(source, root)
    with closing(sqlite3.connect(other / name)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    shutil.copyfile(other / name, root / name)
    _refused(root)
