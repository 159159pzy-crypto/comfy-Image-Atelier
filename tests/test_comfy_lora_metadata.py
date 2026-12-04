import json
from pathlib import Path

import pytest

from anima_webui._vendor.sd_prompt_reader.comfyui import parse_comfyui
from anima_webui.prompt_images import PromptImageStore
from test_prompt_image_metadata import graph, image_bytes


def node(kind, **inputs):
    return {"class_type": kind, "inputs": inputs}


def manager_row(name, weight):
    return {"name": name, "active": True, "strength": weight, "clipStrength": 0, "expand": True}


def mixed_graph():
    api = graph()
    api["rg"] = node("Power Lora Loader (rgthree)", model=["model", 0], clip=["model", 1],
                     lora_7={"on": True, "lora": "shared", "strength": -.5, "strengthTwo": None},
                     lora_1={"on": True, "lora": "clip", "strength": 0, "strengthTwo": -1},
                     lora_12={"on": False, "lora": "disabled", "strength": 1},
                     lora_13={"on": True, "lora": "zero", "strength": 0, "strengthTwo": 0})
    api["core"] = node("LoraLoader", model=["rg", 0], clip=["rg", 1], lora_name="shared",
                       strength_model=.25, strength_clip=0)
    api["stack1"] = node("Lora Stacker (LoraManager)", loras=[manager_row("stack1", -.1)])
    api["stack2"] = node("Lora Stacker (LoraManager)", lora_stack=["stack1", 0], loras=[manager_row("stack2", -.2)])
    api["loader"] = node("Lora Loader (LoraManager)", model=["core", 0], clip=["core", 1],
                         lora_stack=["stack2", 0], loras={"__value__": [manager_row("last", .3)]})
    api["sampler"]["inputs"]["model"] = ["loader", 0]
    api["single:positive"]["inputs"]["clip"] = ["loader", 1]
    api["single:negative"]["inputs"]["clip"] = ["loader", 1]
    api["decoy"] = node("LoraLoader", lora_name="never", strength_model=2, strength_clip=2)
    return api


def visual_graph(api, *, object_links=False):
    """Serialize a test graph like LiteGraph, using native widgets for the loaders."""
    nodes, links = [], []
    for identity, item in api.items():
        kind = item["class_type"]
        visual = {"id": identity, "type": kind, "inputs": [], "widgets_values": []}
        scalars = {}
        for name, value in item["inputs"].items():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
                link = [len(links), value[0], value[1], identity, len(visual["inputs"]), "*"]
                links.append(dict(zip(("id", "origin_id", "origin_slot", "target_id", "target_slot", "type"), link))
                             if object_links else link)
                visual["inputs"].append({"name": name, "link": link[0]})
            else:
                scalars[name] = value
        if kind == "Power Lora Loader (rgthree)":
            visual["widgets_values"] = [{}, {"type": "PowerLoraLoaderHeaderWidget"}, *scalars.values(), ""]
        elif kind in ("Lora Loader (LoraManager)", "Lora Stacker (LoraManager)"):
            rows = scalars["loras"]
            visual["widgets_values"] = [{}, "", rows.get("__value__") if isinstance(rows, dict) else rows]
        elif kind == "LoraLoader":
            visual["widgets_values"] = [scalars[k] for k in ("lora_name", "strength_model", "strength_clip")]
        else:
            visual["widgets_values_named"] = scalars
        nodes.append(visual)
    return {"nodes": nodes, "links": links}


@pytest.mark.parametrize("source", ["prompt", "workflow", "workflow-object-links"])
def test_normalized_stack_preserves_order_flags_weights_and_ports(tmp_path, source):
    data = mixed_graph()
    payload = {"prompt": data} if source == "prompt" else {"workflow": visual_graph(data, object_links=source.endswith("links"))}
    params = PromptImageStore(tmp_path).add(image_bytes(payload))["metadata"]["candidates"][0]["parameters"]
    rows = [(item["name"], item["enabled"], item["applied"], item["strength_model"], item["strength_clip"])
            for item in params["lora_entries"]]
    assert rows == [
        ("shared", True, True, -.5, -.5), ("clip", True, True, 0, -1), ("disabled", False, False, 1, 1),
        ("zero", True, False, 0, 0), ("shared", True, True, .25, 0), ("stack1", True, True, -.1, 0),
        ("stack2", True, True, -.2, 0), ("last", True, True, .3, 0),
    ]
    legacy = params["loras"]["__value__"] if source == "prompt" else params["loras"]
    assert len(legacy) == len(rows) and legacy[-1] == manager_row("last", .3)


