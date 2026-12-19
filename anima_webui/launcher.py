"""Optional startup resource mapping supplied by the Windows launcher."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .workflow import DEFAULT_SETTINGS, WorkflowError, WorkflowTemplates, default_settings_for_profile, normalize_lora_path


def _public_defaults() -> dict[str, Any]:
    return default_settings_for_profile()


def _paths(mapping: Any) -> dict[str, str]:
    if not isinstance(mapping, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in mapping.items()):
        raise WorkflowError("启动器模型映射必须是字符串字典")
    paths = {}
    for key, value in mapping.items():
        normalize_lora_path(value)
        name = normalize_lora_path(key)
        if name in paths:
            raise WorkflowError("启动器模型映射包含重复项")
        paths[name] = value.strip()
    return paths


def read_resource_mapping(path: str) -> dict[str, str]:
    def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(items)
        if len(result) != len(items):
            raise WorkflowError("启动器模型映射包含重复项")
        return result

    return _paths(json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=unique))


def configure_resources(templates: WorkflowTemplates, mapping: dict[str, str] | None) -> dict[str, Any]:
    defaults = _public_defaults()
    # Store the normalized mapping on the template object as well as applying
    # it to the checked-in graph.  The v2 renderer rebinds profile loaders at
    # submission time; without this second copy a later Krea/Anima switch
    # would overwrite launcher-resolved subdirectory paths with basenames.
    templates.resource_paths = {}
    if mapping is None:
        return defaults
    paths = _paths(mapping)
    templates.resource_paths = paths

    def replace(value: Any) -> Any:
        if isinstance(value, str):
            return paths.get(value, value)
        if isinstance(value, list):
            return [replace(item) for item in value]
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        return value

    templates.api = replace(templates.api)
    templates.ui = replace(templates.ui)
    defaults = replace(defaults)
    # A fresh install may deliberately omit optional models.  Keep the old
    # Anima filename mapping working for upgrades while preferring the v2
    # anima-base filename on clean installs.
    if DEFAULT_SETTINGS["model_name"] not in paths:
        for legacy in (
            "miaomiaoHarem_anima14.safetensors",
            "silvermoonmixAnima_v2329BTurbo.safetensors",
            "silvermoonmixAnima_v2329B.safetensors",
        ):
            if legacy in paths:
                defaults["model_name"] = paths[legacy]
                break
    return defaults
