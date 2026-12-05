import asyncio
from pathlib import Path

import pytest

from anima_webui import krea_cast
from anima_webui.catalog import PromptCatalog
from anima_webui.draw import DrawSession
from anima_webui.history import HistoryStore
from anima_webui.model_profiles import model_profile_defaults
from anima_webui.prompt_rules import PromptRuleStore
from anima_webui.runner import BatchManager
from anima_webui.workflow import WorkflowError, WorkflowTemplates, validate_settings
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
    assert shown == {"ids": ["o1"], "total": 1, "pool_total": 2, "selected_total": 1, "matched_selected_total": 1}
    unselected = catalog.search("clothing", query="pine", selection_state=pool, ids_only=True,
                                predicate=lambda item: krea_cast.eligible_item("clothing", item))
    assert unselected == {"ids": ["o2"], "total": 1, "pool_total": 2, "selected_total": 1, "matched_selected_total": 0}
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


@pytest.mark.parametrize("version", [1, 2])
def test_cast_rejects_single_axis_redraw(version, catalog):
    with pytest.raises(WorkflowError, match="不支持单项重抽"):
        resolve(catalog, Motifs(), settings(version=version), regeneration={"mode": "content_redraw"})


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


def test_exact_motif_rules_keep_source_text_and_refuse_unreadable_motif_store(catalog, tmp_path):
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
    with pytest.raises(WorkflowError, match="版本未知"):
        krea_cast.validate_sources(cfg, catalog, motifs)


def test_runner_writes_actual_multi_person_recipe_and_replays_without_sources(tmp_path, catalog):
    asyncio.run(_runner_recipe_roundtrip(tmp_path, catalog))


def cards(**axes):
    cfg = settings(version=2, **axes)
    cfg["extra_prompt"] = ""
    return cfg


def test_replaced_character_supplies_the_name_and_original_wardrobe_from_the_same_text(tmp_path):
    raw = "Mira, wearing a blue coat"
    effective = "Noa, wearing a gold vest"
    rules = PromptRuleStore(tmp_path / "rules.json")
    for source, target in ((raw, effective), (effective, "Theo, wearing a red jacket")):
        asyncio.run(rules.create({"model_profile": "krea2", "from": source, "to": target, "scopes": ["positive"]}))
    cfg = cards(character_mode="fixed", character_fixed=raw, clothing_mode="off", motif_mode="fixed",
                motif_fixed="Portrait of {{name}}. {{character}} {{outfit:upper}}")
    sources = krea_cast.prepare_sources(cfg, None, None)
    record = krea_cast.resolve(cfg, 1, sources, rules=rules)["selected"]["krea_cast"][0]
    actor = record["actors"][0]
    assert actor["character"]["source_text"] == raw
    assert actor["character"]["effective_text"] == effective
    assert record["fragments"]["name"] == "Noa"
    assert actor["written"]["clothing"]["upper"] == "a gold vest"


@pytest.mark.parametrize("people_mode,clothing_mode,motif_mode", [
    ("off", "fixed", "pool"), ("fixed", "off", "off"), ("fixed", "pool", "off"),
    ("pool", "fixed", "fixed"), ("pool", "pool", "pool"), ("fixed", "fixed", "fixed"),
])
def test_card_modes_only_read_and_advance_active_pools(catalog, people_mode, clothing_mode, motif_mode):
    cfg = cards(character_mode=people_mode, clothing_mode=clothing_mode, motif_mode=motif_mode, people_count=2,
                character_fixed="Uma\n\nJun", clothing_fixed="navy coat", motif_fixed="First paragraph.\n\n{{cast}}")
    if people_mode != "pool":
        catalog._items["character"].clear()
    if clothing_mode != "pool":
        catalog._items["clothing"].clear()
    motifs = Motifs() if motif_mode == "pool" else None
    recipe = resolve(catalog, motifs, cfg)["selected"]["krea_cast"][0]
    axes = {"character": people_mode, "clothing": clothing_mode if people_mode != "off" else "off", "motif": motif_mode}
    assert set(recipe["draw"]) == {axis for axis, mode in axes.items() if mode == "pool"}
    assert len(recipe["actors"]) == (0 if people_mode == "off" else 2)
    assert recipe["version"] == 2 and "{{" not in recipe["final_prompt"]
    if people_mode == "off":
        assert "Exactly" not in recipe["final_prompt"]
    if motif_mode == "fixed":
        assert recipe["motif"]["text"] == cfg["krea_cast"]["motif_fixed"]
        assert "id" not in recipe["motif"]
    if people_mode == clothing_mode == "fixed":
        assert all(actor["outfit"]["text"] == "navy coat" for actor in recipe["actors"])
        assert not krea_cast.previous_ids({"krea_cast": [recipe]})


