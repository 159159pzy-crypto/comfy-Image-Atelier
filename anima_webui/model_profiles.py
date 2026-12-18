"""Versioned model profiles shared by the workbench and launcher export.

Capabilities describe supported editing modes, independently of the installed
files, loader choices and evidence for an actual generation.
"""
from __future__ import annotations

import copy
from typing import Any, Mapping


class ModelProfileError(ValueError):
    """Raised when a model profile identifier is not known."""


MODEL_PROFILE_VERSION = 1
DEFAULT_MODEL_PROFILE = "anima"
SINGLE_MODES = ("txt2img", "img2img")
MOSS_VARIANTS = {
    "sft": "moss_image_sft_int8_convrot.safetensors",
    "base": "moss_image_base_int8_convrot.safetensors",
}


def uses_moss_tag_pool(settings: Mapping[str, Any]) -> bool:
    return (settings.get("model_profile") == "moss_image" and settings.get("workbench", "random") == "random"
            and settings.get("prompt_source", "anima_tags") == "anima_tags")

# Missing fields in saved settings keep the defaults with which those settings
# were originally interpreted. New drafts receive explicit profile defaults.
LEGACY_SAMPLING_DEFAULTS = {
    "anima": {"steps": 30, "cfg": 8.0, "sampler_name": "euler", "scheduler": "simple"},
    "krea2": {"steps": 20, "cfg": 8.0, "sampler_name": "euler", "scheduler": "simple"},
    "moss_image": {"steps": 25, "cfg": 2.5, "sampler_name": "er_sde", "scheduler": "simple"},
}

