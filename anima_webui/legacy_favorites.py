"""Read plugin favorites once on demand. A journal changes only the import view."""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from .catalog import CatalogError
from .comfy import ComfyError
from .creative_pools import encode
from .entry_identity import EntryConflict, digest, plugin_source, revision
from .favorites import FavoritesExtensionStore, _extension_section, favorite_key
from .pool_lifecycle import PoolLifecycleError


def _failure(message):
    return PoolLifecycleError(f"已隔离旧收藏记录，{message}。本机收藏未修改",
                              code="legacy_journal_isolated", recovery_required=True)


def _journal(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_bytes())
        if (not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1
                or value.get("profile") != "anima" or not isinstance(value.get("favorites"), dict)
                or type(value.get("commit_decided", False)) is not bool):
            raise ValueError()
        return value
    except (ValueError, OSError) as error:
        raise _failure("恢复记录格式无效") from error


def defer_expression_import(path: Path) -> bool:
    try:
        return "expression" in _journal(path).get("favorites", {})
    except PoolLifecycleError:
        return True


def _correct(section, original, journal, path):
    """Select the matching side of an interrupted transaction, never edit the original."""
    patches = journal.get("favorites", {}).get(section, [])
    if not patches:
        return original
    try:
        current = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
        if current not in (journal["before_hash"], journal["after_hash"]):
            raise _failure("自定义词条原件已变化")
        committed = current == journal["after_hash"] and (
            current != journal["before_hash"] or journal.get("commit_decided", False))
        by_key = {favorite_key(section, item): item for item in original["items"]}
        seen = set()
        for patch in patches:
            key = patch["key"]
            if not key or key in seen or any(value is not None and
                    (not isinstance(value, dict) or favorite_key(section, value) != key)
                    for value in (patch["before"], patch["after"])):
                raise ValueError()
            seen.add(key)
            if by_key.get(key) not in (patch["before"], patch["after"]):
                raise _failure("旧收藏已被其他操作修改")
            target = patch["after" if committed else "before"]
            if target is None:
                by_key.pop(key, None)
            else:
                by_key[key] = target
        return _extension_section({**original, "items": list(by_key.values())}, section)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise _failure("原件、分组或恢复记录无法核对") from error


async def _verify(client, expected=None):
    verify = getattr(client, "verify_environment", None)
    identity = await verify(expected) if verify else getattr(client, "environment_id", None)
    if not isinstance(identity, str) or not identity.strip() or (expected and identity != expected):
        raise _failure("无法确认原生成环境")
    return identity


@dataclass(frozen=True)
class LegacySnapshot:
    source: str
    version: str
    body: dict


async def read_snapshot(lifecycle, section):
    client = lifecycle.favorites["anima"].comfy
    journal_path = lifecycle._journal("anima")
    journal = await asyncio.to_thread(_journal, journal_path)
    expected = journal.get("environment_id")
    if journal and (not isinstance(expected, str) or not expected.strip() or expected.startswith("session:")):
        raise _failure("缺少原环境依据")
    try:
        environment = await _verify(client, expected)
        catalog = lifecycle.custom.catalog
        if section == "expression":
            extension = await asyncio.to_thread(FavoritesExtensionStore, lifecycle.extension.path, migrate_file=False)
            extension.ensure_writable()
            value = extension.get("anima", section)
        else:
            if not catalog.plugin_source_id or plugin_source(catalog.tools_dir) != catalog.plugin_source_id:
                raise _failure("插件来源不可用或已改变")
            roots = getattr(getattr(client, "environment", None), "roots", ())
            if roots and not any(catalog.tools_dir.resolve().is_relative_to(root / "custom_nodes")
                                 for root in roots[:2]):
                raise _failure("词库不属于当前生成环境")
            remote = await client.favorites()
            if not isinstance(remote, dict) or section not in remote:
                raise _failure("插件未返回这类收藏")
            value = _extension_section(remote[section], section)
        await _verify(client, environment)
        if journal != await asyncio.to_thread(_journal, journal_path):
            raise EntryConflict("旧收藏恢复记录已变化，请重新预览")
        corrected = await asyncio.to_thread(_correct, section, value, journal, lifecycle.custom.path)
        source = digest([environment, catalog.plugin_source_id, section])
        return LegacySnapshot(source, digest([source, value, journal, corrected]), corrected)
    except (OSError, ValueError, TypeError, ComfyError, TimeoutError) as error:
        if isinstance(error, EntryConflict):
            raise
        raise _failure(f"原环境收藏读取失败 ({error})") from error


