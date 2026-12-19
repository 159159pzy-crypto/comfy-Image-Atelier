"""Native v2 dispatch must export the active graph, not the interactive template."""
import copy
import json
from pathlib import Path

import pytest

from anima_webui.native_v2_workflow import prepare_native_v2
from anima_webui.pipeline_v3 import attached_nodes
from anima_webui.workflow import WorkflowTemplates, default_settings_for_profile, validate_settings
from anima_webui.workflow_requirements import submission_issues


@pytest.fixture(scope="module")
def templates():
    return WorkflowTemplates.load(Path(__file__).resolve().parents[1] / "templates")


def render(templates, bench="random", *, mode="normal", reference=False):
    settings = default_settings_for_profile("anima", bench)
    for stage in settings["upscalers"].values():
        stage["enabled"] = False
    settings.update(pipeline_version=2, base_mode=mode, width=704, height=976,
                    extra_prompt="stone", lora_managed_triggers=["sky"], negative_prompt="fog",
                    loras=[{"filename": "sky.safetensors", "enabled": True, "strength": 0.65}])
    settings["single"]["positive_prompt"] = "sky, stone"
    if mode == "dual_sampler":
        settings["upscalers"]["seedvr2"]["enabled"] = True
    runtime = None
    if reference:
        settings["generation_mode"] = "img2img"
        settings["single"]["input_image_id"] = "a" * 32
        runtime = {"input_image": "sample/stone.png", "input_image_id": settings["single"]["input_image_id"]}
    settings = validate_settings(settings)
    payload = templates.submission(settings, 42, 23, "test", "native", 1,
                                   resolved_prompt_full="sky, stone", resolved_resources=True, single_runtime=runtime)
    return payload, settings


@pytest.mark.parametrize("bench,mode,reference", [
    ("random", "normal", False),
    ("random", "dual_sampler", False),
    ("single", "dual_sampler", False),
    ("single", "normal", True),
])
def test_selected_branches_and_grouped_loaders_survive_native_projection(templates, bench, mode, reference):
    payload, settings = render(templates, bench, mode=mode, reference=reference)
    prompt = copy.deepcopy(payload["prompt"])
    prepare_native_v2(payload, templates.ui)
    ui = payload["extra_data"]["extra_pnginfo"]["workflow"]
    assert payload["prompt"] == prompt == ui["extra"]["pipeline"]["api_prompt"]
    assert set(ui["extra"]["pipeline_api_ids"].values()) == prompt.keys()
    assert submission_issues(payload, settings, {}) == []
    owners = attached_nodes(ui)
    rows = {node["properties"]["pipeline_api_id"]: node for node in owners.values()
            if "pipeline_api_id" in node["properties"]}
    for key, prop in [("167:56", "unet_name"), ("167:57", "clip_name"), ("167:58", "vae_name")]:
        assert rows[key] is owners[key]
        assert owners[key]["widgets_values"][0] == prompt[key]["inputs"][prop]
    if bench == "random":
        assert rows["72"]["widgets_values"][1] == "sky"
        assert rows["72"]["widgets_values"][2] == prompt["72"]["inputs"]["loras"]["__value__"]
        assert rows["72"]["widgets_values"][2][0]["strength"] == 0.65
        assert rows["1010:995"]["widgets_values"][0] == "sky, stone"
        size = json.loads(prompt["76"]["inputs"]["resolution_json"])
        assert rows["76"]["properties"]["resolutionPresetState"] == {**size, "alignment": 8}
    else:
        assert ui["extra"]["single_workbench"]["api_prompt"] == prompt
    if reference:
        assert [n["widgets_values"][0] for n in ui["nodes"] if n["type"] == "LoadImage"] == ["sample/stone.png"]
    if mode == "dual_sampler":
        assert sum(n["type"] == "KSamplerAdvanced" for n in ui["nodes"]) == 2
        assert rows["712:716"]["widgets_values"][0] == settings["upscalers"]["seedvr2"]["model_name"]
        assert rows["712:719"]["widgets_values"][-1] == prompt["712:719"]["inputs"]["scale_method"]


def test_only_stale_template_canvas_and_bookmark_fields_are_discarded(templates):
    payload, settings = render(templates, "single")
    extra = payload["extra_data"]["extra_pnginfo"]["workflow"]["extra"]
    extra["aaaliceSidebar"] = {"pages": ["personal"]}
    extra["custom"] = {"name": "retained"}
    prepare_native_v2(payload, templates.ui)
    current = payload["extra_data"]["extra_pnginfo"]["workflow"]["extra"]
    assert current["aaaliceSidebar"] == extra["aaaliceSidebar"]
    assert current["custom"] == extra["custom"]
    assert current["single_workbench"] == extra["single_workbench"]
    assert not current.keys() & {"ds", "aaaliceSidebarPresets", "aaaliceGroupNavigation"}
    assert templates.ui["extra"]["ds"] == extra["ds"]
    assert submission_issues(payload, settings, {}) == []


