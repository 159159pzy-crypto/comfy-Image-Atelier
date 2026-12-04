"""Translate serialized UI ports and widgets into the API parser's input graph."""
from __future__ import annotations

from .comfyui_loras import MANAGER, RGTHREE, STACKER
from .formats import MAX_GRAPH_DEPTH, MAX_GRAPH_NODES, MetadataError

# Positional widgets for older workflows which predate named widget values.
WIDGETS = {
    "CLIPTextEncode": ("text",), "CLIPTextEncodeSDXLRefiner": ("ascore", "width", "height", "text"),
    "CLIPTextEncodeSDXL": ("width", "height", "crop_w", "crop_h", "target_width", "target_height", "text_g", "text_l"),
    "CheckpointLoaderSimple": ("ckpt_name",), "UNETLoader": ("unet_name",),
    "LoraLoader": ("lora_name", "strength_model", "strength_clip"),
    "LoraLoaderModelOnly": ("lora_name", "strength_model"),
    "KSampler": ("seed", None, "steps", "cfg", "sampler_name", "scheduler", "denoise"),
    "KSamplerAdvanced": ("add_noise", "noise_seed", None, "steps", "cfg", "sampler_name", "scheduler",
                         "start_at_step", "end_at_step", "return_with_leftover_noise"),
    "ConditionalSaveImage": ("enabled",), "ComfySwitchNode": ("switch",),
    "RandomNoise": ("noise_seed",), "KSamplerSelect": ("sampler_name",),
    "BasicScheduler": ("scheduler", "steps", "denoise"), "CFGGuider": ("cfg",),
    "PrimitiveInt": ("value",), "PrimitiveFloat": ("value",), "PrimitiveNode": ("value",),
    "PrimitiveString": ("value",), "PrimitiveStringMultiline": ("value",), "PrimitiveBoolean": ("value",),
    "Text Multiline": ("text",), "String": ("text",), "CR Seed": ("seed",), "PromptSelector": ("text",),
    "StringConcatenate": ("string_a", "string_b", "delimiter"), "ComfyMathExpression": ("expression",),
}


def _array(value):
    return value if isinstance(value, list) else []


def _valid_id(value):
    return type(value) in (int, str)


def _widgets(kind, node):
    raw = node.get("widgets_values")
    named = node.get("widgets_values_named")
    positional = _array(raw)
    values = {k: v for k, v in zip(WIDGETS.get(kind, ()), positional) if k}
    named_loras = isinstance(named, dict) and any(key.lower().startswith("lora_") for key in named)
    if kind == RGTHREE and not named_loras:
        values.update({f"lora_{i}": row for i, row in enumerate(positional) if isinstance(row, dict) and "lora" in row})
    elif kind in (MANAGER, STACKER) and len(positional) > 2:
        values["loras"] = positional[2]
    for mapping in (raw, named):
        if isinstance(mapping, dict):
            values.update(mapping)
    return values


