"""Live pool identity, immutable inputs and historical snapshot boundaries."""
import json

import pytest

from anima_webui.batch_inputs import BatchCatalog, freeze_candidates
from anima_webui.catalog import CatalogError, PromptCatalog
from anima_webui.draw import DrawSession
from anima_webui.five_pool import append_loras
from anima_webui.pool_definitions import BUILTINS
from anima_webui.workflow import WorkflowError, bind_catalog_pools, validate_settings

LIGHT = "pool-" + "d" * 32
MOOD = "pool-" + "b" * 32
DIRECTORY = [{"id": LIGHT, "name": "光线"}, {"id": MOOD, "name": "氛围"}]


@pytest.fixture
def library(tmp_path):
    catalog = PromptCatalog(tmp_path)
    catalog.set_custom_pools(DIRECTORY)
    catalog.set_custom_items([
        {"id": f"custom:{i}", "section": LIGHT, "title": str(i), "prompt": f"light {i}"} for i in range(6)
    ] + [{"id": "custom:quiet", "section": MOOD, "title": "静", "prompt": "quiet"}])
    return catalog


@pytest.mark.parametrize("profile", ["anima", "moss_image"])
@pytest.mark.parametrize("mode", ["include", "all"])
def test_server_order_counts_exclusions_and_exact_prompt(library, mode, profile):
    payload = {
        "model_profile": profile, "custom_pools": list(reversed(DIRECTORY)),
        "quality_prompt": "", "female_count": 0, "fixed_background": "river",
        f"random_{LIGHT}": True, f"random_{LIGHT}_count": 5, f"fixed_{MOOD}": "sunset",
        "extra_prompt": "night", "pools": {LIGHT: {
            "mode": mode, "ids": [f"custom:{i}" for i in range(6)] + ["custom:quiet", "custom:1"],
            "excluded_ids": ["custom:2"],
        }},
    }
    settings = validate_settings(bind_catalog_pools(payload, library))
    assert payload["custom_pools"] == list(reversed(DIRECTORY))
    assert settings["custom_pools"] == DIRECTORY
    assert tuple(settings["pools"]) == (*BUILTINS, LIGHT, MOOD)
    library.validate_settings(settings)
    resolved = library.resolve_prompt(settings, 42)
    append_loras(resolved, ["trigger"], None)
    entries = resolved["selected"][LIGHT]
    assert {item["id"] for item in entries} == {f"custom:{i}" for i in range(6) if i != 2}
    assert resolved["selected"][MOOD] == []
    assert resolved["full_prompt"] == ", ".join(["river", *(item["prompt"] for item in entries),
                                                 "sunset", "night", "trigger"])
    assert [row["item_id"] for row in resolved["assembly"]["fragments"] if row["source"] == LIGHT] == [
        item["id"] for item in entries]


def test_unknown_directories_and_malformed_inputs_never_create_live_pools(library):
    missing = "pool-" + "f" * 32
    for payload in [
        None, [], {"random_expression_count": True}, {"random_expression_count": 1.0},
        {"custom_pools": [{"id": missing, "name": "已删除"}]}, {"custom_pools": [DIRECTORY[0]] * 2},
        {"custom_pools": [{"id": "expression", "name": "旧"}]},
        {"pools": {missing: {"mode": "all"}}}, {f"fixed_{missing}": "forged"},
        {"random_expression": True}, {"fixed_expression": "injected"},
        {f"random_{LIGHT}": 1}, {f"random_{LIGHT}_count": 0}, {f"random_{LIGHT}_count": 6},
        {f"fixed_{LIGHT}": 2}, {"model_profile": "krea2", "custom_pools": DIRECTORY},
        {"model_profile": "moss_image", "prompt_source": "krea_cards", "custom_pools": DIRECTORY},
        {"workbench": "single", "custom_pools": DIRECTORY},
    ]:
        with pytest.raises(WorkflowError):
            validate_settings(bind_catalog_pools(payload, library))
    cleaned = validate_settings(bind_catalog_pools({
        "random_expression": False, "fixed_expression": "", "random_expression_count": 1,
        "pools": {"expression": {"mode": "include", "ids": []}}}, library))
    assert "expression" not in cleaned["pools"]
    assert not any(key.endswith("expression") for key in cleaned)
    assert library.custom_pools == DIRECTORY


