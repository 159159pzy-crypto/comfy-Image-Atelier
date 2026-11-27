import asyncio
import copy

import pytest

from anima_webui import krea_cast
from anima_webui.catalog import PromptCatalog
from anima_webui.draw import DrawSession
from anima_webui.history import HistoryStore
from anima_webui.model_profiles import model_profile_defaults
from anima_webui.prompt_rules import PromptRuleStore
from anima_webui.runner import BatchManager
from anima_webui.workflow import WorkflowError, validate_settings
from test_runner import FakeComfy, FakeTemplates


class Motifs:
    def __init__(self, text="{{cast}} Sunlight crosses the courtyard."):
        self.items = [{"id": "m1", "title": "日光", "text": text},
                      {"id": "m2", "title": "午后", "text": "Against warm afternoon light: " + text, "weight": 3}]

    def resolve_records(self):
        return list(self.items)


@pytest.fixture
def catalog(tmp_path):
    result = PromptCatalog(tmp_path)
    people = [{"id": f"p{i}", "section": "character", "title": f"Person {i}", "raw_id": f"custom:private-{i}", "builtin": False,
               "hair": "black", "tags": ["brown hair", "black hair", "green eyes", "red jacket"],
               "prompt": f"Person {i}, brown hair, black hair, green eyes, red jacket"} for i in range(9)]
    clothes = [{"id": f"o{i}", "section": "clothing", "title": name, "tags": tags, "prompt": ", ".join(tags)} for i, (name, tags) in
               enumerate([("Blue", ["blue coat", "black boots"]), ("Amber", ["amber coat", "white shoes"]),
                          ("Pine", ["pine green jacket", "grey shoes"])])]
    result._items.update(character=people, clothing=clothes)
    result._by_id = {item["id"]: item for item in people + clothes}
    return result


def settings(count=1, **cast):
    return validate_settings({**model_profile_defaults("krea2"), "loras": [], "extra_prompt": "Keep the edges soft.",
                              "krea_cast": {"enabled": True, "people_count": count, **cast}})


def resolve(catalog, motifs, config, seed=11, session=None, regeneration=None):
    sources = krea_cast.prepare_sources(config, catalog, motifs, regeneration)
    return krea_cast.resolve(config, seed, sources, session, regeneration)


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "3"])
def test_people_count_must_be_a_positive_integer(bad):
    with pytest.raises(WorkflowError, match="正整数"):
        settings(bad)


@pytest.mark.parametrize("text", ["{{weird}}", "{{cast}} {{cast}}", "{{cast}} {{outfit}}",
                                  "{{outfit}} {{outfit:lower}}", "{{partial", "other }}", "{{Cast}}"])
def test_malformed_motifs_are_rejected(text):
    with pytest.raises(WorkflowError):
        krea_cast.validate_template(text)


def test_existing_workbenches_and_neutral_editorial_text():
    assert not validate_settings({"model_profile": "krea2"})["krea_cast"]["enabled"]
    with pytest.raises(WorkflowError, match="随机台"):
        validate_settings({"model_profile": "anima", "krea_cast": {"enabled": True}})
    prose = "Character: an astronomer. Clothing: an indigo coat. Show explicit geometry and the naked eye."
    assert krea_cast.validate_template(prose) == prose


def test_explicit_catalog_clothing_is_filtered_before_counts_and_selection(catalog):
    blocked = catalog._by_id["o0"]
    blocked["tags"].append("underboob")
    pool = {"mode": "include", "ids": ["o0", "o1", "o2"], "excluded_ids": ["o2"]}
    shown = catalog.search("clothing", selection=pool, selection_state=pool, ids_only=True,
                           predicate=lambda item: krea_cast.eligible_item("clothing", item))
    assert shown == {"ids": ["o1"], "total": 1, "pool_total": 2, "selected_total": 1}
    cfg = settings(clothing_pool=pool)
    assert [item["id"] for item in krea_cast.prepare_sources(cfg, catalog, Motifs())["clothing"]] == ["o1"]


