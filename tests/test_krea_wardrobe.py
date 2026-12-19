import copy

import pytest

from anima_webui import batch_inputs, krea_cast
from anima_webui.draw import DrawSession
from anima_webui.workflow import WorkflowError, default_settings_for_profile, validate_krea_cast, validate_settings
from test_krea_combinations import Library


def config(profile="krea2", **axes):
    return validate_settings({
        "model_profile": profile, "prompt_source": "krea_cards",
        "krea_cast": {"version": 2, "enabled": True, "character_mode": "fixed",
                      "character_fixed": "Ari, red coat, long trousers, black boots",
                      "clothing_mode": "fixed", "clothing_fixed": "white shoes", "motif_mode": "off", **axes},
    })


def draw(settings, library=None, seed=15):
    sources = krea_cast.prepare_sources(settings, library, library)
    return krea_cast.resolve(settings, seed, sources)["selected"]["krea_cast"][0]


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
def test_new_random_only_uses_partial_wardrobe(profile):
    old = config(profile)
    assert "red coat" not in draw(old)["final_prompt"]
    fresh = default_settings_for_profile(profile)
    assert fresh["krea_cast"]["wardrobe_mode"] == "partial"
    assert "wardrobe_mode" not in default_settings_for_profile(profile, "single")["krea_cast"]
    assert "wardrobe_mode" not in default_settings_for_profile("anima")["krea_cast"]


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
@pytest.mark.parametrize("axes,kept,shoes", [
    ({"wardrobe_mode": "partial"}, True, False),
    ({"wardrobe_mode": "replace"}, False, False),
    ({"wardrobe_mode": "overlay"}, True, True),
    ({"strip_character_clothing": True}, False, False),
    ({"strip_character_clothing": False}, True, True),
])
def test_full_composition_uses_each_persons_wardrobe_without_mutating_sources(profile, axes, kept, shoes):
    settings = config(profile, **axes)
    before = copy.deepcopy(settings)
    recipe = draw(settings)
    body = recipe["final_prompt"]
    assert ("black boots" in body) == shoes
    assert ("red coat" in body) == ("long trousers" in body) == kept
    assert body.count("white shoes") == 1
    assert settings == before
    assert recipe["actors"][0]["character"]["source_text"] == settings["krea_cast"]["character_fixed"]
    for mode in ("character", "clothing"):
        disabled = config(profile, **axes, **{mode + "_mode": "off"}, motif_mode="fixed",
                          motif_fixed="A street.", motif_composition_fixed="{{cast}} A street.")
        actual = draw(disabled)
        assert ("black boots" in actual["final_prompt"]) == (mode == "clothing")
        assert "white shoes" not in actual["final_prompt"]
        assert len(actual["actors"]) == (mode == "clothing")


@pytest.mark.parametrize("invalid", [
    {"wardrobe_mode": "future"}, {"wardrobe_mode": None}, {"outfit_mode": "unknown"},
    {"wardrobe_mode": "partial", "strip_character_clothing": False},
])
def test_unknown_or_conflicting_wardrobe_never_guessed(invalid):
    with pytest.raises(WorkflowError, match="换装"):
        validate_krea_cast({"version": 2, **invalid})


def test_same_outfit_drives_full_and_local_motif_slots_and_evidence():
    library = Library()
    library.motifs[0].update(required_zones=["upper"], composition_text="{{character}}. {{outfit:upper}}")
    settings = config(wardrobe_mode="partial", motif_mode="pool")
    crop = draw(settings, library)
    actor = crop["actors"][0]
    assert actor["written"]["clothing"] == {"upper": "red coat"}
    assert "red coat" in crop["final_prompt"]
    assert not any(part in crop["final_prompt"] for part in ("black boots", "white shoes", "trousers"))
    assert actor["wardrobe"]["discarded"] == ["black boots"]
    assert actor["wardrobe"]["retained"] == ["red coat", "long trousers"]
    assert not actor["wardrobe"]["used_clothing"]
    library.motifs[0]["composition_text"] = "{{cast}}"
    full = draw(settings, library)
    assert full["actors"][0]["wardrobe"]["used_clothing"]
    assert "white shoes" in full["final_prompt"]
    assert "long trousers" in full["final_prompt"]
    settings["krea_cast"]["wardrobe_mode"] = "replace"
    assert krea_cast.compatibility_report(settings, library, library)["eligible"] == 0


