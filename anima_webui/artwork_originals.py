"""Separate a history row's durable address from proof about its original file."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import aclosing
import hashlib
import json
import re
from typing import Any

from .comfy import ComfyError
from .generation_environment import EnvironmentUnavailable
from .image_location import ImageLocationError, _FILE_TYPES, _record_parts


MAX_ORIGINAL_BYTES = 128 * 1024**2
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REFERENCE = re.compile(r"[0-9a-f]{32}\.[0-9a-f]{32}\.[0-9a-f]{64}")
_MISSING = {
    "legacy": "旧记录缺少生成时的原件证明",
    "unknown": "缺少可核实的原件证明",
    "delayed": "已记录来源，原图内容未经核实",
    "mismatch": "原件证明不完整或与历史记录不符",
    "environment": "无法确认生成环境，未取得原件证明",
    "unsupported": "生成环境未提供原件读取能力",
    "read_failed": "接收作品时未能读取完整原图",
    "oversize": "原图过大，无法获取原件证明",
}


def _digest(*values: Any) -> str:
    raw = json.dumps(values, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _locator(image: dict) -> str:
    kind = image.get("file_type") or image.get("type") or "output"
    if not isinstance(kind, str) or kind not in _FILE_TYPES:
        raise ImageLocationError("历史作品的原图类型无效", code="invalid_image_location")
    return _digest(kind, *_record_parts(image))


def _unverified(environment: str | None = None, code: str = "legacy") -> dict:
    return {"version": 1, "status": "unverified", "environment_id": environment,
            "code": code, "reason": _MISSING[code]}


def original_receipt(image: dict, environment_id: str, size: int, sha256: str) -> dict:
    """Only the live output intake may mint a receipt. Never upgrade a row on read."""
    if (not isinstance(environment_id, str) or not environment_id.strip() or len(environment_id) > 512
            or type(size) is not int or size <= 0 or not isinstance(sha256, str) or not _SHA256.fullmatch(sha256)):
        raise ImageLocationError("原件证明不完整", code="original_unverified")
    return {"version": 1, "status": "verified", "environment_id": environment_id,
            "locator": _locator(image), "sha256": sha256, "size": size}


def recorded_original(image: dict, raw: Any) -> dict:
    """Keep original JSON untouched in storage. Expose only supported, consistent evidence."""
    if not isinstance(raw, dict) or not raw:
        return _unverified()
    environment = raw.get("environment_id")
    if not isinstance(environment, str) or not environment.strip() or len(environment) > 512:
        environment = None
    if raw.get("status") == "unverified":
        code = raw.get("code")
        if not isinstance(code, str) or code not in _MISSING:
            code = "delayed" if environment else "unknown"
        return _unverified(environment, code)
    if type(raw.get("version")) is int and raw["version"] == 1 and raw.get("status") == "verified" and environment:
        try:
            proof = original_receipt(image, environment, raw.get("size"), raw.get("sha256"))
        except ImageLocationError:
            pass
        else:
            if proof["locator"] == raw.get("locator"):
                return proof
    return _unverified(environment, "mismatch")


def attach_artwork_identity(record: dict, library_id: str | None) -> dict:
    raw = record.pop("original_json", "{}")
    try:
        source = json.loads(raw) if isinstance(raw, str) else None
    except (ValueError, TypeError, RecursionError):
        source = None
    record["original"] = recorded_original(record, source)
    record["library_id"] = library_id
    # Changing even one path field or the receipt invalidates old browser links.
    version = _digest(record["batch_id"], record["prompt_id"], record["filename"],
                      record["subfolder"], record["file_type"], raw if isinstance(raw, str) else repr(raw))
    record["content_version"] = version
    record["artwork_ref"] = f"{library_id}.{record['work_id']}.{version}"
    return record


def require_reference(record: dict, supplied: Any) -> None:
    if not isinstance(supplied, str) or not _REFERENCE.fullmatch(supplied) or supplied != record.get("artwork_ref"):
        raise ImageLocationError("作品或资料库已变化，请重新打开作品记录", code="artwork_changed")


def artwork_references(ids: list[int], supplied: Any) -> dict[int, str]:
    if (not isinstance(supplied, dict) or set(supplied) != {str(i) for i in ids}
            or not all(isinstance(ref, str) and _REFERENCE.fullmatch(ref) for ref in supplied.values())):
        raise ImageLocationError("缺少完整的作品版本，请重新选择作品", code="artwork_changed")
    return {i: supplied[str(i)] for i in ids}


def require_original(record: dict) -> dict:
    proof = recorded_original(record, record.get("original"))
    if proof["status"] != "verified":
        raise ImageLocationError(proof["reason"] + "，可保留或只删除记录", code="original_unverified")
    return proof


def check_content(record: dict, size: int, sha256: str) -> None:
    proof = require_original(record)
    if proof["size"] != size or proof["sha256"] != sha256:
        raise ImageLocationError("同路径文件与原作品内容不符，已停止原图操作", code="original_changed")


async def verify_environment(client: Any, expected: str | None) -> None:
    error = ImageLocationError("无法确认作品的原生成环境，请连接原环境", code="original_environment")
    if not expected:
        raise error
    verify = getattr(client, "verify_environment", None)
    try:
        actual = await verify(expected) if verify else getattr(client, "environment_id", None)
    except ComfyError as exc:
        raise error from exc
    if actual != expected:
        raise error


def check_local_owner(client: Any, record: dict) -> None:
    """Recheck the pinned process and roots after hashing, immediately before use."""
    expected = require_original(record)["environment_id"]
    error = ImageLocationError("原生成环境已变化，已停止原图操作", code="original_environment")
    if getattr(client, "environment_id", None) != expected:
        raise error
    binding = getattr(client, "environment", None)
    if binding is not None:
        try:
            binding.check_request(probe=False)
        except EnvironmentUnavailable as exc:
            raise error from exc


async def capture_original(client: Any, image: dict, expected_environment_id: str | None, *,
                           retain: Callable[[bytes], None] | None = None) -> dict:
    """Hash live output; retained chunks are provisional until verified and committed."""
    # An upstream node can also return "id" and "file_type". Those fields
    # designate a local history row to ComfyClient and would let a fresh 404
    # read a previous installation's output. Only forward the live locator.
    image = {field: image[field] for field in ("filename", "subfolder", "type") if field in image}
    try:
        _locator(image)
        await verify_environment(client, expected_environment_id)
        stream = getattr(client, "stream_image", None)
        size = 0
        if stream:
            digest = hashlib.sha256()
            async with aclosing(stream(image, max_bytes=MAX_ORIGINAL_BYTES, timeout=30)) as chunks:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > MAX_ORIGINAL_BYTES:
                        return _unverified(expected_environment_id, "oversize")
                    digest.update(chunk)
                    if retain is not None:
                        retain(chunk)
        elif read := getattr(client, "image_bytes", None):
            body, _ = await read(image, max_bytes=MAX_ORIGINAL_BYTES)
            size = len(body)
            if size > MAX_ORIGINAL_BYTES:
                return _unverified(expected_environment_id, "oversize")
            digest = await asyncio.to_thread(hashlib.sha256, body)
            if retain is not None:
                retain(body)
        else:
            return _unverified(expected_environment_id, "unsupported")
        await verify_environment(client, expected_environment_id)
        return original_receipt(image, expected_environment_id, size, digest.hexdigest())
    except ImageLocationError as exc:
        return _unverified(expected_environment_id, "environment" if exc.code == "original_environment" else "mismatch")
    except (ComfyError, OSError):
        return _unverified(expected_environment_id, "read_failed")


async def read_original(client: Any, record: dict, *, max_bytes: int = MAX_ORIGINAL_BYTES) -> tuple[bytes, str]:
    proof = require_original(record)
    await verify_environment(client, proof["environment_id"])
    body, mime = await client.image_bytes(record, max_bytes=max_bytes)
    await verify_environment(client, proof["environment_id"])
    digest = await asyncio.to_thread(hashlib.sha256, body)
    check_content(record, len(body), digest.hexdigest())
    return body, mime