def test_six_subjects_are_distinct_outfits_are_balanced_and_fixed_seed_survives_restart(catalog):
    config = settings(6)
    motifs = Motifs()
    session = DrawSession(session_seed=547)
    recipe = resolve(catalog, motifs, config, 547, session)["selected"]["krea_cast"][0]
    next_recipe = resolve(catalog, motifs, config, 547, session)["selected"]["krea_cast"][0]
    assert next_recipe["motif"]["id"] != recipe["motif"]["id"]
    assert resolve(catalog, motifs, config, 547)["selected"]["krea_cast"][0] == recipe
    assert len({actor["character"]["id"] for actor in recipe["actors"]}) == 6
    assert len({actor["outfit"]["id"] for actor in recipe["actors"][:3]}) == 3
    assert len({actor["outfit"]["id"] for actor in recipe["actors"][3:]}) == 3
    assert recipe["final_prompt"].startswith("Exactly six people appear in this frame.")
    assert "The sixth person" in recipe["final_prompt"] and "custom:" not in recipe["final_prompt"]
    assert all(recipe["final_prompt"].count(actor["character"]["name"]) == 1 for actor in recipe["actors"])
    assert "brown hair" not in recipe["final_prompt"] and "red jacket" not in recipe["final_prompt"]
    assert recipe["final_prompt"].endswith("Keep the edges soft.")
    with pytest.raises(WorkflowError, match="9 位"):
        resolve(catalog, motifs, settings(10))


def test_single_outfit_and_original_wardrobe(catalog):
    motifs = Motifs()
    cfg = settings(6, clothing_pool={"mode": "include", "ids": ["o2"]})
    actors = resolve(catalog, motifs, cfg)["selected"]["krea_cast"][0]["actors"]
    assert {a["outfit"]["id"] for a in actors} == {"o2"}
    original = settings(3, outfit_mode="original", clothing_pool={"mode": "include", "ids": []})
    recipe = resolve(catalog, motifs, original)["selected"]["krea_cast"][0]
    assert all(a["outfit"]["original"] and "red jacket" in a["outfit"]["text"] for a in recipe["actors"])
    assert krea_cast.redraw_reasons(original, catalog, motifs, recipe)["cast.outfit.0"]


def test_weighted_motif_is_preferred_early_and_each_round_covers_both(catalog):
    config, motifs = settings(), Motifs()
    motifs.items[1]["weight"] = 100
    sources = krea_cast.prepare_sources(config, catalog, motifs)
    first_heavy = 0
    for seed in range(32):
        session = DrawSession(session_seed=seed)
        order = [krea_cast.resolve(config, seed, sources, session)["selected"]["krea_cast"][0]["motif"]["id"]
                 for _ in range(4)]
        assert set(order[:2]) == set(order[2:]) == {"m1", "m2"}
        first_heavy += order[0] == "m2"
    assert first_heavy >= 28


@pytest.mark.parametrize("template, expected, absent", [
    ("Plain story in {{aspect}}. Follow {{name}}.", "blue coat", "{{"),
    ("Intro\n{{character}}\nEnd", "blue coat", "{{"),
    ("Intro\n{{outfit:upper}}\nEnd", "blue coat", "black boots"),
    ("{{character}}\n{{outfit:shoes}}", "black boots", "blue coat"),
    ("{{outfit:dress}}", "green eyes", "blue coat"),
])
def test_cast_identity_survives_slot_choices(catalog, template, expected, absent):
    cfg = settings(3, clothing_pool={"mode": "include", "ids": ["o0"]})
    recipe = resolve(catalog, Motifs(template), cfg)["selected"]["krea_cast"][0]
    assert expected in recipe["final_prompt"] and absent not in recipe["final_prompt"]
    assert "green eyes" in recipe["final_prompt"] and recipe["final_prompt"].startswith("Exactly three people")
    if "dress" in template:
        assert len(recipe["warnings"]) == 3


def test_custom_name_ignores_private_id_and_explicit_no_trigger(catalog):
    config = settings(character_pool={"mode": "include", "ids": ["p1"]})
    catalog._by_id["p1"].update(character_no_trigger=True, trigger=["discarded trigger"])
    result = resolve(catalog, Motifs(), config)
    assert "Person 1" in result["full_prompt"]
    assert "custom:" not in result["full_prompt"] and "discarded trigger" not in result["full_prompt"]


