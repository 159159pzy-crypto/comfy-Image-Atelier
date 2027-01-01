"""Shared, typed image/latent repair chain and faithful editable UI export.

The legacy attachment adapter still prepares the two base sampler modes. This
module starts at their final LATENT and only crosses a VAE boundary when the
next enabled operation actually requires the other representation.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any

from .comfy_extension.atelier_resources.model_protocol import CHECK, LOADER, SOURCE_SOCKET
from .sampling import latent_upscale_node, pixel_hires_resizes


STAGE_LABELS = {
    "base": "底图", "pixel_hires": "像素高清", "nvidia": "N 卡 VSR",
    "seedvr2": "SeedVR2", "latent": "潜空间放大", "post_sampler": "整图后采样",
    "face_refine": "脸部细化", "dlss": "DLSS", "export": "导出保存",
}
STAGE_ORDER = tuple(STAGE_LABELS)
STAGE_ORDER_V4 = ("base", "pixel_hires", "latent", "post_sampler", "face_refine", "seedvr2", "nvidia", "dlss", "export")
MAX_EXECUTION_NONCE = 2**53 - 1
_TILING = {"tiled": True, "tile_size": 512, "overlap": 64, "temporal_size": 64, "temporal_overlap": 8}


@dataclass(frozen=True)
class BaseGraph:
    """References from an independently built base graph into the shared repair chain."""

    first_sampler: str
    final_sampler: str
    vae: str = "167:58"
    face: str = "1253:1215"
    repair_model: list[Any] | None = None


def _link(value: Any) -> bool:
    return (isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)
            and type(value[1]) is int)


def stage_order(version: int) -> tuple[str, ...]:
    return STAGE_ORDER_V4 if version >= 4 else STAGE_ORDER


def needs_main_encode(settings: dict[str, Any]) -> bool:
    stages = settings["upscalers"]
    prior_image_stages = ("pixel_hires",) if settings.get("pipeline_version", 2) >= 4 else ("pixel_hires", "nvidia", "seedvr2")
    return (any(stages[key]["enabled"] for key in prior_image_stages)
            and (stages["latent"]["enabled"] or stages["post_sampler"]["enabled"]))


def required_node_classes(settings: dict[str, Any]) -> set[str]:
    """Return repair-stage requirements, in addition to existing base checks."""
    stages = settings["upscalers"]
    required: set[str] = {"PrimitiveInt", "ComfyMathExpression", "VRAM_Debug"}
    if settings.get("model_profile") == "moss_image":
        from .moss_workflow import required_moss_nodes
        required.update(required_moss_nodes(settings))
    if stages["pixel_hires"]["enabled"]:
        required.update({"UpscaleModelLoader", "ImageUpscaleWithModel"})
        if pixel_hires_resizes(settings):
            required.add("ImageScaleBy")
    if stages["nvidia"]["enabled"]:
        required.add("RTXVideoSuperResolution")
    if stages["seedvr2"]["enabled"]:
        required.update({"ImageScaleBy", "UNETLoader", "VAELoader", "SeedVR2Preprocess",
                         "VAEEncodeTiled", "SeedVR2Conditioning", "KSampler", "VAEDecodeTiled",
                         "SeedVR2PostProcessing"})
    if stages["latent"]["enabled"]:
        latent = settings["single"]["latent"] if settings["workbench"] == "single" else stages["latent"]
        required.add("SesquiLatentUpscale" if latent["upscale_method"] == "sesqui" else "LatentUpscaleBy")
        if settings.get("pipeline_version", 2) >= 4:
            required.add("KSampler")
    if stages["post_sampler"]["enabled"]:
        required.add("KSampler")
    if needs_main_encode(settings):
        tiled = settings["workbench"] != "single" or settings["single"]["vae_encode"]["tiled"]
        required.add("VAEEncodeTiled" if tiled else "VAEEncode")
    if stages["face_refine"]["enabled"]:
        required.add("ForbiddenVisionFaceProcessorIntegrated")
    if stages["dlss"]["enabled"]:
        required.add("DLSS5NeuralRender")
    return required


def _simplify_base(api: dict[str, Any], settings: dict[str, Any], prompt_seed: int) -> None:
    """Resolve constant switches so dormant branches cannot demand resources."""
    for node in api.values():
        if node["class_type"] == "EmptyLatentImage":
            node["inputs"].update(width=settings["width"], height=settings["height"], batch_size=1)
        elif node["class_type"] == "KreaSeedVarianceEnhancer":
            node["inputs"]["seed"] = prompt_seed

    def resolve(value: Any, seen: frozenset[str] = frozenset()) -> Any:
        if not _link(value) or value[0] not in api or value[0] in seen:
            return value
        node = api[value[0]]
        inputs = node["inputs"]
        kind = node["class_type"]
        visited = seen | {value[0]}
        if kind in {"PrimitiveInt", "PrimitiveBoolean", "PrimitiveFloat", "FloatConstant"}:
            return resolve(inputs["value"], visited)
        if kind == "ModelPassThrough" and "model" in inputs:
            return resolve(inputs["model"], visited)
        if kind == "ComfySwitchNode":
            switch = resolve(inputs.get("switch"), visited)
            if isinstance(switch, bool):
                return resolve(inputs["on_true" if switch else "on_false"], visited)
        return value

    for node in api.values():
        node["inputs"] = {name: copy.deepcopy(resolve(value)) for name, value in node["inputs"].items()}


def build_pipeline(api: dict[str, Any], ui_template: dict[str, Any], settings: dict[str, Any],
                   sample_seed: int, prompt_seed: int, filename_prefix: str, *,
                   resource_paths: dict[str, str] | None = None,
                   execution_nonce: int | None = None,
                   post_sampler_seed: int | None = None,
                   base_graph: BaseGraph | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    from .single_workbench import _prune_graph
    from .workflow import V2_OUTPUT_ID, WorkflowError, _mapped_resource_name

    execution_nonce = 0 if execution_nonce is None else execution_nonce
    if type(execution_nonce) is not int or not 0 <= execution_nonce <= MAX_EXECUTION_NONCE:
        raise WorkflowError("execution_nonce 必须是 JavaScript 安全范围内的非负整数")

    api = copy.deepcopy(api)
    version = settings["pipeline_version"]
    stages = settings["upscalers"]
    if base_graph is None:
        base_graph = (BaseGraph("701:1245", "701:1246") if settings["base_mode"] == "dual_sampler"
                      else BaseGraph("691:1240", "691:1240"))
    final_sampler_id = base_graph.final_sampler
    final_sampler = api[final_sampler_id]["inputs"]
    inherited = {key: copy.deepcopy(final_sampler[key]) for key in ("model", "positive", "negative")}
    if base_graph.repair_model is not None:
        inherited["model"] = list(base_graph.repair_model)
    for node in api.values():
        node.setdefault("_meta", {}).update(pipeline_stage="base")

    def add(node_id: str, node_type: str, stage: str, **inputs: Any) -> list[Any]:
        api[node_id] = {"class_type": node_type, "inputs": inputs,
                        "_meta": {"title": f"{STAGE_LABELS[stage]} · {node_type}", "pipeline_stage": stage}}
        return [node_id, 0]

    image: list[Any] | None = None
    latent: list[Any] | None = [final_sampler_id, 0]
    latent_stage = "base"
    codec_index = 0
    single = settings["single"]
    encode_config = single["vae_encode"] if settings["workbench"] == "single" else _TILING
    decode_config = single["vae_decode"] if settings["workbench"] == "single" else _TILING

    def ensure_image() -> list[Any]:
        nonlocal image, codec_index
        if image is None:
            assert latent is not None
            codec_index += 1
            config = decode_config
            image = add(f"v3:decode:{codec_index}", "VAEDecodeTiled" if config["tiled"] else "VAEDecode",
                        latent_stage, samples=list(latent), vae=[base_graph.vae, 0],
                        **({k: v for k, v in config.items() if k != "tiled"} if config["tiled"] else {}))
        return list(image)

    def ensure_latent(stage: str) -> list[Any]:
        nonlocal latent, latent_stage, codec_index
        if latent is None:
            assert image is not None
            codec_index += 1
            config = encode_config
            latent = add(f"v3:encode:{codec_index}", "VAEEncodeTiled" if config["tiled"] else "VAEEncode",
                         stage, pixels=list(image), vae=[base_graph.vae, 0],
                         **({k: v for k, v in config.items() if k != "tiled"} if config["tiled"] else {}))
            latent_stage = stage
        return list(latent)

    active_stages = [stage for stage in stage_order(version)
                     if stage in {"base", "export"} or stages[stage]["enabled"]]
    next_stages = dict(zip(active_stages, active_stages[1:]))

    def finish_stage(stage: str) -> None:
        """Clean after the last operation, including an already-needed decode.

        Keep latent-to-latent paths intact. Every cleanup remains on the image
        dependency chain, so the existing execution nonce also invalidates it.
        Model and conditioning branches retain their normal cache behavior.
        """
        nonlocal image, latent
        node_id = f"v3:cleanup:{stage}"
        options = {"empty_cache": True, "gc_collect": True, "unload_all_models": False}
        if image is None and next_stages[stage] in {"latent", "post_sampler"}:
            assert latent is not None
            latent = add(node_id, "VRAM_Debug", stage, **options, any_input=list(latent))
        else:
            add(node_id, "VRAM_Debug", stage, **options, image_pass=ensure_image())
            image = [node_id, 1]
        api[node_id]["_meta"]["title"] = f"{STAGE_LABELS[stage]} · 清缓存与垃圾回收"

    finish_stage("base")
    if stages["pixel_hires"]["enabled"]:
        config = stages["pixel_hires"]
        model = add("v3:pixel:model", "UpscaleModelLoader", "pixel_hires",
                    model_name=_mapped_resource_name(config["model_name"], resource_paths))
        image = add("v3:pixel:upscale", "ImageUpscaleWithModel", "pixel_hires",
                    upscale_model=model, image=ensure_image())
        latent = None
        if pixel_hires_resizes(settings):
            image = add("v3:pixel:resize", "ImageScaleBy", "pixel_hires", image=image,
                        upscale_method=config["upscale_method"], scale_by=config["percent"] / 100)
        finish_stage("pixel_hires")
    def nvidia_stage() -> None:
        nonlocal image, latent
        config = stages["nvidia"]
        image = add("v3:vsr", "RTXVideoSuperResolution", "nvidia", images=ensure_image(),
                    **{"resize_type": config["resize_type"], "resize_type.scale": config["scale"],
                       "quality": config["quality"]})
        latent = None
    def seedvr2_stage() -> None:
        nonlocal image, latent
        config = stages["seedvr2"]
        resized = add("v3:seed:resize", "ImageScaleBy", "seedvr2", image=ensure_image(),
                      upscale_method="lanczos", scale_by=config["scale_by"])
        model = add("v3:seed:model", "UNETLoader", "seedvr2",
                    unet_name=_mapped_resource_name(config["model_name"], resource_paths), weight_dtype=config["weight_dtype"])
        vae = add("v3:seed:vae", "VAELoader", "seedvr2",
                  vae_name=_mapped_resource_name(config["vae_name"], resource_paths))
        prepared = add("v3:seed:prepare", "SeedVR2Preprocess", "seedvr2", resized_images=resized)
        encoded = add("v3:seed:encode", "VAEEncodeTiled", "seedvr2", pixels=prepared, vae=vae, **config["encode"])
        conditioning = add("v3:seed:conditioning", "SeedVR2Conditioning", "seedvr2", model=model, vae_conditioning=encoded)
        sampled = add("v3:seed:sample", "KSampler", "seedvr2", model=model, positive=conditioning,
                      negative=[conditioning[0], 1], latent_image=encoded, seed=sample_seed, **config["sampler"])
        decoded = add("v3:seed:decode", "VAEDecodeTiled", "seedvr2", samples=sampled, vae=vae, **config["decode"])
        # The reference must precede padding. Using the padded conditioning
        # image here would retain padding and alter downstream geometry.
        image = add("v3:seed:finish", "SeedVR2PostProcessing", "seedvr2", images=decoded,
                    original_resized_images=resized, color_correction_method=config["color_correction_method"])
        latent = None
    def latent_stage_op() -> None:
        nonlocal latent, latent_stage, image
        config = single["latent"] if settings["workbench"] == "single" else stages["latent"]
        resize = latent_upscale_node(ensure_latent("latent"), config, stages["latent"]["scale_by"])
        latent = add("v3:latent", resize["class_type"], "latent", **resize["inputs"])
        if version >= 4:
            latent = add("v4:latent:sample", "KSampler", "latent", latent_image=latent,
                         seed=sample_seed, **inherited, **stages["latent"]["sampler"])
        latent_stage, image = "latent", None

    def post_sampler_stage() -> None:
        nonlocal latent, latent_stage, image
        latent = add("v3:post", "KSampler", "post_sampler", latent_image=ensure_latent("post_sampler"),
                     seed=sample_seed if post_sampler_seed is None else post_sampler_seed, **inherited,
                     **{k: v for k, v in stages["post_sampler"].items() if k != "enabled"})
        latent_stage, image = "post_sampler", None
    def face_refine_stage() -> None:
        nonlocal image, latent
        # Single-workbench overrides have already selected the face stack.
        face_inputs = copy.deepcopy(api[base_graph.face]["inputs"])
        face_inputs["image"] = ensure_image()
        image = add("v3:face", "ForbiddenVisionFaceProcessorIntegrated", "face_refine", **face_inputs)
        latent = None

    operations = {"nvidia": nvidia_stage, "seedvr2": seedvr2_stage, "latent": latent_stage_op,
                  "post_sampler": post_sampler_stage, "face_refine": face_refine_stage}
    for stage in stage_order(version):
        if stage in operations and stages[stage]["enabled"]:
            operations[stage]()
            finish_stage(stage)
    if stages["dlss"]["enabled"]:
        image = add("v3:dlss", "DLSS5NeuralRender", "dlss", images=ensure_image(),
                    **{k: v for k, v in stages["dlss"].items() if k != "enabled"})
        latent = None
        finish_stage("dlss")
    add(V2_OUTPUT_ID, "SaveImage", "export", images=ensure_image(), filename_prefix=filename_prefix)
    _simplify_base(api, settings, prompt_seed)
    # A declared input changes ComfyUI's ancestry cache key without changing
    # the actual sampling seed. Keep resource/conditioning branches cacheable.
    # Insert after constant folding so both dynamic inputs survive UI export.
    seed = add("v3:run:seed", "PrimitiveInt", "base", value=sample_seed)
    nonce = add("v3:run:nonce", "PrimitiveInt", "base", value=execution_nonce)
    add("v3:run:gate", "ComfyMathExpression", "base", expression="a",
        **{"values.a": seed, "values.b": nonce})
    first_sampler_id = base_graph.first_sampler
    seed_input = "noise_seed" if api[first_sampler_id]["class_type"] == "KSamplerAdvanced" else "seed"
    api[first_sampler_id]["inputs"][seed_input] = ["v3:run:gate", 1]
    api = _prune_graph(api, V2_OUTPUT_ID)
    ui = export_ui_workflow(api, ui_template, pipeline_version=version)
    ui.setdefault("extra", {})["pipeline"] = {
        "version": version, "stages": active_stages,
        "execution_nonce": execution_nonce,
        "api_prompt": copy.deepcopy(api),
    }
    return api, ui


# Widget order is part of ComfyUI's editable-workflow format, unlike the API
# input dictionary. Explicit contracts avoid exporting stale template values.
_WIDGETS = {
    LOADER: ["unet_name", "weight_dtype", "fingerprint", "sha256"],
    CHECK: ["unet_name", "weight_dtype", "fingerprint", "sha256", "attempt_id"],
    "VRAM_Debug": ["empty_cache", "gc_collect", "unload_all_models"],
    "PrimitiveInt": ["value", "@fixed"], "ComfyMathExpression": ["expression"],
    "ComfySwitchNode": ["switch"], "EmptyImage": ["width", "height", "batch_size", "color"],
    "PrimitiveStringMultiline": ["value"],
    "UNETLoader": ["unet_name", "weight_dtype"], "CLIPLoader": ["clip_name", "type", "device"],
    "VAELoader": ["vae_name"], "CLIPTextEncode": ["text"], "LoadImage": ["image", "upload"],
    "Lora Loader (LoraManager)": ["__lm_autocomplete_meta_text", "text", "loras"],
    "KSampler": ["seed", "@fixed", "steps", "cfg", "sampler_name", "scheduler", "denoise"],
    "KSamplerAdvanced": ["add_noise", "noise_seed", "@fixed", "steps", "cfg", "sampler_name", "scheduler",
                         "start_at_step", "end_at_step", "return_with_leftover_noise"],
    "EmptyLatentImage": ["width", "height", "batch_size"],
    "EmptyFlux2LatentImage": ["width", "height", "batch_size"],
    "LoraLoaderModelOnly": ["lora_name", "strength_model"],
    "SkipLayerGuidanceDiTSimple": ["double_layers", "single_layers", "start_percent", "end_percent"],
    "VAEDecodeTiled": ["tile_size", "overlap", "temporal_size", "temporal_overlap"],
    "VAEEncodeTiled": ["tile_size", "overlap", "temporal_size", "temporal_overlap"],
    "SesquiLatentUpscale": ["model_format", "scale", "half_precision"],
    "LatentUpscaleBy": ["upscale_method", "scale_by"], "UpscaleModelLoader": ["model_name"],
    "ImageScaleBy": ["upscale_method", "scale_by"], "SeedVR2PostProcessing": ["color_correction_method"],
    "RTXVideoSuperResolution": ["resize_type", "resize_type.scale", "quality"],
    "DLSS5NeuralRender": ["style", "intensity", "local_tone", "local_struct", "output_view", "output_mix", "gpu_gen"],
    "ForbiddenVisionFaceProcessorIntegrated": [
        "steps", "cfg_scale", "sampler", "scheduler", "denoise_strength", "seed", "@fixed", "face_selection",
        "detection_confidence", "manual_rotation", "processing_resolution", "enable_pre_upscale", "upscaler_model",
        "crop_padding", "face_positive_prompt", "replace_positive_prompt", "face_negative_prompt",
        "replace_negative_prompt", "exclusions", "blend_softness", "mask_expansion", "sampling_mask_blur_size",
        "sampling_mask_blur_strength", "enable_color_correction", "enable_segmentation",
        "enable_differential_diffusion", "enable_lightness_rescue", "enable_final_refinement", "offload_models_to_cpu",
    ],
    "SaveImage": ["filename_prefix"],
    "KreaSeedVarianceEnhancer": ["randomize_percent", "auto_strength_factor", "strength", "noise_insert",
        "steps_switchover_percent", "seed", "@fixed", "mask_starts_at", "mask_percent", "log_to_console",
        "noise_distribution", "granularity"],
}
_OUTPUTS = {
    LOADER: [SOURCE_SOCKET], CHECK: ["MODEL"],
    "VRAM_Debug": ["*", "IMAGE", "MODEL", "INT", "INT"],
    "PrimitiveInt": ["INT"], "ComfyMathExpression": ["FLOAT", "INT", "BOOLEAN"],
    "PrimitiveStringMultiline": ["STRING"],
    "UNETLoader": ["MODEL"], "CLIPLoader": ["CLIP"], "VAELoader": ["VAE"],
    "Lora Loader (LoraManager)": ["MODEL", "CLIP", "STRING", "STRING"],
    "CLIPTextEncode": ["CONDITIONING"], "ConditioningZeroOut": ["CONDITIONING"],
    "KreaSeedVarianceEnhancer": ["CONDITIONING", "STRING"], "SeedVR2Conditioning": ["CONDITIONING", "CONDITIONING"],
    "KSampler": ["LATENT"], "KSamplerAdvanced": ["LATENT"], "EmptyLatentImage": ["LATENT"],
    "SesquiLatentUpscale": ["LATENT"], "LatentUpscaleBy": ["LATENT"],
    "VAEEncode": ["LATENT"], "VAEEncodeTiled": ["LATENT"], "VAEDecode": ["IMAGE"], "VAEDecodeTiled": ["IMAGE"],
    "UpscaleModelLoader": ["UPSCALE_MODEL"], "ImageUpscaleWithModel": ["IMAGE"], "ImageScaleBy": ["IMAGE"],
    "SeedVR2Preprocess": ["IMAGE"], "SeedVR2PostProcessing": ["IMAGE"],
    "RTXVideoSuperResolution": ["IMAGE", "FLOAT", "INT", "INT"], "DLSS5NeuralRender": ["IMAGE"],
    "LoadImage": ["IMAGE", "MASK"], "SaveImage": [],
    "EmptyFlux2LatentImage": ["LATENT"], "LoraLoaderModelOnly": ["MODEL"],
    "SkipLayerGuidanceDiTSimple": ["MODEL"], "SpectrumMOSSImageAdaptive": ["MODEL"],
}
_INPUT_SOCKETS = {
    CHECK: [("source", SOURCE_SOCKET)],
    "VRAM_Debug": [("any_input", "*"), ("image_pass", "IMAGE"), ("model_pass", "MODEL")],
}
_OUTPUT_NAMES = {
    "VRAM_Debug": ["any_output", "image_pass", "model_pass", "freemem_before", "freemem_after"],
}


def workflow_widgets(kind: str, inputs: dict[str, Any], graph: dict | None = None) -> list[Any]:
    """Project API values in ComfyUI widget order, including linked seed placeholders."""
    widget_names = _WIDGETS.get(kind)
    if kind == "ResizeImageMaskNode":
        # The active resize mode owns a widget slot even when it is wired
        # to a FloatConstant. The interpolation combo must come after it.
        widget_names = ["resize_type", *(name for name in inputs if name.startswith("resize_type.")),
                        "scale_method"]
    if widget_names is None:
        # Spectrum's scalar input order comes from this peer's object_info;
        # plugin releases have changed widget positions and added switches.
        widget_names = [name for name, value in inputs.items() if not _link(value)]
    values = []
    for name in widget_names:
        if name == "@fixed":
            values.append("fixed")
            continue
        value = inputs.get(name, "default" if name == "device" else "image" if name == "upload" else None)
        if _link(value):
            producer = (graph or {}).get(value[0], {})
            if value[1] == 0 and producer.get("class_type") in {"FloatConstant", "PrimitiveBoolean"}:
                value = producer["inputs"]["value"]
            elif kind == "CLIPTextEncode" and name == "text":
                value = ""
            elif kind == "EmptyImage":
                value = {"width": 512, "height": 512, "batch_size": 1, "color": 0}[name]
            else:
                value = 0
        if isinstance(value, dict) and "__value__" in value:
            value = value["__value__"]
        values.append(copy.deepcopy(value))
    return values


def attached_nodes(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index template instances as graphToPrompt does, including group:node ids."""
    groups = {g["id"]: g for g in workflow.get("definitions", {}).get("subgraphs", [])}
    nodes = {str(n["id"]): n for n in workflow.get("nodes", []) if "id" in n}
    nodes.update({f"{key}:{inner['id']}": inner for key, outer in nodes.items()
                  for inner in groups.get(outer["type"], {}).get("nodes", [])})
    return nodes


