"""Entry words are assembled only for the outfit actually used in the framing."""
import asyncio
from pathlib import Path

import pytest

from anima_webui import batch_inputs, krea_cast
from anima_webui.prompt_rules import PromptRuleStore
from anima_webui.workflow import WorkflowTemplates
from test_krea_combinations import Library
from test_krea_wardrobe import config


def outfit(**fields):
    library = Library()
    library.clothes = [{"id": "c", "title": "Outerwear", "tags": ["blue coat", "black boots"],
                        "prompt": "blue coat, black boots", "trigger": ["Blue_Coat"],
                        "natural_text": "a tailored navy jacket and grey shoes", **fields}]
    return library


def compose(settings, library, rules=None):
    sources = krea_cast.prepare_sources(settings, library, library, rules=rules)
    result = krea_cast.resolve(settings, 15, sources, rules=rules)
    recipe = result["selected"]["krea_cast"][0]
    assert recipe["final_prompt"] == result["composer_prompt"] == result["full_prompt"]
    return recipe


def add(rules, profile, before, after, scope="positive"):
    asyncio.run(rules.create({"model_profile": profile, "from": before, "to": after, "scopes": [scope]}))


@pytest.mark.parametrize("profile,encoder", [("krea2", "1010:995"), ("moss_image", "moss:primary:positive")])
def test_effective_outfit_reaches_its_encoder_only_once_for_a_multi_person_crop(profile, encoder):
    library = outfit()
    cfg = config(profile, wardrobe_mode="partial", character_fixed="Mira\nBo", clothing_mode="pool",
                 motif_mode="fixed", motif_composition_fixed="{{character}} {{outfit:upper}}")
    recipe = compose(cfg, library)
    text = recipe["final_prompt"]
    assert text.count("Blue_Coat") == 1
    assert text.count("a tailored navy jacket") == 2
    assert "grey shoes" not in text
    sources = [row for row in recipe["trigger_sources"] if row["source"] == "clothing"]
    assert [row["actor"] for row in sources] == [1, 2]
    assert all(row["entry_id"] == "c" and row["raw"] == row["text"] == "Blue_Coat" for row in sources)
    assert all(text[row["start"]:row["end"]] == "Blue_Coat" for row in sources)
    templates = WorkflowTemplates.load(Path(__file__).resolve().parents[1] / "templates")
    payload = templates.submission(cfg, 5, 77, "cast/example", "test", 1, resolved_prompt_full=text,
                                   resolved_selection={"krea_cast": [recipe]}, execution_nonce=123)
    assert payload["prompt"][encoder]["inputs"]["text"] == text
    assert library.clothes[0]["trigger"] == ["Blue_Coat"]


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
def test_no_trigger_for_displaced_or_invisible_garments_and_suspended_cards(profile):
    library = outfit(natural_text="white shoes")
    cfg = config(profile, wardrobe_mode="partial", clothing_mode="pool",
                 motif_mode="fixed", motif_fixed="No one here.", motif_composition_fixed="{{outfit:upper}}")
    cropped = compose(cfg, library)
    assert "red coat" in cropped["final_prompt"] and "Blue_Coat" not in cropped["final_prompt"]
    assert not cropped["actors"][0]["wardrobe"]["used_clothing"]
    cfg["krea_cast"]["motif_composition_fixed"] = "{{cast}}"
    assert "Blue_Coat" in compose(cfg, library)["final_prompt"]
    cfg["krea_cast"]["clothing_mode"] = "off"
    assert "Blue_Coat" not in compose(cfg, library)["final_prompt"]
    cfg["krea_cast"].update(character_mode="off", clothing_mode="pool")
    solo = compose(cfg, library)
    assert "Blue_Coat" not in solo["final_prompt"] and not solo["actors"]


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
def test_literal_entry_rules_do_not_try_other_spellings_or_the_lora_scope(profile, tmp_path):
    rules = PromptRuleStore(tmp_path / "rules.json")
    library = outfit()
    library.people = [{"id": "p", "title": "Person", "prompt": "Blue_Coat, dark hair", "tags": ["dark hair"],
                       "trigger": ["Blue_Coat"], "builtin": True}]
    cfg = config(profile, wardrobe_mode="partial", character_mode="pool", clothing_mode="pool")
    for variant in ("Blue Coat", "blue_coat", "BLUE_COAT", "Blue  Coat"):
        add(rules, profile, variant, "Wrong")
    add(rules, profile, "Blue_Coat", "LoraOnly", "lora")
    first = compose(cfg, library, rules)
    assert "Wrong" not in first["final_prompt"] and "LoraOnly" not in first["final_prompt"]
    assert first["final_prompt"].count("Blue_Coat") == 1
    add(rules, profile, "Blue_Coat", "Exact_Entry")
    add(rules, profile, "Exact_Entry", "NotTwice")
    second = compose(cfg, library, rules)
    assert second["final_prompt"].count("Exact_Entry") == 1
    assert all(term not in second["final_prompt"] for term in ("Wrong", "Blue_Coat", "LoraOnly", "NotTwice"))
    actor = second["actors"][0]
    for part in ("character", "outfit"):
        assert actor[part]["confirmed_triggers"] == ["Blue_Coat"]
        assert actor[part]["effective_triggers"] == ["Exact_Entry"]