def test_redraw_single_uses_frozen_other_axes_even_after_deletion(catalog):
    config = settings(3)
    motifs = Motifs()
    original = resolve(catalog, motifs, config)
    recipe = original["selected"]["krea_cast"][0]
    old = copy.deepcopy(recipe)
    motifs.items.clear()
    catalog._items["character"].clear()
    request = {"mode": "content_redraw", "original_selection": original["selected"], "redraw_sections": ["cast.outfit.1"]}
    reasons = krea_cast.redraw_reasons(config, catalog, motifs, recipe)
    assert reasons["cast.motif"] and reasons["cast.character.2"] and not reasons["cast.outfit.1"]
    new = resolve(catalog, motifs, config, 412, regeneration=request)["selected"]["krea_cast"][0]
    assert old == recipe
    assert new["motif"] == old["motif"]
    assert new["actors"][1]["outfit"]["id"] != old["actors"][1]["outfit"]["id"]
    assert new["actors"][1]["character"] == old["actors"][1]["character"]
    assert new["actors"][0] == old["actors"][0] and new["actors"][2] == old["actors"][2]


def test_single_redraw_person_excludes_every_original_subject(catalog):
    config, motifs = settings(8), Motifs()
    original = resolve(catalog, motifs, config)
    old = original["selected"]["krea_cast"][0]
    request = {"mode": "content_redraw", "original_selection": original["selected"], "redraw_sections": ["cast.character.3"]}
    new = resolve(catalog, motifs, config, regeneration=request)["selected"]["krea_cast"][0]
    assert new["actors"][3]["character"]["id"] not in {a["character"]["id"] for a in old["actors"]}
    assert new["actors"][3]["outfit"] == old["actors"][3]["outfit"]
    actual = new["actors"][3]["character"]["id"]
    config["krea_cast"]["character_pool"]["excluded_ids"] = [actual]
    with pytest.raises(WorkflowError, match="没有可替换"):
        resolve(catalog, motifs, config, regeneration=request)


def test_full_outfit_keeps_unclassified_items_and_descriptions(catalog):
    outfit = catalog._by_id["o0"]
    outfit.update(tags=["red raincoat", "black trousers", "embroidered compass motif", "corduroy finish"],
                  prompt="red raincoat, black trousers, embroidered compass motif, corduroy finish")
    cfg = settings(2, clothing_pool={"mode": "include", "ids": ["o0"]})
    result = resolve(catalog, Motifs("In an open courtyard, shoulder to shoulder in a single straight horizontal row. {{cast}}"), cfg)["full_prompt"]
    assert result.startswith("Exactly two people")
    assert "person on the left" in result and "person on the right" in result
    assert result.count("red raincoat") == result.count("black trousers") == 2
    assert result.count("corduroy finish") == 2 and result.count("embroidered compass motif") == 2
    closeup = resolve(catalog, Motifs("{{outfit:upper}}"), cfg)["full_prompt"]
    assert closeup.count("red raincoat") == 2 and "black trousers" not in closeup
    layered = resolve(catalog, Motifs("One person stands in the foreground. The other is further back. {{cast}}"), cfg)["full_prompt"]
    assert "in the foreground" in layered and "further back" in layered
    assert "on the left" not in layered and "on the right" not in layered


def test_legacy_draw_modes_and_source_reordering_reproduce_the_same_sequence(catalog):
    cfg = settings(6, clothing_pool={"draw": {"mode": "uniform"}}, motif_pool={"draw": {"mode": "bag"}})
    motifs = Motifs()
    assert all("draw" not in cfg["krea_cast"][key] for key in ("character_pool", "motif_pool", "clothing_pool"))
    session = DrawSession(session_seed=75)
    original = [resolve(catalog, motifs, cfg, 75, session)["selected"] for _ in range(4)]
    for axis in ("character", "clothing"):
        catalog._items[axis].reverse()
    motifs.items.reverse()
    session = DrawSession(session_seed=75)
    assert original == [resolve(catalog, motifs, cfg, 75, session)["selected"] for _ in range(4)]


