"""Frozen jobs, active drafts and offline artwork all have different owners."""
from __future__ import annotations

from contextlib import closing
from dataclasses import astuple, replace
import hashlib
import json
import os
import sqlite3

import pytest

from anima_webui import batch_inputs, data_pair, preview_files, single_drafts
from anima_webui.artwork_originals import original_receipt
from anima_webui.batch_attempts import Attempt
from anima_webui.batch_requests import _checksum
from anima_webui.creative import DATABASE
from anima_webui.history import HistoryStore
from test_prompt_image_cache_api import source_image
from test_single_drafts import draft
from tests.test_data_pair import _files, _switch
from tests.test_pair_reconciliation import _both, _long_root, _pointer


def _waiting(root, *, external=False):
    _both(root)
    settings = draft("  lake  ", image="a" * 64)["settings"]
    settings["count"] = 1
    entry = dict(settings=settings, seeds={"sample_seed": 0}, regeneration=None,
                 binding_snapshot=None, cast_sources=None, candidates={}, resource_resolution=None, rules=None)
    if external:
        entry["candidates"] = {"section": ["云" * 1024] * 96}
    encoded, refs = batch_inputs.encode(entry, {})
    with closing(sqlite3.connect(root / data_pair.HISTORY)) as db, db:
        db.execute("""INSERT INTO batches(id,total,status,settings_json,created_at,updated_at,request_key)
            VALUES('pending',1,'queued',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,'request')""",
                   (json.dumps(settings),))
        if external:
            db.execute("""CREATE TABLE IF NOT EXISTS batch_sources(
                batch_id TEXT PRIMARY KEY REFERENCES batch_requests(batch_id) ON DELETE CASCADE,
                body TEXT NOT NULL)""")
            fields = json.loads(encoded)
            body = json.dumps([fields.pop("candidates"), fields.pop("cast_sources")],
                              ensure_ascii=False, separators=(",", ":"))
            assert len(body.encode()) > 256 * 1024
            fields["source_digest"] = _checksum(body)
            encoded = json.dumps(fields)
        db.execute("""INSERT INTO batch_requests(request_id,content_digest,origin,batch_id,queue_id,
                        environment_id,input_version,input_json,input_digest,asset_refs_json,refs_digest)
            VALUES('request',?,'editor','pending','queue','environment',?,?,?,?,?)""",
                   ("e" * 64, 3 if external else 2, encoded, _checksum(encoded), refs, _checksum(refs)))
        db.execute("INSERT INTO batch_progress(batch_id) VALUES ('pending')")
        if external:
            db.execute("INSERT INTO batch_sources VALUES('pending',?)", (body,))
    with closing(sqlite3.connect(root / DATABASE)) as db, db:
        single_drafts._initialize(db)
        single_drafts._save_head(db, "anima", {
            "revision": 1, "operation": "newer:1", "draft": draft("red lake", image="b" * 64), "clocks": {}})


def _facts(active):
    report = json.loads((active.parent / "verification.json").read_bytes())
    return report["references"]


@pytest.mark.parametrize("external", [False, True])
def test_a_queue_and_draft_may_reference_different_unavailable_originals_without_rewriting_them(tmp_path, external):
    _waiting(tmp_path, external=external)
    before = _files(tmp_path)
    active = _switch(tmp_path)
    facts = _facts(active)
    assert facts["queued_or_unresolved"] == 1
    assert facts["missing_assets"] == 2 and facts["drafts"] == 1
    with closing(sqlite3.connect(active / data_pair.HISTORY)) as db:
        assert json.loads(db.execute("SELECT asset_refs_json FROM batch_requests").fetchone()[0]) == [["input", "a" * 64]]
    with closing(sqlite3.connect(active / DATABASE)) as db:
        assert db.execute("SELECT asset_id FROM asset_references WHERE owner_kind='draft'").fetchone()[0] == "b" * 64
    assert _files(tmp_path) == before


