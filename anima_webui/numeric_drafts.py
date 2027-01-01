"""Numeric controls in an unfinished editor, never part of a generation request."""
from __future__ import annotations

from functools import lru_cache
import math
import re

from .model_profiles import MODEL_PROFILE_IDS
from .sampling import DUAL_DEFAULTS
from .workflow import (
    DEFAULT_HIRES, DEFAULT_SECOND_SAMPLER, MAX_LORA_STRENGTH, MAX_SAMPLE_SEED,
    MIN_LORA_STRENGTH, PROMPT_SECTIONS, WorkflowError, default_settings_for_profile, validate_settings,
)


@lru_cache(maxsize=1)
def numeric_rules() -> dict:
    """Expose only editable number paths. HTML step is a spinner increment, not a precision limit."""
    rules = {}

    def add(path, low, high, integer=False):
        rules[path] = {"min": low, "max": high, "integer": integer}

    add("seed", 0, MAX_SAMPLE_SEED, True)
    add("count", 1, 1000, True)
    for axis in PROMPT_SECTIONS:
        add(f"random_{axis}_count", 1, 5, True)
    add("random_pool-*_count", 1, 5, True)
    add("krea_cast.people_count", 1, 2**53 - 1, True)
    for key in ("female_count", "male_count"):
        add(key, 0, 5, True)
    for key in ("width", "height"):
        add(key, 64, 4096, True)
    add("base_denoise", 0, 1)
    add("single.denoise", 0, 1)
    for prefix in ("dual.", "single.dual."):
        add(prefix + "switch_step", 0, 149, True)
        add(prefix + "second_cfg", 0, 30)
        add(prefix + "scale", 1, 8)
    for prefix in ("", "upscalers.post_sampler.", "upscalers.latent.second_sampler.",
                   "upscalers.latent.sampler.", "upscalers.seedvr2.sampler.", "second_sampler."):
        add(prefix + "steps", 1, 150, True)
        add(prefix + "cfg", .1, 30)
        if prefix:
            add(prefix + "denoise", 0, 1)
    add("hires.percent", 1, 1000, True)
    add("upscalers.pixel_hires.percent", 1, 100, True)
    for stage in ("latent.scale_by", "seedvr2.scale_by", "nvidia.scale"):
        add("upscalers." + stage, .01, 64)
    for key in ("intensity", "local_tone", "local_struct", "output_mix"):
        for prefix in ("upscalers.dlss.", "upscalers.nvidia.dlss.", "single.dlss."):
            add(prefix + key, 0, 1)
    for path in ("encode", "decode"):
        for prefix, bounds in (
            ("upscalers.seedvr2." + path, ((64, 16384), (0, 4096), (1, 16384), (0, 4096))),
            ("single.vae_" + path, ((64, 4096), (0, 2048), (8, 4096), (4, 4096))),
        ):
            for field, (low, high) in zip(("tile_size", "overlap", "temporal_size", "temporal_overlap"), bounds):
                add(f"{prefix}.{field}", low, high, True)
    for field, low, high in (("steps", 1, 150), ("face_selection", 0, 1000000),
                             ("processing_resolution", 64, 8192), ("blend_softness", 0, 4096),
                             ("mask_expansion", 0, 4096), ("sampling_mask_blur_size", 0, 4096)):
        add("upscalers.face_refine." + field, low, high, True)
    for field, low, high in (("cfg_scale", .1, 30), ("denoise_strength", 0, 1),
                             ("detection_confidence", 0, 1), ("crop_padding", 0, 16),
                             ("sampling_mask_blur_strength", 0, 6)):
        add("upscalers.face_refine." + field, low, high)
    add("loras.*.strength", MIN_LORA_STRENGTH, MAX_LORA_STRENGTH)

    def numbers(settings):
        settings = {"hires": DEFAULT_HIRES, "second_sampler": DEFAULT_SECOND_SAMPLER, **settings}
        result = {"seed": 0, "krea_cast.people_count": 1, "loras.*.strength": 1}
        for path in rules:
            value = settings
            for part in path.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            if type(value) in (int, float):
                result[path] = value
        return result

    defaults, modes = {}, {}
    for profile in MODEL_PROFILE_IDS:
        settings = default_settings_for_profile(profile)
        defaults[profile] = numbers(settings)
        modes[profile] = settings["base_mode"]
        if profile != "moss_image":
            # v4 includes both sampler groups. v2/v3 read only the paths
            # actually present in the snapshot and use the same base values.
            legacy = validate_settings({"model_profile": profile, "pipeline_version": 4}, for_editing=True)
            defaults[profile + ":legacy"] = numbers({**legacy, "dual": DUAL_DEFAULTS})
    return {"fields": rules, "defaults": defaults, "baseModes": modes,
            "alignment": {"anima": 8, "krea2": 8, "moss_image": 16}}


def validate_numeric_edits(entry: dict, allowed=None) -> None:
    if "numericEdits" not in entry:
        return
    edits = entry["numericEdits"]
    fields = numeric_rules()["fields"] if allowed is None else allowed
    if not isinstance(edits, dict):
        raise WorkflowError("草稿数值编辑格式无效")
    for key, raw in edits.items():
        lora = allowed is None and re.fullmatch(r"loras\.(0|[1-9][0-9]{0,3})\.strength", key)
        if (not lora and (key not in fields or "*" in key)
                or not isinstance(raw, str) or len(raw) > 128
                or raw and (not re.fullmatch(r"-?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", raw)
                            or not math.isfinite(float(raw)))):
            raise WorkflowError("草稿数值编辑格式无效")
