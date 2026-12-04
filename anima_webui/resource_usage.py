"""User-confirmed resource roles, bound to a current file identity."""
from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from .async_utils import serialized_mutation
from .persistence import StorageProtection
from .workflow import WorkflowError, normalize_lora_path


RESOURCE_ROLES = {
    "models": {"anima.model", "krea2.model", "seedvr2.model", "moss_image.model", "moss_image.sft", "moss_image.base"},
    "clips": {"anima.clip", "krea2.clip", "moss_image.clip"},
    "vaes": {"anima.vae", "krea2.vae", "seedvr2.vae", "moss_image.vae"},
    "upscale_models": {"upscale"},
    "loras": {"anima.lora", "krea2.lora", "moss_image.lora"},
}


def apply_usage(item: dict[str, Any], store: ResourceUsageStore | None) -> None:
    """Keep detection intact while projecting a current confirmation into legacy fields."""
    kind, status, source = item["kind"], item["status"], item["source"]
    excluded = set(item.get("incompatible_roles", ()))
    if "moss_image.model" in excluded:
        excluded.update({"moss_image.sft", "moss_image.base"})
    automatic = [role for role in item["roles"] if role not in excluded]
    if item["roles"] and not automatic and status == "recognized":
        status = item["status"] = "unknown"
        source = item["source"] = "header"
        item["classification_reason"] = "文件张量维度与标注的用途不兼容"
    item["roles"] = automatic.copy()
    allowed = RESOURCE_ROLES[kind].copy()
    structural = item.get("structural_status")
    if structural is None and source in {"header", "local-header", "manifest-sha256"}:
        structural = status
    if structural in {"invalid", "incompatible"}:
        status = item["status"] = structural
        automatic = item["roles"] = []
    hard_conflict = status == "incompatible" and source not in {"lora-manager", "header-metadata", "rgthree"}
    blocked = status in {"invalid", "ambiguous"} or hard_conflict or structural in {"incompatible", "invalid"}
    if structural == "recognized":
        proven = set(item.get("structural_roles", automatic))
        if proven == {"moss_image.model"}:
            proven = {"moss_image.base", "moss_image.sft"}
        allowed = allowed.intersection(proven) - {"moss_image.model"}
    allowed = allowed.difference(excluded)
    # A Manager digest is suitable for old history receipts. Only the serving
    # file inspector can attest that its current file still matches that digest.
    fingerprint = item.get("fingerprint") or ""
    can_assign = bool(fingerprint and not fingerprint.startswith("sha256:") and not blocked)
    item.update(compatible_roles=automatic.copy(), automatic_roles=automatic, automatic_source=source, automatic_status=status,
                manual_roles=None, assignable_roles=sorted(allowed) if can_assign else [],
                can_assign=can_assign)
    if not store or not can_assign:
        return
    usage = store.lookup(kind, item["name"], fingerprint)
    if usage is not None and set(usage["roles"]).issubset(allowed):
        roles = usage["roles"]
        item.update(roles=roles.copy(), manual_roles=roles, manual_fingerprint=usage["fingerprint"], source="manual",
                    status="recognized" if roles else "excluded")


