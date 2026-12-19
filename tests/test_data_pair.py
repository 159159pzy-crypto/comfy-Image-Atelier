"""Exercise the desktop command without a real library, plugin or GPU."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from anima_webui import data_pair
from anima_webui.workbench_directory import directory_writer
from tests.test_history_migrations import _create_legacy_history


def _old(root):
    root.mkdir(exist_ok=True)
    _create_legacy_history(root / "history.sqlite3")
    with closing(sqlite3.connect(root / "history.sqlite3")) as db, db:
        db.execute("UPDATE images SET sample_seed=0, positive_prompt='蓝色山谷', negative_prompt='' WHERE id=1")
        db.execute("UPDATE batches SET status='running' WHERE id='legacy'")
    for name in ("style-preset-covers/old.png", "input-images/ref.webp", "prompt-images/ref.jpg",
                 "artwork-previews/1.png", "ai/config.json", "favorites-lifecycle-anima.json"):
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'{"version":1}' if path.suffix == ".json" else b"asset")
    return _files(root)


def _files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ".atelier-pairs" not in p.parts and p.name != ".atelier.lock"}


def _select(root, target="current", *, ok=True):
    result = subprocess.run(
        [sys.executable, "-B", "-m", "anima_webui", "--data-dir", str(root), "--select-data", target],
        env={**os.environ, "PYTHONUTF8": "1"}, capture_output=True, text=True, encoding="utf8", timeout=25,
    )
    if not ok:
        assert result.returncode != 0
        return result.stderr
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_legacy_converts_once_and_only_the_matching_pair_is_writable(tmp_path):
    before = _old(tmp_path)
    result = _select(tmp_path)
    active = Path(result["active_data_dir"])
    assert result["active"] == "current" and active != tmp_path and active.is_relative_to(tmp_path)
    assert _files(tmp_path) == before
    backup = active.parent / "source"
    assert {p.relative_to(backup): p.read_bytes() for p in backup.rglob("*") if p.is_file()} == before
    assert (active / "input-images/ref.webp").read_bytes() == b"asset"
    with closing(sqlite3.connect(active / "history.sqlite3")) as db, db:
        assert db.execute("SELECT count(*) FROM images").fetchone()[0] == 2
        assert db.execute("SELECT positive_prompt,negative_prompt,sample_seed,prompt_seed FROM images WHERE id=1"
                          ).fetchone() == ("蓝色山谷", "", 0, 8)
        assert db.execute("SELECT image_id FROM history_search_documents WHERE instr(search_text,'山谷')"
                          ).fetchall() == [(1,)]
        assert db.execute("SELECT status FROM batches WHERE id='legacy'").fetchone() == ("running",)
        db.execute("UPDATE images SET positive_prompt='新版增量' WHERE id=2")
    assert _select(tmp_path, "legacy")["active_data_dir"] == str(tmp_path.resolve())
    assert _files(tmp_path) == before
    with closing(sqlite3.connect(tmp_path / "history.sqlite3")) as db, db:
        assert db.execute("SELECT positive_prompt FROM images WHERE id=2").fetchone() == ("",)
        db.execute("UPDATE images SET positive_prompt='旧版增量' WHERE id=2")
    assert _select(tmp_path)["active_data_dir"] == str(active)
    with closing(sqlite3.connect(active / "history.sqlite3")) as db:
        assert db.execute("SELECT positive_prompt FROM images WHERE id=2").fetchone() == ("新版增量",)
    assert _select(tmp_path, "legacy")["active"] == "legacy"
    with closing(sqlite3.connect(tmp_path / "history.sqlite3")) as db:
        assert db.execute("SELECT positive_prompt FROM images WHERE id=2").fetchone() == ("旧版增量",)
    assert "子目录" in _select(active, ok=False)


@pytest.mark.parametrize("field", ["user_version", "journal", "links", "missing", "conflict"])
def test_unknown_or_unverifiable_sources_are_never_activated(tmp_path, field):
    root = tmp_path / "legacy"
    _old(root)
    path = root / "history.sqlite3"
    if field == "user_version":
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA user_version=333")
    elif field == "journal":
        path.with_name(path.name + "-journal").write_bytes(b"unknown evidence")
    elif field == "links":
        os.link(root / "input-images/ref.webp", tmp_path / "outside")
    elif field == "missing":
        path.unlink()
    else:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE images SET batch_id='orphan'")
    before = _files(root)
    assert "资料" in _select(root, ok=False)
    assert before == _files(root)
    assert not (root / ".atelier-pairs/pair.json").exists()


def test_uncooperative_legacy_process_can_block_the_copy_and_reactivation(tmp_path):
    _old(tmp_path)
    for first in (True, False):
        if not first:
            _select(tmp_path)
            _select(tmp_path, "legacy")
        code = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE images SET sample_seed=sample_seed+1')
print('owned', flush=True)
sys.stdin.readline()
db.rollback()
"""
        with subprocess.Popen([sys.executable, "-B", "-c", code, str(tmp_path / "history.sqlite3")],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as old:
            try:
                assert old.stdout.readline().strip() == "owned"
                assert "停写" in _select(tmp_path, ok=False)
                marker = tmp_path / ".atelier-pairs/pair.json"
                assert not marker.exists() if first else json.loads(marker.read_bytes())["active"] == "legacy"
            finally:
                old.communicate("\n", timeout=10)


@pytest.mark.parametrize("failure", ["full", "copy", "checksum", "records", "drift", "pre", "post", "rollback"])
def test_failure_before_and_after_the_only_commit_point(tmp_path, monkeypatch, failure):
    original = _old(tmp_path)
    pointer = tmp_path / ".atelier-pairs/pair.json"
    write, copy, convert = data_pair._write, data_pair._copy, data_pair.convert_history

    def damaged_copy(source, target, files):
        if failure == "copy":
            raise OSError("模拟磁盘故障")
        copy(source, target, files)
        if failure == "checksum":
            (target / "prompt-images/ref.jpg").write_bytes(b"bad")
        if failure == "drift":
            (tmp_path / "concurrent").write_bytes(b"written while converting")

    def altered_copy(folder):
        result = convert(folder)
        if failure == "records":
            with closing(sqlite3.connect(folder / "history.sqlite3")) as db, db:
                db.execute("UPDATE images SET sample_seed=999 WHERE id=1")
        return result

    def interrupted(path, record):
        if path == pointer and failure in ("pre", "rollback"):
            raise OSError("模拟切换前中断")
        write(path, record)
        if path == pointer and failure == "post":
            raise OSError("模拟切换后中断")

    with directory_writer(tmp_path):
        if failure == "rollback":
            with data_pair.paired_directory(tmp_path) as old:
                assert old.storage.exists()
        with monkeypatch.context() as m:
            if failure == "full":
                m.setattr(data_pair.shutil, "disk_usage", lambda _: type("Disk", (), {"free": 10}))
            m.setattr(data_pair, "_copy", damaged_copy)
            m.setattr(data_pair, "_write", interrupted)
            m.setattr(data_pair, "convert_history", altered_copy)
            with pytest.raises(data_pair.PairError):
                with data_pair.paired_directory(tmp_path, "legacy" if failure == "rollback" else "current"):
                    pytest.fail("不完整的转换不应放行")
        assert pointer.exists() == (failure in ("post", "rollback"))
        if pointer.exists():
            assert json.loads(pointer.read_bytes())["active"] == "current"
        with data_pair.paired_directory(tmp_path) as pair:
            with closing(sqlite3.connect(pair.storage / "history.sqlite3")) as db:
                assert db.execute("SELECT sample_seed FROM images WHERE id=1").fetchone() == (0,)
        assert {name: (tmp_path / name).read_bytes() for name in original} == original


def test_real_uncheckpointed_wal_is_retained_and_converted_on_copy(tmp_path):
    _old(tmp_path)
    code = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
db.execute("UPDATE images SET negative_prompt='只在旁文件' WHERE id=1")
db.commit()
os._exit(0)
"""
    subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path / "history.sqlite3")], check=True)
    before = _files(tmp_path)
    assert Path("history.sqlite3-wal") in before
    with directory_writer(tmp_path), data_pair.paired_directory(tmp_path) as pair:
        with closing(sqlite3.connect(pair.storage / "history.sqlite3")) as db:
            assert db.execute("SELECT negative_prompt FROM images WHERE id=1").fetchone() == ("只在旁文件",)
        assert (pair.storage.parent / "source/history.sqlite3-wal").read_bytes() == before[Path("history.sqlite3-wal")]
    assert _files(tmp_path) == before
    assert _select(tmp_path, "legacy")["active"] == "legacy"


def test_missing_or_manipulated_pointers_cannot_start_an_empty_replacement(tmp_path):
    _old(tmp_path)
    current = Path(_select(tmp_path)["active_data_dir"])
    original = (current / "history.sqlite3").read_bytes()
    pointer = tmp_path / ".atelier-pairs/pair.json"
    record = json.loads(pointer.read_bytes())
    for changes in ({"slot": "../../sibling"}, {"format": 100}, {"library_id": "a" * 32}, {}):
        if changes:
            pointer.write_text(json.dumps({**record, **changes}), encoding="utf8")
        else:
            pointer.unlink()
        assert "资料" in _select(tmp_path, ok=False)
        assert (current / "history.sqlite3").read_bytes() == original


@pytest.mark.parametrize("kind", ["active", "legacy-entry", "activated"])
def test_pairing_never_resolves_ambiguous_metadata_by_last_key(tmp_path, kind):
    _old(tmp_path)
    current = _switch(tmp_path)
    pointer = tmp_path / ".atelier-pairs/pair.json"
    file = current.parent / "activated" if kind == "activated" else pointer
    original = file.read_text(encoding="utf8")
    if kind == "legacy-entry":
        conflict = original.replace('"legacy": {', '"legacy": {"history.sqlite3": "invalid", ', 1)
    else:
        key = "slot" if kind == "activated" else "active"
        conflict = '{"' + key + '": "other", ' + original[1:]
    assert conflict != original and json.loads(conflict) == json.loads(original)
    file.write_text(conflict, encoding="utf8")
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert file.read_text(encoding="utf8") == conflict


def _switch(root, target="current"):
    with directory_writer(root), data_pair.paired_directory(root, target, verify=True) as selection:
        return selection.storage


@pytest.mark.skipif(os.name != "nt", reason="Windows desktop configuration lock")
def test_desktop_writer_and_pair_selection_are_exclusive_but_service_can_stay_open(tmp_path, monkeypatch):
    import msvcrt

    lock = tmp_path / ".atelier.lock"

    def claim(handle):
        handle.seek(1)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    with directory_writer(tmp_path):
        with lock.open("r+b") as desktop:
            claim(desktop)
            with pytest.raises(data_pair.PairError, match="保存"):
                with data_pair.paired_directory(tmp_path):
                    pytest.fail("paired while desktop was writing")
        assert not (tmp_path / ".atelier-pairs").exists()
        with data_pair.paired_directory(tmp_path, "legacy"):
            with lock.open("r+b") as desktop:
                claim(desktop)

    written = []
    write = data_pair._write

    def checked_write(path, record):
        if path.name in ("preparing.json", "pair.json", "activated"):
            with lock.open("r+b") as desktop, pytest.raises(OSError):
                claim(desktop)
            written.append(path.name)
        write(path, record)

    monkeypatch.setattr(data_pair, "_write", checked_write)
    with directory_writer(tmp_path), data_pair.paired_directory(tmp_path) as pair:
        with lock.open("r+b") as desktop:
            claim(desktop)
        assert pair.storage.is_dir()
    assert written == ["preparing.json", "pair.json", "activated"]
    assert _switch(tmp_path, "legacy") == tmp_path
    assert written[-1] == "pair.json"
    assert _switch(tmp_path) == pair.storage
    assert not lock.read_bytes()


@pytest.mark.parametrize("change", ["pending", "old", "other", "backup", "link", "asset", "fresh"])
def test_inconsistent_generations_cannot_be_substituted_at_switch(tmp_path, change, monkeypatch):
    root = tmp_path / "library"
    root.mkdir()
    if change != "fresh":
        _old(root)
    pointer = root / ".atelier-pairs/pair.json"
    if change in ("asset", "fresh"):
        verify = data_pair.verify_converted

        def concurrent(*args):
            verify(*args)
            if change == "fresh":
                _old(root)
            else:
                (root / "input-images/ref.webp").write_bytes(b"late edit")

        monkeypatch.setattr(data_pair, "verify_converted", concurrent)
        with pytest.raises(data_pair.PairError):
            _switch(root)
        assert not pointer.exists()
        return
    active = _switch(root)
    next_version = "legacy"
    if change == "pending":
        pointer.unlink()
        pointer.with_name("preparing.json").write_text('{"format":1,"slot":"not-valid"}', encoding="utf8")
        next_version = "current"
    if change == "old":
        for name in ("history.sqlite3", ".history.sqlite3.atelier"):
            shutil.copyfile(active / name, root / name)
    if change == "other":
        peer = tmp_path / "peer"
        _old(peer)
        with closing(sqlite3.connect(peer / "history.sqlite3")) as db, db:
            db.execute("UPDATE images SET sample_seed=100")
        os.replace(peer / "history.sqlite3", root / "history.sqlite3")
    if change == "backup":
        (active.parent / "source/input-images/ref.webp").unlink()
    if change == "link":
        _switch(root, "legacy")
        target = active / "input-images/ref.webp"
        target.unlink()
        os.link(root / "input-images/ref.webp", target)
        next_version = "current"
    previous = pointer.read_bytes() if pointer.exists() else None
    with pytest.raises(data_pair.PairError):
        _switch(root, next_version)
    assert (pointer.read_bytes() if pointer.exists() else None) == previous


@pytest.mark.parametrize("corruption", ["truncated", "bad-frame", "fake-journal"])
def test_partial_sqlite_recovery_does_not_silently_discard_the_last_commit(tmp_path, corruption):
    _old(tmp_path)
    if corruption == "fake-journal":
        (tmp_path / "history.sqlite3-journal").write_bytes(bytes.fromhex("d9d505f920a163d7") + b"x" * 128)
    else:
        code = """
import sqlite3, os, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=WAL")
for value in ("first", "second"):
    db.execute("UPDATE images SET negative_prompt=? WHERE id=1", (value,))
    db.commit()
os._exit(0)
"""
        subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path / "history.sqlite3")], check=True)
        wal = tmp_path / "history.sqlite3-wal"
        data = bytearray(wal.read_bytes())
        data[-8] ^= 1
        wal.write_bytes(data[:-64] if corruption == "truncated" else data)
    before = _files(tmp_path)
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert not (tmp_path / ".atelier-pairs/pair.json").exists() and _files(tmp_path) == before


@pytest.mark.parametrize("damage", [False, True])
def test_hot_rollback_journal_never_promotes_uncommitted_edits(tmp_path, damage):
    _old(tmp_path)
    code = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=DELETE')
db.execute('PRAGMA cache_size=2')
db.execute('PRAGMA synchronous=FULL')
db.execute('BEGIN IMMEDIATE')
db.execute("UPDATE images SET negative_prompt='uncommitted' WHERE id=1")
db.execute('CREATE TABLE spill(v BLOB)')
db.executemany('INSERT INTO spill VALUES(zeroblob(5000))', [() for _ in range(40)])
os._exit(0)
"""
    subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path / "history.sqlite3")], check=True)
    journal = tmp_path / "history.sqlite3-journal"
    if damage:
        content = bytearray(journal.read_bytes())
        sector, page = int.from_bytes(content[20:24], "big"), int.from_bytes(content[24:28], "big")
        content[sector + page + 7] ^= 1
        journal.write_bytes(content)
    before = _files(tmp_path)
    if damage:
        with pytest.raises(data_pair.PairError):
            _switch(tmp_path)
        assert not (tmp_path / ".atelier-pairs/pair.json").exists()
    else:
        current = _switch(tmp_path)
        with closing(sqlite3.connect(current / "history.sqlite3")) as db:
            assert db.execute("SELECT negative_prompt FROM images WHERE id=1").fetchone() == ("",)
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='spill'").fetchone()
    assert before == _files(tmp_path)


