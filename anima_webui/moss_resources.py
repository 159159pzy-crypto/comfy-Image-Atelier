"""Compatibility with local ComfyUI instances running an older resource inspector."""
from pathlib import Path, PurePosixPath
from typing import Any

from .comfy_extension.atelier_resources.inspector import KINDS, inspect_file
from .model_profiles import MOSS_VARIANTS, get_model_profile


def pending_local_headers(items: list) -> list[dict[str, Any]]:
    profile = get_model_profile("moss_image")
    names = {"models": set(MOSS_VARIANTS.values()), "clips": {profile["clip_name"]}, "vaes": {profile["vae_name"]}}
    return [item for item in items if isinstance(item, dict) and item.get("kind") in names
            and item.get("source") == "header" and item.get("status") in {"unknown", "incompatible"}
            and str(item.get("fingerprint") or "").startswith("v1:")
            and PurePosixPath(str(item.get("name", "")).replace("\\", "/")).name.casefold() in names[item["kind"]]]


def recheck_local_headers(items: list[dict[str, Any]], directories: Any) -> None:
    """Require the original peer's fingerprint before accepting a new role.

    A loopback port can forward to another computer. Its file path or model
    basename alone does not establish that this process can see the same file.
    """
    if not isinstance(directories, list):
        return
    roots = {row["name"]: row["folders"] for row in directories if isinstance(row, dict)
             and isinstance(row.get("name"), str) and isinstance(row.get("folders"), list)}
    for item in items:
        rel = PurePosixPath(item["name"].replace("\\", "/"))
        if rel.is_absolute() or ".." in rel.parts or ":" in str(rel) or "\x00" in str(rel):
            continue
        for folder in roots.get(KINDS[item["kind"]], []):
            if not isinstance(folder, str) or not Path(folder).is_absolute() or folder.startswith(("//", "\\\\")):
                continue
            try:
                candidate = Path(folder).joinpath(*rel.parts)
                if not candidate.is_file():
                    continue
                local = inspect_file(item["kind"], item["name"], candidate)
            except (OSError, ValueError):
                continue
            if item["fingerprint"] in (local["fingerprint"], local.get("legacy_fingerprint")) and local["status"] == "recognized":
                item.update({key: local[key] for key in ("roles", "status", "architecture", "evidence",
                             "structural_status", "structural_roles", "incompatible_roles") if key in local})
                item["source"] = "local-header"
                break