# Values intentionally contain filenames only.  Launcher resource mappings can
# safely prefix these names with a model directory before templates are used.
MODEL_PROFILES: dict[str, dict[str, Any]] = {
    "anima": {
        "id": "anima",
        "label": "Anima",
        "aliases": ("anima1", "anima_v1", "anima-base"),
        "random_modes": ("anima_tags",),
        "single_modes": SINGLE_MODES,
        "resource_ids": {"model": "anima-base-v1", "clip": "qwen-text", "vae": "qwen-vae"},
        "model_name": "anima-base-v1.0.safetensors",
        "clip_name": "qwen_3_06b_base.safetensors",
        "vae_name": "qwen_image_vae.safetensors",
        # The attached Anima Turbo workflow loads this encoder through the
        # stock stable-diffusion CLIPLoader mode.  Krea 2 is the profile that
        # explicitly opts into the dedicated ``krea2`` encoder mode below.
        "clip_type": "stable_diffusion",
        "prompt_mode": "tag_or_natural",
        "defaults": {
            "steps": 30,
            "cfg": 4.0,
            "sampler_name": "er_sde",
            "scheduler": "simple",
            "base_mode": "dual_sampler",
        },
        "dual_defaults": {
            "switch_step": 15, "scale": 1.0, "second_cfg": 4.0,
            "second_sampler_name": "er_sde", "second_scheduler": "simple",
            "upscale_method": "sesqui", "model_format": "Wan 2.1", "half_precision": True,
        },
        "face_refine_defaults": {
            "steps": 16, "cfg_scale": 4.0, "sampler": "er_sde",
            "scheduler": "simple", "denoise_strength": 0.3,
        },
        "seedvr2_model": "seedvr2_3b_int8_convrot.safetensors",
        "seedvr2_vae": "ema_vae_fp16.safetensors",
        "pixel_hires_model": "4x_foolhardy_Remacri.pth",
        "post_sampler_defaults": {
            "enabled": False, "steps": 16, "cfg": 4.0, "denoise": 0.2,
            "sampler_name": "er_sde", "scheduler": "simple",
        },
        "latent_sampler_defaults": {
            "steps": 16, "cfg": 4.0, "denoise": 0.2,
            "sampler_name": "er_sde", "scheduler": "simple",
        },
        "lora_namespace": "anima",
        "pool_namespace": "anima",
        "style_namespace": "anima",
        # Older installs used this Silvermoon/Anima filename.  It remains a
        # migration alias so existing saved settings continue to work.
        "legacy_model_names": (
            "miaomiaoHarem_anima14.safetensors",
            "silvermoonmixAnima_v2329BTurbo.safetensors",
            "silvermoonmixAnima_v2329B.safetensors",
        ),
    },
    "krea2": {
        "id": "krea2",
        "label": "Krea 2",
        "aliases": ("krea", "krea 2", "krea-2"),
        "random_modes": ("krea_cards",),
        "single_modes": SINGLE_MODES,
        "resource_ids": {"model": "krea2-turbo", "clip": "qwen3vl-krea2", "vae": "qwen-vae"},
        "model_name": "krea2_turbo_int8_convrot.safetensors",
        "clip_name": "qwen3vl_4b_fp8_scaled.safetensors",
        "vae_name": "qwen_image_vae.safetensors",
        # Krea 2 uses the Qwen image text encoder through the same ComfyUI
        # CLIPLoader node; the value is kept explicit for workflow contracts
        # and future encoder node variants.
        "clip_type": "krea2",
        "prompt_mode": "natural_language",
        "defaults": {
            "steps": 8,
            "cfg": 1.0,
            "sampler_name": "euler",
            "scheduler": "simple",
            "base_mode": "normal",
        },
        "dual_defaults": {
            "switch_step": 4, "scale": 1.0, "second_cfg": 1.0,
            "second_sampler_name": "euler", "second_scheduler": "simple",
            "upscale_method": "sesqui", "model_format": "Wan 2.1", "half_precision": True,
        },
        "face_refine_defaults": {
            "steps": 8, "cfg_scale": 1.0, "sampler": "euler",
            "scheduler": "simple", "denoise_strength": 0.3,
        },
        "seedvr2_model": "seedvr2_3b_int8_convrot.safetensors",
        "seedvr2_vae": "ema_vae_fp16.safetensors",
        "pixel_hires_model": "4x-AnimeSharp.pth",
        "post_sampler_defaults": {
            "enabled": False, "steps": 10, "cfg": 1.0, "denoise": 0.3,
            "sampler_name": "er_sde", "scheduler": "simple",
        },
        "latent_sampler_defaults": {
            "steps": 10, "cfg": 1.0, "denoise": 0.3,
            "sampler_name": "er_sde", "scheduler": "simple",
        },
        "lora_namespace": "krea2",
        "pool_namespace": "krea2",
        "style_namespace": "krea2",
        "legacy_model_names": (),
    },
    "moss_image": {
        "id": "moss_image", "label": "MOSS-Image",
        "aliases": ("moss-image", "moss"),
        "random_modes": ("anima_tags", "krea_cards"),
        "single_modes": SINGLE_MODES,
        "resource_ids": {"model": "moss-sft", "clip": "moss-text", "vae": "moss-vae"},
        "model_name": MOSS_VARIANTS["sft"],
        "clip_name": "qwen3.5_9b_w4a8_gptq.safetensors",
        "vae_name": "flux2-vae_small.safetensors", "clip_type": "moss_image",
        "prompt_mode": "natural_language",
        "defaults": {
            "steps": 25, "cfg": 2.5, "sampler_name": "er_sde", "scheduler": "simple",
            "base_mode": "normal", "moss_variant": "sft", "prompt_source": "anima_tags",
            "spectrum_enabled": False, "moss_layout": {"items": []},
        },
        "dual_defaults": {
            "switch_step": 8, "scale": 1.5, "second_cfg": 2.5,
            "second_sampler_name": "er_sde", "second_scheduler": "simple",
            "upscale_method": "bicubic", "model_format": "Flux2", "half_precision": True,
        },
        "face_refine_defaults": {
            "steps": 16, "cfg_scale": 2.5, "sampler": "er_sde",
            "scheduler": "simple", "denoise_strength": 0.3,
        },
        "seedvr2_model": "seedvr2_3b_int8_convrot.safetensors",
        "seedvr2_vae": "ema_vae_fp16.safetensors",
        "pixel_hires_model": "4x_foolhardy_Remacri.pth",
        "post_sampler_defaults": {"enabled": False, "steps": 16, "cfg": 2.5, "denoise": 0.2,
                                  "sampler_name": "er_sde", "scheduler": "simple"},
        "latent_sampler_defaults": {"steps": 16, "cfg": 2.5, "denoise": 0.2,
                                    "sampler_name": "er_sde", "scheduler": "simple"},
        "lora_namespace": "moss_image", "pool_namespace": "moss_image",
        "style_namespace": "moss_image", "legacy_model_names": (),
    },
}

MODEL_PROFILE_IDS = tuple(MODEL_PROFILES)


def _profile_aliases() -> dict[str, str]:
    aliases = {}
    for profile_id, profile in MODEL_PROFILES.items():
        if profile["id"] != profile_id or not profile["random_modes"] or not profile["single_modes"]:
            raise ModelProfileError(f"模型档案 {profile_id} 缺少双工作台定义")
        for alias in (profile_id, *profile["aliases"]):
            if not alias or alias != alias.strip().lower() or alias in aliases:
                raise ModelProfileError(f"模型档案别名重复或无效 {alias}")
            aliases[alias] = profile_id
    return aliases


