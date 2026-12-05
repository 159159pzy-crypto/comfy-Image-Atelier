import asyncio
import copy
import re
from pathlib import Path

import pytest

from anima_webui import krea_cast, krea_combinations
from anima_webui.draw import DrawSession
from anima_webui.krea_motifs import _read_defaults
from anima_webui.prompt_rules import PromptRuleStore
from anima_webui.workflow import WorkflowError, validate_settings


class Library:
    def __init__(self):
        self.people = [{"id": str(i), "title": name, "prompt": name, "tags": [name]} for i, name in enumerate(("Ari", "Mira"))]
        self.clothes = [{"id": str(i), "title": name, "prompt": name, "tags": [name]}
                        for i, name in enumerate(("green jacket", "black boots"))]
        self.motifs = [{"id": "m", "title": "Studio", "text": "Original scene.", "composition_text": "{{cast}} by the window."}]

    def selected_records(self, section, pool):
        return self.people if section == "character" else self.clothes

    def resolve_records(self):
        return self.motifs


def config(**axes):
    return validate_settings({"model_profile": "krea2", "krea_cast": {"version": 2, **axes},
                              "width": 1024, "height": 768})


def draw(cfg, sources, session):
    return krea_cast.resolve(cfg, 40, sources, session)["selected"]["krea_cast"][0]


def test_two_by_two_pool_reaches_all_pairs_and_records_only_accepted_trials():
    library, cfg = Library(), config()
    source = krea_cast.prepare_sources(cfg, library, library)
    def batch():
        session = DrawSession(session_seed=21)
        rows = [draw(cfg, source, session) for _ in range(8)]
        return rows, session.recent_updates()
    rows, updates = batch()
    assert [row["combination_signature"] for row in rows[:4]] == list(dict.fromkeys(
        row["combination_signature"] for row in rows[:4]))
    assert len(set(row["combination_signature"] for row in rows[:4])) == 4
    assert updates[source.cache_key] == [row["combination_signature"] for row in rows]
    assert rows == batch()[0]
    for row in range(0, 8, 2):
        assert {r["actors"][0]["character"]["id"] for r in rows[row:row + 2]} == {"0", "1"}
        assert {r["actors"][0]["outfit"]["id"] for r in rows[row:row + 2]} == {"0", "1"}
    rng = DrawSession(session_seed=21, recent=updates)
    assert draw(cfg, source, rng)["combination_signature"] != rows[-1]["combination_signature"]


def test_singleton_can_repeat_and_actor_order_alone_is_not_a_new_pairing():
    library, cfg = Library(), config()
    library.people.pop()
    library.clothes.pop()
    source = krea_cast.prepare_sources(cfg, library, library)
    session = DrawSession(session_seed=0)
    first, second = (draw(cfg, source, session) for _ in range(2))
    assert first["combination_signature"] == second["combination_signature"]
    first["actors"].append({"character": {"id": "x"}, "outfit": {"id": "y"}})
    before = krea_combinations.combination_signature(first)
    first["actors"].reverse()
    assert before == krea_combinations.combination_signature(first)
    first["actors"][0]["outfit"], first["actors"][1]["outfit"] = first["actors"][1]["outfit"], first["actors"][0]["outfit"]
    assert before != krea_combinations.combination_signature(first)


def test_cross_batch_reordered_fixed_pairs_share_recent_context_and_layer_modes_do_not():
    lib = Library()
    lib.motifs.append({**lib.motifs[0], "id": "other"})
    first_cfg = config(character_mode="fixed", character_fixed="Mira\nArlo",
                       clothing_mode="fixed", clothing_fixed="navy coat\nred trousers")
    second_cfg = config(character_mode="fixed", character_fixed="Arlo\nMira",
                        clothing_mode="fixed", clothing_fixed="red trousers\nnavy coat")
    first_src = krea_cast.prepare_sources(first_cfg, lib, lib)
    second_src = krea_cast.prepare_sources(second_cfg, lib, lib)
    assert first_src.cache_key == second_src.cache_key
    first_session = DrawSession(session_seed=6)
    first = draw(first_cfg, first_src, first_session)
    assert draw(second_cfg, second_src, DrawSession(session_seed=6))["combination_signature"] == first["combination_signature"]
    # Pass only the combination cache so the motif bag cannot independently avoid this draw.
    recent = {first_src.cache_key: first_session.recent_updates()[first_src.cache_key]}
    next_row = draw(second_cfg, second_src, DrawSession(session_seed=6, recent=recent))
    assert next_row["motif"]["id"] != first["motif"]["id"]
    second_cfg["krea_cast"]["strip_character_clothing"] = False
    assert krea_cast.prepare_sources(second_cfg, lib, lib).cache_key != first_src.cache_key