@pytest.mark.parametrize("axes,error", [
    ({"character_mode": "off", "motif_mode": "off", "clothing_mode": "fixed"}, "均已关闭"),
    ({"character_mode": "fixed", "character_fixed": "\n ", "motif_mode": "off"}, "填写固定人物"),
    ({"character_mode": "fixed", "character_fixed": "P\nQ\nR", "clothing_mode": "fixed",
      "clothing_fixed": "coat\nshirt"}, "1 行或 3 行"),
    ({"people_count": 10}, "需要 10 位，当前可用 9 位"),
    ({"character_mode": "off", "motif_mode": "fixed", "motif_fixed": "{{cast}} {{aspect}} !"}, "没有可生成的正文"),
    ({"motif_mode": "fixed", "motif_fixed": "{{broken}}"}, "未知占位符"),
])
def test_cards_preflight_errors(catalog, axes, error):
    with pytest.raises(WorkflowError, match=error):
        krea_cast.validate_sources(cards(**axes), catalog, Motifs())


def test_motif_only_skips_empty_templates_and_ignores_suspended_clothing():
    cfg = cards(character_mode="off", clothing_mode="fixed", clothing_fixed="", motif_mode="pool")
    motifs = Motifs()
    motifs.items[0]["text"] = "{{name}} {{outfit:upper}} {{aspect}}."
    motifs.items[1]["text"] = "Dawn at the quay.\n\n{{cast}}{{aspect}}"
    recipe = resolve(None, motifs, cfg)["selected"]["krea_cast"][0]
    assert recipe["motif"]["id"] == "m2"
    assert recipe["final_prompt"] == "Dawn at the quay.\n\n" + krea_cast._aspect(cfg)
    assert krea_cast.previous_ids({"krea_cast": [recipe]}) == {"krea_cast.motif": "m2"}
    motifs.items.pop()
    with pytest.raises(WorkflowError, match="母题展开没有可生成的正文"):
        krea_cast.validate_sources(cfg, None, motifs)


def test_wardrobe_modes_with_fixed_natural_language():
    people = "Ari wears a red coat and waves\n阿宁穿着一件蓝色的外套站在窗边"
    outfits = "green jacket\n黄色衬衫"
    def run(mode, strip):
        cfg = cards(character_mode="fixed", character_fixed=people, clothing_mode=mode,
                    clothing_fixed=outfits, strip_character_clothing=strip, motif_mode="off")
        return resolve(None, None, cfg)["selected"]["krea_cast"][0]

    original, replaced, layered = run("off", True), run("fixed", True), run("fixed", False)
    assert original["people_count"] == 2
    for i, (person, garment) in enumerate(zip(people.splitlines(), outfits.splitlines())):
        assert person in original["final_prompt"] and garment not in original["final_prompt"]
        assert person in layered["final_prompt"] and garment in layered["final_prompt"]
        assert replaced["actors"][i]["character"]["source_text"] == person
        assert replaced["actors"][i]["written"]["clothing"]["full"] == garment
    assert "Ari waves" in replaced["final_prompt"] and "阿宁站在窗边" in replaced["final_prompt"]
    assert "red coat" not in replaced["final_prompt"] and "蓝色的外套" not in replaced["final_prompt"]
    assert [row["character"]["name"] for row in replaced["actors"]] == ["Ari", "阿宁"]


def test_ambiguous_clothing_mentions_and_authored_motif_survive():
    people = "Ari, silver hair, watches someone wearing a wool coat, Bea wears a red coat, blue skirt"
    motif = " {{cast}}\n\nThe exhibit displays a blue skirt. \n"
    cfg = cards(character_mode="fixed", character_fixed=people, clothing_mode="fixed", clothing_fixed="navy suit",
                motif_mode="fixed", motif_fixed=motif)
    recipe = resolve(None, None, cfg)["selected"]["krea_cast"][0]
    assert recipe["motif"]["text"] == motif
    assert "watches someone wearing a wool coat, Bea wears a red coat" in recipe["final_prompt"]
    assert "silver hair" in recipe["final_prompt"] and recipe["final_prompt"].count("blue skirt") == 1