def test_independent_clip_chain_and_distinct_sampling_branches():
    api = mixed_graph()
    api.update(graph("other", seed=77, suffix="b"))
    api["clip_only"] = node("LoraLoader", model=["model", 0], clip=["model", 1], lora_name="clip path",
                            strength_model=0, strength_clip=-.4)
    api["single:positive"]["inputs"]["clip"] = ["clip_only", 1]
    api["single:negative"]["inputs"].pop("clip")
    first, second = parse_comfyui(api)["candidates"]
    rows = first["parameters"]["lora_entries"]
    assert next(row for row in rows if row["name"] == "clip")["applied"] is False
    assert rows[-1]["name"] == "clip path" and rows[-1]["applied"]
    assert "lora_entries" not in second["parameters"]


def test_clip_only_upstream_precedes_shared_loader_once():
    data = mixed_graph()
    data["rg"]["inputs"]["clip"] = ["up", 1]
    data["up"] = node("LoraLoader", model=["model", 0], clip=["model", 1],
                      lora_name="clip upstream", strength_model=0, strength_clip=.5)
    rows = parse_comfyui(data)["candidates"][0]["parameters"]["lora_entries"]
    assert [row["name"] for row in rows][:3] == ["clip upstream", "shared", "clip"]


def test_submission_wrapper_uses_the_executed_api_graph():
    api = mixed_graph()
    result = parse_comfyui({"prompt": api, "client_id": "test", "extra_data": {"extra_pnginfo": {"workflow": {}}}})
    assert result["candidates"] == parse_comfyui(api)["candidates"]


def test_custom_loaders_with_standard_port_and_widget_layout_keep_legacy_fields():
    api = mixed_graph()
    api["core"]["class_type"] = "Custom Single LoRA"
    api["loader"]["class_type"] = "Custom LoRA List"
    params = parse_comfyui(api)["candidates"][0]["parameters"]
    assert params["loras"]["__value__"][-1] == manager_row("last", .3)
    assert [(r["name"], r["source_type"]) for r in params["lora_entries"] if r["source_type"].startswith("Custom")] == [
        ("shared", "Custom Single LoRA"), ("last", "Custom LoRA List")]


@pytest.mark.parametrize("empty", [[], {"__value__": [], "version": 1}])
def test_empty_legacy_manager_stack_round_trips(empty):
    api = graph()
    api["loader"] = node("Lora Loader (LoraManager)", model=["model", 0], loras=empty)
    api["sampler"]["inputs"]["model"] = ["loader", 0]
    assert parse_comfyui(api)["candidates"][0]["parameters"]["loras"] == empty


def test_api_wins_and_damaged_prompt_falls_back_to_workflow(tmp_path):
    api = mixed_graph()
    visual = visual_graph(api)
    ui_rg = next(row for row in visual["nodes"] if row["id"] == "rg")
    ui_rg["widgets_values"][2]["lora"] = "saved UI value"
    api["rg"]["inputs"]["lora_7"] = {"on": True, "lora": "executed", "strength": 1}
    store = PromptImageStore(tmp_path)
    for raw, expected in [(api, "executed"), ("{bad", "saved UI value")]:
        found = store.add(image_bytes({"prompt": raw, "workflow": visual}))["metadata"]
        assert found["parameters"]["lora_entries"][0]["name"] == expected
        assert bool(found["warnings"]) == isinstance(raw, str)


