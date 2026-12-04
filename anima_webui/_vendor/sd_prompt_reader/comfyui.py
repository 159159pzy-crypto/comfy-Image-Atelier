"""Bounded, branch-local ComfyUI parser adapted from SD Prompt Reader 1.3.5.

Copyright (c) 2023 Rhys Yang. MIT; see LICENSE and UPSTREAM.txt.
"""
from __future__ import annotations

import json
from typing import Any

from .comfyui_loras import MANAGER, MAX_LORA_ENTRIES, STACKER, loader_format, lora_rows, ordered_entries
from .comfyui_workflow import workflow_graph
from .formats import MAX_GRAPH_DEPTH, MAX_GRAPH_NODES, MAX_METADATA_BYTES, MetadataError, candidate, join_text, object_json, parameters, text

SAMPLERS = {"KSampler", "KSamplerAdvanced", "KSampler (Efficient)", "SamplerCustom", "SamplerCustomAdvanced"}
OUTPUTS = {"SaveImage", "Image Save", "SDPromptSaver", "SaveImageWithMetadata", "ConditionalSaveImage"}
IMAGE_INPUTS = ("images", "image", "samples", "samples_from", "latent_image", "pixels")
VRAM_PASSTHROUGH_INPUTS = {0: "any_input", 1: "image_pass", 2: "model_pass"}


