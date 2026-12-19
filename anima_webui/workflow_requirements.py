"""Validate the rendered API graph against the selected resources and live peer.

Configuration determines the intended files. The sampling edges determine which
loader will use each file, independent of node ids and insertion order.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .comfy_extension.atelier_resources.model_protocol import CHECK, LOADER
from .model_profiles import base_resource_roles, get_model_profile
from .native_v2_workflow import visible_graph
from .pipeline_v3 import _link, attached_nodes, editable_graph, selected_properties, workflow_widgets
from .resource_resolution import FACE_RESIZERS, capability_issue, face_upscaler_problem
from .sampling import node_input_issues
from .single_workbench import active_lora_pipelines
from .workflow import WorkflowError

Graph = dict[str, dict[str, Any]]
Issue = dict[str, str]


@dataclass(frozen=True)
class ModelLoaders:
    main: str
    seed_model: str | None
    seed_vae: str | None


def model_loaders(graph: Graph) -> ModelLoaders:
    """Follow MODEL wires only. A SeedVR2 sampler consumes an independent model."""
    def origin(link: Any) -> str:
        if not _link(link) or link[0] not in graph:
            raise WorkflowError("采样依赖缺少有效连接")
        return link[0]

    def source(link: Any, seen: frozenset[str] = frozenset()) -> str:
        key = origin(link)
        if key in seen or link[1] != 0:
            raise WorkflowError("主模型连接存在循环或输出端口错误")
        node = graph[key]
        if node["class_type"] == "UNETLoader":
            return key
        if node["class_type"] == CHECK:
            source_id = origin(node["inputs"].get("source"))
            if node["inputs"]["source"][1] != 0 or graph[source_id]["class_type"] != LOADER:
                raise WorkflowError("主模型核验节点未连接到受保护的加载器")
            return source_id
        if node["class_type"] == LOADER:
            raise WorkflowError("主模型加载器缺少本次采样前核验")
        inputs = node["inputs"]
        if node["class_type"] == "ComfySwitchNode":
            # The v2 attachment switches LoRA stacks, both rooted in one model.
            options = {source(inputs.get(pin), seen | {key}) for pin in ("on_false", "on_true")}
            if len(options) != 1:
                raise WorkflowError("采样分支的主模型加载器不唯一")
            return options.pop()
        return source(inputs.get("model"), seen | {key})

    main = set()
    seed_model = seed_vae = None
    for node in graph.values():
        if node["class_type"] not in {"KSampler", "KSamplerAdvanced", "ForbiddenVisionFaceProcessorIntegrated"}:
            continue
        inputs = node["inputs"]
        loader = source(inputs.get("model"))
        positive = origin(inputs.get("positive"))
        if graph[positive]["class_type"] != "SeedVR2Conditioning":
            main.add(loader)
            continue
        conditioning = graph[positive]["inputs"]
        if (seed_model is not None or origin(inputs.get("negative")) != positive
                or source(conditioning.get("model")) != loader):
            raise WorkflowError("SeedVR2 条件与采样加载器不一致")
        seed_model = loader
        encode = graph[origin(conditioning.get("vae_conditioning"))]
        seed_vae = origin(encode["inputs"].get("vae"))
        if graph[seed_vae]["class_type"] != "VAELoader":
            raise WorkflowError("SeedVR2 缺少独立的 VAE 加载器")
    if len(main) != 1 or seed_model in main:
        raise WorkflowError("采样使用的主模型加载器缺失、不唯一或与 SeedVR2 混用")
    primary = main.pop()
    if any(node["class_type"] in (CHECK, LOADER) for node in graph.values()):
        from .model_load import checked_attempt
        checked_attempt(graph, primary)
    return ModelLoaders(primary, seed_model, seed_vae)


def main_model_loader(graph: Graph) -> str:
    return model_loaders(graph).main


def _issue(module: str, field: str, code: str, message: str) -> Issue:
    return {"module": module, "field": field, "code": code, "message": message}


def _lora_files(graph: Graph) -> set[str]:
    """The v2 switch may share an enabled file across multiple adapter stacks."""
    names = set()
    for node in graph.values():
        inputs = node["inputs"]
        if node["class_type"] == "LoraLoaderModelOnly":
            names.add(inputs["lora_name"])
        elif node["class_type"] == "Lora Loader (LoraManager)":
            names.update(row["name"] for row in inputs["loras"]["__value__"] if row["active"])
        elif node["class_type"] == "Power Lora Loader (rgthree)":
            names.update(row["lora"] for row in inputs.values() if isinstance(row, dict) and row.get("on"))
    return names


def _resource_issues(graph: Graph, settings: dict, inventory: dict) -> list[Issue]:
    try:
        loaders = model_loaders(graph)
    except WorkflowError as error:
        return [_issue("base", "model_name", "main_model", str(error))]
    problems = []
    stacks = {"primary": settings["loras"], "secondary": settings["single"]["loras_secondary"]}
    active = {row["filename"] for name in active_lora_pipelines(settings) for row in stacks[name] if row["enabled"]}
    if _lora_files(graph) != active:
        problems.append(_issue("loras", "loras", "wrong_resource", "工作流中启用的 LoRA 与本张已核对的文件不一致"))
    images = sum(node["class_type"] == "LoadImage" for node in graph.values())
    if images != int(settings["generation_mode"] == "img2img"):
        problems.append(_issue("base", "input_image", "wrong_resource", "工作流的输入图片与本次生成模式不一致"))
    roles = base_resource_roles(settings)
    seed = settings["upscalers"]["seedvr2"]
    legacy = any(node["class_type"] == "Power Lora Loader (rgthree)" for node in graph.values())
    if sum(node["class_type"] == "CLIPLoader" for node in graph.values()) != 1:
        problems.append(_issue("base", "clip_name", "wrong_resource", "文本编码器加载器缺失或不唯一"))
    if sum(node["class_type"] == "VAELoader" for node in graph.values()) != 1 + int(loaders.seed_vae is not None):
        problems.append(_issue("base", "vae_name", "wrong_resource", "VAE 加载器与采样和放大角色不一致"))
    catalog = {(item["kind"], item["name"]): item for item in inventory.get("resource_catalog", [])}

    def file(module: str, field: str, kind: str, role: str, expected: str, actual: str) -> None:
        row = catalog.get((kind, actual)) if isinstance(actual, str) else None
        if (expected != actual or (kind in inventory and actual not in (inventory[kind] or []))
                or (row and role not in row.get("roles", []))):
            problems.append(_issue(module, field, "wrong_resource", f"工作流中的 {role} 与已核对资源不一致：{actual}"))

    if not legacy and bool(seed["enabled"]) != (loaders.seed_model is not None):
        problems.append(_issue("seedvr2", "upscalers.seedvr2", "wrong_resource", "SeedVR2 采样分支与设置不一致"))
    for key, node in graph.items():
        kind, values = node["class_type"], node["inputs"]
        if kind in {"UNETLoader", LOADER}:
            if key == loaders.main:
                file("base", "model_name", "models", roles["model_name"], settings["model_name"], values.get("unet_name"))
            elif key == loaders.seed_model:
                file("seedvr2", "upscalers.seedvr2.model_name", "models", "seedvr2.model", seed["model_name"], values.get("unet_name"))
            else:
                problems.append(_issue("base", "model_name", "wrong_resource", "工作流包含用途不明的模型加载器：" + key))
        elif kind == "CLIPLoader":
            file("base", "clip_name", "clips", roles["clip_name"], settings["clip_name"], values.get("clip_name"))
            encoder = get_model_profile(settings["model_profile"])["clip_type"]
            if values.get("type") != encoder or ("clip_types" in inventory and encoder not in (inventory["clip_types"] or [])):
                problems.append(_issue("base", "clip_type", "missing_encoder_type",
                                       f"CLIPLoader.type 与模型档案不兼容，需要：{encoder}"))
        elif kind == "VAELoader":
            if key == loaders.seed_vae:
                file("seedvr2", "upscalers.seedvr2.vae_name", "vaes", "seedvr2.vae", seed["vae_name"], values.get("vae_name"))
            else:
                file("base", "vae_name", "vaes", roles["vae_name"], settings["vae_name"], values.get("vae_name"))
        elif kind == "UpscaleModelLoader":
            pixel = settings["hires"] if legacy else settings["upscalers"]["pixel_hires"]
            file("pixel_hires", "hires.model_name" if legacy else "upscalers.pixel_hires.model_name", "upscale_models",
                 "upscale", pixel["model_name"], values.get("model_name"))
        elif kind == "ForbiddenVisionFaceProcessorIntegrated":
            face = settings["upscalers"]["face_refine"]
            field = "upscalers.face_refine.upscaler_model"
            name = values.get("upscaler_model")
            if not face["enabled"] or values.get("enable_pre_upscale") is not face["enable_pre_upscale"]:
                problems.append(_issue("face_refine", field, "wrong_resource", "工作流的脸部预放大开关与设置不一致"))
            elif face["enable_pre_upscale"]:
                if problem := face_upscaler_problem(name):
                    problems.append(_issue("face_refine", field, "invalid_choice", problem))
                elif name in FACE_RESIZERS:
                    if name != face["upscaler_model"]:
                        problems.append(_issue("face_refine", field, "wrong_resource", "工作流的脸部预放大方式与设置不一致"))
                else:
                    file("face_refine", field, "upscale_models", "upscale", face["upscaler_model"], name)
    return problems


def _dependencies(kind: str, inputs: dict) -> list[str]:
    if kind == "SesquiLatentUpscale":
        return ["sesqui." + inputs["model_format"]]
    if kind == "ForbiddenVisionFaceProcessorIntegrated":
        return ["face.detect", "face.segment"] if inputs.get("enable_segmentation", True) else ["face.detect"]
    if kind == "RTXVideoSuperResolution":
        return ["nvidia.vsr"]
    if kind == "DLSS5NeuralRender":
        return ["nvidia.dlss"]
    return []


def _invalid_literal(value: Any, spec: Any) -> bool:
    if not isinstance(spec, (list, tuple)) or not spec or _link(value):
        return False
    kind = spec[0]
    if kind == "BOOLEAN":
        return type(value) is not bool
    if kind == "INT":
        return type(value) is not int
    if kind == "FLOAT":
        return type(value) not in (int, float)
    if kind == "STRING":
        return not isinstance(value, str)
    # Custom sockets, dynamic inputs and combo branches are not primitive values.
    return False


def bypass_legacy_image_debug(graph: Graph, original: Graph) -> bool:
    """v2 only. Its optional debug nodes pass an unchanged IMAGE on slot 1.

    Never bypass an injected node, a model or latent dependency, a stage
    cleanup gate, or a different socket. Check the full rewrite before editing.
    """
    sources = {}
    for key, node in graph.items():
        if node["class_type"] != "VRAM_Debug":
            continue
        inputs = node["inputs"]
        if (original.get(key, {}).get("class_type") != "VRAM_Debug"
                or set(inputs) != {"image_pass", "empty_cache", "gc_collect", "unload_all_models"}
                or inputs["unload_all_models"] is not False or not _link(inputs["image_pass"])):
            return False
        sources[key] = inputs["image_pass"]
    if not sources or any(link[0] not in graph or link[0] in sources for link in sources.values()):
        return False
    replacements = []
    for node in graph.values():
        for name, value in node["inputs"].items():
            if _link(value) and value[0] in sources:
                if value[1] != 1:
                    return False
                replacements.append((node["inputs"], name, sources[value[0]]))
    for inputs, name, source in replacements:
        inputs[name] = source.copy()
    for key in sources:
        del graph[key]
    return True


def graph_issues(graph: Graph, settings: dict, inventory: dict) -> list[Issue]:
    """The modern peer supplies complete schemas. Compact peers expose partial facts."""
    issues = []
    complete = inventory.get("workflow_schemas")
    declared = set(complete) if complete is not None else inventory.get("node_types")
    compact = inventory.get("nodes") or {}
    for node in graph.values():
        kind, values = node["class_type"], node["inputs"]
        stage = node.get("_meta", {}).get("pipeline_stage", "base")
        field = "nodes." + kind
        if (declared is not None and kind not in declared) or (declared is None and compact.get(kind) is False):
            message = f"缺少节点：{kind}"
            if kind == "VRAM_Debug":
                message += "（清缓存和垃圾回收，请安装或更新 ComfyUI-KJNodes 后重启 ComfyUI）"
            issues.append(_issue(stage, field, "missing_node", message))
            continue
        for name, value in values.items():
            if _link(value) and (value[0] not in graph or value[1] < 0):
                issues.append(_issue(stage, field + "." + name, "missing_input", f"{kind} 输入连接无效：{name}"))
        for key in _dependencies(kind, values):
            problem = capability_issue(inventory, settings["model_profile"], stage, key)
            if problem:
                issues.append(problem)
        if complete is not None:
            required = complete[kind].get("required", {})
            for name in required:
                if name not in values and not any(value.startswith(name + ".") for value in values):
                    issues.append(_issue(stage, field + "." + name, "missing_input", f"{kind} 缺少必需输入：{name}"))
            schema = {**complete[kind].get("optional", {}), **required}
            for name, spec in schema.items():
                if name in values and _invalid_literal(values[name], spec):
                    issues.append(_issue(stage, field + "." + name, "invalid_input", f"{kind} 输入类型不匹配：{name}"))
        else:
            schema = (inventory.get("node_inputs") or {}).get(kind, {})
        # Connected inputs are supplied by their producer. An uploaded image
        # can be in a subdirectory outside LoadImage's static dropdown.
        literal = {name: value for name, value in values.items()
                   if not _link(value) and (kind, name) != ("LoadImage", "image")}
        for gap in node_input_issues({"node_inputs": {kind: schema}}, kind, literal, kind):
            name, _, value = gap["name"].partition("=")
            issues.append(_issue(stage, field + "." + name, "invalid_input", f"{gap['label']} {name}：{value}"))
    issues.extend(_resource_issues(graph, settings, inventory))
    return issues


def _matches_workflow(graph: Graph, workflow: dict, version: int) -> bool:
    extra = workflow.get("extra", {})
    if any(node["class_type"] == "Power Lora Loader (rgthree)" for node in graph.values()):
        owners = {str(row["id"]): row for row in workflow["nodes"]}
    elif extra.get("pipeline", {}).get("api_prompt") != graph:
        return False
    else:
        owners = None
    editor = extra.get("single_workbench")
    if editor is not None and editor.get("api_prompt") != graph:
        return False
    mapping = extra.get("pipeline_api_ids")
    if mapping is None:
        # Losing the id map must not downgrade a projected graph to a legacy template.
        if any("pipeline_api_id" in row.get("properties", {}) for row in workflow["nodes"]):
            return False
        # A legacy attachment cannot express the executable proof edge.
        if any(node["class_type"] in (LOADER, CHECK) for node in graph.values()):
            return False
        # The v2 attachment also contains interactive, non-submitted branches.
        if owners is None:
            if version != 2:
                return False
            owners = attached_nodes(workflow)
        for key, node in graph.items():
            kind, inputs = node["class_type"], node["inputs"]
            if kind not in {"ResolutionPreset", "UNETLoader", "CLIPLoader", "VAELoader"}:
                continue
            owner = owners[key]
            props = owner.get("properties", {})
            if owner["type"] != kind or props != selected_properties(kind, inputs, props):
                return False
            if kind != "ResolutionPreset" and owner.get("widgets_values") != workflow_widgets(kind, inputs):
                return False
        return True
    if not isinstance(mapping, dict) or set(mapping.values()) != graph.keys() or len(mapping) != len(graph):
        return False
    # The editable prompt-seed control represents a submitted integer. Derive
    # its value and sole intended edge from the API, never from the attachment.
    projected = editable_graph(graph)
    widgets = extra.get("pipeline_widget_ids", {})
    if (not isinstance(widgets, dict) or mapping.keys() & widgets.keys()
            or len(widgets) != len(projected) - len(graph) or set(widgets.values()) != projected.keys() - graph.keys()):
        return False
    mapping = {**mapping, **widgets}
    graph = projected
    rows, links = visible_graph(workflow)
    nodes = {node["id"]: node for node in rows}
    if len(nodes) != len(graph) or len(nodes) != len(rows):
        return False
    expected = {}
    for number, node in nodes.items():
        key = mapping.get(str(number))
        if key not in graph or node["properties"].get("pipeline_api_id") != key or node["mode"] != 0:
            return False
        kind, inputs = graph[key]["class_type"], graph[key]["inputs"]
        if node["type"] != kind or node.get("widgets_values") != workflow_widgets(kind, inputs, graph):
            return False
        if selected_properties(kind, inputs, node["properties"]) != node["properties"]:
            return False
        if kind == "ComfySwitchNode":
            output_type = node["outputs"][0]["type"]
            if any(pin["type"] != output_type for pin in node["inputs"]
                   if pin["name"] in ("on_false", "on_true") and pin["link"] is not None):
                return False
        for name, value in inputs.items():
            if _link(value):
                expected[key, name] = value
    actual = {}
    for link, origin, slot, target, index, wire_type in links:
        if type(index) is not int or index < 0 or type(slot) is not int or slot < 0:
            return False
        pin = nodes[target]["inputs"][index]
        output = nodes[origin]["outputs"][slot]
        if (pin["link"] != link or link not in output["links"] or pin["type"] != wire_type
                or output["type"] not in ("*", wire_type)):
            return False
        actual[mapping[str(target)], pin["name"]] = [mapping[str(origin)], slot]
    return expected == actual and len(actual) == len(links)


def submission_issues(payload: dict, settings: dict, inventory: dict) -> list[Issue]:
    graph = payload["prompt"]
    issues = graph_issues(graph, settings, inventory)
    png = payload.get("extra_data", {}).get("extra_pnginfo", {})
    try:
        matches = _matches_workflow(graph, png.get("workflow", {}), settings["pipeline_version"])
    except (KeyError, IndexError, TypeError, ValueError):
        matches = False
    if not matches:
        issues.append(_issue("base", "workflow", "workflow_mismatch", "实际提交图与随图保存的可编辑工作流不一致"))
    images = [node["inputs"].get("image") for node in graph.values() if node["class_type"] == "LoadImage"]
    if settings["generation_mode"] == "img2img":
        runtime = png.get("anima_random_webui", {}).get("single_runtime", {})
        if not runtime.get("input_image") or images != [runtime["input_image"]] or runtime.get("input_image_id") != settings["single"]["input_image_id"]:
            issues.append(_issue("base", "input_image", "wrong_resource", "图生图参考文件与本张已上传的参考图不一致"))
    return issues