def test_wardrobe_prompt_matches_visual_branch_and_named_widgets_only_once(tmp_path):
    visual = visual_graph(mixed_graph())
    rg = next(n for n in visual["nodes"] if n["id"] == "rg")
    rg["widgets_values_named"] = {"lora_1": {"on": True, "lora": "named", "strength": .6}}
    result = PromptImageStore(tmp_path).add(image_bytes({"anima_v4_prompt": {"positive": "a blue bird", "negative": "blur"},
                                                         "workflow": visual}))["metadata"]
    rows = result["parameters"]["lora_entries"]
    assert [item["name"] for item in rows if item["source_type"] == "Power Lora Loader (rgthree)"] == ["named"]
    assert result["format"] == "Anima Wardrobe"


def test_bad_row_or_cycle_does_not_hide_valid_entries_or_collect_other_nodes():
    api = mixed_graph()
    api["rg"]["inputs"].update(lora_20=None, lora_21={"on": "false", "lora": "bad", "strength": 1},
                               lora_22={"on": True, "lora": "inf", "strength": float("inf")})
    api["stack1"]["inputs"]["lora_stack"] = ["stack2", 0]
    api["unusable"] = {"class_type": [], "inputs": []}
    parsed = parse_comfyui(api)
    assert parsed["warnings"]
    names = [row["name"] for row in parsed["candidates"][0]["parameters"]["lora_entries"]]
    assert "shared" in names and not {"bad", "inf", "never"}.intersection(names)
    with pytest.raises(ValueError):
        parse_comfyui([])


def test_bypass_mute_and_unwired_links_limit_visual_reach():
    ui = visual_graph(mixed_graph())
    by_id = {row["id"]: row for row in ui["nodes"]}
    rg = by_id["rg"]
    rg.update(mode=4, outputs=[{"type": "MODEL"}, {"type": "CLIP"}])
    for port in rg["inputs"]:
        port["type"] = port["name"].upper()
    rows = parse_comfyui(ui)["candidates"][0]["parameters"]["lora_entries"]
    assert [r["source_node"] for r in rows] == ["core", "stack1", "stack2", "loader"]
    by_id["out"]["mode"] = 2
    assert not parse_comfyui(ui)["candidates"]
    by_id["out"]["mode"] = 0
    by_id["out"]["inputs"][0]["link"] = 9999
    assert not parse_comfyui(ui)["candidates"]


def test_preview_only_output_and_ambiguous_model_switch_exclude_unused_loras():
    data = mixed_graph()
    data["out"]["class_type"] = "PreviewImage"
    data.update(graph("no output", suffix="unused"))
    del data["outunused"]
    data["switch"] = node("UnknownModelChooser", model=["rg", 0], model_2=["decoy", 0])
    data["sampler"]["inputs"]["model"] = ["switch", 0]
    for key in ("single:positive", "single:negative"):
        data[key]["inputs"].pop("clip")
    parsed = parse_comfyui(data)
    assert len(parsed["candidates"]) == 1 and parsed["warnings"]
    assert "lora_entries" not in parsed["candidates"][0]["parameters"]


def test_real_v2_ui_subgraphs_resolve_selected_model_and_clip_stack(tmp_path):
    path = Path(__file__).resolve().parents[1] / "templates" / "workflow_ui_v2.json"
    workflow = json.loads(path.read_text(encoding="utf-8"))
    by_id = {n["id"]: n for n in workflow["nodes"]}
    for key, mode in ((299, 0), (691, 0), (701, 2)):
        by_id[key]["mode"] = mode
    by_id[168]["widgets_values"] = ["garden"]
    for key, name in ((72, "primary"), (243, "secondary")):
        by_id[key]["widgets_values"][2] = [manager_row(name, .6)]
    selection = next(group for group in workflow["definitions"]["subgraphs"] if group["id"] == by_id[299]["type"])
    toggle = next(n for n in selection["nodes"] if n["id"] == 750)
    for enabled, expected in ((False, "primary"), (True, "secondary")):
        toggle["widgets_values"] = [enabled]
        parsed = PromptImageStore(tmp_path).add(image_bytes({"workflow": workflow}))["metadata"]
        assert parsed["text"] == "garden"
        assert [row["name"] for row in parsed["parameters"]["lora_entries"]] == [expected]