def parse_comfyui(graph: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(graph, dict):
        raise MetadataError("ComfyUI 工作流必须是对象")
    submitted = graph.get("prompt")
    if isinstance(submitted, dict) and not isinstance(submitted.get("class_type"), str) and not any(
            isinstance(item, dict) and isinstance(item.get("class_type"), str) for item in graph.values()):
        graph = submitted
    sampler_fallback = True
    if isinstance(graph.get("nodes"), list):
        graph, visual_output = workflow_graph(graph, OUTPUTS | {"PreviewImage"})
        sampler_fallback = not visual_output
    if not graph or len(graph) > MAX_GRAPH_NODES:
        raise MetadataError("ComfyUI 节点数超过限制或工作流为空")
    graph = {str(k): v for k, v in graph.items() if isinstance(v, dict) and isinstance(v.get("class_type"), str)}
    warnings: set[str] = set()
    loader_rows = {}
    # Bound total work as well as recursion: repeated links in a DAG must not
    # turn a small metadata file into exponential traversal.
    budget = MAX_GRAPH_NODES * 8

    def node(identity: str, seen: frozenset[str]) -> tuple[dict[str, Any], str, frozenset[str]]:
        nonlocal budget
        budget -= 1
        if budget < 0 or len(seen) >= MAX_GRAPH_DEPTH or identity in seen:
            raise MetadataError("ComfyUI 工作流包含循环或超过遍历限制")
        item = graph.get(identity)
        if not isinstance(item, dict) or not isinstance(item.get("inputs"), dict):
            raise MetadataError("ComfyUI 工作流包含无效连接")
        return item["inputs"], str(item.get("class_type", "")), seen | {identity}

    def reference(value: Any) -> str | None:
        if isinstance(value, list) and len(value) == 2 and type(value[0]) in (str, int) and type(value[1]) is int and value[1] >= 0:
            return str(value[0])
        return None

    def switch_port(values, kind, seen):
        if kind == "Any Switch (rgthree)":
            wired = [v for k, v in values.items() if k.startswith("any_") and v is not None]
            if len(wired) > 1:
                warnings.add("动态切换节点的运行时选择未知，已跳过该连接")
            return wired[0] if len(wired) == 1 else None
        toggle = scalar(values.get("switch"), seen)
        if type(toggle) is bool:
            return values.get("on_true" if toggle else "on_false")
        warnings.add("切换节点的条件无法确定，已跳过该连接")
        return None

    def scalar(value: Any, seen: frozenset[str] = frozenset(), *, target: str = "") -> Any:
        linked = reference(value)
        if linked is None:
            return value if isinstance(value, (str, int, float, bool)) else None
        values, kind, visited = node(linked, seen)
        if kind == "VRAM_Debug":
            return scalar(values.get(VRAM_PASSTHROUGH_INPUTS.get(value[1])), visited, target=target)
        if kind == "SDParameterGenerator":
            field = target if target in values else "seed" if target == "noise_seed" else target
            return scalar(values.get(field), visited, target=field)
        if kind == "ComfyMathExpression" and value[1] == 1 and values.get("expression") == "a":
            # The execution gate returns its integer seed unchanged. Recognize
            # only that identity; imported metadata must never evaluate code.
            original = scalar(values.get("values.a"), visited, target=target)
            return original if type(original) is int else None
        if kind in {"Any Switch (rgthree)", "ComfySwitchNode"}:
            return scalar(switch_port(values, kind, visited), visited, target=target)
        if kind in {"CR Seed", "PrimitiveNode", "PrimitiveInt", "PrimitiveFloat", "PrimitiveBoolean", "String", "Text Multiline", "SDParameterGenerator"}:
            for key in ("seed", "value", "text"):
                if key in values:
                    return scalar(values[key], visited, target=target)
        return None

    def conditioning(value: Any, role: str, seen: frozenset[str] = frozenset(), *, clips: list | None = None) -> dict[str, str]:
        if isinstance(value, str):
            return {"": text(value)} if text(value) else {}
        linked = reference(value)
        if linked is None:
            return {}
        values, kind, visited = node(linked, seen)
        def follow(source):
            return conditioning(source, role, visited, clips=clips)
        if kind in {"CLIPTextEncode", "CLIPTextEncodeSDXL", "CLIPTextEncodeSDXLRefiner"} and clips is not None and reference(values.get("clip")):
            clips.append(values["clip"])
        if kind in {"Any Switch (rgthree)", "ComfySwitchNode"}:
            return follow(switch_port(values, kind, visited))
        if kind == "PreviewAny":
            return follow(values.get("source"))
        if kind == "VRAM_Debug":
            return follow(values.get(VRAM_PASSTHROUGH_INPUTS.get(value[1])))
        if kind == "CLIPTextEncodeSDXL":
            output = {}
            for label, key in (("CLIP G", "text_g"), ("CLIP L", "text_l")):
                parts = follow(values.get(key))
                joined = join_text(parts.values())
                if joined:
                    output[label] = joined
            return output
        if kind in {"CLIPTextEncode", "CLIPTextEncodeSDXLRefiner"}:
            output = follow(values.get("text"))
            if kind.endswith("Refiner") and output:
                return {"Refiner": join_text(output.values())}
            return output
        if kind == "SDXLPromptStyler":
            return follow(values.get("text_positive" if role == "positive" else "text_negative"))
        if kind == "SDPromptReader":
            cached = graph[linked].get("is_changed", [])
            if isinstance(cached, list) and cached:
                values = object_json(cached[0])
            sdxl = values.get(f"{role}_sdxl")
            if isinstance(sdxl, dict) and sdxl:
                return {str(k): text(v) for k, v in sdxl.items() if text(v)}
            return follow(values.get(role))
        if kind in {"String", "Text Multiline", "PrimitiveNode", "PrimitiveString", "PrimitiveStringMultiline", "SDParameterGenerator", "PromptSelector"}:
            return follow(values.get("text", values.get("value", values.get(role))))
        if kind == "StringConcatenate":
            parts = [join_text(follow(values.get(key)).values()) for key in ("string_a", "string_b")]
            delimiter = values.get("delimiter", "")
            return {"": join_text(parts, delimiter)} if isinstance(delimiter, str) else {}
        if kind == "ConditioningZeroOut":
            return {}
        if kind == "ControlNetApplyAdvanced":
            return follow(values.get({0: "positive", 1: "negative"}.get(value[1])))
        if kind == "CFGGuider":
            return follow(values.get(role))
        if kind in {"ConditioningCombine", "ConditioningConcat", "ConditioningAverage"}:
            output: dict[str, str] = {}
            for key in ("conditioning_1", "conditioning_2", "conditioning_to", "conditioning_from"):
                for label, content in follow(values.get(key)).items():
                    if content and content != output.get(label):
                        output[label] = join_text((output.get(label), content))
            return output
        if "conditioning" in values:
            return follow(values["conditioning"])
        warnings.add(f"未解析提示词节点：{kind or linked}")
        return {}

    def model_values(model, clips):
        output, entries, originals, tails, dependencies = {}, {}, {}, {}, {}
        legacy_wrapper = None
        legacy_list = False

        def trace(value, channel, seen=frozenset(), consumer=None, before_stack=None):
            nonlocal legacy_wrapper, legacy_list, budget
            linked = reference(value)
            if linked is None:
                return
            mark = (linked, value[1], channel, consumer)
            if mark in tails:
                return tails[mark]
            try:
                values, kind, visited = node(linked, seen)
            except MetadataError:
                warnings.add("部分模型或 CLIP 连接无法可靠解析")
                return
            tail = before_stack
            if kind in {"Any Switch (rgthree)", "ComfySwitchNode"}:
                tail = trace(switch_port(values, kind, visited), channel, visited, consumer, before_stack)
            elif kind == "VRAM_Debug":
                tail = trace(values.get(VRAM_PASSTHROUGH_INPUTS.get(value[1])), channel, visited, consumer, before_stack)
            elif (adapter := loader_format(kind, values)) is not None:
                stack = adapter == STACKER
                expected = 0 if channel == "model" or stack else 1
                if value[1] != expected or stack != (consumer is not None) or (adapter == "LoraLoaderModelOnly" and channel == "clip"):
                    return
                if not stack and channel == "clip" and reference(values.get("clip")) is None:
                    return
                if not stack:
                    tail = trace(values.get(channel), channel, visited)
                if adapter in (MANAGER, STACKER):
                    stack_tail = trace(values.get("lora_stack"), channel, visited, consumer or linked, tail)
                    if stack_tail is not None:
                        tail = stack_tail
                    if channel == "model":
                        if isinstance(values.get("loras"), dict):
                            legacy_wrapper = values["loras"]
                        elif isinstance(values.get("loras"), list):
                            legacy_list = True
                if linked not in loader_rows:
                    def warn(message):
                        warnings.add(f"LoRA 节点 {linked} {message}")
                    loader_rows[linked] = list(lora_rows(adapter, values, scalar, warn))
                budget -= len(loader_rows[linked])
                if budget < 0:
                    raise MetadataError("ComfyUI LoRA 超过遍历限制")
                for index, entry, original in loader_rows[linked]:
                    token = (consumer or linked, linked, index)
                    if token not in entries and len(entries) >= MAX_LORA_ENTRIES:
                        warnings.add("LoRA 条目超过 1000 项，已截断")
                        break
                    saved = entries.setdefault(token, {**entry, "source_node": linked, "source_type": kind, "applied": False})
                    originals[token] = original
                    usable = stack or reference(values.get("model")) in graph
                    saved["applied"] |= usable and entry["enabled"] and entry["strength_" + channel] != 0
                    predecessors = dependencies.setdefault(token, set())
                    if tail is not None and tail != token:
                        predecessors.add(tail)
                    tail = token
            elif consumer is None and value[1] == 0:
                if any(k.startswith(channel + "_") and reference(v) for k, v in values.items()):
                    warnings.add(f"节点 {linked} 的 {channel.upper()} 分支无法确定")
                    return
                tail = trace(values.get(channel), channel, visited)
                if channel == "model":
                    for key in ("ckpt_name", "unet_name", "model_name"):
                        if isinstance(values.get(key), str):
                            output["model"] = values[key]
            tails[mark] = tail
            return tail

        for channel, link in [("model", model), *(("clip", clip) for clip in clips)]:
            try:
                trace(link, channel)
            except MetadataError:
                warnings.add("部分模型或 CLIP 连接无法可靠解析")
        if entries:
            try:
                order = ordered_entries(entries, dependencies)
            except MetadataError as error:
                warnings.add(str(error))
                return output
            output["lora_entries"] = [entries[token] for token in order]
            # Keep the original API shapes for consumers of the old, nonuniform field.
            raw = [originals[token] for token in order]
            output["loras"] = {**legacy_wrapper, "__value__": raw} if legacy_wrapper is not None else raw
        elif legacy_wrapper is not None:
            output["loras"] = {**legacy_wrapper, "__value__": []}
        elif legacy_list:
            output["loras"] = []
        return output

    def sampling_values(values: dict[str, Any], clips) -> dict[str, Any]:
        output = {key: scalar(values[key], target=key) for key in (
            "seed", "noise_seed", "steps", "cfg", "sampler_name", "scheduler", "denoise", "add_noise",
            "start_at_step", "end_at_step", "return_with_leftover_noise") if key in values}
        output = {key: value for key, value in output.items() if value is not None}
        output.update(model_values(values.get("model"), clips))
        for source in ("noise", "sampler", "sigmas"):
            linked = reference(values.get(source))
            if linked:
                child, _, _ = node(linked, frozenset())
                for key in ("noise_seed", "seed", "sampler_name", "scheduler", "steps", "denoise"):
                    if key in child and scalar(child[key], target=key) is not None:
                        output[key] = scalar(child[key], target=key)
        return parameters(output)

    roots = [key for key, value in graph.items() if value.get("class_type") in OUTPUTS]
    if not roots:
        roots = [key for key, value in graph.items() if value.get("class_type") == "PreviewImage"]
    if not roots and sampler_fallback:
        roots = [key for key, value in graph.items() if value.get("class_type") in SAMPLERS]
    candidates: list[dict[str, Any]] = []
    partial: dict[str, Any] = {}
    seen_candidates: set[tuple[str, str, str]] = set()
    candidate_bytes = 0
    oversized = False

    def visit(identity: str, root: str, seen: frozenset[str], output_slot: int | None = None) -> None:
        nonlocal candidate_bytes, oversized
        values, kind, visited = node(identity, seen)
        if kind == "ConditionalSaveImage" and scalar(values.get("enabled", True), visited) is not True:
            return
        if kind in {"Any Switch (rgthree)", "ComfySwitchNode"}:
            value = switch_port(values, kind, visited)
            linked = reference(value)
            if linked:
                visit(linked, root, visited, value[1])
            return
        if kind == "SimpleNotify" and output_slot == 0:
            value = values.get("value")
            if reference(value):
                visit(str(value[0]), root, visited, value[1])
            return
        if kind == "VRAM_Debug":
            # Only the selected output's input is on this image branch. The
            # two free-memory counters are observations, never graph aliases.
            value = values.get(VRAM_PASSTHROUGH_INPUTS.get(output_slot))
            linked = reference(value)
            if linked:
                visit(linked, root, visited, value[1])
            return
        if kind in SAMPLERS:
            sampling = dict(values)
            guider = reference(values.get("guider"))
            if guider:
                guide, _, _ = node(guider, visited)
                sampling = {**guide, **sampling}
                if "conditioning" in guide and "positive" not in sampling:
                    sampling["positive"] = guide["conditioning"]
            clips = []
            positives = conditioning(sampling.get("positive"), "positive", clips=clips)
            negatives = conditioning(sampling.get("negative"), "negative", clips=clips)
            params = sampling_values(sampling, clips)
            if not partial:
                partial.update(params)
            for label, positive in positives.items():
                negative = negatives.get(label, negatives.get("", ""))
                marker = (identity, label, positive)
                if marker in seen_candidates:
                    continue
                seen_candidates.add(marker)
                item = candidate(f"comfy:{root}:{identity}:{len(candidates)}",
                                 f"输出 {root} · 采样器 {identity}" + (f" · {label}" if label else ""),
                                 positive, negative, params)
                if item:
                    candidate_bytes += len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
                    if candidate_bytes > MAX_METADATA_BYTES:
                        oversized = True
                        raise MetadataError("ComfyUI 候选提示词总量超过限制")
                    candidates.append(item)
        for key in IMAGE_INPUTS:
            value = values.get(key)
            linked = reference(value)
            if linked:
                visit(linked, root, visited, value[1])

    for root in roots:
        try:
            visit(root, root, frozenset())
        except (ValueError, TypeError, KeyError, RecursionError):
            warnings.add(f"输出 {root} 的部分工作流无法可靠解析")
        if oversized:
            candidates.clear()
            warnings.add("ComfyUI 候选结果超过 4 MiB，已跳过提取")
            break
    if not roots:
        warnings.add("ComfyUI 工作流没有可识别的输出或采样器")
    return {"format": "ComfyUI", "candidates": candidates, "parameters": partial,
            "warnings": sorted(warnings)}