_ALIASES = _profile_aliases()


def profile_capabilities(profile_id: str) -> dict[str, list[str]]:
    """Return the same v1 capability fields for /api/config and the offline launcher."""
    profile = MODEL_PROFILES[profile_id]
    return {
        "aliases": list(profile["aliases"]),
        "random": list(profile["random_modes"]),
        "single": list(profile["single_modes"]),
    }


def normalize_model_profile(value: Any) -> str:
    """Return a canonical profile id or raise :class:`ModelProfileError`."""

    if not isinstance(value, str):
        raise ModelProfileError("model_profile 必须是字符串")
    key = value.strip().lower()
    profile_id = _ALIASES.get(key)
    if profile_id is None:
        raise ModelProfileError(
            f"model_profile 无效，可选值: {', '.join(MODEL_PROFILE_IDS)}"
        )
    return profile_id


def normalize_profile_map(values: Mapping[str, Any]) -> dict[str, Any]:
    """Reject collisions before a second legacy spelling can overwrite a namespace."""
    normalized = {}
    for name, value in values.items():
        profile = normalize_model_profile(name)
        if profile in normalized:
            raise ModelProfileError(f"model_profile 重复，多个档案标识指向 {profile}")
        normalized[profile] = value
    return normalized


def recorded_profile(*sources: Mapping[str, Any]) -> str | None:
    """Resolve explicit identity across snapshots. Only a missing field is legacy."""
    profile = None
    for source in sources:
        if "model_profile" in source:
            current = normalize_model_profile(source["model_profile"])
            if profile is not None and current != profile:
                raise ModelProfileError("记录中的 model_profile 不一致，请检查原始记录")
            profile = current
    return profile


def get_model_profile(value: Any = DEFAULT_MODEL_PROFILE) -> dict[str, Any]:
    """Return a defensive copy of a profile definition."""

    profile_id = normalize_model_profile(value)
    return copy.deepcopy(MODEL_PROFILES[profile_id])


def base_resource_roles(settings: Mapping[str, Any]) -> dict[str, str]:
    """Roles are profile-specific even when multiple profiles name the same file."""
    profile = normalize_model_profile(settings.get("model_profile", DEFAULT_MODEL_PROFILE))
    model = settings.get("moss_variant", "sft") if profile == "moss_image" else "model"
    return {"model_name": f"{profile}.{model}", "clip_name": f"{profile}.clip", "vae_name": f"{profile}.vae"}


def model_profile_defaults(value: Any = DEFAULT_MODEL_PROFILE) -> dict[str, Any]:
    """Return settings controlled by a profile.

    ``model_profile`` and the bound resource names are included so callers can
    merge this result into user settings without accidentally retaining the
    previous model's CLIP or VAE.
    """

    profile = get_model_profile(value)
    defaults = copy.deepcopy(profile["defaults"])
    defaults.update(
        {
            "model_profile": profile["id"],
            "model_name": profile["model_name"],
            "clip_name": profile["clip_name"],
            "vae_name": profile["vae_name"],
            "clip_type": profile["clip_type"],
        }
    )
    return defaults


def profile_resource_names(value: Any = DEFAULT_MODEL_PROFILE) -> dict[str, str]:
    profile = get_model_profile(value)
    return {
        "model_name": profile["model_name"],
        "clip_name": profile["clip_name"],
        "vae_name": profile["vae_name"],
        "seedvr2_model": profile["seedvr2_model"],
        "seedvr2_vae": profile["seedvr2_vae"],
    }