@pytest.mark.parametrize("person,stripped", [
    ("Ari in a red coat stands by the window.", "Ari stands by the window."),
    ("A botanist with green eyes wearing a blue coat and black boots", "A botanist with green eyes"),
    ("穿红衣的阿宁站在窗边", "阿宁站在窗边"),
    ("An artist watching a person with green eyes wearing a blue coat.",
     "An artist watching a person with green eyes wearing a blue coat."),
])
def test_fixed_identity_preserves_subject_actions(person, stripped):
    cfg = cards(character_mode="fixed", character_fixed=person, clothing_mode="fixed",
                clothing_fixed="yellow parka", motif_mode="off")
    actor = resolve(None, None, cfg)["selected"]["krea_cast"][0]["actors"][0]
    assert actor["written"]["character"] == stripped
    assert actor["character"]["source_text"] == person


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
def test_fixed_card_name_position_and_wardrobe_preserve_authored_prose(profile):
    people = "Mira Chen reads a book. She turns a page.\n阿宁站在窗边"
    wardrobe = "a blue and white jacket with brass buttons and red boots\n蓝和白的上衣和黑色长靴"
    cfg = validate_settings({"model_profile": profile, **({"prompt_source": "krea_cards"} if profile == "moss_image" else {}),
                             "krea_cast": {"version": 2, "enabled": True, "character_mode": "fixed",
                                           "character_fixed": people, "clothing_mode": "fixed", "clothing_fixed": wardrobe,
                                           "motif_mode": "fixed", "motif_fixed": "{{character}}\n{{outfit:upper}}\n"
                                           "One stands behind the other, not side by side. A sign says {{name}}."}})
    recipe = resolve(None, None, cfg)["selected"]["krea_cast"][0]
    prompt = recipe["final_prompt"]
    assert [actor["character"]["source_text"] for actor in recipe["actors"]] == people.splitlines()
    assert "A sign says Mira Chen and 阿宁." in prompt and "She turns a page." in prompt
    assert "The person on the left" not in prompt and "The person on the right" not in prompt
    assert "a blue and white jacket with brass buttons" in prompt and "蓝和白的上衣" in prompt
    assert "red boots" not in prompt and "长靴" not in prompt
    templates = WorkflowTemplates.load(Path(__file__).resolve().parents[1] / "templates")
    payload = templates.submission(cfg, 17, 11, "cast/test", "test", 1,
                                   resolved_prompt_full=prompt, resolved_selection={"krea_cast": [recipe]}, execution_nonce=5)
    encoder = "moss:primary:positive" if profile == "moss_image" else "1010:995"
    assert payload["prompt"][encoder]["inputs"]["text"] == prompt
    metadata = payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]
    assert metadata["resolved_prompt_full"] == metadata["resolved_selection"]["krea_cast"][0]["final_prompt"] == prompt
    cfg["krea_cast"]["motif_composition_fixed"] = "{{outfit}}"
    full = resolve(None, None, cfg)["full_prompt"]
    assert all(line in full for line in wardrobe.splitlines())


@pytest.mark.parametrize("motif,horizontal", [
    ("The subjects stand side by side.", True), ("两人并排站在窗前。", True),
    ("不是前后站，而是并排。", True), ("人物不要并排，一人在前一人在后。", False),
    ("They do not stand side by side.", False), ("The notice reads “side by side”.", False),
    ("They look at boats side by side on a pond.", False),
])
def test_infer_horizontal_positions_only_from_affirmative_cast_directions(motif, horizontal):
    cfg = cards(character_mode="fixed", character_fixed="Ari\nBo", clothing_mode="off", motif_mode="fixed",
                motif_fixed=motif + " {{cast}}")
    prompt = resolve(None, None, cfg)["full_prompt"]
    assert ("The person on the left" in prompt) is horizontal
    assert motif in prompt


def test_name_slot_uses_neutral_reference_for_an_unnamed_subject():
    cfg = cards(character_mode="fixed", character_fixed="An artist reads a book. She smiles.\nJean-Luc",
                clothing_mode="off", motif_mode="fixed", motif_fixed="The sign lists {{name}}. {{cast}}")
    prompt = resolve(None, None, cfg)["full_prompt"]
    assert "The sign lists one person and Jean-Luc." in prompt
    assert "An artist reads a book. She smiles." in prompt


def test_partial_outfits_keep_adjacent_modifiers_and_unlimited_recognized_pieces():
    wardrobe = "a jacket with brass buttons and blue and white shoes"
    cfg = cards(character_mode="fixed", character_fixed="Ari", clothing_mode="fixed", clothing_fixed=wardrobe,
                motif_mode="fixed", motif_fixed="{{outfit:shoes}}")
    prompt = resolve(None, None, cfg)["full_prompt"]
    assert "blue and white shoes" in prompt and "jacket" not in prompt and "buttons" not in prompt
    cfg["krea_cast"].update(character_fixed="Ari wears a blue and white jacket", clothing_mode="off",
                            motif_composition_fixed="{{character}} {{outfit:upper}}")
    assert "wears a blue and white jacket" in resolve(None, None, cfg)["full_prompt"]
    cfg["krea_cast"].update(clothing_mode="fixed", clothing_fixed=", ".join(f"jacket {i}" for i in range(15)))
    assert "jacket 14" in resolve(None, None, cfg)["full_prompt"]