def _index(catalog, section):
    lookup = {}
    for item in catalog.selected_records(section, {"mode": "all"}):
        if item.get("retained"):
            continue
        key = item.get("legacy_favorite_key", item["favorite_key"])
        lookup.setdefault(key, []).append(item)
    return lookup


def _target(section, row, lookup):
    matches = lookup.get(favorite_key(section, row), [])
    if section == "character" and not row.get("isCustom"):
        # Old clients often wrote just a name. A single visible match today
        # does not mean that a second person was absent at the time.
        copyright_name = str(row.get("copyright") or "").strip()
        if not copyright_name:
            return None
        matches = [item for item in matches if item.get("copyright") == copyright_name]
    if len(matches) != 1:
        return None
    item = matches[0]
    if item["origin"] == "plugin" and not item.get("has_native_id") and section != "character":
        return None
    if (item["origin"] == "custom") != bool(row.get("isCustom")):
        return None
    if item["origin"] == "builtin" and section != "expression":
        return None
    return item


async def plan_import(lifecycle, section, snapshot, request):
    """Recompute preview under the same publishing lock on apply."""
    local = lifecycle.extension
    documents = local.documents
    local.ensure_writable()
    lifecycle.custom.ensure_writable()
    current = local.get("anima", section)
    prior = json.loads(documents.read("favorite_imports") or "{}")
    if not isinstance(prior, dict) or not isinstance(prior.get(snapshot.source, {}), dict):
        raise _failure("本机导入记录无效")
    record = prior.get(snapshot.source, {})
    seen = set(record.get("entries", []))
    group_ids = {"default": "default"}
    existing = {g["id"] for g in current["groups"]}
    additions = []
    for group in snapshot.body["groups"]:
        if group["id"] != "default":
            group_ids[group["id"]] = "import:" + digest([snapshot.source, group["id"]])
    for group in snapshot.body["groups"]:
        key = group_ids[group["id"]]
        if key in existing or key in record.get("groups", []):
            continue
        parent = group_ids.get(group["parentId"])
        if parent and parent not in existing and parent in record.get("groups", []):
            continue
        additions.append({**group, "id": key, "parentId": parent, "sourceCustomGroupId": None})
    current["groups"].extend(additions)
    valid = {g["id"] for g in current["groups"]}
    occupied = {favorite_key(section, item) for item in current["items"]}
    lookup = _index(documents.catalog, section)
    targets, unresolved = [], []
    for raw in snapshot.body["items"]:
        key = favorite_key(section, raw)
        item = _target(section, raw, lookup)
        memberships = [group_ids[g] for g in raw["groupIds"]]
        if not item or not set(memberships).issubset(valid):
            unresolved.append({"key": key, "reason": "原词条、来源或分组无法唯一核对"})
            continue
        stamp = digest([key, item["id"]])
        destination = item["favorite_key"]
        if stamp in seen or destination in occupied:
            continue
        saved = {**raw, "groupIds": memberships}
        saved["name" if section == "character" else "id"] = destination
        current["items"].append(saved)
        seen.add(stamp)
        occupied.add(destination)
        targets.append({"id": item["id"], "title": item["title"], "entry_revision": revision(item)})
    try:
        current = _extension_section(current, section)
    except (TypeError, ValueError) as error:
        raise CatalogError(f"合并后收藏无法保存 ({error})") from error
    token = digest([documents.creative.database_id, snapshot.version, documents.versions, targets, current, unresolved])
    result = {"token": token, "source": snapshot.source, "add_count": len(targets),
              "group_count": len(additions), "targets": targets, "unresolved": unresolved,
              "skipped": len(snapshot.body["items"]) - len(targets) - len(unresolved)}
    if request["action"] == "preview":
        return result
    if token != request["token"]:
        raise EntryConflict("来源、目标或分组已变化，请重新预览收藏")
    after = {**local.profiles["anima"], section: current}
    prior[snapshot.source] = {"entries": sorted(seen), "groups": sorted(set(record.get("groups", [])) |
                                  {g["id"] for g in additions}), "unresolved": unresolved,
                              "version": snapshot.version, "section": section}
    await documents.save({"favorites": encode(after), "favorite_imports": encode(prior)},
                         keep=local.retained_items({section: current}))
    local.profiles["anima"] = after
    return result