def test_raw_identifier_as_the_subject_is_replaced_once_without_touching_other_mentions(tmp_path):
    rules = PromptRuleStore(tmp_path / "rules.json")
    add(rules, "krea2", "Hero_Name", "Nova")
    library = outfit(trigger=[])
    library.people = [{"id": "p", "title": "Person", "prompt": "Hero_Name", "tags": ["dark hair"],
                       "trigger": ["Hero_Name"], "builtin": True, "natural_text": "Hero_Name studies a picture of Hero_Name."}]
    cfg = config(wardrobe_mode="partial", character_mode="pool", clothing_mode="pool")
    result = compose(cfg, library, rules)
    assert "Nova studies a picture of Hero_Name." in result["final_prompt"]
    assert result["final_prompt"].count("Nova") == 1


def test_manual_source_positions_respect_disabled_natural_cleanup_and_card_edge_trimming(tmp_path):
    rules = PromptRuleStore(tmp_path / "rules.json")
    rules.profiles["krea2"]["disabledBuiltins"] = ["natural-whitespace"]
    settings = config(wardrobe_mode="partial", clothing_mode="off")
    settings.update(extra_prompt="  Handwritten.   \nInk_Code  ", lora_managed_triggers=["Ink_Code"])
    output = compose(settings, outfit(), rules)
    rows = output["trigger_sources"]
    assert [(row["source"], row["text"]) for row in rows] == [("manual", "Handwritten.   "), ("lora", "Ink_Code")]
    assert all(output["final_prompt"][row["start"]:row["end"]] == row["text"] for row in rows)


@pytest.mark.parametrize("natural,present", [
    ("Blue_Coat, a white jacket", True),
    ("A white jacket is labelled Blue_Coat.", True),
    ("Mark MyBlue_Coat2 appears over a white jacket", False),
    ("blue_coat, white jacket", False),
])
def test_exact_words_already_in_the_effective_prompt_are_not_duplicated(natural, present):
    cfg = config(wardrobe_mode="partial", clothing_mode="pool")
    recipe = compose(cfg, outfit(natural_text=natural))
    expected = natural.count("Blue_Coat") + (not present)
    assert recipe["final_prompt"].count("Blue_Coat") == expected
    assert recipe["final_prompt"].count(natural) == 1


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
def test_adapted_sentence_matches_only_a_literal_entry_word_and_keeps_ordinary_words(profile, tmp_path):
    rules = PromptRuleStore(tmp_path / "rules.json")
    add(rules, profile, "Blue_Coat", "Navy_Garment")
    add(rules, profile, "Navy_Garment", "NotTwice")
    library = outfit(natural_text="A Blue_Coat jacket with a Blue Coat label.")
    cfg = config(profile, wardrobe_mode="partial", clothing_mode="pool")
    recipe = compose(cfg, library, rules)
    assert "A Navy_Garment jacket with a Blue Coat label." in recipe["final_prompt"]
    assert recipe["final_prompt"].count("Navy_Garment") == 1
    assert not recipe["trigger_sources"][0]["supplemented"]


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
def test_only_card_extra_lines_are_managed_single_input_is_one_authored_field(profile, tmp_path):
    rules = PromptRuleStore(tmp_path / "rules.json")
    add(rules, profile, "Ink_Code", "Ink_LoRA", "lora")
    text = "A sample.\nInk_Code"
    result = rules.normalize_fields({"single_prefix": text, "extra_prompt": text}, ["Ink_Code"], model_profile=profile)
    assert result["fields"] == {"single_prefix": text, "extra_prompt": "A sample.\nInk_LoRA"}


