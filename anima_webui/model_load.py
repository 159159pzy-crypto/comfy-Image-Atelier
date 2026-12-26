"""Bind one main-model edge, preserving the rest of the submitted graph."""
from __future__ import annotations

import json

from .comfy_extension.atelier_resources.model_protocol import CHECK, LOADER, ModelAttempt, ModelReceipt, ModelTarget
from .pipeline_v3 import refresh_submission_workflow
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
                or any("is_changed" in node for node in (graph[main], graph[checks[0]]))):
            raise ValueError("主模型加载参数或核验目标不匹配")
    except (KeyError, ValueError, TypeError) as error:
        raise WorkflowError("主模型核验图与本次加载要求不一致") from error
    return checks[0], attempt, dtype


def bind_submission(payload: dict, template: dict, attempt: ModelAttempt) -> None:
    bind_model(payload["prompt"], attempt)
    refresh_submission_workflow(payload, template)


def executable_graph(graph: dict) -> dict:
    """Compare executable inputs in the form used for existing dispatch digests."""
    result = {}
    for key, node in graph.items():
        kind, inputs = node["class_type"], node["inputs"]
        if kind == "Lora Loader (LoraManager)":
            # ComfyUI unwraps declared widgets during validation. Restore only
            # LoRA entry lists in this view, leaving links and history intact.
            loras = inputs.get("loras")
            if isinstance(loras, list) and all(isinstance(entry, dict) for entry in loras):
                inputs = {**inputs, "loras": {"__value__": loras}}
        result[key] = {"class_type": kind, "inputs": inputs}
    return result


def model_load_receipt(payload: dict, history: dict, prompt_id: str) -> ModelReceipt:
    """Accept only the live check output for this submitted graph and remote job.

    History and image metadata can both echo caller-controlled extra_pnginfo.
    Neither is accepted as a substitute for the check node's execution result.
    """
    from .comfy import extract_images
    from .workflow_requirements import main_model_loader

    def signature(graph):
        # Comfy may add runtime-only is_changed values and _meta annotations.
        # Python equality treats a boolean as the integer 0 or 1. They are
        # distinct values on Comfy's wire, including in node port references.
        return json.dumps(executable_graph(graph), sort_keys=True, allow_nan=False, separators=(",", ":"))

    try:
        expected = payload["prompt"]
        check, attempt, dtype = checked_attempt(expected, main_model_loader(expected))
        prompt = history["prompt"]
        status = history["status"]
        if (not prompt_id or prompt[1] != prompt_id or status.get("completed") is not True
                or status.get("status_str") != "success" or signature(prompt[2]) != signature(expected)):
            raise ValueError("主模型核验回执与已提交的任务或工作流不一致")
        for event, data in status.get("messages", []):
            if event == "execution_cached" and check in data.get("nodes", []):
                raise ValueError("主模型核验回执来自旧缓存")
        outputs = history["outputs"]
        if [key for key, output in outputs.items() if "atelier_model_load" in output] != [check]:
            raise ValueError("缺少来自本次采样依赖链的唯一核验结果")
        images = extract_images(history)
        saved = {key: output for key, output in outputs.items()
                 if expected.get(key, {}).get("class_type") == "SaveImage"}
        if not images or images != extract_images({"outputs": saved}):
            raise ValueError("无法将主模型核验回执关联到本次工作流的实际输出")
        return ModelReceipt.verified(attempt, dtype, outputs[check])
    except (AttributeError, IndexError, KeyError, TypeError, WorkflowError) as error:
        raise ValueError("无法核对本次主模型加载凭据") from error
