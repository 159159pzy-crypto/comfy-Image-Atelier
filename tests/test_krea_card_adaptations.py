import asyncio
import copy
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from anima_webui import krea_cast
from anima_webui.catalog import PromptCatalog
from anima_webui.catalog_natural_text import CatalogNaturalTextStore
from anima_webui.custom_prompts import CustomPromptStore
from anima_webui.prompt_rules import PromptRuleStore
from anima_webui.server import create_app
from test_server import APP_DIR, FakeComfy, _write_fake_tools


def test_builtin_editor_updates_both_profiles_and_survives_restart(tmp_path):
    tools = _write_fake_tools(tmp_path)
    original = (tools / "js" / "clothing_data.js").read_bytes()

    async def run():
        for initial in (True, False):
            app = create_app(app_dir=APP_DIR, data_dir=tmp_path / "data", comfy=FakeComfy(), anima_tools_dir=tools)
            async with TestClient(TestServer(app)) as client:
                if initial:
                    current = (await (await client.get("/api/pools/clothing")).json())["items"][0]
                    response = await client.put("/api/catalog/natural-text", json={
                        "id": "clothing:coat", "natural_text": "A fitted denim jacket.",
                        "entry_revision": current["entry_revision"]})
                    assert response.status == 200, await response.text()
                    assert (await response.json())["item"]["prompt"] == "red coat"
                    stale = await client.put("/api/catalog/natural-text", json={
                        "id": "clothing:coat", "natural_text": "Stale.", "entry_revision": current["entry_revision"]})
                    assert stale.status == 409
                # Krea's picker requests the shared Anima catalog explicitly.
                for profile in ("anima", "moss_image"):
                    response = await client.post("/api/pools/clothing/query", json={"model_profile": profile, "krea_cast": True})
                    assert response.status == 200, await response.text()
                    item = (await response.json())["items"][0]
                    assert item["natural_text"] == "A fitted denim jacket."
                    assert item["id"] == "clothing:coat" and item["tags"] == ["red coat"]
                if not initial:
                    response = await client.put("/api/catalog/natural-text", json={
                        "id": "clothing:coat", "natural_text": "", "entry_revision": item["entry_revision"]})
                    assert (await response.json())["item"]["natural_text"] == ""
                    response = await client.put("/api/catalog/natural-text", json={
                        "id": "pose:stand", "natural_text": "A pose."})
                    assert response.status == 400
                    response = await client.put("/api/catalog/natural-text", json={
                        "id": "clothing:coat", "natural_text": "\ud800"})
                    assert response.status == 400

    asyncio.run(run())
    assert (tools / "js" / "clothing_data.js").read_bytes() == original


def test_builtin_edit_does_not_mutate_queued_sources(tmp_path):
    catalog = PromptCatalog(tmp_path, _write_fake_tools(tmp_path))
    old = catalog.selected_records("clothing", {"mode": "all"})[0]
    store = CatalogNaturalTextStore(tmp_path / "text.json", catalog)
    asyncio.run(store.update(old["id"], "Blue trousers."))
    assert "natural_text" not in old
    assert catalog.get(old["id"])["natural_text"] == "Blue trousers."


@pytest.mark.parametrize("file_format", ["json", "csv"])
def test_custom_adapter_roundtrips_and_anima_keeps_source(tmp_path, file_format):
    catalog = PromptCatalog(tmp_path, _write_fake_tools(tmp_path))
    store = CustomPromptStore(tmp_path / "custom.json", catalog)
    _, _, template = store.template("clothing", file_format)
    rows = store.preview_import(file_format, template.decode("utf-8-sig"), "clothing", "Imported")["rows"]
    asyncio.run(store.commit_import(rows, "clothing", bundle_name="Imported"))
    reloaded = CustomPromptStore(tmp_path / "custom.json", catalog).list("clothing")[0]
    adapted = reloaded["natural_text"]
    item = catalog.get(reloaded["id"])
    assert krea_cast.materialize_card("clothing", item, {"model_profile": "moss_image"})["text"] == adapted
    assert item["tags"] == ["oversized hoodie", "pleated skirt", "casual outfit"]
    assert json.loads(store.path.read_text(encoding="utf-8"))["items"][0]["natural_text"] == adapted


def test_field_rules_preserve_confirmed_identity_and_original_wardrobe(tmp_path):
    item = {"id": "char", "title": "Mira", "trigger": ["Mira", "Blue Coat"], "character_status": "ready",
            "character_parts": [{"role": "trigger", "text": "Mira"}, {"role": "trigger", "text": "Blue Coat"},
                                {"role": "feature", "text": "silver earrings"}, {"role": "feature", "text": "green jacket"}],
            "natural_text": "A cartographer at work.", "prompt": "Mira, Blue Coat, silver earrings, green jacket"}
    settings = {"model_profile": "krea2"}
    rules = PromptRuleStore(tmp_path / "rules.json")
    for before, after in ((item["natural_text"], "A pianist at work."), ("green jacket", "navy coat"),
                          ("A pianist at work.", "A surveyor.")):
        asyncio.run(rules.create({"from": before, "to": after, "model_profile": "krea2", "scopes": ["positive"]}))
    card = krea_cast.materialize_card("character", item, settings, rules)
    assert card["name"] == "Mira" and card["source_text"] == item["prompt"]
    assert all(word in card["text"] for word in ("A pianist at work.", "Mira", "Blue Coat", "silver earrings"))
    assert "surveyor" not in card["text"] and "jacket" not in card["text"]
    assert card["original_outfit"]["zones"]["upper"] == ["navy coat"]
    assert card["natural_text"] == item["natural_text"]
    assert card["confirmed_triggers"] == card["effective_triggers"] == ["Mira", "Blue Coat"]
    assert card["signature_accessories"] == ["silver earrings"]
    assert all("jacket" not in value and "earrings" not in value for value in card["appearance"])