def workflow_graph(workflow, output_kinds):
    """Expand subgraph instances by scoped ID and connect only their wired ports."""
    definitions = workflow.get("definitions")
    subgraphs = {sub["id"]: sub for sub in _array(definitions.get("subgraphs") if isinstance(definitions, dict) else None)
                 if isinstance(sub, dict) and isinstance(sub.get("id"), str)}
    graph, aliases, connections = {}, {}, {}
    setters, getters = {}, []
    missing = object()  # An unbound subgraph input uses the inner widget's saved value.
    remaining = MAX_GRAPH_NODES
    wire_budget = MAX_GRAPH_NODES * 12
    # The sampler-only fallback is useful for minimal graphs. A workflow with
    # a muted output, including inside a group, must not expose unrelated samplers.
    has_output = any(isinstance(n, dict) and isinstance(n.get("type"), str) and n["type"] in output_kinds
                     for group in (workflow, *subgraphs.values()) for n in _array(group.get("nodes")))

    def flatten(group, scope, ancestry, outer=None, instance=None):
        nonlocal remaining, wire_budget
        rows = _array(group.get("nodes"))
        remaining -= len(rows) + 1
        edges = _array(group.get("links"))
        wire_budget -= len(edges)
        if remaining < 0 or wire_budget < 0 or len(ancestry) >= MAX_GRAPH_DEPTH:
            raise MetadataError("ComfyUI 子图超过节点或连接数量限制")

        def identity(value):
            return scope + str(value).replace("%", "%25").replace(":", "%3A")

        links = {}
        for edge in edges:
            if isinstance(edge, dict):
                edge = [edge.get(key) for key in ("id", "origin_id", "origin_slot", "target_id", "target_slot")]
            if (not isinstance(edge, list) or len(edge) < 5 or not all(_valid_id(edge[i]) for i in (0, 1, 3))
                    or not all(type(edge[i]) is int and edge[i] >= 0 for i in (2, 4))):
                continue
            key, src, port, dst, slot = edge[:5]
            links[str(key)] = ([identity(src), port], str(dst), slot) if str(key) not in links else None
        if instance is not None:
            input_node = group["inputNode"].get("id", -10) if isinstance(group.get("inputNode"), dict) else -10
            output_node = group["outputNode"].get("id", -20) if isinstance(group.get("outputNode"), dict) else -20
            for index, port in enumerate(_array(group.get("inputs"))):
                if isinstance(port, dict) and isinstance(port.get("name"), str):
                    aliases[identity(input_node), index] = outer.get(port["name"], missing)
            for index, port in enumerate(_array(group.get("outputs"))):
                if not isinstance(port, dict):
                    continue
                sources = [link[0] for k in _array(port.get("linkIds")) if _valid_id(k)
                           and (link := links.get(str(k))) and link[1:] == (str(output_node), index)]
                if sources and all(source == sources[0] for source in sources):
                    aliases[instance, index] = sources[0]
        used = set()
        for row in rows:
            if not isinstance(row, dict) or not _valid_id(row.get("id")) or not isinstance(row.get("type"), str):
                continue
            key, kind = identity(row["id"]), row["type"]
            if key in used:
                raise MetadataError("ComfyUI 子图包含重复节点编号")
            used.add(key)
            values = _widgets(kind, row)
            wires = {}
            ports = [port for port in _array(row.get("inputs")) if isinstance(port, dict)]
            for slot, port in enumerate(_array(row.get("inputs"))):
                if not isinstance(port, dict) or not isinstance(name := port.get("name"), str) or port.get("link") is None:
                    continue
                link = links.get(str(port["link"]))
                wires[name] = link[0] if link and link[1:] == (str(row["id"]), slot) else None
            mode = row.get("mode", 0)
            if mode == 4:
                for i, output in enumerate(_array(row.get("outputs"))):
                    if isinstance(output, dict):
                        matching = [wires[p["name"]] for p in ports if p.get("type") == output.get("type")
                                    and isinstance(p.get("name"), str) and p["name"] in wires]
                        if len(matching) == 1:
                            aliases[key, i] = matching[0]
                continue
            if mode == 2:
                continue
            if kind in subgraphs:
                if kind in ancestry:
                    raise MetadataError("ComfyUI 子图递归引用")
                widgets = [p["name"] for p in ports if isinstance(p.get("widget"), dict) and isinstance(p.get("name"), str)]
                positional = _array(row.get("widgets_values"))
                if len(widgets) == len(positional):
                    for name, value in zip(widgets, positional):
                        values.setdefault(name, value)
                flatten(subgraphs[kind], key + ":", ancestry | {kind}, {**values, **wires}, key)
            elif kind in ("SetNode", "GetNode"):
                widget = _array(row.get("widgets_values"))
                if widget and isinstance(widget[0], str):
                    if kind == "SetNode" and len(wires) == 1:
                        setters.setdefault((scope, widget[0]), []).append(next(iter(wires.values())))
                    elif kind == "GetNode":
                        getters.append((key, scope, widget[0]))
            elif kind == "Reroute" and len(wires) == 1:
                aliases[key, 0] = next(iter(wires.values()))
            else:
                graph[key] = {"class_type": kind, "inputs": values}
                connections[key] = wires

    flatten(workflow, "", frozenset())
    for key, scope, name in getters:
        while True:
            matches = setters.get((scope, name))
            if matches:
                if len(matches) == 1:
                    aliases[key, 0] = matches[0]
                break
            if not scope:
                break
            scope = scope.rstrip(":").rpartition(":")[0]
            scope = scope + ":" if scope else ""
    for key, wires in connections.items():
        values = graph[key]["inputs"]
        for name, source in wires.items():
            seen = set()
            while isinstance(source, list) and len(source) == 2 and isinstance(source[0], str) and type(source[1]) is int:
                ref = tuple(source)
                if ref in seen or len(seen) >= MAX_GRAPH_DEPTH:
                    source = None
                    break
                if ref not in aliases:
                    if source[0] not in graph:
                        source = None
                    break
                seen.add(ref)
                source = aliases[ref]
            if source is not missing:
                values[name] = source
    return graph, has_output