@pytest.mark.parametrize("defect", ["draft", "queue", "digest", "unknown", "source", "lost", "cursor"])
def test_logical_reference_breaks_block_upgrade_even_if_sqlite_integrity_checks_pass(tmp_path, defect):
    _waiting(tmp_path, external=defect in {"source", "lost"})
    with closing(sqlite3.connect(tmp_path / (DATABASE if defect == "draft" else data_pair.HISTORY))) as db, db:
        if defect == "draft":
            db.execute("DELETE FROM asset_references WHERE owner_kind='draft'")
        elif defect == "queue":
            db.execute("UPDATE batch_requests SET asset_refs_json='[]',refs_digest=?", (_checksum("[]"),))
        elif defect == "digest":
            db.execute("UPDATE batch_requests SET input_digest='lost'")
        elif defect == "unknown":
            db.execute("UPDATE batch_requests SET input_version=999")
        elif defect == "source":
            db.execute("UPDATE batch_sources SET body='[{},{}]'")
        elif defect == "lost":
            db.execute("DELETE FROM batch_sources")
        else:
            db.execute("DELETE FROM batch_progress")
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    before = _files(tmp_path)
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert not _pointer(tmp_path).exists() and _files(tmp_path) == before


@pytest.mark.parametrize("defect", [None, "unknown", "missing-output"])
def test_release_requires_a_receipt_per_sequence_even_after_deleting_the_work(tmp_path, defect):
    _waiting(tmp_path, external=True)
    with closing(sqlite3.connect(tmp_path / data_pair.HISTORY)) as db, db:
        db.execute("DELETE FROM batch_sources")
        db.execute("UPDATE batches SET status='completed',completed=1")
        cursor = json.dumps(["pending", 1, None])
        db.execute("UPDATE batch_progress SET sequence=1,state_json=?,state_digest=?", (cursor, _checksum(cursor)))
        inputs, = db.execute("SELECT input_digest FROM batch_requests").fetchone()
        for status in (["unknown", "completed"] if defect == "unknown" else ["completed"]):
            attempt = Attempt.prepare(batch_id="pending", sequence=1, environment_id="environment",
                                      input_digest=inputs, sample_seed=0, prompt_seed=0, prefix="test", payload={},
                                      details={}, use_history_positive=False, resources=[])
            db.execute("""INSERT INTO batch_attempts(
                attempt_id,batch_id,sequence,environment_id,input_digest,sample_seed,prompt_seed,
                evidence_json,evidence_digest,status) VALUES(
                :attempt_id,:batch_id,:sequence,:environment_id,:input_digest,:sample_seed,:prompt_seed,
                :evidence_json,:evidence_digest,:status)""", {**vars(attempt), "status": status})
        if defect != "missing-output":
            db.execute("INSERT INTO attempt_outputs VALUES(?,'output',0,?,NULL,?)",
                       (attempt.attempt_id, "c" * 64, "a" * 32))
    before = _files(tmp_path)
    if defect:
        with pytest.raises(data_pair.PairError, match="尚需保留"):
            _switch(tmp_path)
        assert not _pointer(tmp_path).exists()
    else:
        active = _switch(tmp_path)
        assert _facts(active)["released_sources"] == 1
        assert _switch(tmp_path, "legacy") == tmp_path and _switch(tmp_path) == active
    assert _files(tmp_path) == before


def _preview(root):
    _both(root)
    store = HistoryStore(root / data_pair.HISTORY, recover=False)
    body = source_image("blue")
    image = {"filename": "lake.png", "type": "output"}
    settings = {"model_profile": "anima", "workbench": "single"}
    original = original_receipt(image, "source", len(body), hashlib.sha256(body).hexdigest())
    try:
        with store.connection as db:
            store._insert_batch("batch", 1, settings)
            image_id = store._insert_image(batch_id="batch", sequence=1, prompt_id="lake", image=image,
                                           sample_seed=0, prompt_seed=0, settings=settings,
                                           positive_prompt="lake", negative_prompt="", original=original)
        record = store._get_image(image_id)
        file, payload = preview_files.encode(record, body, "e" * 32)
        preview_files.publish(root / "artwork-previews", file, payload)
        with store.connection as db:
            db.execute("INSERT INTO artwork_preview_files VALUES(?,?,?,?,?,?,?)", astuple(file))
            db.execute("UPDATE artwork_previews SET status='ready'")
        return file
    finally:
        store.close_unstarted()