def test_retry_keeps_the_weighted_motif_when_an_outfit_can_change():
    lib = Library()
    lib.motifs.append({**lib.motifs[0], "id": "heavy", "weight": 100})
    cfg = config(character_mode="fixed", character_fixed="Mira")
    sources = krea_cast.prepare_sources(cfg, lib, lib)
    heavy = 0
    for seed in range(32):
        normal = draw(cfg, sources, DrawSession(session_seed=seed))
        recent = {sources.cache_key: [normal["combination_signature"]]}
        session = DrawSession(session_seed=seed, recent=recent)
        retry = draw(cfg, sources, session)
        assert retry["combination_signature"] != normal["combination_signature"]
        assert retry["motif"]["id"] == normal["motif"]["id"]
        assert draw(cfg, sources, session)["motif"]["id"] != retry["motif"]["id"]
        heavy += retry["motif"]["id"] == "heavy"
    assert heavy >= 28


def test_guided_cast_keeps_distinct_people_and_exhausts_scarce_clothes_first(monkeypatch):
    lib = Library()
    lib.people = [{"id": str(i), "title": name, "prompt": name, "tags": ["green eyes"]}
                  for i, name in enumerate(("Ari", "Bo", "Cora", "Din", "Eli", "Fen", "Gail", "Hana"))]
    lib.people[-1]["tags"].append("grey boots")
    lib.clothes = [{"id": str(i), "title": name, "prompt": name, "tags": [name]}
                   for i, name in enumerate(("brown jacket", "red coat", "green blouse"))]
    lib.motifs[0]["required_zones"] = ["upper", "shoes"]
    cfg = config(people_count=5, strip_character_clothing=False)
    sources = krea_cast.prepare_sources(cfg, lib, lib)
    guided_axes = set()
    actual_draw = krea_cast._guided_draw
    def track(axis, *args):
        guided_axes.add(axis)
        return actual_draw(axis, *args)
    monkeypatch.setattr(krea_cast, "_guided_draw", track)
    session = DrawSession(session_seed=1)
    for _ in range(12):
        actors = draw(cfg, sources, session)["actors"]
        people = {actor["character"]["id"] for actor in actors}
        outfits = [actor["outfit"]["id"] for actor in actors]
        assert len(people) == 5 and "7" in people
        assert len(set(outfits[:3])) == 3 and len(set(outfits[3:])) == 2
    assert guided_axes == {"character", "clothing"}


def test_cumulative_zones_and_actual_fixed_count_filter_without_changing_selection():
    library = Library()
    library.motifs = [{**library.motifs[0], "id": str(i), **extra} for i, extra in enumerate((
        {"required_zones": ["upper", "shoes"], "people_min": 2},
        {"composition_text": ""}, {"aspects": ["square"]}, {"people_max": 1},
        {"required_zones": ["acc"]}))]
    cfg = config(character_mode="fixed", character_fixed="Ari\nMira")
    original = copy.deepcopy(cfg)
    report = krea_cast.compatibility_report(cfg, library, library)
    assert (report["total"], report["eligible"], report["error"]) == (5, 1, "")
    assert sum(report["reasons"].values()) == 4
    sources = krea_cast.prepare_sources(cfg, library, library)
    for seed in range(8):
        result = draw(cfg, sources, DrawSession(session_seed=seed))
        assert result["motif"]["id"] == "0"
        assert {a["outfit"]["id"] for a in result["actors"]} == {"0", "1"}
    assert cfg == original
    cfg["krea_cast"]["character_fixed"] = "Ari"
    sources = krea_cast.prepare_sources(cfg, library, library)
    assert [m["id"] for m in sources["motif"]] == ["3"]


def test_witness_guarantees_a_valid_draw_for_one_rare_garment_after_rules(tmp_path):
    lib = Library()
    lib.clothes += [{"id": str(i), "title": "coat", "prompt": "blue coat", "tags": ["blue coat"]} for i in range(2, 48)]
    lib.motifs[0]["required_zones"] = ["acc"]
    cfg = config()
    with pytest.raises(WorkflowError, match="服装部位不足"):
        krea_cast.prepare_sources(cfg, lib, lib)
    rules = PromptRuleStore(tmp_path / "rules.json")
    asyncio.run(rules.create({"model_profile": "krea2", "from": "black boots", "to": "gold scarf", "scopes": ["positive"]}))
    sources = krea_cast.prepare_sources(cfg, lib, lib, rules=rules)
    for seed in range(5):
        record = draw(cfg, sources, DrawSession(session_seed=seed))
        assert record["actors"][0]["outfit"]["id"] == "1"
        assert "gold scarf" in record["final_prompt"]


def test_person_off_uses_original_and_actual_aspect_without_wardrobe():
    lib = Library()
    lib.motifs[0].update(required_zones=["acc"], people_min=3, aspects=["horizontal"])
    cfg = config(character_mode="off", clothing_mode="fixed", clothing_fixed="")
    record = draw(cfg, krea_cast.prepare_sources(cfg, lib, lib), DrawSession(session_seed=0))
    assert record["motif"]["body_field"] == "text"
    assert "Original scene." in record["final_prompt"] and "window" not in record["final_prompt"]
    cfg.update(width=640, height=1024)
    with pytest.raises(WorkflowError, match="画幅不符"):
        krea_cast.prepare_sources(cfg, lib, lib)