def test_exact_motif_rules_apply_before_render_and_frozen_redraw_uses_original_effective_motif(catalog, tmp_path):
    original = "A stage opens. {{cast}}"
    edited = "An orchard opens. {{cast}}"
    cfg = settings(2, motif_pool={"mode": "include", "ids": ["m1"]})
    motifs = Motifs(original)
    rules = PromptRuleStore(tmp_path / "rules.json")
    asyncio.run(rules.create({"from": original, "to": edited, "scopes": ["positive"], "model_profile": "krea2"}))
    sources = krea_cast.prepare_sources(cfg, catalog, motifs)
    krea_cast.apply_motif_rules(sources, cfg, rules)
    first = krea_cast.resolve(cfg, 1, sources)
    recipe = first["selected"]["krea_cast"][0]
    assert recipe["motif"]["text"] == original and recipe["motif"]["effective_text"] == edited
    assert "An orchard opens." in first["full_prompt"] and "A stage opens." not in first["full_prompt"]
    motifs.read_only_reason = "母题文件版本未知"
    reasons = krea_cast.redraw_reasons(cfg, catalog, motifs, recipe)
    assert "版本未知" in reasons["cast.motif"] and not reasons["cast.character.0"]
    with pytest.raises(WorkflowError, match="版本未知"):
        krea_cast.validate_sources(cfg, catalog, motifs)
    request = {"mode": "content_redraw", "original_selection": first["selected"], "redraw_sections": ["cast.character.0"]}
    changed = resolve(catalog, motifs, cfg, 8, regeneration=request)
    assert "An orchard opens." in changed["full_prompt"]
    assert changed["selected"]["krea_cast"][0]["motif"] == recipe["motif"]


def test_runner_writes_actual_multi_person_recipe_and_replays_without_sources(tmp_path, catalog):
    asyncio.run(_runner_recipe_roundtrip(tmp_path, catalog))


async def _runner_recipe_roundtrip(tmp_path, catalog):
    history = HistoryStore(tmp_path / "history.sqlite3")
    try:
        comfy = FakeComfy()
        config = settings(6)
        comfy.available_models.append(config["model_name"])
        comfy.available_samplers.append(config["sampler_name"])
        manager = BatchManager(FakeTemplates(), history, comfy, catalog=catalog)
        manager.krea_motifs = Motifs()
        await manager.start({**config, "count": 2}, seeds={"sample_seed": 31, "prompt_seed": 13})
        assert (await manager.wait())["status"] == "completed"
        first, second = comfy.submissions
        assert first["prompt_seed"] == second["prompt_seed"] == 13
        recipe = first["resolved_selection"]["krea_cast"][0]
        assert recipe["motif"]["id"] != second["resolved_selection"]["krea_cast"][0]["motif"]["id"]
        assert recipe["final_prompt"] == first["resolved_prompt_full"]
        manager.krea_motifs = None
        manager.catalog = None
        replay = {"mode": "replay", "fixed_selection": first["resolved_selection"],
                  "frozen_positive_prompt": recipe["final_prompt"], "frozen_negative_prompt": ""}
        await manager.start({**config, "count": 1}, seeds={"sample_seed": 31, "prompt_seed": 13}, regeneration=replay)
        assert (await manager.wait())["status"] == "completed"
        assert comfy.submissions[-1]["resolved_prompt_full"] == recipe["final_prompt"]
        manager.krea_motifs = Motifs()
        manager.catalog = catalog
        comfy.block = asyncio.Event()
        await manager.start({**config, "count": 1})
        queued = await manager.start({**config, "count": 1})
        assert queued["status"] == "queued"
        assert "cast_sources" not in queued and "cast_sources" not in manager.queue_snapshot()[0]
        assert "settings" not in manager.queue_snapshot()[0] and "cast_sources" not in manager.snapshot()
        manager.krea_motifs.items.clear()
        catalog._items["character"].clear()
        comfy.block.set()
        assert (await manager.wait())["status"] == "completed"
        assert len(comfy.submissions) == 5
    finally:
        await history.close()