def test_empty_insufficient_and_foreign_only_pools_fail_before_drawing(library):
    for section, selection, count in [(LIGHT, {"mode": "include", "ids": ["custom:quiet"]}, 1),
                                      (MOOD, {"mode": "all"}, 2),
                                      (MOOD, {"mode": "all", "excluded_ids": ["custom:quiet"]}, 1)]:
        settings = validate_settings({"custom_pools": DIRECTORY, "pools": {section: selection},
                                      f"random_{section}": True, f"random_{section}_count": count})
        with pytest.raises(CatalogError, match="光线|氛围"):
            library.validate_settings(settings)


@pytest.mark.parametrize("legacy", [False, True])
def test_frozen_checkpoint_reopens_after_removal(library, legacy):
    section = "expression" if legacy else LIGHT
    settings = validate_settings({
        **({} if legacy else {"custom_pools": DIRECTORY}), f"random_{section}": True,
        "pools": {section: {"mode": "all"}}, "quality_prompt": "", "female_count": 0,
    })
    if legacy:
        records = {section: [{"id": f"expression:{i}", "section": section, "title": str(i),
                              "builtin": True, "tags": [f"word {i}"], "prompt": f"word {i}"} for i in range(4)]}
    else:
        records = freeze_candidates(library, settings, None)
    original = BatchCatalog(records)
    session = DrawSession(session_seed=99)
    for _ in range(3):
        original.resolve_prompt(settings, 99, draw_session=session)
    frozen = json.dumps([settings, records, session.checkpoint()])
    library.set_custom_pools([])
    assert section not in library.sections
    with pytest.raises(CatalogError, match="已移除"):
        library.validate_settings(settings)
    loaded, candidates, progress = json.loads(frozen)
    resumed, restored = BatchCatalog(candidates), DrawSession.restore(progress)
    for _ in range(10):
        next_item = original.resolve_prompt(settings, 99, draw_session=session)
        assert restored.checkpoint()["bags"][section]["signature"] == session.checkpoint()["bags"][section]["signature"]
        assert resumed.resolve_prompt(loaded, 99, draw_session=restored) == next_item
    assert session.checkpoint() == restored.checkpoint()


def test_rename_reorder_and_added_pool_keep_frozen_draw_sequence_and_recent_window(library):
    def series(directory, seed=91, recent=None):
        library.set_custom_pools(directory)
        payload = {"custom_pools": directory, "pools": {}, "female_count": 0}
        for pool in directory:
            section = pool["id"]
            payload["pools"][section] = {"mode": "all"}
            payload[f"random_{section}"] = True
        settings = validate_settings(bind_catalog_pools(payload, library))
        library.validate_settings(settings)
        snapshot = BatchCatalog(freeze_candidates(library, settings, None))
        draw = DrawSession(session_seed=seed, recent=recent)
        selected = [snapshot.resolve_prompt(settings, seed, draw_session=draw)["selected"][LIGHT][0]["id"]
                    for _ in range(18)]
        return selected, draw.recent_updates()

    original, recent = series(DIRECTORY[:1])
    assert len(set(original[:6])) == 6
    library.set_custom_pools(DIRECTORY)
    library.set_custom_items([
        {"id": f"custom:{i}", "section": LIGHT, "title": str(i), "prompt": f"light {i}"} for i in range(6)
    ] + [{"id": "custom:quiet", "section": MOOD, "title": "静", "prompt": "quiet"}])
    assert series(DIRECTORY)[0] == original
    reordered = [DIRECTORY[1], {"id": LIGHT, "name": "光影"}]
    assert series(reordered)[0] == original
    # The first item would repeat if the next batch ignored the previous ID.
    next_batch, _ = series(reordered, recent={key: [original[0]] for key in recent})
    assert next_batch[0] != original[0]
    assert series(reordered, recent=recent)[0][0] != original[-1]