def test_legacy_favorites_without_declared_constraints_require_both_ends(tmp_path):
    _old(tmp_path)
    with closing(sqlite3.connect(tmp_path / "history.sqlite3")) as db, db:
        db.execute("CREATE TABLE artwork_memberships(folder_id TEXT, image_id INTEGER)")
        db.execute("INSERT INTO artwork_memberships VALUES('lost', 99999)")
    with pytest.raises(data_pair.PairError, match="引用"):
        _switch(tmp_path)


def test_empty_legacy_name_reserved_only_while_new_program_is_running(tmp_path):
    database = tmp_path / "history.sqlite3"
    with directory_writer(tmp_path), data_pair.paired_directory(tmp_path):
        with pytest.raises(sqlite3.OperationalError):
            with closing(sqlite3.connect(database, timeout=0)) as old:
                old.execute("CREATE TABLE accidental_write (id TEXT)")
    assert not database.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file description lock")
def test_legacy_name_is_not_exposed_before_its_write_lock_is_held(tmp_path, monkeypatch):
    path = tmp_path / "history.sqlite3"
    observed = []

    def unavailable(*_args):
        observed.append(path.exists())
        raise OSError("lock unavailable")

    monkeypatch.setattr(data_pair, "_lock_posix", unavailable)
    with pytest.raises(data_pair.PairError):
        _switch(tmp_path)
    assert observed == [False]
    assert not path.exists() and not (tmp_path / ".atelier-pairs/pair.json").exists()


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_legacy_sqlite_stays_locked_after_readback_for_other_connections_and_processes(tmp_path, journal):
    _old(tmp_path)
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=" + journal).fetchone()[0] == journal
    assert not path.with_suffix(".sqlite3-shm").exists()
    before = _files(tmp_path)
    attempt = """
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1], timeout=0)) as db, db:
    db.execute("UPDATE images SET prompt_seed=123 WHERE id=1")
"""
    with directory_writer(tmp_path), data_pair.paired_directory(tmp_path):
        # The verifier and backup code open and close their own descriptors.
        # A process-scoped POSIX lock would disappear after this read.
        assert path.read_bytes() == before[Path("history.sqlite3")]
        other = subprocess.run([sys.executable, "-B", "-c", attempt, str(path)], capture_output=True, timeout=15)
        assert other.returncode != 0 and b"sqlite3.OperationalError" in other.stderr
        with pytest.raises(sqlite3.OperationalError):
            with closing(sqlite3.connect(path, timeout=0)) as db, db:
                db.execute("UPDATE images SET prompt_seed=456 WHERE id=1")
    assert _files(tmp_path) == before
    with closing(sqlite3.connect(path, timeout=0)) as db, db:
        db.execute("UPDATE images SET prompt_seed=789 WHERE id=1")