@pytest.mark.parametrize("bench,version", [("single", 2), ("random", 2), ("single", 5), ("random", 5)])
def test_literal_text_survives_editor_projection_and_tampering_is_rejected(templates, bench, version):
    from anima_webui.pipeline_v3 import refresh_submission_workflow

    payload, settings = render(templates, bench)
    settings["pipeline_version"] = version
    if version == 5:
        payload = templates.submission(settings, 42, 23, "test", "latest", 1, resolved_prompt_full="stone",
                                       resolved_resources=True)
    graph = payload["prompt"]
    encoders = [key for key, node in graph.items() if node["class_type"] == "CLIPTextEncode"]
    assert len(encoders) >= 2
    for i, key in enumerate(encoders):
        graph[key]["inputs"]["text"] = ("stone {blue|red}" if i % 2 else "fog // dusk\n" + r"sky \| cloud")
    original = copy.deepcopy(graph)
    if version == 2:
        prepare_native_v2(payload, templates.ui)
    else:
        refresh_submission_workflow(payload, templates.ui)
    ui = payload["extra_data"]["extra_pnginfo"]["workflow"]
    assert graph == original == ui["extra"]["pipeline"]["api_prompt"]
    assert submission_issues(payload, settings, {}) == []
    rows = {node["id"]: node for node in ui["nodes"]}
    for key in encoders:
        owner = next(n for n in rows.values() if n["properties"].get("pipeline_api_id") == key)
        slot, = [i for i, pin in enumerate(owner["inputs"]) if pin["name"] == "text"]
        link, = [edge for edge in ui["links"] if edge[3:5] == [owner["id"], slot]]
        control = rows[link[1]]
        assert control["type"] == "PrimitiveStringMultiline"
        assert str(control["id"]) in ui["extra"]["pipeline_widget_ids"]
        assert control["widgets_values"] == [original[key]["inputs"]["text"]]
        assert link[2] == 0 and link[5] == "STRING"
        assert owner["widgets_values"] == [""]
    control["widgets_values"][0] = "silently rewritten"
    assert submission_issues(payload, settings, {})


@pytest.mark.parametrize("literal", ["a {stone}", "fog /* stone */", "https://example.invalid", r"rock \| sky"])
def test_dynamic_prompt_syntax_is_literal_only_on_the_editable_copy(literal):
    from anima_webui.pipeline_v3 import editable_graph

    source = {"a": {"class_type": "CLIPTextEncode", "inputs": {"text": literal}},
              "b": {"class_type": "CLIPTextEncode", "inputs": {"text": "simple text"}}}
    projected = editable_graph(source)
    ref, port = projected["a"]["inputs"]["text"]
    assert port == 0 and projected[ref]["inputs"]["value"] == literal
    assert source["a"]["inputs"]["text"] == literal
    assert projected["b"] == source["b"]
    assert editable_graph(projected) == projected


def test_rebuilding_attachment_drops_retired_text_controls(templates):
    from anima_webui.pipeline_v3 import refresh_submission_workflow

    payload, settings = render(templates, "single")
    graph = payload["prompt"]
    text = next(n["inputs"] for n in graph.values() if n["class_type"] == "CLIPTextEncode")
    text["text"] = "fog // dusk"
    prepare_native_v2(payload, templates.ui)
    png = payload["extra_data"]["extra_pnginfo"]
    assert png["workflow"]["extra"]["pipeline_widget_ids"]
    text["text"] = "ordinary text"
    refresh_submission_workflow(payload, templates.ui)
    assert "pipeline_widget_ids" not in png["workflow"]["extra"]
    assert submission_issues(payload, settings, {}) == []


def test_foreign_template_group_id_uses_an_intact_flat_graph(templates):
    payload, settings = render(templates)
    alternate = copy.deepcopy(templates.ui)
    next(n for n in alternate["nodes"] if n["id"] == 167)["id"] = 123456
    prepare_native_v2(payload, alternate)
    ui = payload["extra_data"]["extra_pnginfo"]["workflow"]
    assert "definitions" not in ui
    assert all(str(n["id"]) in ui["extra"]["pipeline_api_ids"] or
               str(n["id"]) in ui["extra"]["pipeline_widget_ids"] for n in ui["nodes"])
    assert submission_issues(payload, settings, {}) == []


@pytest.mark.parametrize("change", [
    "loader", "slot", "group", "wire", "widgets", "missing_mapping", "missing_link",
    "missing_input", "missing_proxy", "proxy_source", "proxy_type", "edge", "extra_input",
    "negative_port", "negative_target",
])
def test_corrupt_group_is_rejected_even_with_an_intact_api_copy(templates, change):
    payload, settings = render(templates, "single", reference=True)
    prepare_native_v2(payload, templates.ui)
    ui = payload["extra_data"]["extra_pnginfo"]["workflow"]
    assert submission_issues(payload, settings, {}) == []
    outer = next(n for n in ui["nodes"] if n["id"] == 167)
    group, = ui["definitions"]["subgraphs"]
    if change == "loader":
        attached_nodes(ui)["167:56"]["widgets_values"][0] = "other.safetensors"
    elif change == "slot":
        group["links"][0]["target_slot"] = 2
    elif change == "group":
        del ui["definitions"]
    elif change == "wire":
        group["outputs"][0]["linkIds"] = []
    elif change == "widgets":
        del outer["widgets_values"]
    elif change == "missing_mapping":
        del ui["extra"]["pipeline_api_ids"]
    elif change == "missing_link":
        group["links"].pop()
    elif change == "missing_input":
        del attached_nodes(ui)["167:56"]["inputs"]
    elif change == "missing_proxy":
        outer["properties"]["proxyWidgets"].pop()
    elif change == "proxy_source":
        group["links"][-1]["origin_slot"] = 0
    elif change == "proxy_type":
        group["inputs"][0]["type"] = "IMAGE"
    elif change == "edge":
        next(link for link in ui["links"] if link[1] == 167)[2] = 1
    elif change == "extra_input":
        outer["inputs"].append({"name": "override", "link": 1})
    elif change == "negative_port":
        next(link for link in ui["links"] if link[1:3] == [167, 2])[2] = -1
    elif change == "negative_target":
        sink = next(n for n in ui["nodes"] if n["type"] == "SaveImage")
        next(link for link in ui["links"] if link[3] == sink["id"])[4] = -1
    assert ui["extra"]["pipeline"]["api_prompt"] == payload["prompt"]
    assert "workflow_mismatch" in {issue["code"] for issue in submission_issues(payload, settings, {})}