@pytest.mark.parametrize("body,expected", [
    ("Mira studies a painting of Mira.", "Noa studies a painting of Mira."),
    ("At the gallery, Mira studies a painting of Mira.", "At the gallery, Noa studies a painting of Mira."),
    ("A painter studies a portrait of Mira.", "Noa. A painter studies a portrait of Mira."),
    ("Mira Chen is standing outside.", "Noa. Mira Chen is standing outside."),
])
def test_renamed_subject_updates_only_its_own_name_anchor(tmp_path, body, expected):
    item = {"id": "char", "title": "Mira", "builtin": True, "trigger": ["mira", "Signal"],
            "tags": ["green eyes", "silver earrings", "navy coat"], "natural_text": body, "prompt": "mira"}
    rules = PromptRuleStore(tmp_path / "rules.json")
    asyncio.run(rules.create({"from": "mira", "to": "Noa", "model_profile": "krea2", "scopes": ["positive"]}))
    card = krea_cast.materialize_card("character", item, {"model_profile": "krea2"}, rules)
    assert card["name"] == "Noa" and expected in card["text"]
    assert card["confirmed_triggers"] == ["mira", "Signal"]
    assert card["effective_triggers"] == ["Noa", "Signal"]
    assert card["signature_accessories"] == ["silver earrings"]
    assert card["original_outfit"]["text"] == "navy coat"


def test_fixed_metadata_and_uncertain_regions_are_kept_separate():
    person = krea_cast._fixed_person("Mira, green eyes, silver earrings, watches someone wearing a blue jacket")
    assert person["confirmed_triggers"] == [] and person["signature_accessories"] == ["silver earrings"]
    assert "green eyes" in person["appearance"] and person["original_outfit"]["text"] == ""
    assert person["uncertain_wardrobe_zones"] == ["upper"]
    recipe = {"version": 2, "actors": [{"character": person, "outfit": person["original_outfit"]}],
              "motif": {"text": "", "effective_text": "{{cast}}"}, "extra_prompt": "",
              "strip_character_clothing": True, "clothing_mode": "off"}
    record = krea_cast._assemble(recipe, {"width": 800, "height": 600})["selected"]["krea_cast"][0]
    assert any("归属不明确（上装）" in warning for warning in record["warnings"])
    assert "watches someone wearing a blue jacket" in record["final_prompt"]


@pytest.mark.parametrize("slots,missing", [
    ("{{character}}", "outfit"), ("{{outfit}}", "character"), ("{{outfit:upper}}", "character"),
    ("{{name}} in {{aspect}}", "cast"),
])
@pytest.mark.parametrize("cast_version", [1, 2])
def test_new_slot_contents_are_independent_with_single_completion(slots, missing, cast_version):
    person = krea_cast._fixed_person("Mira, silver hair, red coat")
    outfit = {"text": "a blue jacket and black boots", "zones": {"upper": ["a blue jacket"], "shoes": ["black boots"]}}
    recipe = {"version": cast_version, "actors": [{"character": person, "outfit": outfit}],
              "motif": {"effective_text": slots, "text": "Standalone.", "body_field": "composition_text",
                        "composition_version": 2}, "extra_prompt": "", "strip_character_clothing": True, "clothing_mode": "pool"}
    modern = krea_cast._assemble(copy.deepcopy(recipe), {"width": 800, "height": 600})["selected"]["krea_cast"][0]
    assert modern["final_prompt"].count("silver hair") == modern["final_prompt"].count("blue jacket") == 1
    assert "silver hair" in modern["actors"][0]["written"]["character"]
    assert any("blue jacket" in value for value in modern["actors"][0]["written"]["clothing"].values())
    assert "{{" not in modern["final_prompt"] and missing in modern["fragments"]
    if "character" in modern["fragments"]:
        assert "blue jacket" not in modern["fragments"]["character"]
    if slots == "{{outfit:upper}}":
        assert "black boots" not in modern["final_prompt"]
        assert "silver hair" not in modern["fragments"]["outfit:upper"]
    old = {**recipe, "motif": {**recipe["motif"], "composition_version": 1}}
    legacy = krea_cast._assemble(old, {"width": 800, "height": 600})["selected"]["krea_cast"][0]
    if slots == "{{character}}":
        assert "blue jacket" in legacy["fragments"]["character"]