@pytest.mark.parametrize("phase", ["verification.json", "pair.json", "activated"])
def test_abrupt_exit_does_not_require_finally_to_publish_the_right_copy(tmp_path, phase):
    original = _old(tmp_path)
    code = """
import os, sys
from pathlib import Path
from anima_webui import data_pair
from anima_webui.workbench_directory import directory_writer
write = data_pair._write
def interrupted(path, record):
    write(path, record)
    if path.name == sys.argv[2]:
        os._exit(91)
data_pair._write = interrupted
with directory_writer(Path(sys.argv[1])) as root, data_pair.paired_directory(root):
    os._exit(92)
"""
    result = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), phase], timeout=15)
    assert result.returncode == 91
    marker = tmp_path / ".atelier-pairs/pair.json"
    committed = json.loads(marker.read_bytes()) if marker.exists() else None
    assert bool(committed) == (phase != "verification.json")
    active = _switch(tmp_path)
    assert _files(tmp_path) == original
    if committed:
        assert active.parent.name == committed["slot"]
    assert (active.parent / "activated").is_file()
    assert not marker.with_name("preparing.json").exists()


@pytest.mark.parametrize("boundary", ["inventory", "after_digest", "reactivation"])
def test_old_process_cannot_win_a_race_for_the_absent_database_name(tmp_path, monkeypatch, boundary):
    inventory, fingerprints = data_pair._inventory, data_pair._fingerprints
    held = []

    def old_writer():
        _old(tmp_path)
        db = sqlite3.connect(tmp_path / "history.sqlite3")
        held.append(db)
        db.execute("BEGIN IMMEDIATE")

    def late_inventory(path, **kwargs):
        if path == tmp_path and not held and boundary == "inventory":
            old_writer()
        return inventory(path, **kwargs)

    def late_hash(path, files):
        result = fingerprints(path, files)
        if path == tmp_path and not held and boundary == "after_digest" and list(path.rglob("verification.json")):
            old_writer()
        return result

    monkeypatch.setattr(data_pair, "_inventory", late_inventory)
    monkeypatch.setattr(data_pair, "_fingerprints", late_hash)
    marker = tmp_path / ".atelier-pairs/pair.json"
    if boundary == "reactivation":
        _switch(tmp_path)
        _switch(tmp_path, "legacy")
        verify = data_pair._verify_legacy

        def late_verify(*args):
            verify(*args)
            old_writer()

        monkeypatch.setattr(data_pair, "_verify_legacy", late_verify)
    before = marker.read_bytes() if marker.exists() else None
    try:
        with pytest.raises(data_pair.PairError):
            _switch(tmp_path)
        assert held and (marker.read_bytes() if marker.exists() else None) == before
    finally:
        for db in held:
            db.close()
