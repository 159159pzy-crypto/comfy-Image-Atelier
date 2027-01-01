"""Build native MOSS-Image bases and pass their actual endpoints into the v5 repair chain."""
from __future__ import annotations

import copy
from typing import Any

from .moss_layout import compile_layout
from .pipeline_v3 import BaseGraph, build_pipeline
from .sampling import latent_upscale_node
from .single_workbench import active_lora_pipelines, resolve_single_runtime


SPECTRUM_INPUTS = {
    "warmup_steps": 7, "detail_guard_steps": 1, "tail_actual_steps": 1,
    "post_guard_horizon_cap": 2, "window_size": 2.0, "flex_window": 0.5,
    "cache_device": "main_device", "debug": False, "error_tolerance": 1.0,
}


def spectrum_parameters(schema: dict | None, frozen: dict | None = None) -> dict:
    """Map the reference settings to the active node's named, ordered inputs."""
    from .workflow import WorkflowError
    if not isinstance(schema, dict) or not schema.get("model") or schema["model"][0] != "MODEL":
        raise WorkflowError("缺少 SpectrumMOSSImageAdaptive 节点的有效输入定义，请刷新 ComfyUI 节点信息")
    if frozen is not None and (not isinstance(frozen, dict) or set(frozen) - (set(schema) - {"model"})):
        raise WorkflowError("历史 Spectrum 参数与当前节点不兼容，无法按原参数重跑")
    result = {}
    for name, spec in schema.items():
        if name == "model":
            continue
        if not isinstance(spec, (tuple, list)) or not spec:
            raise WorkflowError(f"Spectrum 节点参数 {name} 定义无效")
        kind = spec[0]
        options = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
        choices = kind if isinstance(kind, list) else options.get("options") if kind == "COMBO" else None
        supported = isinstance(choices, list) or kind in ("INT", "FLOAT", "STRING", "BOOLEAN")
        if not supported or options.get("forceInput"):
            raise WorkflowError(f"Spectrum 节点有未支持的必需连接 {name}，请关闭加速或选择兼容版本")
        if frozen is not None and name in frozen:
            value = frozen[name]
        elif name in SPECTRUM_INPUTS:
            value = SPECTRUM_INPUTS[name]
        elif "default" in options:
            value = options["default"]
        else:
            raise WorkflowError(f"Spectrum 新参数 {name} 缺少默认值，请关闭加速或选择兼容版本")
        if choices is not None:
            valid = value in choices
        elif kind == "BOOLEAN":
            valid = type(value) is bool
        elif kind == "STRING":
            valid = isinstance(value, str)
        else:
            valid = type(value) is int if kind == "INT" else type(value) in (int, float)
            valid = valid and options.get("min", float("-inf")) <= value <= options.get("max", float("inf"))
        if not valid:
            raise WorkflowError(f"Spectrum 参数 {name} 的值与当前节点定义不兼容")
        result[name] = value
    return result


def sampling_record(graph: dict) -> dict:
    """Project the actual executable graph onto small, public sampling fields."""
    record = {"stages": [], "spectrum": None}
    spectrum = graph.get("moss:spectrum")
    if spectrum:
        record["spectrum"] = {k: v for k, v in spectrum["inputs"].items() if k != "model"}
    resize = graph.get("moss:enlarge")
    if resize:
        values = resize["inputs"]
        if resize["class_type"] == "SesquiLatentUpscale":
            record["dual_upscale"] = {"method": "sesqui", **{key: values[key] for key in
                                                            ("scale", "model_format", "half_precision")}}
        else:
            record["dual_upscale"] = {"method": values["upscale_method"], "scale": values["scale_by"]}

    base_names = {"moss:sample": "base", "moss:first": "base_first", "moss:second": "base_second"}
    for node_id, node in graph.items():
        kind = node["class_type"]
        if kind not in {"KSampler", "KSamplerAdvanced", "ForbiddenVisionFaceProcessorIntegrated"}:
            continue
        values = node["inputs"]
        seed = values.get("noise_seed", values.get("seed"))
        if isinstance(seed, list):
            # The v5 execution gate forwards its input 'a' as an integer.
            gate = graph[seed[0]]["inputs"]["values.a"]
            seed = graph[gate[0]]["inputs"]["value"]
        stage = {
            "stage": base_names.get(node_id, node["_meta"]["pipeline_stage"]), "node_type": kind, "seed": seed,
            "steps": values["steps"], "start_at_step": values.get("start_at_step", 0),
            "end_at_step": values.get("end_at_step", values["steps"]),
            "cfg": values.get("cfg", values.get("cfg_scale")), "sampler_name": values.get("sampler_name", values.get("sampler")),
            "scheduler": values["scheduler"], "spectrum_enabled": values["model"][0] == "moss:spectrum",
        }
        for key in ("denoise", "add_noise", "return_with_leftover_noise"):
            if key in values:
                stage[key] = values[key]
        if "denoise_strength" in values:
            stage["denoise"] = values["denoise_strength"]
        record["stages"].append(stage)
    return record


