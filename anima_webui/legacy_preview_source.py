"""Resolve exactly one local PNG in the recorded date and batch directory."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
import hashlib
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
from .generation_environment import EnvironmentUnavailable, GenerationEnvironment, _fingerprint
from .prompt_images import MAX_IMAGE_PIXELS, _unsafe_png_metadata
from .workflow import encoder_prompt_inputs


def eligible(record: dict) -> bool:
    """Only call on empty-receipt outputs of batches without a modern request."""
    try:
        folder, day, batch, filename = image_location._record_parts(record)
        return (image_location.is_history_output(record)
                and folder in ("AnimaRandom", "AnimaSingle")
                and day == date.fromisoformat(day).isoformat()
                and batch == record["batch_id"] and filename.lower().endswith(".png"))
    except (image_location.ImageLocationError, ValueError):
        return False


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
            return offset + 12 == len(body)
        if kind in (b"tEXt", b"iTXt", b"zTXt"):
            key = body[offset + 8:offset + 8 + min(size, 80)].partition(b"\0")[0]
            if key in (b"prompt", b"anima_random_webui", b"workflow", b"anima_prompt"):
                if key in keys:
                    return False
                keys.add(key)
        offset += size + 12
    return False


def _same_run(record: dict, native: dict, settings: dict, pipeline: dict, graph: dict) -> bool:
    context = record["execution_context"]
    version = record.get("pipeline_version")
    if not isinstance(context, dict) or (version is not None and type(version) is not int):
        return False
    execution = context.get("execution_id")
    if execution and not re.fullmatch(r"[a-f0-9]{32}", execution):
        return False
    if not context and version is None:
        return False
    if "version" in pipeline and pipeline["version"] != version:
        return False
    early = version == 2 and not context
    if early and any(key.startswith("v3:run:") for key in graph):
        return False
    for data in (settings, native, pipeline):
        if data.get("pipeline_version", version) != version:
            return False
        embedded = data.get("execution_context", {})
        if not isinstance(embedded, dict) or (early and embedded):
            return False
        for key, value in embedded.items():
            if key in context and value != context[key]:
                return False
        for key in ("execution_id", "execution_nonce", "attempt_id"):
            if key in data and (early or (key in context and data[key] != context[key])):
                return False
    for key, expected in (("nonce", context.get("execution_nonce")), ("seed", record["sample_seed"])):
        node = graph.get("v3:run:" + key)
        if node and expected is not None and node["inputs"].get("value", expected) != expected:
            return False
    # These are the base samplers wired to sample_seed by 1.x. Other
    # stages can legitimately have their own seeds. Links are not literals.
    for key in ("37", "691:1240", "701:1245", "701:1246"):
        node = graph.get(key, {})
        if node.get("class_type") in ("KSampler", "KSamplerAdvanced"):
            for name in ("seed", "noise_seed"):
                value = node["inputs"].get(name)
                if type(value) is int and value != record["sample_seed"]:
                    return False
    return True


def _random_positive_matches(record: dict, native: dict, graph: dict, pipeline: dict, prompts: dict) -> bool:
    final = record.get("positive_prompt")
    if not isinstance(final, str) or not final.strip() or "resolved_prompt_full" not in native:
        return True
    resolved = native["resolved_prompt_full"]
    node = graph.get("42", {})
    # Before pipeline IDs, the random workbench saved a draft in resolved_prompt_full.
    # Its history writer used the final text emitted by AnimaPromptPlusClipEncode.
    if (node.get("class_type") != "AnimaPromptPlusClipEncode"
            or record.get("pipeline_version") != 2 or record["execution_context"]
            or "version" in pipeline
            or any("pipeline_version" in data for data in (native, native.get("settings", {}), pipeline))):
        return resolved == final
    inputs = node["inputs"]
    emitted = prompts.get("42", {})
    if (native.get("frozen_positive_prompt", "") not in ("", final)
            or not isinstance(emitted, dict) or emitted.get("positive", final) != final
            or inputs.get("text", final) != final):
        return False
    # Only supersede the draft when both final text fields agree with history.
    return resolved == final or (isinstance(resolved, str) and "positive" in emitted and "text" in inputs)


def _consistent(record: dict, native: dict, graph: dict, prefix: str, pipeline: dict, prompts: dict) -> bool:
    """Missing old fields are common. Reject actual contradictions, including a different run."""
    if (not isinstance(native, dict) or not isinstance(graph, dict)
            or not all(isinstance(node, dict) and isinstance(node.get("inputs"), dict) for node in graph.values())):
        return False
    outputs = [node["inputs"].get("filename_prefix") for node in graph.values()
               if node.get("class_type") == "SaveImage"]
    if outputs and (len(outputs) != 1 or not isinstance(outputs[0], str)
                    or outputs[0].replace("\\", "/") != prefix):
        return False
    for key in ("batch_id", "prompt_id", "positive_prompt", "negative_prompt"):
        if record.get(key) and native.get(key, record[key]) != record[key]:
            return False
    for key in ("sequence", "sample_seed", "prompt_seed"):
        if key in native and (type(native[key]) is not int or native[key] != record[key]):
            return False
    settings = native.get("settings", {})
    workbench = "single" if prefix.startswith("AnimaSingle/") else "random"
    if not isinstance(settings, dict) or settings.get("workbench", workbench) != workbench:
        return False
    if (type(record["sequence"]) is not int or record["sequence"] <= 0
            or type(record["sample_seed"]) is not int or type(record["prompt_seed"]) is not int
            or not _same_run(record, native, settings, pipeline, graph)):
        return False
    if workbench == "random":
        if not _random_positive_matches(record, native, graph, pipeline, prompts):
            return False
        for entry in encoder_prompt_inputs(graph):
            expected = record.get(entry["slot"] + "_prompt")
            if entry["pipeline"] == "primary" and expected and entry["text"] != expected:
                return False
        return True

    # 1.x single stored editor text in the PNG, and the actual encoder
    # text (with managed triggers) in history. Compare like with like.
    final = record.get("positive_prompt")
    saved = record.get("single_runtime", {})
    raw = saved.get("positive", final)
    if isinstance(raw, str) and raw.strip() and native.get("resolved_prompt_full", raw) != raw:
        return False
    if saved or native.get("single_runtime"):
        active = record.get("active_pipeline")
        if active is None and not graph and not native.get("single_runtime") and "single" not in settings:
            return True
        if active not in ("primary", "secondary"):
            return False
        if "single" in settings:
            single = settings["single"]
            selected = (single["dual"]["second_pipeline"] if settings.get("base_mode") == "dual_sampler"
                        else single["normal_pipeline"])
            if selected != active:
                return False
        for item in (saved, native.get("single_runtime", {})):
            if not isinstance(item, dict) or item.get("positive", raw) != raw:
                return False
            if item.get("effective_positive", {}).get(active, final) != final:
                return False
        encoded = [item["text"] for item in encoder_prompt_inputs(graph)
                   if item["pipeline"] == active and item["slot"] == "positive"]
        if encoded and encoded != [final]:
            return False
    return True


def _matches(body: bytes, record: dict) -> bool:
    if not _unique_png_keys(body) or _unsafe_png_metadata(body):
        return False
    folder, day, batch, filename = image_location._record_parts(record)
    stem = re.sub(r"_[0-9]+_$", "", filename[:-4])
    seed = re.fullmatch(r"\d{6}-s(\d+)", stem)
    if seed and record.get("sample_seed") and int(seed[1]) != record["sample_seed"]:
        return False
    with Image.open(io.BytesIO(body), formats=("PNG",)) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS or image.n_frames != 1:
            return False
        image.verify()
    # PNG text may be written after IDAT. Load the image before checking
    # metadata so a conflicting trailing chunk cannot look like absent text.
    with Image.open(io.BytesIO(body), formats=("PNG",)) as image:
        image.load()
        native = json.loads(image.info.get("anima_random_webui", "{}"), object_pairs_hook=_unique_fields)
        graph = json.loads(image.info.get("prompt", "{}"), object_pairs_hook=_unique_fields)
        prompts = json.loads(image.info.get("anima_prompt", "{}"), object_pairs_hook=_unique_fields)
        workflow = json.loads(image.info.get("workflow", "{}"), object_pairs_hook=_unique_fields)
        pipeline = workflow.get("extra", {}).get("pipeline", {})
        if not isinstance(pipeline, dict) or not isinstance(prompts, dict):
            return False
    prefix = "/".join((folder, day, batch, stem))
    if not _consistent(record, native, graph, prefix, pipeline, prompts):
        return False
    if "api_prompt" in pipeline and not _consistent(record, native, pipeline["api_prompt"], prefix, pipeline, prompts):
        return False
    return True


def _candidate(output: Path, record: dict, stats: dict | None) -> Path | None:
    # Only ExternalLaunch's checked sandbox permits its installation's old
    # output tree. A custom --output-directory never grants the same fallback.
    if output.resolve(strict=True) != output:
        return None
    previous = image_location.verified_legacy_output(record, stats) if stats else None
    try:
        current = image_location.recorded_image_path(output, record)
    except image_location.ImageLocationError as error:
        if error.code == "image_file_missing":
            return previous
        raise
    return None if previous else current


@dataclass(frozen=True)
class LocalOriginal:
    path: Path
    directory_id: str
    binding: GenerationEnvironment
    stats: dict | None
    sha256: str
    body: bytes

    @property
    def output(self) -> Path:
        # eligible() requires exactly four components beneath the output root.
        return self.path.parents[3]

    @property
    def external(self) -> bool:
        return self.output != self.binding.roots[-1]

    def check(self, client: Any, record: dict) -> None:
        try:
            self.binding.check_request(probe=False)
            if (client.environment is self.binding and client.environment_id == self.binding.identity
                    and not getattr(client, "local_only_reason", None)
                    and self.path == _candidate(self.binding.roots[-1], record, self.stats)
                    and self.directory_id == _fingerprint((self.output,))):
                return
        except (EnvironmentUnavailable, OSError, image_location.ImageLocationError):
            pass
        raise image_location.ImageLocationError("原图或生成环境已变化", code="original_environment")


def _read(client: Any, binding: GenerationEnvironment, record: dict, stats: dict | None,
          max_bytes: int) -> LocalOriginal | None:
    binding.check_request(probe=False)
    path = _candidate(binding.roots[-1], record, stats)
    if not path:
        return None
    directory_id = _fingerprint((path.parents[3],))
    stamp = file_stamp(path)
    if not 0 < stamp[2] <= max_bytes:
        return None
    with artwork_files._open(path, deleting=False) as stream:
        if not os.path.samestat(os.fstat(stream.fileno()), path.stat()) or file_stamp(path) != stamp:
            return None
        body = stream.read(stamp[2] + 1)
    digest = hashlib.sha256(body).hexdigest()
    # An exact digest has already passed the PNG and generation metadata checks.
    # The transaction compares every later digest and source, including changes.
    if (len(body) != stamp[2] or (not record.get("matched_sha256") and not _matches(body, record))
            or file_stamp(path) != stamp):
        return None
    result = LocalOriginal(path, directory_id, binding, stats, digest, body)
    result.check(client, record)
    return result


async def legacy_preview_source(client: Any, record: dict, *, max_bytes: int) -> LocalOriginal | None:
    binding = getattr(client, "environment", None)
    if (not isinstance(binding, GenerationEnvironment) or getattr(client, "local_only_reason", None)
            or not eligible(record) or record["original"].get("code") != "legacy"):
        return None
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
        return await asyncio.to_thread(_read, client, binding, record, stats, max_bytes)
    except (EnvironmentUnavailable, image_location.ImageLocationError, ComfyError, OSError, LookupError,
            TypeError, ValueError, SyntaxError, RuntimeError, EOFError, OverflowError, struct.error,
            AttributeError, Image.DecompressionBombError):
        return None
