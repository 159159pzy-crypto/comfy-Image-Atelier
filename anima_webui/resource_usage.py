"""User-confirmed resource roles, bound to a current file identity."""
from __future__ import annotations

import asyncio
from collections import Counter
import copy
import hashlib
import json
from pathlib import Path
from typing import Any
import uuid

from .async_utils import serialized_mutation
from .persistence import StorageProtection, atomic_write_bytes, backup_for_migration
from .workflow import WorkflowError, normalize_lora_path


RESOURCE_ROLES = {
    "models": {"anima.model", "krea2.model", "seedvr2.model", "moss_image.model", "moss_image.sft", "moss_image.base"},
    "clips": {"anima.clip", "krea2.clip", "moss_image.clip"},
    "vaes": {"anima.vae", "krea2.vae", "seedvr2.vae", "moss_image.vae"},
    "upscale_models": {"upscale"},
    "loras": {"anima.lora", "krea2.lora", "moss_image.lora"},
}


def resource_environment(client: Any) -> str | None:
    """Clients without a process binding may use a private, standalone store."""
    identity = getattr(client, "environment_id", None)
    return identity or (None if getattr(client, "environment", None) is not None else "")


def _signature(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _conflict(item: dict[str, Any], roles: list[str]) -> str:
    if not set(roles).intersection(item["conflicting_roles"]):
        return ""
    return _signature(item["conflicting_roles"], item.get("architecture"), item.get("structural_status"),
                      item["automatic_status"], item["automatic_roles"], sorted(roles))


def apply_usage(item: dict[str, Any], store: ResourceUsageStore | None, *, environment_id: str | None = "") -> None:
    """Keep detection intact while projecting a current confirmation into legacy fields."""
    kind, status, source = item["kind"], item["status"], item["source"]
    try:
        normalize_lora_path(item["name"])
    except WorkflowError:
        item.update(status="invalid", roles=[], structural_status="invalid")
        status = "invalid"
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
    if structural in {"invalid", "incompatible", "ambiguous"}:
        status = item["status"] = structural
        automatic = item["roles"] = []
    hard_conflict = status == "incompatible" and source not in {"lora-manager", "header-metadata", "rgthree"}
    blocked = status in {"invalid", "ambiguous"} or structural in {"invalid", "ambiguous"}
    if hard_conflict or structural == "incompatible":
        allowed.clear()
    if structural == "recognized":
        proven = set(item.get("structural_roles", automatic))
        if proven == {"moss_image.model"}:
            proven = {"moss_image.base", "moss_image.sft"}
        allowed = allowed.intersection(proven) - {"moss_image.model"}
    allowed = allowed.difference(excluded)
    # Unknown and conflicting choices remain distinct. An assignment can be
    # scoped to a loader name, but can never supply a missing file receipt.
    conflicts = RESOURCE_ROLES[kind] - allowed - {"moss_image.model"}
    can_assign = not blocked and environment_id is not None
    item.update(compatible_roles=automatic.copy(), automatic_roles=automatic, automatic_source=source, automatic_status=status,
                manual_roles=None, assignable_roles=sorted(allowed) if can_assign else [],
                conflicting_roles=sorted(conflicts) if can_assign else [], manual_conflict=False,
                environment_id=environment_id, can_assign=can_assign)
    if not store or not can_assign:
        return
    usage = store.describe(item)
    if usage is not None:
        roles = usage["roles"]
        conflict = _conflict(item, roles)
        if conflict and usage["confirmed_conflict"] != conflict:
            item["review_roles"] = roles.copy()
            return
        item.update(roles=roles.copy(), manual_roles=roles, manual_fingerprint=usage["fingerprint"], source="manual",
                    manual_conflict=bool(conflict), status="recognized" if roles else "excluded")


UsageKey = tuple[str, str, str | None, str]


class ResourceUsageStore(StorageProtection):
    store_name = "resource_usage"

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self.load_warnings: list[str] = []
        self.reload()

    def _replace_entries(self, entries: dict[UsageKey, dict[str, Any]]) -> None:
        self.entries = entries
        self.legacy_entries = {key: entry for key, entry in entries.items()
                               if entry["environment_id"] is None or entry["fingerprint"].startswith(("v1:", "stat-v1:", "sha256:"))}
        self._by_path: dict[tuple[str, str], list[dict]] = {}
        for key, entry in entries.items():
            self._by_path.setdefault(key[:2], []).append(entry)

    @staticmethod
    def _entry(kind: Any, name: Any, roles: Any, fingerprint: Any, environment_id: str | None = "",
               *, confirmed_conflict: str = "", revision: str | None = None) -> dict[str, Any]:
        if not isinstance(kind, str) or kind not in RESOURCE_ROLES:
            raise WorkflowError("资源类型无效")
        name = normalize_lora_path(name)
        if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
            raise WorkflowError("用途 roles 必须是字符串数组")
        if set(roles) - RESOURCE_ROLES[kind]:
            raise WorkflowError("用途与资源加载类型不兼容")
        if len(set(roles)) > 1 and set(roles) != {"anima.vae", "krea2.vae"}:
            raise WorkflowError("不能把同一模型指定为互不兼容的用途")
        if not isinstance(fingerprint, str) or len(fingerprint) > 512 or (fingerprint or environment_id is None) and not fingerprint.strip():
            raise WorkflowError("当前文件身份不可用，请刷新资源后重试")
        if environment_id is not None and (not isinstance(environment_id, str) or len(environment_id) > 512):
            raise WorkflowError("资源所属环境无效")
        if not isinstance(confirmed_conflict, str) or revision is not None and not isinstance(revision, str):
            raise WorkflowError("模型用途确认记录无效")
        return {"kind": kind, "name": name, "roles": sorted(set(roles)), "fingerprint": fingerprint,
                "environment_id": environment_id, "revision": revision or uuid.uuid4().hex,
                "confirmed_conflict": confirmed_conflict}

    @staticmethod
    def _key(kind: str, name: str, environment_id: str | None, fingerprint: str) -> UsageKey:
        return kind, normalize_lora_path(name).casefold(), environment_id, fingerprint

    def reload(self) -> None:
        self._replace_entries({})
        self._generation = uuid.uuid4().hex
        self._revocations: dict[UsageKey, str] = {}
        self.load_warnings = []
        self.read_only_reason = None
        self._backup_v1 = False
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or type(data.get("version")) is not int:
                raise WorkflowError("模型用途文件格式无效")
            if data["version"] not in (1, 2):
                self._protect_storage("模型用途文件版本不受支持，保留原文件")
                return
            if not isinstance(data.get("items"), list):
                raise WorkflowError("模型用途清单无效")
            self._backup_v1 = data["version"] == 1
            entries = {}
            for item in data["items"]:
                if not isinstance(item, dict):
                    raise WorkflowError("模型用途条目无效")
                if not self._backup_v1 and not {"environment_id", "revision", "confirmed_conflict"} <= item.keys():
                    raise WorkflowError("模型用途缺少所属环境或版本")
                entry = self._entry(item.get("kind"), item.get("name"), item.get("roles"), item.get("fingerprint"),
                                    None if self._backup_v1 else item["environment_id"],
                                    confirmed_conflict="" if self._backup_v1 else item["confirmed_conflict"],
                                    revision=None if self._backup_v1 else item["revision"])
                key = self._key(entry["kind"], entry["name"], entry["environment_id"], entry["fingerprint"])
                if key in entries:
                    self._protect_storage("同一文件有多项用途记录，无法自动确定，请核对原文件")
                    return
                entries[key] = entry
            self._replace_entries(entries)
        except (OSError, ValueError, TypeError) as error:
            self._recover_load_failure(error)

    def public(self) -> dict[str, Any]:
        items = [{field: copy.deepcopy(entry[field]) for field in ("kind", "name", "roles", "fingerprint")}
                 for entry in self.entries.values()]
        return {"version": 2, "items": items, "storage": self.storage_status()}

    async def upgrade_fingerprints(self, items: list[dict], *, kind: str | None = None, environment_id: str | None = "") -> None:
        """Promote only a unique matching inspection. Preserve every unresolved legacy entry."""
        if not self.legacy_entries or self.read_only_reason or environment_id is None:
            return
        observations: dict[tuple[str, str], list[dict]] = {}
        for row in items:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                continue
            row_kind = kind or row.get("kind")
            if row_kind in RESOURCE_ROLES:
                observations.setdefault((row_kind, row["name"].replace("\\", "/").casefold()), []).append(row)
        matches = {}
        for path, rows in observations.items():
            if len(rows) != 1:
                continue
            row = rows[0]
            actual = row.get("fingerprint")
            if not isinstance(actual, str) or not actual.startswith("v2:"):
                continue
            if any(row.get(key) in ("invalid", "ambiguous") for key in ("status", "classification_status", "structural_status")):
                continue
            aliases = [actual, row.get("legacy_fingerprint")]
            if isinstance(digest := row.get("verified_sha256"), str) and digest:
                aliases.append("sha256:" + digest)
            sources = [entry for entry in self._by_path.get(path, [])
                       if entry["environment_id"] in (None, environment_id) and entry["fingerprint"] in aliases]
            target = (*path, environment_id, actual)
            if len(sources) == 1 and target not in self.entries:
                source = sources[0]
                key = (*path, source["environment_id"], source["fingerprint"])
                if key in self.legacy_entries:
                    matches[key] = (source["revision"], target)
        if matches:
            await self._pin_fingerprints(matches)

    @serialized_mutation
    async def _pin_fingerprints(self, matches: dict[UsageKey, tuple[str, UsageKey]]) -> None:
        updated = dict(self.entries)
        for key, (revision, target) in matches.items():
            entry = updated.get(key)
            if entry and entry["revision"] == revision and target not in updated:
                updated.pop(key)
                updated[target] = {**entry, "environment_id": target[2], "fingerprint": target[3]}
        if updated == self.entries or self.read_only_reason:
            return
        try:
            await self._commit(updated)
        except OSError as error:
            warning = f"旧版模型用途指纹迁移失败：{error}"
            if warning not in self.load_warnings:
                self.load_warnings.append(warning)

    def lookup(self, kind: str, name: str, fingerprint: str, *, environment_id: str = "") -> dict[str, Any] | None:
        return copy.deepcopy(self.entries.get(self._key(kind, name, environment_id, fingerprint)))

    def describe(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """A review covers the exact target, structural evidence and both saved revisions."""
        key = self._key(item["kind"], item["name"], item["environment_id"], item["fingerprint"])
        current = self.entries.get(key)
        previous = None
        if current is None:
            candidates = [entry for entry in reversed(self._by_path.get(key[:2], [])) if entry["environment_id"] is not None]
            if candidates:
                previous = max(candidates, key=lambda row: (row["environment_id"] == key[2], row["fingerprint"] == key[3]))
                item["carry_usage"] = {"roles": previous["roles"].copy(), "same_environment": previous["environment_id"] == key[2]}
        item["usage_token"] = _signature(self._generation, self._revocations.get(key), key, item["name"],
                                         item["automatic_roles"], item["automatic_status"],
                                         item["conflicting_roles"], item.get("architecture"), item.get("structural_status"),
                                         current and current["revision"], previous and previous["revision"])
        return copy.deepcopy(current)

    def classify_loras(self, inventory: dict[str, Any], *, environment_id: str | None = "") -> dict[str, Any]:
        items = []
        names = Counter(row["name"].replace("\\", "/").casefold() for row in inventory.get("items", []))
        for raw in inventory.get("items", []):
            row = dict(raw)
            if inventory.get("manager_available") is False:
                row["manager_available"] = False
            profile = raw.get("model_profile")
            role = f"{profile}.lora"
            automatic = raw.get("automatic_roles", [role] if role in RESOURCE_ROLES["loras"] else [])
            status = raw.get("automatic_status", raw.get("classification_status", "unknown"))
            source = raw.get("automatic_source", raw.get("classification_source", "inventory"))
            row.update(kind="loras", roles=automatic, source=source, status=status,
                       fingerprint=raw.get("fingerprint") or "", architecture=raw.get("architecture"),
                       evidence=raw.get("evidence") or [],
                       automatic_reason=raw.get("automatic_reason", raw.get("classification_reason", "")))
            if names[row["name"].replace("\\", "/").casefold()] > 1:
                row["structural_status"] = "ambiguous"
            apply_usage(row, self, environment_id=environment_id)
            public_status = "unsupported" if row["status"] == "incompatible" else row["status"]
            row.update(model_profile=row["roles"][0].split(".")[0] if row["roles"] else None,
                       classification_source=row["source"], classification_status=public_status)
            if row["source"] == "manual":
                row["classification_reason"] = "已手动指定用途" if row["roles"] else "已手动排除全部用途"
            items.append(row)
        return {**inventory, "items": items, "environment_id": environment_id}

    def _check_review(self, item: dict[str, Any], token: str | None, *, needs_review: bool = False) -> None:
        if not item.get("can_assign"):
            raise WorkflowError("文件已损坏、加载名称不唯一或无法核对所属环境")
        refreshed = item.copy()
        refreshed.pop("carry_usage", None)
        self.describe(refreshed)
        if token is None:
            # A v1 client can still edit a single known file without an override.
            path = self._key(item["kind"], item["name"], None, "")[:2]
            if needs_review or not item["fingerprint"] or item.get("carry_usage") or len(self._by_path.get(path, [])) > 1:
                raise WorkflowError("此用途需要核对当前文件，请刷新工作台后重试")
            token = item["usage_token"]
        if token != refreshed["usage_token"]:
            raise WorkflowError("所属环境、模型文件或用途已变化，请刷新后重试")

    @serialized_mutation
    async def set_usage(self, kind: str, name: str, roles: list[str], fingerprint: str,
                        *, source_status: str = "unknown", assignable_roles: list[str] | None = None,
                        item: dict | None = None, usage_token: str | None = None,
                        confirm_conflict: bool = False, carry: bool = False) -> dict[str, Any]:
        self.ensure_writable()
        if source_status in {"invalid", "incompatible", "ambiguous"}:
            raise WorkflowError("无效文件或明确不兼容的架构不能覆盖用途")
        environment_id = item["environment_id"] if item else ""
        entry = self._entry(kind, name, roles, fingerprint, environment_id)
        if assignable_roles is not None and set(entry["roles"]) - set(assignable_roles):
            raise WorkflowError("所选用途与已确认的文件架构或变体不兼容")
        if item is not None:
            if (item["kind"], item["name"], item["fingerprint"]) != (kind, name, fingerprint):
                raise WorkflowError("模型文件已变化，请刷新后重试")
            conflict = _conflict(item, entry["roles"])
            if conflict and confirm_conflict is not True:
                raise WorkflowError("所选用途与文件结构冲突，可能无法加载。请先确认仍要指定此用途")
            self._check_review(item, usage_token, needs_review=bool(conflict or carry))
            if carry and (item.get("carry_usage") or {}).get("roles") != entry["roles"]:
                raise WorkflowError("原用途已变化，请刷新后重新选择")
            if set(entry["roles"]) - set(item["assignable_roles"]) - set(item["conflicting_roles"]):
                raise WorkflowError("请明确指定支持的模型用途和变体")
            entry["confirmed_conflict"] = conflict
        key = self._key(kind, name, environment_id, fingerprint)
        changed = dict(self.entries)
        changed.pop(key, None)
        changed[key] = entry
        await self._commit(changed)
        return copy.deepcopy(entry)

    @serialized_mutation
    async def remove_usage(self, kind: str, name: str, *, fingerprint: str | None = None, item: dict | None = None,
                           usage_token: str | None = None) -> dict[str, Any]:
        self.ensure_writable()
        if not isinstance(kind, str) or kind not in RESOURCE_ROLES:
            raise WorkflowError("资源类型无效")
        environment_id = item["environment_id"] if item else ""
        if item is not None:
            self._check_review(item, usage_token, needs_review=item.get("manual_conflict", False))
            if (item["kind"], item["name"]) != (kind, name) or fingerprint not in (None, item["fingerprint"]):
                raise WorkflowError("模型文件已变化，请刷新后重试")
            fingerprint = item["fingerprint"]
        if fingerprint is None:
            rows = self._by_path.get(self._key(kind, name, environment_id, "")[:2], [])
            if len(rows) != 1:
                raise WorkflowError("无法唯一确定要撤销的用途")
            fingerprint = rows[0]["fingerprint"]
        key = self._key(kind, name, environment_id, fingerprint)
        if key not in self.entries:
            raise WorkflowError("该文件的用途已变化，请刷新后重试")
        changed = dict(self.entries)
        changed.pop(key)
        await self._commit(changed)
        self._revocations[key] = uuid.uuid4().hex
        return self.public()

    async def _commit(self, entries: dict[UsageKey, dict]) -> None:
        await asyncio.to_thread(self._write, entries)
        self._replace_entries(entries)

    def _write(self, entries: dict[UsageKey, dict]) -> None:
        self.ensure_writable()
        if self._backup_v1:
            backup_for_migration(self.path, 1)
            self._backup_v1 = False
        data = json.dumps({"version": 2, "items": list(entries.values())}, ensure_ascii=False, indent=2)
        atomic_write_bytes(self.path, (data + "\n").encode("utf-8"))