def selected_properties(kind: str, inputs: dict, properties: dict) -> dict:
    """Sync fields that extensions read separately from ComfyUI widget values."""
    result = properties.copy()
    if kind == "ResolutionPreset":
        # The plugin rebuilds resolution_json from this property on graphToPrompt.
        # A template preset id or alignment can silently change the requested size.
        size = json.loads(inputs["resolution_json"])
        result["resolutionPresetState"] = {"version": size["version"], "width": size["width"],
                                           "height": size["height"], "alignment": 8}
    if kind in {"UNETLoader", "CLIPLoader", "VAELoader"} and "models" in result:
        # The template's download suggestion belongs only to its original file.
        selected = inputs[_WIDGETS[kind][0]]
        hints = result["models"]
        if not isinstance(hints, list) or not all(isinstance(h, dict) and h.get("name") == selected for h in hints):
            result.pop("models")
    return result


def sync_attached_resources(api: dict[str, Any], workflow: dict[str, Any]) -> None:
    """Update the active nodes in a legacy workflow without flattening the editor."""
    owners = attached_nodes(workflow)
    for key, node in api.items():
        kind, inputs = node["class_type"], node["inputs"]
        if key not in owners or kind not in {"UNETLoader", "CLIPLoader", "VAELoader", "ResolutionPreset"}:
            continue
        owner = owners[key]
        if kind != "ResolutionPreset":
            owner["widgets_values"] = workflow_widgets(kind, inputs)
        owner["properties"] = selected_properties(kind, inputs, owner.get("properties", {}))