def test_closeup_projects_each_person_and_layers_visible_original_only():
    people = "Ari, red jacket, black boots\nBo, green jacket, tan shoes"
    cfg = cards(character_mode="fixed", character_fixed=people, clothing_mode="fixed",
                clothing_fixed="a yellow coat and grey shoes\n蓝色上衣和黑色长靴", motif_mode="fixed",
                motif_fixed="Upper-body portrait.\n{{character}}\n{{outfit:upper}}", strip_character_clothing=False)
    recipe = resolve(None, None, cfg)["selected"]["krea_cast"][0]
    first, second = recipe["actors"]
    assert first["written"]["clothing"]["upper"] == "red jacket and a yellow coat"
    assert second["written"]["clothing"]["upper"] == "green jacket and 蓝色上衣"
    assert all(term not in recipe["final_prompt"] for term in ("boots", "shoes", "长靴"))


def test_all_random_cards_repeat_seed_across_rounds(catalog):
    cfg = cards(people_count=6)
    motifs = Motifs()
    sources = krea_cast.prepare_sources(cfg, catalog, motifs)
    def batch():
        session = DrawSession(session_seed=491)
        return [krea_cast.resolve(cfg, 491, sources, session)["selected"]["krea_cast"][0] for _ in range(5)]
    expected = batch()
    assert expected == batch()
    for recipe in expected:
        assert len({a["character"]["id"] for a in recipe["actors"]}) == 6
        assert len({a["outfit"]["id"] for a in recipe["actors"][:3]}) == 3
        assert "red jacket" not in recipe["final_prompt"]


def test_catalog_preserves_confirmed_triggers_and_recognizable_accessories(catalog):
    person = catalog._by_id["p0"]
    person.update(character_status="ready", trigger=["Blue Coat"], character_parts=[
        {"role": "trigger", "text": "Blue Coat"}, {"role": "feature", "text": "silver earrings"},
        {"role": "feature", "text": "green jacket"}, {"role": "feature", "text": "waves at the platform"}])
    cfg = cards(character_pool={"mode": "include", "ids": ["p0"]}, clothing_mode="fixed",
                clothing_fixed="amber sweater", motif_mode="off")
    recipe = resolve(catalog, None, cfg)["selected"]["krea_cast"][0]
    assert all(s in recipe["final_prompt"] for s in ("Blue Coat", "silver earrings", "waves at the platform", "amber sweater"))
    assert "green jacket" not in recipe["final_prompt"]
    assert recipe["actors"][0]["character"]["original_outfit"]["text"] == "green jacket"


@pytest.mark.parametrize("features,hair,eyes,expected", [
    (["short silver hair", "silver hair", "bright amber eyes"], "silver", "amber",
     ["short silver hair", "bright amber eyes"]),
    (["straight black hair", "curly brown hair", "blue eyes", "wide blue eyes"], "black", "green",
     ["straight black hair", "curly black hair", "wide green eyes"]),
    (["wavy grey hair", "straight hair", "round golden eyes"], "gray", "gold",
     ["wavy grey hair", "straight hair", "round golden eyes"]),
    (["short hair", "hair over one eye"], "black", "green",
     ["short hair", "hair over one eye", "black hair", "green eyes"]),
    (["black hair with silver tips", "left amber eye", "right violet eye"], "green", "blue",
     ["black hair with silver tips", "left amber eye", "right violet eye"]),
    (["heterochromia", "amber eyes", "violet eyes", "multicolored hair"], "brown", "blue",
     ["heterochromia", "amber eyes", "violet eyes", "multicolored hair"]),
    (["one figure has red hair and the other has blue hair"], "black", "",
     ["one figure has red hair and the other has blue hair"]),
])
def test_pool_color_merging_only_changes_clear_single_color_descriptions(catalog, features, hair, eyes, expected):
    entry = catalog._by_id["p0"]
    entry.update(tags=features, hair=hair, eye=eyes)
    cfg = cards(character_pool={"mode": "include", "ids": ["p0"]}, clothing_mode="off", motif_mode="off")
    actor = resolve(catalog, None, cfg)["selected"]["krea_cast"][0]["actors"][0]
    assert actor["written"]["character"] == ", ".join(["Person 0", *expected])


def test_catalog_color_rules_do_not_rewrite_fixed_people():
    text = "Nia, short silver hair, silver hair, deep amber eyes, amber eyes"
    cfg = cards(character_mode="fixed", character_fixed=text, clothing_mode="off", motif_mode="off")
    actor = resolve(None, None, cfg)["selected"]["krea_cast"][0]["actors"][0]
    assert actor["written"]["character"] == text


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
