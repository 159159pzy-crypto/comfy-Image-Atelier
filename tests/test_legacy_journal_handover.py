"""An unmodified older executable must not receive recovery logs it would replay."""
import hashlib
import json

import pytest

from anima_webui.data_pair import PairError
from tests.test_data_pair import _files, _old, _select, _switch


def _interrupted_commit(root):
    # e07e13a can lose power between saving the source and unlinking the journal.
    # Its next startup only checks the source digest, not the destination plugin.
    key = "custom:" + "a" * 32
    item = {"id": key, "section": "pose", "title": "mountain", "subtitle": "", "prompt": "landscape",
            "gender": "unknown", "hair": "", "eye": "", "copyright": "", "categories": [], "traits": [], "groupIds": []}
    groups = {name: [] for name in ("character", "clothing", "pose", "background", "expression")}
    text = json.dumps({"version": 5, "groups": groups, "items": [item]}, indent=2).encode()
    (root / "custom_prompts.json").write_bytes(text)
    favorite = {"id": key, "name": key, "nickname": "mountain", "customContent": "landscape",
                "subtitle": "", "groupIds": ["default"], "isCustom": True}
    record = {"version": 1, "id": "b" * 32, "profile": "anima", "before_hash": None,
              "after_hash": hashlib.sha256(text).hexdigest(), "commit_decided": True,
              "favorites": {"pose": [{"key": key, "before": None, "after": favorite}]}}
    (root / "favorites-lifecycle-anima.json").write_bytes(json.dumps(record).encode())


def test_rollback_cannot_hand_an_interrupted_plugin_commit_to_an_older_executable(tmp_path):
    _old(tmp_path)
    _interrupted_commit(tmp_path)
    original = _files(tmp_path)
    current = _switch(tmp_path)
    pointer = tmp_path / ".atelier-pairs/pair.json"
    decision = pointer.read_bytes()
    message = _select(tmp_path, "legacy", ok=False)
    assert "旧收藏" in message and "原环境" in message
    assert pointer.read_bytes() == decision
    assert _files(tmp_path) == original
    assert _switch(tmp_path) == current


@pytest.mark.parametrize("body", [
    b'{"version":1,"profile":"anima","favorites":{"pose":[]}}',
    b'{"version":1,"profile":"anima","environment_id":"previous","favorites":{}}',
    b'{"version":1,"favorites":[]}',
    b'{"version":1,"version":1}',
    b'{"version":1.0}',
    b'{"version":true}',
    b'{"version":2}',
    b'{"version":1',
    b'\xef\xbb\xbf{"version":1}',
    b'{"version":1}' + b' ' * 16384,
])
def test_legacy_without_pair_retains_unknown_or_pending_recovery(tmp_path, body):
    journal = tmp_path / "favorites-lifecycle-anima.json"
    journal.write_bytes(body)
    with pytest.raises(PairError, match="旧收藏"):
        _switch(tmp_path, "legacy")
    assert journal.read_bytes() == body
    assert not (tmp_path / ".atelier-pairs").exists()


def test_standalone_krea_journal_also_blocks_return_to_a_running_legacy_selection(tmp_path):
    _old(tmp_path)
    _switch(tmp_path)
    _switch(tmp_path, "legacy")
    journal = tmp_path / "favorites-lifecycle-krea2.json"
    journal.write_bytes(b'{"version":1,"profile":"krea2","favorites":{"prompt":[]}}')
    with pytest.raises(PairError, match="旧收藏"):
        _switch(tmp_path, "legacy")
    # Selection of the new application remains possible. It won't replay the log.
    assert _switch(tmp_path) != tmp_path
    assert journal.exists()


def test_linked_marker_does_not_authorize_an_old_executable(tmp_path):
    source = tmp_path / "elsewhere"
    source.write_bytes(b'{"version":1}')
    (tmp_path / "favorites-lifecycle-anima.json").hardlink_to(source)
    with pytest.raises(PairError, match="旧收藏"):
        _switch(tmp_path, "legacy")
    assert source.read_bytes() == b'{"version":1}'
