"""Read a matching local legacy PNG only as input to the display cache."""
from __future__ import annotations

import asyncio
from datetime import date
import io
import json
import os
from pathlib import Path
import re
import struct
from typing import Any

from PIL import Image

from . import artwork_files, image_location
from .asset_files import file_stamp
from .comfy import ComfyError
from .generation_environment import EnvironmentUnavailable, GenerationEnvironment
from .prompt_images import MAX_IMAGE_PIXELS, _unsafe_png_metadata
from .workflow import MAX_SAMPLE_SEED, encoder_prompt_inputs


def _v2(version: Any) -> bool:
    return type(version) is int and version == 2


def _v2_metadata(data: dict) -> bool:
    return (_v2(data.get("pipeline_version", 2)) and data.get("execution_context", {}) == {}
            and not {"execution_id", "execution_nonce", "attempt_id"}.intersection(data))


def _output_prefix(record: dict) -> str | None:
    """Only the two historical SaveImage layouts containing the full batch ID."""
    original = record.get("original")
    context = record.get("execution_context")
    if (not image_location.is_history_output(record) or not isinstance(original, dict)
            or original.get("status") != "unverified" or original.get("code") != "legacy"
            or not isinstance(context, dict)
            or type(record.get("sequence")) is not int or record["sequence"] <= 0
            or type(record.get("sample_seed")) is not int or not 0 <= record["sample_seed"] <= MAX_SAMPLE_SEED
            or type(record.get("prompt_seed")) is not int or not 0 <= record["prompt_seed"] < 2**31):
        return None
    if context:
        run = context.get("execution_id")
        if not isinstance(run, str) or not re.fullmatch(r"[a-f0-9]{32}", run):
            return None
    else:
        positive = record.get("positive_prompt")
        if (not _v2(record.get("pipeline_version")) or not record["sample_seed"] or not record["prompt_seed"]
                or not isinstance(positive, str) or not positive.strip()):
            return None
    folder, day, batch, filename = image_location._record_parts(record)
    if (folder not in ("AnimaRandom", "AnimaSingle") or day != date.fromisoformat(day).isoformat()
            or batch != record.get("batch_id") or not re.fullmatch(r"[a-f0-9]{12}", batch)):
        return None
    # The ComfyUI counter is independent of the sequence, particularly before 1.9.
    name = re.fullmatch(r"(image|(?:[01][0-9]|2[0-3])[0-5][0-9][0-5][0-9]-s([0-9]+))_[0-9]{5,}_[.]png", filename)
    if not name or name[2] is not None and name[2] != str(record["sample_seed"]):
        return None
    return "/".join((folder, day, batch, name[1]))