def test_preview_is_verified_against_its_original_work_and_preserved_for_rollback(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("preview")
    file = _preview(tmp_path)
    active = _switch(tmp_path)
    assert _facts(active)["verified_previews"] == 1
    assert preview_files.read(active / "artwork-previews", file) == preview_files.read(tmp_path / "artwork-previews", file)
    with closing(sqlite3.connect(active / DATABASE)) as db:
        assert db.execute("SELECT 1 FROM asset_references WHERE owner_kind='rollback' AND asset_id=?",
                          (file.asset_id,)).fetchone()


@pytest.mark.parametrize("target", ["current", "legacy"])
def test_inactive_previews_cannot_be_replaced_before_reentering_either_program(tmp_path, target):
    file = _preview(tmp_path)
    current = _switch(tmp_path)
    if target == "current":
        assert _switch(tmp_path, "legacy") == tmp_path
    directory = current if target == "current" else tmp_path
    path = file.path(directory / "artwork-previews")
    original = path.read_bytes()
    path.write_bytes(bytes(len(original)))
    before = _pointer(tmp_path).read_bytes()
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path, target)
    assert _pointer(tmp_path).read_bytes() == before
    assert path.read_bytes() == bytes(len(original))
    path.write_bytes(original)
    assert _switch(tmp_path, target) == directory


@pytest.mark.parametrize("inactive", [True, False])
@pytest.mark.parametrize("kind", ["draft", "progress"])
def test_reselecting_current_checks_references_after_the_first_conversion(tmp_path, inactive, kind):
    _waiting(tmp_path)
    active = _switch(tmp_path)
    if inactive:
        _switch(tmp_path, "legacy")
    before = _pointer(tmp_path).read_bytes()
    database = active / (DATABASE if kind == "draft" else data_pair.HISTORY)
    with closing(sqlite3.connect(database)) as db, db:
        sql = "DELETE FROM asset_references WHERE owner_kind='draft'" if kind == "draft" else "DELETE FROM batch_progress"
        assert db.execute(sql).rowcount == 1
    damaged = database.read_bytes()
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert _pointer(tmp_path).read_bytes() == before and database.read_bytes() == damaged


@pytest.mark.parametrize("defect", ["identity", "file", "registration"])
def test_changed_preview_cannot_be_certified_by_the_copy_itself(tmp_path_factory, defect):
    tmp_path = tmp_path_factory.mktemp("preview")
    file = _preview(tmp_path)
    if defect == "file":
        file.path(tmp_path / "artwork-previews").write_bytes(b"other content")
    else:
        with closing(sqlite3.connect(tmp_path / data_pair.HISTORY)) as db, db:
            if defect == "identity":
                db.execute("UPDATE images SET filename='some_other_file.png'")
            else:
                db.execute("DELETE FROM artwork_preview_files")
    before = _files(tmp_path)
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert not _pointer(tmp_path).exists() and _files(tmp_path) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows native path boundary")
def test_long_preview_copies_and_reopens_without_changing_the_database_address(tmp_path_factory):
    root = _long_root(tmp_path_factory, 136)
    file = _preview(root)
    previous = preview_files.read(root / "artwork-previews", file)
    active = _switch(root)
    assert len(str(active / "artwork-previews" / f"{file.asset_id}.webp")) > 260
    assert not str(active).startswith("\\\\?\\")
    assert preview_files.read(active / "artwork-previews", file) == previous
    fresh = replace(file, token="d" * 32 + "." + "c" * 32)
    preview_files.publish(active / "artwork-previews", fresh, previous)
    assert preview_files.read(active / "artwork-previews", fresh) == previous
    assert _switch(root, "legacy") == root
    assert _switch(root) == active
    assert preview_files.read(active / "artwork-previews", file) == previous