def required_moss_nodes(settings: dict[str, Any]) -> set[str]:
    required = {"SkipLayerGuidanceDiTSimple"}
    if settings["generation_mode"] == "txt2img":
        required.add("EmptyFlux2LatentImage")
    if settings["spectrum_enabled"]:
        required.add("SpectrumMOSSImageAdaptive")
    if settings["moss_layout"].get("items"):
        required.add("PrimitiveStringMultiline")
    stacks = {"primary": settings["loras"], "secondary": settings["single"]["loras_secondary"]}
    if any(row["enabled"] for stack in active_lora_pipelines(settings) for row in stacks[stack]):
        required.add("LoraLoaderModelOnly")
    return required


def render_moss(ui_template: dict, settings: dict, sample_seed: int, prompt_seed: int,
                filename_prefix: str, resolved_prompt: str, resolved_prompt_full: str,
                frozen_positive_prompt: str, frozen_negative_prompt: str,
                resource_paths: dict[str, str] | None, single_runtime: dict | None,
                execution_nonce: int | None, spectrum_inputs: dict | None = None, *, exact_positive: bool = False,
                post_sampler_seed: int | None = None) -> tuple[dict, dict]:
    from .workflow import WorkflowError, _mapped_resource_name, _v2_prompt

    graph = {}

    def add(key: str, kind: str, **inputs: Any) -> list:
        node_id = "moss:" + key
        graph[node_id] = {"class_type": kind, "inputs": inputs}
        return [node_id, 0]

    single = settings["workbench"] == "single"
    controls = settings["single"]
    image_mode = settings["generation_mode"] == "img2img"
    if single:
        runtime, positive, effective, negative = resolve_single_runtime(
            settings, single_runtime, frozen_positive_prompt, frozen_negative_prompt,
        )
        if "effective_positive" not in runtime:
            effective = {key: compile_layout(settings["moss_layout"], text, settings["width"], settings["height"])
                         for key, text in effective.items()}
    else:
        runtime = {}
        positive = frozen_positive_prompt or _v2_prompt(settings, resolved_prompt, resolved_prompt_full, exact=exact_positive)
        negative = frozen_negative_prompt or settings["negative_prompt"]
        effective = {"primary": positive}

    model = add("model", "UNETLoader", unet_name=_mapped_resource_name(settings["model_name"], resource_paths),
                weight_dtype=controls["weight_dtype"] if single else "default")
    clip = add("clip", "CLIPLoader", clip_name=_mapped_resource_name(settings["clip_name"], resource_paths),
               type="moss_image", device="default")
    vae = add("vae", "VAELoader", vae_name=_mapped_resource_name(settings["vae_name"], resource_paths))
    pipes = {}
    for name in sorted(active_lora_pipelines(settings)):
        adapted = model
        stack = settings["loras"] if name == "primary" else controls["loras_secondary"]
        for index, lora in enumerate(stack):
            if lora["enabled"]:
                adapted = add(f"{name}:lora:{index}", "LoraLoaderModelOnly", model=adapted,
                              lora_name=lora["filename"], strength_model=lora["strength"])
        guided = add(f"{name}:slg", "SkipLayerGuidanceDiTSimple", model=adapted,
                     single_layers="22", double_layers="", start_percent=0.0, end_percent=1.0)
        text = effective[name]
        if settings["moss_layout"]["items"]:
            # CLIPTextEncode's editable text widget treats {…} as wildcard
            # syntax when the ComfyUI frontend converts a PNG back to a prompt.
            text = add(f"{name}:layout", "PrimitiveStringMultiline", value=text)
        pos = add(f"{name}:positive", "CLIPTextEncode", clip=clip, text=text)
        neg = add(f"{name}:negative", "CLIPTextEncode", clip=clip, text=negative)
        zero = (controls["zero_negative" if name == "primary" else "secondary_zero_negative"]
                if single else settings["zero_negative"])
        if zero:
            neg = add(f"{name}:zero", "ConditioningZeroOut", conditioning=neg)
        pipes[name] = {"model": guided, "positive": pos, "negative": neg}

    if image_mode:
        if not runtime.get("input_image"):
            raise WorkflowError("图生图缺少已上传的输入图像")
        pixels = add("input", "LoadImage", image=runtime["input_image"])
        tile = controls["vae_encode"]
        latent = add("input:encode", "VAEEncodeTiled" if tile["tiled"] else "VAEEncode", vae=vae, pixels=pixels,
                     **({k: v for k, v in tile.items() if k != "tiled"} if tile["tiled"] else {}))
    else:
        latent = add("empty", "EmptyFlux2LatentImage", width=settings["width"], height=settings["height"], batch_size=1)

    is_dual = settings["base_mode"] == "dual_sampler"
    dual = controls["dual"] if single else settings["dual"]
    first_name = (dual["first_pipeline"] if is_dual else controls["normal_pipeline"]) if single else "primary"
    first_pipe = dict(pipes[first_name])
    if settings["spectrum_enabled"]:
        if spectrum_inputs is None:
            raise WorkflowError("启用 Spectrum 前需要从当前 ComfyUI 读取节点参数")
        first_pipe["model"] = add("spectrum", "SpectrumMOSSImageAdaptive", model=first_pipe["model"], **spectrum_inputs)
    sampler = {key: settings[key] for key in ("steps", "cfg", "sampler_name", "scheduler")}
    final_name = first_name
    if is_dual:
        pass_flags = {}
        for stage in ("first", "second"):
            pass_flags[stage] = {
                "add_noise": "enable" if not single or dual[f"{stage}_add_noise"] else "disable",
                "return_with_leftover_noise": "enable" if single and dual[f"{stage}_leftover_noise"] else "disable",
            }
        first = add("first", "KSamplerAdvanced", latent_image=latent, noise_seed=sample_seed,
                    start_at_step=0, end_at_step=settings["steps"], **sampler, **first_pipe, **pass_flags["first"])
        resize = latent_upscale_node(first, dual, dual["scale"])
        enlarged = add("enlarge", resize["class_type"], **resize["inputs"])
        final_name = dual["second_pipeline"] if single else "primary"
        final = add("second", "KSamplerAdvanced", latent_image=enlarged, noise_seed=sample_seed, steps=settings["steps"],
                    start_at_step=dual["switch_step"], end_at_step=settings["steps"], cfg=dual["second_cfg"],
                    sampler_name=dual["second_sampler_name"], scheduler=dual["second_scheduler"],
                    **pipes[final_name], **pass_flags["second"])
    else:
        first = final = add("sample", "KSampler", latent_image=latent, seed=sample_seed, **sampler, **first_pipe,
                            denoise=controls["denoise"] if image_mode else settings["base_denoise"])

    face = settings["upscalers"]["face_refine"]
    if face["enabled"]:
        face_pipe = pipes[controls["face_pipeline"] if single else "primary"]
        add("face", "ForbiddenVisionFaceProcessorIntegrated", **face_pipe, clip=clip, vae=vae,
            seed=sample_seed, **{k: v for k, v in face.items() if k != "enabled"})
    base = BaseGraph(first[0], final[0], vae[0], "moss:face", repair_model=pipes[final_name]["model"])
    api, ui = build_pipeline(graph, ui_template, settings, sample_seed, prompt_seed, filename_prefix,
                             resource_paths=resource_paths, execution_nonce=execution_nonce, base_graph=base,
                             post_sampler_seed=post_sampler_seed)
    if single:
        ui["extra"]["single_workbench"] = {
            "settings": copy.deepcopy(controls), "positive": positive, "negative": negative,
            "effective_positive": effective, "api_prompt": copy.deepcopy(api),
        }
    return api, ui