def test_same_replacement_across_two_lora_words_does_not_reassign_the_authors_line(tmp_path):
    rules = PromptRuleStore(tmp_path / "rules.json")
    for word in ("Ink_Code", "Second_Code"):
        add(rules, "krea2", word, "Ink\nWash", "lora")
    library = outfit(trigger=[])
    settings = config(wardrobe_mode="partial", clothing_mode="pool")
    settings.update(extra_prompt="Ink\nWash\nInk_Code\nSecond_Code", lora_managed_triggers=["Ink_Code", "Second_Code"])
    normalized = rules.normalize_settings(settings)[0]
    sources = krea_cast.prepare_sources(normalized, library, library, rules=rules)
    result = krea_cast.resolve(normalized, 51, sources, rules=rules, authored_fields=settings)
    rows = result["selected"]["krea_cast"][0]["trigger_sources"]
    assert [(row["source"], row["raw"]) for row in rows] == [
        ("manual", "Ink\nWash"), ("lora", "Ink_Code"), ("lora", "Second_Code")]
    assert len({row["start"] for row in rows}) == 3
    for row in rows:
        assert result["full_prompt"][row["start"]:row["end"]] == row["text"] == "Ink\nWash"


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
def test_restored_queue_rebuilds_word_sources_only_from_admitted_cards_and_rules(profile, tmp_path):
    rules = PromptRuleStore(tmp_path / "rules.json")
    add(rules, profile, "Blue_Coat", "Admitted_Garment")
    add(rules, profile, "Blue_Coat", "Admitted_LoRA", "lora")
    library = outfit()
    cfg = config(profile, wardrobe_mode="partial", clothing_mode="pool")
    cfg.update(extra_prompt="On a sign.\nBlue_Coat", lora_managed_triggers=["Blue_Coat"])
    sources = krea_cast.prepare_sources(cfg, library, library, rules=rules)
    encoded, _ = batch_inputs.encode(dict(settings=cfg, cast_sources=sources, rules=rules, candidates=None,
                                          seeds=None, regeneration=None, binding_snapshot=None, resource_resolution=None), {})
    normalized = rules.normalize_settings(cfg)[0]
    expected = krea_cast.resolve(normalized, 24, sources, rules=rules, authored_fields=cfg)
    library.clothes[0]["trigger"] = ["Different_Coat"]
    rules.profiles[profile]["rules"].clear()
    frozen = batch_inputs.decode(encoded)
    settings = frozen["rules"].normalize_settings(frozen["settings"])[0]
    actual = krea_cast.resolve(settings, 24, frozen["cast_sources"], rules=frozen["rules"], authored_fields=frozen["settings"])
    assert actual == expected
    assert "Admitted_Garment" in actual["full_prompt"] and "Admitted_LoRA" in actual["full_prompt"]
    assert "Different_Coat" not in actual["full_prompt"]


def test_unclassified_or_missing_explicit_triggers_are_not_inferred_from_tags():
    cfg = config(wardrobe_mode="partial", clothing_mode="pool")
    recipe = compose(cfg, outfit(trigger=[], prompt="Do_Not_Use", tags=["Do_Not_Use"]))
    assert "Do_Not_Use" not in recipe["final_prompt"]


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
def test_tag_conversion_does_not_reinterpret_a_confirmed_trigger_as_a_description(profile, tmp_path):
    rules = PromptRuleStore(tmp_path / "rules.json")
    add(rules, profile, "Blue Coat", "Wrong")
    library = outfit(natural_text="", tags=["Blue_Coat", "red jacket"], prompt="Blue_Coat, red jacket")
    cfg = config(profile, wardrobe_mode="partial", clothing_mode="pool")
    result = compose(cfg, library, rules)["final_prompt"]
    assert "Wrong" not in result and result.count("Blue_Coat") == 1
    assert "red jacket" in result


def test_unavailable_adaptation_never_turns_a_trigger_into_a_required_body_zone():
    library = outfit(natural_text="Blue_Coat, black shoes", trigger=["Blue_Coat"])
    library.motifs[0].update(required_zones=["upper"])
    settings = config(character_fixed="Mira", clothing_mode="pool", wardrobe_mode="partial", motif_mode="pool")
    assert krea_cast.compatibility_report(settings, library, library)["eligible"] == 0


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
def test_confirmed_voice_and_lora_use_separate_scopes_inside_the_same_composition(profile, tmp_path):
    rules = PromptRuleStore(tmp_path / "rules.json")
    add(rules, profile, "Ink_Code", "Ink_Entry")
    add(rules, profile, "Ink_Code", "Ink_LoRA", "lora")
    add(rules, profile, "Ink_LoRA", "NotTwice", "lora")
    library = outfit(trigger=["Ink_Code"], natural_text="a tailored navy jacket")
    settings = config(profile, wardrobe_mode="partial", clothing_mode="pool")
    authored = "🎨  Ink_Code is handwritten.\n\nOn paper.\nInk_Code"
    settings.update(extra_prompt=authored, lora_managed_triggers=["Ink_Code"])
    normalized = rules.normalize_settings(settings, model_profile=profile)[0]
    assert normalized["extra_prompt"] == "🎨  Ink_Code is handwritten.\n\nOn paper.\nInk_LoRA"
    sources = krea_cast.prepare_sources(normalized, library, library, rules=rules)
    result = krea_cast.resolve(normalized, 124, sources, rules=rules, authored_fields=settings)
    body = result["full_prompt"]
    assert "Ink_Entry" in body and "Ink_LoRA" in body and "NotTwice" not in body
    recipe = result["selected"]["krea_cast"][0]
    rows = {row["source"]: row for row in recipe["trigger_sources"]}
    assert rows["manual"]["raw"] == rows["manual"]["text"] == "🎨  Ink_Code is handwritten.\n\nOn paper."
    assert rows["lora"]["raw"] == "Ink_Code" and rows["lora"]["text"] == "Ink_LoRA"
    assert rows["clothing"]["raw"] == "Ink_Code" and rows["clothing"]["text"] == "Ink_Entry"
    for row in rows.values():
        assert body[row["start"]:row["end"]] == row["text"]