def record_v2_workflow(api: dict[str, Any], workflow: dict[str, Any]) -> None:
    """Keep the original v2 attachment but never ship a different model choice in it."""
    extra = workflow.setdefault("extra", {})
    if "pipeline_api_ids" not in extra:
        sync_attached_resources(api, workflow)
    extra["pipeline"] = {"version": 2, "api_prompt": copy.deepcopy(api)}


def refresh_submission_workflow(payload: dict, template: dict) -> None:
    """Rebuild every editable copy after adapting the actual execution graph."""
    graph = payload["prompt"]
    png = payload["extra_data"]["extra_pnginfo"]
    version = png["anima_random_webui"]["settings"]["pipeline_version"]
    workflow = export_ui_workflow(graph, template, pipeline_version=version)
    previous = png["workflow"].get("extra", {})
    if version == 2 and "pipeline_api_ids" not in previous:
        # The original canvas offset and third-party sidebars target the old
        # interactive template, not the freshly numbered execution graph.
        previous = previous.copy()
        defaults = template.get("extra", {})
        for key in ("ds", "aaaliceGroupNavigation", "aaaliceSidebar", "aaaliceSidebarPresets"):
            if key in defaults and previous.get(key) == defaults[key]:
                previous.pop(key, None)
    extra = {**previous, **workflow["extra"]}
    if "pipeline_widget_ids" not in workflow["extra"]:
        extra.pop("pipeline_widget_ids", None)
    extra.setdefault("pipeline", {"version": version})["api_prompt"] = copy.deepcopy(graph)
    if "single_workbench" in extra:
        extra["single_workbench"]["api_prompt"] = copy.deepcopy(graph)
    workflow["extra"] = extra
    png["workflow"] = workflow