def profile_public(
    value: Any = DEFAULT_MODEL_PROFILE,
    *,
    available: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the stable JSON shape returned by ``GET /api/resources``.

    ``available`` may contain inventories from ComfyUI (``models``, ``clips``,
    ``vaes``, ``upscale_models`` and ``nodes``).  Unknown/missing inventories
    are reported as ``None`` rather than pretending a resource is installed.
    """

    profile = get_model_profile(value)
    inventory = dict(available or {})

    def _contains(kind: str, filename: str) -> bool | None:
        values = inventory.get(kind)
        if values is None:
            return None
        try:
            wanted = str(filename).replace("\\", "/").casefold()
            wanted_base = wanted.rsplit("/", 1)[-1]
            available = {
                str(item).replace("\\", "/").casefold() for item in values
            }
            # object_info may expose a model relative to a configured
            # subdirectory while the profile stores its canonical basename.
            # A basename match is sufficient here because ComfyUI rejects
            # duplicate model names in the same loader inventory; preserve
            # exact matching for normal installs.
            return wanted in available or wanted_base in {
                item.rsplit("/", 1)[-1] for item in available
            }
        except TypeError:
            return None

    resource_map = {
        "model": ("model_name", profile["model_name"]),
        "clip": ("clip_name", profile["clip_name"]),
        "vae": ("vae_name", profile["vae_name"]),
        "seedvr2": ("seedvr2_model", profile["seedvr2_model"]),
    }
    # SeedVR2 has a separate VAE loader in the attachment.  Keep its
    # availability separate from the generation VAE when the client advertises
    # the v2 inventory field.  Older test/integration clients retain the
    # compact four-key profile shape until they upgrade their inventory.
    if "seedvr2_vaes" in inventory:
        resource_map["seedvr2_vae"] = ("seedvr2_vae", profile["seedvr2_vae"])
    # ComfyUI's stock object_info does not expose CLIP/VAE choices in the
    # previous client contract.  Accept both old and explicit inventory keys.
    aliases = {
        "clip": ("clips", "clip_models"),
        "vae": ("vaes", "vae_models"),
        "seedvr2_vae": ("seedvr2_vaes", "vaes", "vae_models"),
    }
    availability: dict[str, bool | None] = {}
    missing: list[str] = []
    for key, (field, filename) in resource_map.items():
        kinds = aliases.get(key, ("seedvr2_models", "models") if key == "seedvr2" else ("models",))
        value_available: bool | None = None
        for kind in kinds:
            value_available = _contains(kind, filename)
            if value_available is not None:
                break
        availability[key] = value_available
        if value_available is False:
            missing.append(filename)

    def _component_status(category: str, names: tuple[str, ...]) -> bool | None:
        values = inventory.get(category)
        if values is None:
            return None
        expected = {name.casefold() for name in names}
        if isinstance(values, Mapping):
            normalized = {str(key).casefold(): bool(value) for key, value in values.items()}
            matches = [normalized[name] for name in expected if name in normalized]
            return any(matches) if matches else False
        if isinstance(values, (str, bytes)):
            values = [values]
        try:
            installed = {str(value).casefold() for value in values}
        except TypeError:
            return None
        return bool(expected & installed)

    node_status = {
        "unet_loader": _component_status("nodes", ("UNETLoader",)),
        "clip_loader": _component_status("nodes", ("CLIPLoader",)),
        "vae_loader": _component_status("nodes", ("VAELoader",)),
        "seedvr2": _component_status(
            "nodes",
            ("SeedVR2", "SeedVR2Conditioning", "SeedVR2Preprocess", "SeedVR2PostProcessing"),
        ),
        "nvidia_upscale": _component_status(
            "nodes", ("NvidiaUpscale", "RTXVideoSuperResolution")
        ),
        "face_refine": _component_status(
            "nodes", ("ForbiddenVisionFaceProcessorIntegrated",)
        ),
    }
    plugin_status = {
        name: _component_status("plugins", (name,))
        for name in ("seedvr2", "nvidia_upscale", "forbidden_vision_face")
    }
    result = {
        "id": profile["id"],
        "label": profile["label"],
        "model_name": profile["model_name"],
        "clip_name": profile["clip_name"],
        "vae_name": profile["vae_name"],
        "clip_type": profile["clip_type"],
        "prompt_mode": profile["prompt_mode"],
        "capabilities": profile_capabilities(profile["id"]),
        "defaults": copy.deepcopy(profile["defaults"]),
        "dual_defaults": copy.deepcopy(profile["dual_defaults"]),
        "face_refine_defaults": copy.deepcopy(profile["face_refine_defaults"]),
        "post_sampler_defaults": copy.deepcopy(profile["post_sampler_defaults"]),
        "latent_sampler_defaults": copy.deepcopy(profile["latent_sampler_defaults"]),
        "seedvr2_model": profile["seedvr2_model"],
        "seedvr2_vae": profile["seedvr2_vae"],
        "namespaces": {
            "lora": profile["lora_namespace"],
            "pool": profile["pool_namespace"],
            "style": profile["style_namespace"],
        },
        "available": availability,
        "missing": missing,
        "nodes": node_status,
        "plugins": plugin_status,
    }
    if profile["id"] == "moss_image":
        result["variants"] = {key: {"model_name": filename, "available": _contains("models", filename)}
                              for key, filename in MOSS_VARIANTS.items()}
    return result


def profile_ids() -> tuple[str, ...]:
    return MODEL_PROFILE_IDS