def _unique_fields(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("ambiguous PNG metadata")
    return values


def _unique_png_keys(body: bytes) -> bool:
    # Pillow keeps only the last value of a repeated text key. Count the
    # actual chunk keywords without inspecting compressed image contents.
    offset = 8
    keys = set()
    while offset + 12 <= len(body):
        size, kind = struct.unpack_from(">I4s", body, offset)
        if kind == b"IEND":
            return {b"prompt", b"anima_random_webui"} <= keys and offset + 12 == len(body)
        if kind in (b"tEXt", b"iTXt", b"zTXt"):
            key = body[offset + 8:offset + 8 + min(size, 80)].partition(b"\0")[0]
            if key in (b"prompt", b"anima_random_webui", b"workflow"):
                if key in keys:
                    return False
                keys.add(key)
        offset += size + 12
    return False


def _v2_workflow(raw: str) -> bool:
    # Pipeline v3+ also stores a run nonce in the editable workflow.
    workflow = json.loads(raw, object_pairs_hook=_unique_fields)
    extra = workflow.get("extra", {}) if isinstance(workflow, dict) else None
    if not isinstance(extra, dict):
        return False
    pipeline = extra.get("pipeline", {})
    return isinstance(pipeline, dict) and _v2(pipeline.get("version", 2)) and _v2_metadata(pipeline)


def _v2_positive(record: dict, native: dict, graph: dict, workbench: str) -> bool:
    raw, final = native.get("resolved_prompt_full"), record["positive_prompt"]
    saved, embedded = record.get("single_runtime", {}), native.get("single_runtime", {})
    if workbench != "single" or saved == embedded == {}:
        return raw == final
    # 1.x stored the editor text in resolved_prompt_full, but the actual
    # active encoder text (including managed triggers) in history.
    active = record.get("active_pipeline")
    settings = native["settings"]
    if (active not in ("primary", "secondary") or not isinstance(raw, str) or not raw.strip()
            or settings.get("workbench") != "single" or settings.get("base_mode") not in ("normal", "dual_sampler")):
        return False
    single = settings["single"]
    selected = single["dual"]["second_pipeline"] if settings["base_mode"] == "dual_sampler" else single["normal_pipeline"]
    if selected != active or any(item["positive"] != raw or item["effective_positive"][active] != final
                                 for item in (saved, embedded)):
        return False
    encoded = [(item["node"], item["text"]) for item in encoder_prompt_inputs(graph)
               if item["pipeline"] == active and item["slot"] == "positive"]
    return encoded == [(f"single:{active}:positive", final)]


def _matches(body: bytes, record: dict, prefix: str) -> bool:
    if not _unique_png_keys(body) or _unsafe_png_metadata(body):
        return False
    with Image.open(io.BytesIO(body), formats=("PNG",)) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS or image.n_frames != 1:
            return False
        native = json.loads(image.info["anima_random_webui"], object_pairs_hook=_unique_fields)
        graph = json.loads(image.info["prompt"], object_pairs_hook=_unique_fields)
        if not record["execution_context"] and not _v2_workflow(image.info.get("workflow", "{}")):
            return False
        image.verify()
    if (not isinstance(native, dict) or not isinstance(graph, dict)
            or not all(isinstance(node, dict) and isinstance(node.get("inputs"), dict) for node in graph.values())):
        return False
    outputs = [node["inputs"]["filename_prefix"] for node in graph.values()
               if node.get("class_type") == "SaveImage"]
    if (outputs != [prefix] or native.get("batch_id", record["batch_id"]) != record["batch_id"]
            or not all(type(native.get(k)) is int and native[k] == record[k]
                       for k in ("sample_seed", "prompt_seed", "sequence"))):
        return False
    if record["execution_context"]:
        return native.get("execution_context") == record["execution_context"]
    # The old v2 renderer wrote the final positive but never assigned an
    # execution ID. Never downgrade a PNG that claims a different execution.
    settings = native.get("settings")
    workbench = "single" if prefix.startswith("AnimaSingle/") else "random"
    return (isinstance(settings, dict) and _v2_metadata(settings) and _v2_metadata(native)
            and settings.get("workbench", workbench) == workbench
            and not any(key.startswith("v3:run:") for key in graph)
            and _v2_positive(record, native, graph, workbench))


def _candidate(output: Path, record: dict, stats: dict | None) -> Path | None:
    # Only ExternalLaunch's checked sandbox permits its installation's old
    # output tree. A custom --output-directory never grants the same fallback.
    previous = image_location.verified_legacy_output(record, stats) if stats else None
    try:
        current = image_location.recorded_image_path(output, record)
    except image_location.ImageLocationError as error:
        if error.code == "image_file_missing":
            return previous
        raise
    return None if previous else current


def _read(binding: GenerationEnvironment, record: dict, prefix: str, stats: dict | None,
          max_bytes: int) -> bytes | None:
    binding.check_request(probe=False)
    path = _candidate(binding.roots[-1], record, stats)
    if not path:
        return None
    stamp = file_stamp(path)
    if not 0 < stamp[2] <= max_bytes:
        return None
    with artwork_files._open(path, deleting=False) as stream:
        if not os.path.samestat(os.fstat(stream.fileno()), path.stat()) or file_stamp(path) != stamp:
            return None
        body = stream.read(stamp[2] + 1)
    if (len(body) != stamp[2] or not _matches(body, record, prefix) or file_stamp(path) != stamp
            or path != _candidate(binding.roots[-1], record, stats)):
        return None
    binding.check_request(probe=False)
    return body


async def legacy_preview_source(client: Any, record: dict, *, max_bytes: int) -> bytes | None:
    """Use a confirmed local environment, letting the gallery retry a pending startup probe."""
    binding = getattr(client, "environment", None)
    if not isinstance(binding, GenerationEnvironment) or getattr(client, "local_only_reason", None):
        return None
    try:
        prefix = _output_prefix(record)
    except (image_location.ImageLocationError, ValueError):
        return None
    if not prefix:
        return None
    # The gallery and /api/status start together. Do not turn a pending probe into
    # a permanent miss or send one extra probe per visible card.
    identity = getattr(client, "environment_id", None)
    if not identity:
        raise image_location.ImageLocationError("生成环境尚未就绪", code="preview_pending", status=503)
    if binding.identity != identity:
        return None
    try:
        output = binding.roots[-1]
        stats = None
        if image_location.IS_WINDOWS and output.parent.parent.name == "launch-only":
            stats = await client.status()
        body = await asyncio.to_thread(_read, binding, record, prefix, stats, max_bytes)
        return body if client.environment is binding and client.environment_id == identity else None
    except (EnvironmentUnavailable, image_location.ImageLocationError, ComfyError, OSError, LookupError,
            TypeError, ValueError, SyntaxError, RuntimeError, EOFError, OverflowError, struct.error,
            Image.DecompressionBombError):
        return None
