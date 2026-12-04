"""Read LoRA widget values without importing ComfyUI or custom nodes."""
from __future__ import annotations

import math
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush

from .formats import MetadataError

CORE = {"LoraLoader", "LoraLoaderModelOnly"}
RGTHREE = "Power Lora Loader (rgthree)"
MANAGER = "Lora Loader (LoraManager)"
STACKER = "Lora Stacker (LoraManager)"
LOADERS = CORE | {MANAGER, RGTHREE}
MAX_LORA_ENTRIES = 1000


def loader_format(kind, inputs):
    if kind in LOADERS or kind == STACKER:
        return kind
    # Older API metadata accepted custom loaders with the native field layout.
    # Require the incoming model port so arbitrary widget metadata stays out.
    if "model" in inputs:
        if all(field in inputs for field in ("lora_name", "strength_model")):
            return "LoraLoader"
        rows = inputs.get("loras")
        if isinstance(rows, list) or isinstance(rows, dict) and isinstance(rows.get("__value__"), list):
            return MANAGER
    return None


def ordered_entries(entries, dependencies):
    """Preserve application order across shared MODEL and CLIP paths."""
    graph = TopologicalSorter(dependencies)
    try:
        graph.prepare()
    except CycleError as error:
        raise MetadataError("LoRA 连接存在循环") from error
    rank = {token: i for i, token in enumerate(entries)}
    ready, result = [], []
    while graph.is_active():
        for token in graph.get_ready():
            heappush(ready, (rank[token], token))
        _, token = heappop(ready)
        result.append(token)
        graph.done(token)
    return result


def lora_rows(kind, inputs, scalar, warn):
    if kind == RGTHREE:
        rows = [value for name, value in inputs.items() if name.lower().startswith("lora_")]
        names = ("lora", "on", "strength", "strengthTwo")
    elif kind in (MANAGER, STACKER):
        rows = inputs.get("loras", [])
        if isinstance(rows, dict):
            rows = rows.get("__value__")
        names = ("name", "active", "strength", "clipStrength")
    elif kind in CORE:
        rows = [inputs]
        names = ("lora_name", None, "strength_model", "strength_clip")
    else:
        return
    if not isinstance(rows, list):
        warn("堆格式无效，已跳过")
        return
    for index, row in enumerate(rows):
        if index >= MAX_LORA_ENTRIES:
            warn("条目超过 1000 项，已截断")
            break
        if not isinstance(row, dict):
            warn("有无效条目，已跳过")
            continue
        filename, flag, model, clip = names
        try:
            name = scalar(row.get(filename))
            strength = scalar(row.get(model))
            if kind == "LoraLoaderModelOnly":
                clip_strength = 0
            elif row.get(clip) is not None:
                clip_strength = scalar(row[clip])
            else:
                clip_strength = strength
        except MetadataError:
            warn("有无效连接，已跳过")
            continue
        if name is None or isinstance(name, str) and name.strip() in ("", "None"):
            continue
        enabled = row.get(flag, False if kind in (MANAGER, STACKER) else None) if flag else True
        if (not isinstance(name, str) or type(enabled) is not bool or
                not all(type(number) is int and abs(number) <= 2**53 - 1 or type(number) is float and math.isfinite(number)
                        for number in (strength, clip_strength))):
            warn("有无效条目，已跳过")
            continue
        entry = {"name": name, "enabled": enabled, "strength_model": strength, "strength_clip": clip_strength}
        if kind in CORE:
            original = {"lora_name": name, "strength_model": strength}
            if clip in row:
                original["strength_clip"] = clip_strength
        elif kind == RGTHREE:
            original = {"name": name, "active": enabled, "strength": strength, "clipStrength": clip_strength}
        else:
            original = row
        yield index, entry, original