def editable_graph(api: dict[str, Any]) -> dict[str, Any]:
    """Represent socket-only seeds and literal text without changing the submitted graph."""
    edited = api.copy()
    for key, node in api.items():
        kind, inputs = node["class_type"], node["inputs"]
        if kind == "ComfyMathExpression" and type(inputs.get("values.a")) is int:
            field, primitive, title = "values.a", "PrimitiveInt", "提示词种子"
        elif kind == "CLIPTextEncode" and isinstance(text := inputs.get("text"), str):
            # ComfyUI's dynamic prompt widget expands braces, removes comments
            # and interprets escapes on export. A linked multiline string is literal.
            if not any(token in text for token in ("{", "//", "/*", "\\")):
                continue
            field, primitive, title = "text", "PrimitiveStringMultiline", "提示词原文"
        else:
            continue
        control = f"atelier:widget:{key}:{field}"
        if control in api:
            raise ValueError(f"可编辑{title}与工作流节点冲突")
        edited[control] = {"class_type": primitive, "inputs": {"value": inputs[field]},
                           "_meta": {"title": title}}
        edited[key] = {**node, "inputs": {**inputs, field: [control, 0]}}
    return edited


def export_ui_workflow(api: dict[str, Any], template: dict[str, Any], *, pipeline_version: int = 3) -> dict[str, Any]:
    """Flatten the executable graph into an editable ComfyUI 0.4 workflow.

    Preserve custom node socket/widget metadata from the attached templates,
    while rebuilding every id/link and widget value from the submitted graph.
    """
    # Different instances of the same node can have different socket types
    # (MatchType) or different widget inputs (DynamicCombo).
    owners = attached_nodes(template)
    defaults = {}
    for graph in [template, *template.get("definitions", {}).get("subgraphs", [])]:
        for node in graph.get("nodes", []):
            defaults.setdefault(node["type"], node)
    examples = {}
    submitted = api
    api = editable_graph(submitted)
    ids = {key: index + 1 for index, key in enumerate(api)}
    nodes: dict[str, dict[str, Any]] = {}
    for index, (key, source) in enumerate(api.items()):
        kind = source["class_type"]
        example = owners.get(key, {})
        if example.get("type") != kind:
            example = defaults.get(kind, {})
        examples[key] = example
        properties = selected_properties(kind, source["inputs"], copy.deepcopy(example.get("properties", {})))
        properties.pop("aaaliceControlHostId", None)
        properties.update({"Node name for S&R": kind, "pipeline_api_id": key,
                           "pipeline_stage": source.get("_meta", {}).get("pipeline_stage", "base")})
        inputs = source["inputs"]
        values = workflow_widgets(kind, inputs, api)
        output_types = _OUTPUTS.get(kind)
        if output_types is None:
            output_types = [out.get("type", "*") for out in example.get("outputs", [])]
        output_names = _OUTPUT_NAMES.get(kind, output_types)
        outputs = [{"name": name, "type": output_type, "links": []}
                   for name, output_type in zip(output_names, output_types)]
        stage_index = stage_order(pipeline_version).index(properties["pipeline_stage"])
        nodes[key] = {"id": ids[key], "type": kind, "title": source.get("_meta", {}).get("title", kind),
                      "pos": [stage_index * 440 + (index % 2) * 40, (index // 2) * 240],
                      "size": [360, max(100, 55 + 26 * len(values))], "flags": {}, "order": index, "mode": 0,
                      "inputs": [], "outputs": outputs, "properties": properties, "widgets_values": values}
    def link_type(origin: str, slot: int) -> str:
        # The wildcard pass-through has a real LATENT/IMAGE source. Preserve
        # that wire type without changing the node's declared wildcard socket.
        source = api[origin]
        if source["class_type"] == "VRAM_Debug" and slot == 0:
            value = source["inputs"].get("any_input")
            if _link(value):
                return link_type(*value)
        outputs = nodes[origin]["outputs"]
        return outputs[slot]["type"] if slot < len(outputs) else "*"

    links = []
    for key, source in api.items():
        kind = source["class_type"]
        example_inputs = {item["name"]: item for item in examples[key].get("inputs", [])}
        if kind in _INPUT_SOCKETS:
            example_inputs = {name: {"name": name, "type": socket_type}
                              for name, socket_type in _INPUT_SOCKETS[kind]}
        # Keep normal sockets even when optional/unconnected; ComfyUI matches
        # their positional slots when configuring the imported node.
        ordered_names = [name for name, spec in example_inputs.items() if "widget" not in spec]
        ordered_names.extend(name for name, value in source["inputs"].items() if _link(value) and name not in ordered_names)
        for name in ordered_names:
            value = source["inputs"].get(name)
            spec = copy.deepcopy(example_inputs.get(name, {"name": name, "type": "*"}))
            spec["link"] = None
            if _link(value):
                origin, slot = value
                while len(nodes[origin]["outputs"]) <= slot:
                    nodes[origin]["outputs"].append({"name": "*", "type": "*", "links": []})
                output = nodes[origin]["outputs"][slot]
                wire_type = link_type(origin, slot)
                spec["type"] = wire_type
                link_id = len(links) + 1
                spec["link"] = link_id
                links.append([link_id, ids[origin], slot, ids[key], len(nodes[key]["inputs"]), wire_type])
                output["links"].append(link_id)
            nodes[key]["inputs"].append(spec)
    extra = {"pipeline_api_ids": {str(ids[key]): key for key in submitted}}
    if len(api) != len(submitted):
        extra["pipeline_widget_ids"] = {str(ids[key]): key for key in api if key not in submitted}
    return {"version": 0.4, "last_node_id": len(nodes), "last_link_id": len(links),
            "nodes": list(nodes.values()), "links": links, "groups": [], "config": {},
            "extra": extra}
