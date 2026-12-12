"""Independent prompt graphs and durable snapshots for single-image jobs."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from .workflow import WorkflowError

OUTPUT_NODE = "studio_prompt_result"


def build_tagger_graph(snapshot: dict[str, Any], client_id: str, image: str) -> dict[str, Any]:
    """Use the source workflow's tagger with one image and no gallery branch."""
    settings = snapshot["tagger"]
    return {"client_id": client_id, "prompt": {
        "studio_reverse_image": {"class_type": "LoadImage", "inputs": {"image": image}},
        "studio_prompt_tagger": {"class_type": "WDTimmTagger", "inputs": {
            "image": ["studio_reverse_image", 0], "model_name": settings["model"],
            "dtype": "auto", "general_threshold": settings["general_threshold"],
            "character_threshold": settings["character_threshold"],
            "exclude_tags": settings["exclude_tags"], "add_rating": False, "batch_size": 1,
        }},
        OUTPUT_NODE: {"class_type": "PreviewAny", "inputs": {"source": ["studio_prompt_tagger", 0]}},
    }}


def compose_prompt(settings: dict[str, Any]) -> str:
    from .single_workbench import compose_single_prompt
    return compose_single_prompt(settings)


def prompt_fingerprint(settings: dict[str, Any]) -> str:
    single = settings["single"]
    value = {
        "model_profile": settings["model_profile"],
        "text": compose_prompt(settings),
        "processing": single["prompt_processing"],
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def final_prompts(settings: dict[str, Any], text: str) -> dict[str, str]:
    from .single_workbench import effective_single_prompts
    values = effective_single_prompts(settings, text)
    return {"text": text, **values, "negative": settings.get("negative_prompt", "")}


def extract_prompt_result(entry: dict[str, Any]) -> str:
    status = entry.get("status") or {}
    if status.get("completed") is not True or status.get("status_str") != "success":
        raise WorkflowError("提示词处理任务未成功完成")
    for message in status.get("messages") or []:
        if isinstance(message, (list, tuple)) and message and message[0] in {"execution_error", "execution_interrupted"}:
            raise WorkflowError("提示词处理任务失败或已中断")
    output = (entry.get("outputs") or {}).get(OUTPUT_NODE) or {}
    values = output.get("text")
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str) or not values[0].strip():
        raise WorkflowError("提示词处理未返回单个非空文本")
    return values[0]
