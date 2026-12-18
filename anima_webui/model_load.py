"""Bind one main-model edge, preserving the rest of the submitted graph."""
from __future__ import annotations

import copy

from .comfy_extension.atelier_resources.model_protocol import CHECK, LOADER, ModelAttempt, ModelTarget
from .pipeline_v3 import export_ui_workflow
from .workflow import WorkflowError

_SOURCE = "atelier:model:source"


def bind_model(graph: dict, attempt: ModelAttempt) -> None:
    from .workflow_requirements import main_model_loader

    main = main_model_loader(graph)
    loader = graph[main]
    inputs = loader["inputs"]
    if (loader["class_type"] != "UNETLoader" or _SOURCE in graph
            or set(inputs) != {"unet_name", "weight_dtype"}
            or inputs["unet_name"] != attempt.target.unet_name):
        raise WorkflowError("主模型核验目标与实际加载器不一致或加载参数不受支持")
    try:
        fields = attempt.target.inputs(inputs["weight_dtype"])
    except ValueError as error:
        raise WorkflowError(str(error)) from error
    # Existing consumers now depend on the attempt check without changing a
    # single LoRA, seed, sampler, conditional switch or repair edge.
    graph[_SOURCE] = {"class_type": LOADER, "inputs": fields, "_meta": {"title": "Atelier 主模型加载"}}
    graph[main] = {"class_type": CHECK, "_meta": {"title": "Atelier 采样前核验"},
                   "inputs": {"source": [_SOURCE, 0], **fields, "attempt_id": attempt.attempt_id}}


def checked_attempt(graph: dict, main: str) -> tuple[str, ModelAttempt, str]:
    """Reject unbound checks, duplicate loader paths and mismatched widget inputs."""
    checks = [key for key, node in graph.items() if node["class_type"] == CHECK]
    loaders = [key for key, node in graph.items() if node["class_type"] == LOADER]
    if len(checks) != 1 or loaders != [main]:
        raise WorkflowError("受保护的加载器与主模型角色不一致")
    values = graph[main]["inputs"]
    gate = graph[checks[0]]["inputs"]
    try:
        target = ModelTarget(values["unet_name"], values["fingerprint"], values["sha256"])
        dtype = values["weight_dtype"]
        attempt = target.for_attempt(gate["attempt_id"])
        if (values != target.inputs(dtype) or gate != {"source": [main, 0], **values, "attempt_id": attempt.attempt_id}
                or any(node.get("is_changed") is not None for node in (graph[main], graph[checks[0]]))):
            raise ValueError("主模型加载参数或核验目标不匹配")
    except (KeyError, ValueError, TypeError) as error:
        raise WorkflowError("主模型核验图与本次加载要求不一致") from error
    return checks[0], attempt, dtype


def bind_submission(payload: dict, template: dict, attempt: ModelAttempt) -> None:
    graph = payload["prompt"]
    png = payload["extra_data"]["extra_pnginfo"]
    version = png["anima_random_webui"]["settings"]["pipeline_version"]
    bind_model(graph, attempt)
    workflow = export_ui_workflow(graph, template, pipeline_version=version)
    extra = {**png["workflow"].get("extra", {}), **workflow["extra"]}
    extra.setdefault("pipeline", {"version": version})["api_prompt"] = copy.deepcopy(graph)
    if "single_workbench" in extra:
        extra["single_workbench"]["api_prompt"] = copy.deepcopy(graph)
    workflow["extra"] = extra
    png["workflow"] = workflow
