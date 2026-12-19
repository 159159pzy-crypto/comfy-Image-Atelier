"""Preserve the v2 loader controls in the editable graph of a native dispatch."""
from __future__ import annotations

import copy

from .pipeline_v3 import refresh_submission_workflow
from .workflow import V2_CLIP_ID, V2_UNET_ID, V2_VAE_ID

# Ordered output ports of the bundled loader group, not of a SeedVR2 repair.
_LOADERS = (V2_UNET_ID, V2_CLIP_ID, V2_VAE_ID)
_GROUP = int(V2_UNET_ID.split(":")[0])
_CONTROLS = ((V2_UNET_ID, "unet_name"), (V2_CLIP_ID, "clip_name"),
             (V2_VAE_ID, "vae_name"), (V2_CLIP_ID, "type"))


def prepare_native_v2(payload: dict, template: dict) -> None:
    """Project the actual prompt, keeping the three active loader widgets grouped.

    Bare template callers still receive the historical editor. That editor also
    contains interactive and disconnected branches, unsuitable for a PNG of the
    actual dispatch. Reuse only the loader group, wiring it to the new graph.
    """
    png = payload["extra_data"]["extra_pnginfo"]
    if "pipeline_api_ids" in png["workflow"]["extra"]:
        return  # Already projected, e.g. zero-negative or a pruned debug node.
    refresh_submission_workflow(payload, template)
    ui = png["workflow"]
    ids = ui["extra"]["pipeline_api_ids"]
    rows = {n["properties"]["pipeline_api_id"]: n for n in ui["nodes"]}
    original = next((n for n in template["nodes"] if n["id"] == _GROUP), None)
    if not original or str(_GROUP) in ids or not set(_LOADERS) <= rows.keys():
        return  # Reduced templates need the ordinary flat projection.
    group = next((g for g in template.get("definitions", {}).get("subgraphs", [])
                  if g["id"] == original["type"]), None)
    if not group or {f"{_GROUP}:{n['id']}" for n in group["nodes"]} != set(_LOADERS):
        return
    outer, group = copy.deepcopy((original, group))
    outer["pos"] = rows[V2_UNET_ID]["pos"]
    outer["properties"].pop("aaaliceControlHostId", None)
    slots = {}
    for inner in group["nodes"]:
        key = f"{_GROUP}:{inner['id']}"
        active = rows[key]
        slot = _LOADERS.index(key)
        slots[active["id"]] = slot
        inner["properties"] = active["properties"]
        inner["widgets_values"] = active["widgets_values"]
        outer["outputs"][slot]["links"] = active["outputs"][0]["links"]
        group["outputs"][slot]["linkIds"] = inner["outputs"][0]["links"].copy()
        del ids[str(active["id"])]
        ids[key] = key
    for link in ui["links"]:
        if link[1] in slots:
            link[1:3] = [_GROUP, slots[link[1]]]
    ui["nodes"] = [outer, *(n for n in ui["nodes"] if n["id"] not in slots)]
    ui["definitions"] = {"subgraphs": [group]}
    ui["last_node_id"] = max(_GROUP, ui["last_node_id"])


def _check_controls(outer: dict, group: dict) -> None:
    """A displayed combo must drive the loader input it claims to edit."""
    proxies = outer["properties"]["proxyWidgets"]
    edges = {edge["id"]: edge for edge in group["links"]}
    controls = {(f"{_GROUP}:{node['id']}", pin["name"]): (slot, pin)
                for node in group["nodes"] for slot, pin in enumerate(node["inputs"])}
    if (len(edges) != len(group["links"]) or len(edges) != len(_LOADERS) + len(_CONTROLS)
            or len(proxies) != len(group["inputs"]) or len(proxies) != len(_CONTROLS)
            or controls.keys() != set(_CONTROLS)):
        raise ValueError("模型加载分组缺少控件或连接")
    for index, (key, name) in enumerate(_CONTROLS):
        slot, pin = controls[key, name]
        port = group["inputs"][index]
        wire = edges[pin["link"]]
        if (proxies[index] != [key.split(":")[1], name] or port["name"] != name
                or not pin["type"] == port["type"] == wire["type"] == "COMBO"
                or port["linkIds"] != [wire["id"]] or pin["widget"]["name"] != name
                or wire["origin_id"] != group["inputNode"]["id"] or wire["origin_slot"] != index
                or f"{_GROUP}:{wire['target_id']}" != key or wire["target_slot"] != slot):
            raise ValueError("模型加载控件与实际输入不一致")


def visible_graph(ui: dict) -> tuple[list, list]:
    """Resolve grouped MODEL/CLIP/VAE ports to the loader ids used by graphToPrompt."""
    mapping = ui["extra"]["pipeline_api_ids"]
    if V2_UNET_ID not in mapping:
        return ui["nodes"], ui["links"]
    outer, = (n for n in ui["nodes"] if n["id"] == _GROUP)
    group, = ui["definitions"]["subgraphs"]
    if (outer["mode"] != 0 or outer["inputs"] or outer["widgets_values"] or outer["type"] != group["id"]
            or len(group["nodes"]) != len(_LOADERS) or any(mapping[k] != k for k in _LOADERS)):
        raise ValueError("模型加载分组与实际加载器不一致")
    _check_controls(outer, group)
    nodes = [n for n in ui["nodes"] if n is not outer]
    for inner in group["nodes"]:
        key = f"{_GROUP}:{inner['id']}"
        slot = _LOADERS.index(key)
        wire, = (edge for edge in group["links"] if edge["origin_id"] == inner["id"])
        socket = outer["outputs"][slot]
        port = group["outputs"][slot]
        if (wire["target_id"] != group["outputNode"]["id"] or wire["origin_slot"] != 0
                or wire["target_slot"] != slot or port["linkIds"] != [wire["id"]]
                or inner["outputs"][0]["links"] != [wire["id"]]
                or not wire["type"] == socket["type"] == port["type"] == inner["outputs"][0]["type"]):
            raise ValueError("模型加载分组的输出连接不一致")
        nodes.append({**inner, "id": key, "outputs": [socket]})
    links = []
    for edge in ui["links"]:
        link, origin, slot, target, index, kind = edge
        if origin == _GROUP:
            if type(slot) is not int or not 0 <= slot < len(_LOADERS):
                raise ValueError("模型加载分组的输出编号无效")
            edge = [link, _LOADERS[slot], 0, target, index, kind]
        links.append(edge)
    return nodes, links
