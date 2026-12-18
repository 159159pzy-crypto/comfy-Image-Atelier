"""Explicit markers in user files must survive older readers without reinterpretation."""
import asyncio
import json

import pytest

from anima_webui.favorites import FavoritesExtensionStore
from anima_webui.lora_triggers import LoraTriggerOverrideStore
from anima_webui.persistence import StorageReadOnlyError
from anima_webui.prompt_rules import PromptRuleStore
from anima_webui.style_presets import StylePresetStore
from anima_webui.workflow import WorkflowError


def _save(path, payload):
    raw = json.dumps(payload, indent=2).encode()
    path.write_bytes(raw)
    return raw


@pytest.mark.parametrize("store_type,section", [
    (LoraTriggerOverrideStore, "overrides"),
    (PromptRuleStore, "profiles"),
    (FavoritesExtensionStore, "profiles"),
])
@pytest.mark.parametrize("profiles", [{"": {}}, {"future": {}}, {"krea": {}, "krea2": {}}])
def test_ambiguous_or_unknown_names_preserve_store_in_place(tmp_path, store_type, section, profiles):
    path = tmp_path / "store.json"
    original = _save(path, {"version": 2, section: profiles})
    store = store_type(path)
    assert path.read_bytes() == original
    assert store.read_only_reason and "model_profile" in store.read_only_reason
    with pytest.raises(StorageReadOnlyError):
        store.ensure_writable()


def test_aliases_resolve_to_a_single_namespace(tmp_path):
    path = tmp_path / "store.json"
    _save(path, {"version": 2, "overrides": {"Krea 2": {"style.safetensors": ["flower"]}}})
    triggers = LoraTriggerOverrideStore(path)
    assert triggers.get("style.safetensors", "krea2") == ["flower"]
    assert triggers.get("style.safetensors", "anima") is None
    with pytest.raises(WorkflowError, match="model_profile"):
        triggers.get("style.safetensors", "")

    rule = {"id": "prompt_rule_a", "model_profile": "krea", "from": "large", "to": "tall"}
    _save(path, {"version": 2, "profiles": {"Krea 2": {"rules": [rule]}}})
    rules = PromptRuleStore(path)
    assert rules.profiles["krea2"]["rules"][0]["model_profile"] == "krea2"
    assert not rules.profiles["anima"]["rules"]

    _save(path, {"version": 2, "profiles": {"krea-2": {"retired": "preserved"}}})
    favorites = FavoritesExtensionStore(path)
    assert favorites.profiles["krea2"] == {"retired": "preserved"}


def test_nested_rule_marker_cannot_silently_change_namespaces(tmp_path):
    path = tmp_path / "store.json"
    rule = {"id": "prompt_rule_a", "model_profile": "future", "from": "large", "to": "tall"}
    original = _save(path, {"version": 1, "rules": [rule]})
    store = PromptRuleStore(path)
    assert path.read_bytes() == original
    assert store.read_only_reason and not store.custom_rules


@pytest.mark.parametrize("version", [1, 2, 4])
@pytest.mark.parametrize("bad", [{"model_profile": None}, {"model_profile": ""}, {"settings": {"model_profile": "future"}}])
def test_unrecognized_preset_keeps_siblings_visible_and_blocks_migration(tmp_path, version, bad):
    path = tmp_path / "store.json"
    items = [
        {"id": "old", "name": "Legacy", "settings": {"model_profile": "krea-2"}},
        {"id": "new", "name": "Unsupported", **bad},
    ]
    original = _save(path, {"version": version, "items": items})
    store = StylePresetStore(path)
    assert path.read_bytes() == original
    assert store.read_only_reason and not store.cover_references_complete
    assert [(item["id"], item["model_profile"]) for item in store.items] == [("old", "krea2")]
    with pytest.raises(StorageReadOnlyError):
        asyncio.run(store.create({"name": "another", "settings": {}}))
    assert path.read_bytes() == original


def test_preset_group_aliases_match_and_empty_marker_cannot_create_anima(tmp_path):
    path = tmp_path / "presets.json"
    groups = [{"id": "a", "name": "Group", "model_profile": "krea-2"}]
    items = [{"id": "style", "name": "Style", "model_profile": "Krea 2", "groups": ["a"]}]
    original = _save(path, {"version": 4, "groups": groups, "items": items})
    store = StylePresetStore(path)
    assert store.items[0]["groups"] == ["a"]
    with pytest.raises(WorkflowError, match="model_profile"):
        asyncio.run(store.create({"name": "other", "model_profile": "", "settings": {}}))
    assert path.read_bytes() == original