def test_unseparable_conflicting_outfit_yields_but_identity_and_other_peoples_clothing_are_preserved():
    text = "Ari wears a coat stitched to black boots, green eyes, watches Bo wearing a blue coat"
    recipe = draw(config(wardrobe_mode="partial", character_fixed=text))
    assert "stitched" not in recipe["final_prompt"] and "black boots" not in recipe["final_prompt"]
    assert "green eyes, watches Bo wearing a blue coat" in recipe["final_prompt"]
    assert any("拆分" in warning for warning in recipe["warnings"])
    assert recipe["actors"][0]["character"]["source_text"] == text


@pytest.mark.parametrize("person,retained,removed", [
    ("Ari, a blue coat, grey trousers and black boots", ["a blue coat", "grey trousers"], "black boots"),
    ("Ari wears a coat with brass buttons and red boots", ["a coat with brass buttons"], "red boots"),
    ("阿宁，黑靴和长裤连成一体，绿色外套", ["绿色外套"], "黑靴和长裤连成一体"),
])
def test_connected_garments_keep_modifiers_and_never_duplicate_the_old_shoes(person, retained, removed):
    recipe = draw(config(wardrobe_mode="partial", character_fixed=person))
    wardrobe = recipe["actors"][0]["wardrobe"]
    assert wardrobe["discarded"] == [removed]
    assert removed not in recipe["final_prompt"] and "white shoes" in recipe["final_prompt"]
    assert wardrobe["retained"] == retained
    assert all(piece in recipe["final_prompt"] for piece in retained)
    if "连成一体" in person:
        assert any("拆分" in message for message in recipe["warnings"])


def test_fixed_lines_local_replacement_in_chinese_and_english():
    people = "阿宁穿着红色外套、长裤、黑靴\n\nBo wears a wool coat and black boots"
    result = draw(config(wardrobe_mode="partial", character_fixed=people, clothing_fixed="白鞋\nbrown sandals"))
    first, second = result["actors"]
    assert first["wardrobe"]["discarded"] == ["黑靴"]
    assert first["wardrobe"]["retained"] == ["红色外套", "长裤"]
    assert second["wardrobe"]["discarded"] == ["black boots"]
    assert second["wardrobe"]["retained"] == ["a wool coat"]
    for term in ["阿宁", "红色外套", "长裤", "白鞋", "Bo", "a wool coat", "brown sandals"]:
        assert result["final_prompt"].count(term) == 1


def test_dress_replacement_cannot_supply_the_original_lower_half():
    library = Library()
    library.motifs[0].update(required_zones=["lower"], composition_text="{{outfit:lower}}")
    cfg = config(wardrobe_mode="partial", character_fixed="Mira, green dress", clothing_fixed="tan jacket",
                 motif_mode="pool")
    assert krea_cast.compatibility_report(cfg, library, library)["eligible"] == 0
    simple = draw(config(wardrobe_mode="partial", character_fixed="Mira, green dress", clothing_fixed="tan jacket"))
    assert "green dress" not in simple["final_prompt"]
    assert any("拆分" in warning for warning in simple["warnings"])
    cfg["krea_cast"]["clothing_mode"] = "pool"
    for seed in range(12):
        recipe = draw(cfg, library, seed)
        assert recipe["actors"][0]["outfit"]["title"] == "black boots"
        assert "green dress" in recipe["final_prompt"] and "boots" not in recipe["final_prompt"]


def test_two_person_guidance_survives_every_checkpoint_and_does_not_cross_wire_fixed_clothing():
    library = Library()
    library.motifs[0].update(required_zones=["dress", "upper", "lower", "shoes"])
    library.people[0]["tags"].append("green dress")
    settings = config(wardrobe_mode="partial", character_mode="pool", people_count=2, motif_mode="pool",
                      clothing_fixed="yellow jacket\nblack boots")
    original = copy.deepcopy(library.people)
    sources = krea_cast.prepare_sources(settings, library, library)
    raw, _ = batch_inputs.encode(dict(settings=settings, cast_sources=sources, rules=None, candidates=None, seeds=None,
                                     regeneration=None, binding_snapshot=None, resource_resolution=None), {})
    first = DrawSession(session_seed=7)
    second = DrawSession(session_seed=7)
    for seed in range(12):
        frozen = batch_inputs.decode(raw)
        second = DrawSession.restore(second.checkpoint())
        result = krea_cast.resolve(settings, seed, sources, first)
        assert result == krea_cast.resolve(frozen["settings"], seed, frozen["cast_sources"], second)
        recipe = result["selected"]["krea_cast"][0]
        assert [actor["character"]["id"] for actor in recipe["actors"]] == ["1", "0"]
        assert recipe["actors"][1]["wardrobe"]["retained"] == ["green dress"]
    assert library.people == original