class ResourceUsageStore(StorageProtection):
    store_name = "resource_usage"

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self.load_warnings: list[str] = []
        self.entries: dict[str, dict[str, Any]] = {}
        self.legacy_entries: dict[str, dict[str, Any]] = {}
        self.reload()

    def _replace_entries(self, entries: dict[str, dict[str, Any]]) -> None:
        self.entries = entries
        self.legacy_entries = {key: entry for key, entry in entries.items()
                               if entry["fingerprint"].startswith(("v1:", "stat-v1:", "sha256:"))}

    @staticmethod
    def _entry(kind: Any, name: Any, roles: Any, fingerprint: Any) -> dict[str, Any]:
        if not isinstance(kind, str) or kind not in RESOURCE_ROLES:
            raise WorkflowError("资源类型无效")
        name = normalize_lora_path(name)
        if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
            raise WorkflowError("用途 roles 必须是字符串数组")
        if set(roles) - RESOURCE_ROLES[kind]:
            raise WorkflowError("用途与资源加载类型不兼容")
        # The shared generation VAE can serve both supported profiles; other
        # model families are intentionally exclusive.
        if len(set(roles)) > 1 and set(roles) != {"anima.vae", "krea2.vae"}:
            raise WorkflowError("不能把同一模型指定为互不兼容的用途")
        if not isinstance(fingerprint, str) or not fingerprint.strip() or len(fingerprint) > 512:
            raise WorkflowError("当前文件身份不可用，请刷新资源后重试")
        return {"kind": kind, "name": name, "roles": sorted(set(roles)), "fingerprint": fingerprint}

    @staticmethod
    def _key(kind: str, name: str) -> str:
        return kind + ":" + normalize_lora_path(name).casefold()

    def reload(self) -> None:
        self._replace_entries({})
        self.load_warnings = []
        self.read_only_reason = None
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("items"), list):
                raise WorkflowError("模型用途文件版本或格式无效")
            entries = {}
            for item in data["items"]:
                if not isinstance(item, dict):
                    raise WorkflowError("模型用途条目无效")
                entry = self._entry(item.get("kind"), item.get("name"), item.get("roles"), item.get("fingerprint"))
                entries[self._key(entry["kind"], entry["name"])] = entry
            self._replace_entries(entries)
        except (OSError, ValueError, TypeError) as error:
            self._recover_load_failure(error)

    def public(self) -> dict[str, Any]:
        return {"version": 1, "items": copy.deepcopy(list(self.entries.values())),
                "storage": self.storage_status()}

    async def upgrade_fingerprints(self, items: list[dict], *, kind: str | None = None) -> None:
        """Pin older confirmations to the first verified v2 identity for that file."""
        if not self.legacy_entries or self.read_only_reason:
            return
        matches = {}
        for row in items:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                continue
            actual, alias = row.get("fingerprint"), row.get("legacy_fingerprint")
            if not isinstance(actual, str) or not actual.startswith("v2:"):
                continue
            if row.get("status") == "invalid" or row.get("classification_status") in {"invalid", "ambiguous"}:
                continue
            row_kind = kind or row.get("kind")
            if row_kind in RESOURCE_ROLES:
                key = self._key(row_kind, row["name"])
                entry = self.legacy_entries.get(key)
                digest = row.get("verified_sha256")
                if entry and entry["fingerprint"] in (alias, "sha256:" + digest if digest else None):
                    matches[key] = (entry["fingerprint"], actual)
        if matches:
            await self._pin_fingerprints(matches)

    @serialized_mutation
    async def _pin_fingerprints(self, matches: dict[str, tuple[str, str]]) -> None:
        updated = dict(self.entries)
        for key, (alias, actual) in matches.items():
            entry = self.entries.get(key)
            if entry and entry["fingerprint"] == alias:
                updated[key] = {**entry, "fingerprint": actual}
        if updated == self.entries or self.read_only_reason:
            return
        try:
            await asyncio.to_thread(self._write, updated)
        except OSError as error:
            warning = f"旧版模型用途指纹迁移失败：{error}"
            if warning not in self.load_warnings:
                self.load_warnings.append(warning)
            return
        self._replace_entries(updated)

    def lookup(self, kind: str, name: str, fingerprint: str) -> dict[str, Any] | None:
        entry = self.entries.get(self._key(kind, name))
        return copy.deepcopy(entry) if fingerprint and entry and entry["fingerprint"] == fingerprint else None

    def classify_loras(self, inventory: dict[str, Any]) -> dict[str, Any]:
        items = []
        for raw in inventory.get("items", []):
            row = dict(raw)
            profile = raw.get("model_profile")
            role = f"{profile}.lora"
            automatic = raw.get("automatic_roles", [role] if role in RESOURCE_ROLES["loras"] else [])
            status = raw.get("automatic_status", raw.get("classification_status", "unknown"))
            source = raw.get("automatic_source", raw.get("classification_source", "inventory"))
            row.update(kind="loras", roles=automatic, source=source, status=status,
                       fingerprint=raw.get("fingerprint") or "", architecture=raw.get("architecture"),
                       evidence=raw.get("evidence") or [],
                       automatic_reason=raw.get("automatic_reason", raw.get("classification_reason", "")))
            apply_usage(row, self)
            public_status = "unsupported" if row["status"] == "incompatible" else row["status"]
            row.update(model_profile=row["roles"][0].split(".")[0] if row["roles"] else None,
                       classification_source=row["source"], classification_status=public_status)
            if row["source"] == "manual":
                row["classification_reason"] = "已手动指定用途" if row["roles"] else "已手动排除全部用途"
            items.append(row)
        return {**inventory, "items": items}

    @serialized_mutation
    async def set_usage(self, kind: str, name: str, roles: list[str], fingerprint: str,
                        *, source_status: str = "unknown", assignable_roles: list[str] | None = None) -> dict[str, Any]:
        self.ensure_writable()
        if source_status in {"invalid", "incompatible", "ambiguous"}:
            raise WorkflowError("无效文件或明确不兼容的架构不能覆盖用途")
        entry = self._entry(kind, name, roles, fingerprint)
        if assignable_roles is not None and set(entry["roles"]) - set(assignable_roles):
            raise WorkflowError("所选用途与已确认的文件架构或变体不兼容")
        changed = {**self.entries, self._key(kind, name): entry}
        await asyncio.to_thread(self._write, changed)
        self._replace_entries(changed)
        return copy.deepcopy(entry)

    @serialized_mutation
    async def remove_usage(self, kind: str, name: str, *, fingerprint: str | None = None) -> dict[str, Any]:
        self.ensure_writable()
        if not isinstance(kind, str) or kind not in RESOURCE_ROLES:
            raise WorkflowError("资源类型无效")
        key = self._key(kind, name)
        entry = self.entries.get(key)
        if fingerprint is not None and entry and fingerprint != entry["fingerprint"]:
            raise WorkflowError("该文件的用途已变化，请刷新后重试")
        changed = dict(self.entries)
        changed.pop(key, None)
        await asyncio.to_thread(self._write, changed)
        self._replace_entries(changed)
        return self.public()

    def _write(self, entries: dict[str, Any]) -> None:
        self.ensure_writable()
        fd, name = tempfile.mkstemp(prefix="resource-usage-", suffix=".json", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump({"version": 1, "items": list(entries.values())}, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
