"""Join real loader choices, local file evidence and optional Manager metadata."""
from __future__ import annotations

import ntpath
import posixpath
import re
from typing import Any

from .workflow import normalize_lora_path
from .comfy_extension.atelier_resources.lora_detection import PROFILES, declared_family


def classify_base_model(value: str | None) -> tuple[str | None, str, str]:
    base_model = (value or "").strip()
    key = re.sub(r"[\s_-]+", "", base_model).casefold()
    family = declared_family(base_model)
    if family in PROFILES:
        return family, "recognized", ""
    if not key or key == "unknown":
        return None, "unknown", "LoRA Manager 尚未识别架构，请在插件中补充 base_model"
    return None, "unsupported", f"LoRA Manager 标注为 {base_model}，当前支持 Anima、Krea 2 和 MOSS-Image"


def _absolute_path(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("LoRA Manager 返回了无效的模型绝对路径")
    path = value.strip().replace("\\", "/")
    drive, tail = ntpath.splitdrive(path)
    if drive:
        if not (drive.startswith("//") or re.fullmatch(r"[a-zA-Z]:", drive)):
            raise ValueError("LoRA Manager 返回了无效的模型绝对路径")
        if tail and not tail.startswith("/"):
            raise ValueError("LoRA Manager 返回了非绝对模型路径")
        if not tail and not drive.startswith("//"):
            raise ValueError("LoRA Manager 返回了非绝对模型路径")
    elif not path.startswith("/"):
        raise ValueError("LoRA Manager 返回了非绝对模型路径")
    if ".." in path.split("/"):
        raise ValueError("LoRA Manager 返回的模型路径包含上级目录")
    return posixpath.normpath(path)


def _path_key(path: str) -> str:
    # Windows drives and UNC shares are case-insensitive; POSIX roots are not.
    return path.casefold() if ntpath.splitdrive(path)[0] else path


def _trigger_words(metadata: dict[str, Any]) -> list[str]:
    civitai = metadata.get("civitai")
    values = civitai.get("trainedWords") if isinstance(civitai, dict) else []
    if not isinstance(values, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if isinstance(value, str):
            word = value.strip()
            if word and word.casefold() not in seen:
                result.append(word)
                seen.add(word.casefold())
    return result


def _loader_item(filename: str, candidates: list[dict | None]) -> dict[str, Any]:
    normalized = normalize_lora_path(filename)
    metadata = candidates[0] if len(candidates) == 1 and candidates[0] is not None else {}
    base_model = str(metadata.get("base_model") or "").strip()
    if len(candidates) > 1 or None in candidates:
        profile, status, reason = None, "ambiguous", "LoRA Manager 中多个模型映射到同一加载路径，请在插件中整理重名资源"
    elif not candidates:
        profile, status, reason = None, "unindexed", "LoRA Manager 尚未收录此加载路径，请在插件中扫描并确认模型目录"
    else:
        profile, status, reason = classify_base_model(base_model)
    preview = str(metadata.get("preview_url") or "")
    return {
        "name": normalized,
        "filename": filename,
        "normalized_path": normalized,
        "folder": normalized.rpartition("/")[0],
        "basename": normalized.rsplit("/", 1)[-1],
        "file_path": str(metadata.get("file_path") or ""),
        "base_model": base_model,
        "model_profile": profile,
        "classification_source": "lora-manager",
        "manager_indexed": bool(metadata),
        "classification_status": status,
        "classification_reason": reason,
        "display_name": str(metadata.get("model_name") or normalized.rsplit("/", 1)[-1].rsplit(".", 1)[0]),
        "tags": metadata.get("tags") if isinstance(metadata.get("tags"), list) else [],
        "preview": preview,
        "has_preview": bool(preview),
        "preview_nsfw_level": metadata.get("preview_nsfw_level", 0),
        "trigger_words": _trigger_words(metadata),
        "trigger_metadata_available": bool(metadata),
        "metadata_source": "lora-manager",
        "size": metadata.get("file_size"),
        "sha256": str(metadata.get("sha256") or ""),
        "favorite": metadata.get("favorite") is True,
        "notes": str(metadata.get("notes") or ""),
        "modified": metadata.get("modified", 0),
        "usage_count": metadata.get("usage_count", 0),
    }


def _manager_files(manager_items):
    """A repeated page may agree with itself. Conflicting index rows cannot assign a role."""
    files: dict[str, tuple[str, dict | None]] = {}

    def facts(row):
        return (classify_base_model(row.get("base_model"))[:2], str(row.get("sha256") or "").lower(),
                row.get("file_size"), _trigger_words(row))

    for metadata in manager_items:
        if not isinstance(metadata, dict):
            raise ValueError("LoRA Manager 返回了无效清单条目")
        path = _absolute_path(metadata.get("file_path"))
        if metadata.get("base_model") is not None and not isinstance(metadata["base_model"], str):
            raise ValueError("LoRA Manager 返回了无效 base_model")
        key = _path_key(path)
        if key not in files:
            files[key] = path, metadata
        else:
            previous = files[key][1]
            if previous is not None and facts(previous) != facts(metadata):
                files[key] = path, None
    yield from files.values()


def classify_resources(
    names: list[str], manager_items: list[dict[str, Any]], roots: list[str]
) -> list[dict[str, Any]]:
    """Match only contained, exact relative paths; never guess from basenames."""
    normalized_roots = {_path_key(_absolute_path(root)): _absolute_path(root) for root in roots}
    ordered_roots = sorted(normalized_roots, key=len, reverse=True)
    matches: dict[str, dict[str, dict[str, Any] | None]] = {}
    for path, metadata in _manager_files(manager_items):
        key = _path_key(path)
        for root in ordered_roots:
            prefix = root.rstrip("/") + "/"
            if key.startswith(prefix):
                relative = path[len(normalized_roots[root].rstrip("/")) + 1:]
                identity = relative.casefold() if ntpath.splitdrive(path)[0] else relative
                matches.setdefault(identity, {}).setdefault(key, metadata)

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    windows_roots = any(ntpath.splitdrive(root)[0] for root in normalized_roots.values())
    for filename in names:
        normalized = normalize_lora_path(filename)
        identity = normalized.casefold() if windows_roots else normalized
        if identity in seen:
            continue
        seen.add(identity)
        candidates = list(matches.get(identity, {}).values())
        items.append(_loader_item(filename, candidates))
    return items


def merge_inspected_loras(names: list[str], files: list[dict], manager_items: list[dict],
                         manager_roots: list[str]) -> tuple[list[dict], list[str]]:
    """Use the file selected by the peer, joining auxiliary metadata by absolute path."""
    roots = list(dict.fromkeys(_absolute_path(root) for root in
                 [*manager_roots, *(row["root"] for row in files if row.get("root"))]))
    by_path = {_path_key(path): row for path, row in _manager_files(manager_items)}
    windows = any(ntpath.splitdrive(root)[0] for root in roots)

    def identity(name: str) -> str:
        value = normalize_lora_path(name)
        return value.casefold() if windows else value

    by_name: dict[str, list[dict]] = {}
    for row in files:
        by_name.setdefault(identity(row["name"]), []).append(row)
    items = []
    seen = set()
    for filename in names:
        key = identity(filename)
        if key in seen:
            continue
        seen.add(key)
        matches = by_name.get(key, [])
        if not matches:
            # A current inspector advertised this directory but could not resolve this entry.
            row = _loader_item(filename, [])
            row.update(model_profile=None, classification_status="unknown", classification_source="inventory",
                       classification_reason="资源检查未返回该加载路径，请刷新清单")
            items.append(row)
            continue
        if len(matches) != 1:
            row = _loader_item(filename, [])
            row.update(model_profile=None, file_path="", fingerprint="", classification_status="ambiguous",
                       classification_source="inventory", classification_reason="多个模型文件对应同一加载路径",
                       trigger_words=[], trigger_metadata_available=False, sha256="", preview="", has_preview=False)
            items.append(row)
            continue
        local = matches[0]
        path = local.get("file_path", "")
        path_key = _path_key(_absolute_path(path)) if path else ""
        metadata = by_path.get(path_key)
        digest = str(local.get("sha256") or "").lower()
        evidence = list(local.get("evidence") or [])
        if path_key in by_path and metadata is None:
            evidence.append("LoRA Manager 对同一文件给出了互相矛盾的资料，已忽略")
        if metadata:
            size = metadata.get("file_size")
            if ((digest and metadata.get("sha256") and digest != str(metadata["sha256"]).lower())
                    or (type(size) is int and size > 0 and local.get("size") is not None and size != local["size"])):
                evidence.append("LoRA Manager 的文件摘要或大小与当前文件不符，已忽略旧资料")
                metadata = None
        # Reuse the existing metadata adapter with only this exact file: a stale index
        # at a different root must never contribute its base model, words or preview.
        base = _loader_item(filename, [metadata] if metadata else [])
        status = local.get("classification_status", "unknown")
        source = local.get("classification_source", "header")
        reason = local.get("classification_reason", "")
        roles = local.get("compatible_roles", [])
        profile = roles[0].split(".", 1)[0] if status == "recognized" and len(roles) == 1 else None
        manager_role = f"{base['model_profile']}.lora" if base["model_profile"] else None
        if manager_role and manager_role in local.get("incompatible_roles", []):
            reason = f"{reason}；LoRA Manager 标注为 {base['base_model']}，与张量维度冲突".lstrip("；")
        elif status == "unknown" and not local.get("conflict") and metadata and base["classification_status"] in {"recognized", "unsupported"}:
            profile, status, source, reason = (base[key] for key in (
                "model_profile", "classification_status", "classification_source", "classification_reason"))
        elif profile and base["classification_status"] in {"recognized", "unsupported"} and base["model_profile"] != profile:
            reason = f"{reason}；LoRA Manager 标注为 {base['base_model']}".lstrip("；")
        if metadata and source == "lora-manager":
            base["manager_sha256"] = str(metadata.get("sha256") or "").lower()
        if metadata and base["base_model"]:
            evidence.append("LoRA Manager base_model=" + base["base_model"])
        words = list(base["trigger_words"])
        seen_words = {word.casefold() for word in words}
        for word in local.get("trigger_words", []):
            if isinstance(word, str) and word.strip() and word.casefold() not in seen_words:
                words.append(word)
                seen_words.add(word.casefold())
        base.update({key: local[key] for key in (
            "architecture", "structural_status", "structural_roles", "incompatible_roles",
            "compatible_roles", "fingerprint", "legacy_fingerprint", "root",
            "size", "modified", "warnings") if key in local})
        base.update(evidence=evidence, model_profile=profile, classification_status=status, classification_source=source,
                    classification_reason=reason, sha256=digest, file_path=path, locally_inspected=True,
                    manager_indexed=bool(metadata), trigger_words=words,
                    trigger_metadata_available=bool(metadata or local.get("trigger_metadata_available")),
                    metadata_source=base["metadata_source"] if metadata else local.get("metadata_source", "file"))
        if not metadata or not metadata.get("model_name"):
            base["display_name"] = local.get("display_name") or base["display_name"]
        base["manager_base_model"] = base["base_model"]
        base["declared_base_model"] = local.get("base_model") or base["base_model"]
        architecture = local.get("architecture") or profile
        base["base_model"] = PROFILES.get(architecture) or architecture or base["declared_base_model"] or "Unknown"
        items.append(base)
    return items, roots