def test_missing_zone_diagnostic_distinguishes_absence_from_a_combination_limit():
    lib = Library()
    lib.motifs[0]["required_zones"] = ["upper", "shoes"]
    cfg = config(character_mode="fixed", character_fixed="Mira")
    assert "无法同时提供上装、鞋" in krea_cast.compatibility_report(cfg, lib, lib)["error"]
    cfg["krea_cast"].update(clothing_mode="fixed", clothing_fixed="a wool coat")
    assert "服装部位不足（缺少鞋）" in krea_cast.compatibility_report(cfg, lib, lib)["error"]


def test_required_zones_check_the_complete_outfit_with_partial_framing():
    lib = Library()
    lib.motifs[0].update(required_zones=["shoes"], composition_text="Close framing. {{character}} {{outfit:upper}}")
    cfg = config(character_mode="fixed", character_fixed="Mira", clothing_mode="fixed",
                 clothing_fixed="a grey jacket and blue boots")
    sources = krea_cast.prepare_sources(cfg, lib, lib)
    result = draw(cfg, sources, DrawSession(session_seed=0))
    assert sources.report["eligible"] == 1
    assert result["actors"][0]["outfit"]["zones"]["shoes"] == ["blue boots"]
    assert "grey jacket" in result["final_prompt"] and "blue boots" not in result["final_prompt"]


def test_fixed_only_the_active_authored_body_is_validated_before_rules(tmp_path):
    lib = Library()
    cfg = config(character_mode="fixed", character_fixed="Mira", clothing_mode="off",
                 motif_mode="fixed", motif_fixed="{{unknown}}", motif_composition_fixed="{{cast}} in a studio.")
    before = copy.deepcopy(cfg)
    assert krea_cast.compatibility_report(cfg, lib, lib)["eligible"] == 1
    assert cfg == before
    cfg["krea_cast"].update(character_mode="off", motif_fixed="A studio.", motif_composition_fixed="{{unknown}}")
    assert krea_cast.compatibility_report(cfg, lib, lib)["eligible"] == 1
    rules = PromptRuleStore(tmp_path / "rules.json")
    asyncio.run(rules.create({"model_profile": "krea2", "from": "{{unknown}}", "to": "A studio.", "scopes": ["positive"]}))
    cfg["krea_cast"]["character_mode"] = "fixed"
    with pytest.raises(WorkflowError, match="未知占位符"):
        krea_cast.prepare_sources(cfg, lib, lib, rules=rules)


@pytest.fixture(scope="module")
def builtin_motifs():
    return _read_defaults(Path(__file__).resolve().parents[1] / "anima_webui" / "krea_defaults")


@pytest.mark.parametrize("profile", ["krea2", "moss_image"])
@pytest.mark.parametrize("size,aspect", [((1024, 768), "horizontal 4:3"), ((768, 1024), "vertical 3:4"),
                                         ((1024, 1024), "square 1:1")])
@pytest.mark.parametrize("count", [1, 3])
def test_builtin_compositions_across_profiles_sizes_and_casts(builtin_motifs, profile, size, aspect, count):
    rows = builtin_motifs
    library = Library()
    names = ["Fen Arbor", "Nico Vale", "Jun Alder"][:count]
    config = validate_settings({"model_profile": profile, "workbench": "random", "prompt_source": "krea_cards",
                                "width": size[0], "height": size[1], "krea_cast": {
                                    "version": 2, "character_mode": "fixed", "character_fixed": "\n".join(names),
                                    "clothing_mode": "fixed", "clothing_fixed": "a plum coat and grey boots",
                                    "motif_mode": "pool"}})
    assert len(rows) == 114
    for motif_id, item in rows.items():
        library.motifs = [{"id": motif_id, **item}]
        sources = krea_cast.prepare_sources(config, None, library)
        result = draw(config, sources, DrawSession(session_seed=91))
        prompt = result["final_prompt"]
        assert result["motif"]["id"] == motif_id
        assert result["motif"]["body_field"] == "composition_text"
        assert result["motif"]["text"] == item["text"]
        assert result["motif"]["effective_text"] == item["composition_text"]
        assert result["people_count"] == count
        assert all(prompt.count(name) == 1 for name in names), motif_id
        assert prompt.count(aspect) == 1 and prompt.count("plum coat") == count, motif_id
        assert "{{" not in prompt and "}}" not in prompt
        # Recurring fixed identities and genders in the originals must never leak into a recast scene.
        assert not re.search(r"\b(?:hatsune|miku|woman|man|girl|boy)\b|初音未来", prompt, re.I), motif_id
