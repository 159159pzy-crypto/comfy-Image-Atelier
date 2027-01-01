"""Active pool writes. Legacy plugin transactions are never replayed against this store."""
from __future__ import annotations

import asyncio
import copy
import json
import re
import uuid
from pathlib import Path

from .async_utils import serialized_mutation
from .catalog import SECTIONS, CatalogError
from .creative_pools import PoolDocuments, encode
from .entry_identity import EntryConflict, digest, revision
from .pool_definitions import definitions, is_custom_id, validate_custom_pools
from .favorites import FavoritesExtensionStore, _extension_section, favorite_key, normalize_artist_name, normalize_section
from .persistence import StorageProtection, StorageReadOnlyError
from .pool_lifecycle import PoolLifecycleError, PoolLifecycleService


class LocalFavorites(StorageProtection):
    store_name = "favorite_extensions"

    @property
    def sections(self):
        return (*self._catalog.sections, "artist")

    def __init__(self, legacy_path: Path, documents: PoolDocuments):
        self.documents = documents
        self._catalog = documents.catalog
        self.path = legacy_path
        self.load_warnings = []
        self._lock = asyncio.Lock()
        self.source_trusted = False
        self.load_state = "invalid"
        self.profiles = {"anima": {}}
        try:
            saved = documents.read("favorites")
            if saved is None:
                legacy = FavoritesExtensionStore(legacy_path, migrate_file=False)
                legacy.ensure_writable()
                values = {section: legacy.get("anima", section) for section in self._catalog.sections}
                saved = encode(values)
                documents.seed({"favorites": saved})
            values = json.loads(saved)
            if not isinstance(values, dict) or not set(self._catalog.sections).issubset(values) or set(values) - set(self.sections):
                raise ValueError("本机收藏分类不完整")
            self.profiles["anima"] = {s: _extension_section(values.get(s, {"groups": [], "items": []}), s)
                                       for s in self.sections}
            self.load_state = "loaded"
            self.source_trusted = True
        except (ValueError, TypeError, StorageReadOnlyError) as error:
            self._protect_storage(f"本机收藏无法完整读取 ({error})")

    def get(self, profile, section):
        return copy.deepcopy(self.profiles.get(profile, {}).get(section, normalize_section({})))

    def retained_items(self, changes):
        for section, value in changes.items():
            if section not in SECTIONS:
                continue
            keys = {favorite_key(section, item) for item in value["items"] if item.get("groupIds")}
            if keys:
                yield from (item for item in self._catalog.selected_records(section, {"mode": "all"})
                            if item["favorite_key"] in keys and item.get("origin") == "plugin")

    @serialized_mutation
    async def save(self, value, model_profile="anima", section=None, *, catalog_path=None, extra=None):
        self.ensure_writable()
        if model_profile != "anima" or section not in self.sections:
            raise CatalogError("本机收藏分类不支持")
        try:
            current = _extension_section(value, section)
        except (ValueError, TypeError) as error:
            raise CatalogError(str(error)) from error
        after = {**self.profiles["anima"], section: current}
        options = {} if catalog_path is None else {"catalog_path": catalog_path, "extra": extra}
        await self.documents.save({"favorites": encode(after)}, keep=self.retained_items({section: current}), **options)
        self.profiles["anima"] = after

    async def import_artist_favorites(self, raw: dict, *, catalog_path=None, extra=None) -> dict:
        """Merge the plugin's read-only artist favorites into this workbench once."""
        from .favorites import _repair_group_hierarchy, artist_key

        source = normalize_section(raw)
        current = self.get("anima", "artist")
        group_map = {"default": "default"}
        pending_groups = [group for group in source["groups"] if group["id"] != "default"]
        while pending_groups:
            remaining_groups = []
            for group in pending_groups:
                source_parent = group.get("parentId") or "default"
                if source_parent not in group_map:
                    remaining_groups.append(group)
                    continue
                parent = group_map[source_parent]
                key = " ".join(group["name"].casefold().split())
                existing_group = next((item for item in current["groups"]
                                       if item.get("parentId") == (None if parent == "default" else parent)
                                       and " ".join(item["name"].casefold().split()) == key), None)
                if existing_group:
                    group_map[group["id"]] = existing_group["id"]
                    continue
                new_id = group["id"]
                if any(item["id"] == new_id for item in current["groups"]):
                    new_id = "legacy_" + uuid.uuid4().hex[:16]
                current["groups"].append({
                    "id": new_id, "name": group["name"], "isSystem": False,
                    "parentId": None if parent == "default" else parent, "sourceCustomGroupId": None,
                })
                group_map[group["id"]] = new_id
            if len(remaining_groups) == len(pending_groups):
                # A malformed hierarchy should remain usable instead of losing its entries.
                remaining_groups[0]["parentId"] = None
            pending_groups = remaining_groups
        _repair_group_hierarchy(current["groups"])
        existing = {artist_key(item.get("name")): item for item in current["items"]}
        imported = 0
        for item in source["items"]:
            try:
                name = normalize_artist_name(item.get("name"), literal=bool(item.get("artistId")))
            except ValueError:
                continue
            key = artist_key(name)
            mapped = list(dict.fromkeys(group_map.get(value, "default") for value in item.get("groupIds", []))) or ["default"]
            if key in existing:
                existing[key]["groupIds"] = list(dict.fromkeys([*existing[key].get("groupIds", []), *mapped]))
                if not existing[key].get("nickname") and item.get("nickname"):
                    existing[key]["nickname"] = str(item["nickname"])[:300]
            else:
                saved = copy.deepcopy(item)
                saved["name"] = name
                saved["nickname"] = str(saved.get("nickname") or "")[:300]
                saved["groupIds"] = mapped
                current["items"].append(saved)
                existing[key] = saved
                imported += 1
        await self.save(current, "anima", "artist", catalog_path=catalog_path, extra=extra)
        return {"imported": imported, "groups": len(group_map) - 1}


class LocalPools(PoolLifecycleService):
    """Use the established validation and planning code with a single local commit."""
    local = True
    _legacy_journal = None

    def pool_directory(self):
        catalog = self.custom.catalog
        counts = {section: catalog.count(section) for section in catalog.sections}
        return {"pool_definitions": definitions(catalog.custom_pools, counts),
                "pool_revision": self.custom.documents.versions.get("custom_pools", 0)}

    def _pool(self, section):
        if not is_custom_id(section):
            raise CatalogError("只能管理自定义池")
        for pool in self.custom.catalog.custom_pools:
            if pool["id"] == section:
                return pool
        raise EntryConflict("自定义池已删除或不可用，请刷新后再试")

    def _impact(self, pool):
        # Only this section is being discarded. Draft autosaves and unrelated
        # edits in another pool must not invalidate an open confirmation.
        section = pool["id"]
        items = [row for row in self.custom.items if row["section"] == section]
        favorites = self.extension.profiles["anima"][section]
        covers = {key: value for key, value in self.covers._covers.items() if key.startswith(section + ":")}
        return {"name": pool["name"], "count": len(items), "favorites": len(favorites["items"]),
                "covers": len(covers), "impact_revision": digest([
                    pool, items, self.custom.groups[section], favorites, covers])}

    async def impact(self, section):
        async with self._lock, self._participants(), self.covers._lock:
            self._trusted(self.custom)
            self._trusted(self.extension)
            if self.covers.reason:
                raise StorageReadOnlyError(self.covers.path, "creative", self.covers.reason)
            return self._impact(self._pool(section))

    @serialized_mutation
    async def manage(self, operation, payload, section=None):
        """Serialize directory changes with entry, favorite and cover publication."""
        async with self._participants():
            source = self.custom
            self._trusted(source)
            self._trusted(self.extension)
            documents = source.documents
            fields = {"create": {"name"}, "rename": {"name"}, "reorder": {"ids"}, "delete": {"impact_revision"}}
            impact = payload.get("impact_revision")
            if (set(payload) != {"revision", *fields[operation]} or type(payload.get("revision")) is not int
                    or operation == "delete" and (not isinstance(impact, str) or not re.fullmatch(r"[0-9a-f]{64}", impact))):
                raise CatalogError("池管理参数或修订无效")
            if payload["revision"] != documents.versions.get("custom_pools"):
                raise EntryConflict("自定义池目录已变化，请刷新后再试")
            pools = list(source.catalog.custom_pools)
            if operation == "create":
                section = "pool-" + uuid.uuid4().hex
                pools.append({"id": section, "name": payload["name"]})
            elif operation == "reorder":
                ids = payload["ids"]
                by_id = {pool["id"]: pool for pool in pools}
                if (not isinstance(ids, list) or not all(is_custom_id(key) for key in ids)
                        or len(ids) != len(by_id) or set(ids) != by_id.keys()):
                    raise CatalogError("排序须包含全部自定义池，每个池仅出现一次")
                pools = [by_id[key] for key in ids]
            else:
                current = self._pool(section)
                if operation == "rename":
                    pools[pools.index(current)] = {**current, "name": payload["name"]}
                else:
                    if impact != self._impact(current)["impact_revision"]:
                        raise EntryConflict("池内容已变化，请重新核对删除范围")
                    pools.remove(current)
            try:
                pools = validate_custom_pools(pools)
            except ValueError as error:
                raise CatalogError(str(error)) from error
            values = {"custom_pools": encode(pools)}
            if operation in ("create", "delete"):
                groups = dict(source.groups)
                favorites = dict(self.extension.profiles["anima"])
                items = source.items
                if operation == "create":
                    groups[section] = []
                    favorites[section] = normalize_section({})
                else:
                    del groups[section], favorites[section]
                    items = [item for item in source.items if item["section"] != section]
                values["custom"] = source._serialize(groups, items, source.source_completeness)
                values["favorites"] = encode(favorites)
                if operation == "delete":
                    removed = [item for item in source.items if item["section"] == section]
                    await self.covers.save_removal(values, removed=removed, sections={section})
                else:
                    await documents.save(values)
                source.groups, source.items = groups, items
                self.extension.profiles["anima"] = favorites
            else:
                await documents.save(values)
            source.catalog.set_custom_pools(pools)
            return self.pool_directory()

    def has_unresolved_changes(self):
        path = self._journal("anima")
        if not path.exists():
            return False
        info = path.lstat()
        return self._legacy_journal != (info.st_ino, info.st_size, info.st_mtime_ns)

    async def history_favorites(self):
        """Called under the publishing locks. A filter read never triggers a write."""
        documents = self.extension.documents
        versions = await documents.creative.read(
            lambda db: dict(db.execute("SELECT name,version FROM pool_documents WHERE name IN ('favorites','custom')")))
        if any(not versions.get(key) or versions[key] != documents.versions.get(key) for key in ("favorites", "custom")):
            raise ValueError("本机词库分组已变化，请重新载入")
        return self.extension.profiles["anima"]

    @staticmethod
    def _trusted(store):
        store.ensure_writable()
        if not getattr(store, "load_trusted", getattr(store, "source_trusted", False)):
            raise PoolLifecycleError("词库未完整加载，已暂停修改", code="favorite_source_unavailable")

    @staticmethod
    def _check_missing_source(source, saved):
        # Absence from today's plugin list cannot revoke yesterday's favorites.
        # Never infer a deletion from a missing source document.
        if not source.load_trusted:
            raise PoolLifecycleError("源词库缺失，已保留收藏", code="favorite_source_unavailable")

    async def _read_favorites(self, profile, sections):
        self._trusted(self.extension)
        return {s: self.extension.get(profile, s) for s in sections if s in self.custom.catalog.sections}

    async def _recover(self, profile):
        # A legacy journal describes remote side effects. Even a matching
        # URL cannot identify those writes. It stays in the stopped backup.
        return None

    async def recover_pending(self):
        path = self._journal("anima")
        if not path.exists():
            return {}
        info = path.lstat()
        self._legacy_journal = (info.st_ino, info.st_size, info.st_mtime_ns)
        return {"anima": {"code": "legacy_journal_isolated",
                          "error": "检测到旧收藏恢复记录，已隔离并保留，请在原环境核对。"}}

    async def ensure_ready(self, profile):
        # Reading the local view never triggers repair or a connection.
        return None

    async def _reconcile_locked(self, profile, section):
        source = self.custom
        if source.source_completeness != "complete":
            return await super()._reconcile_locked(profile, section)

        # Opening a pool normally changes nothing. Under the participant locks
        # we can compare just this section's private copy with the published
        # favorites, without copying or serializing the entire custom library.
        self._trusted(source)
        checked = await self._read_favorites(profile, [section])
        self._check_missing_source(source, checked)
        keys = {favorite_key(section, item) for item in checked[section]["items"] if item.get("isCustom")}
        if keys:
            sources = {item["id"]: item for item in source.items if item["id"] in keys}
            self._sync(sources, sources, checked, reconcile=True)
            if checked[section] != self.extension.profiles[profile][section]:
                return await super()._reconcile_locked(profile, section)
        return {"model_profile": profile, "section": section, "updatedItemIds": [], "deletedItemIds": [],
                "favoritesSync": {"state": "complete", "updatedCount": 0, "deletedCount": 0}}

    async def _commit(self, profile, planned, before, after, *, save=None):
        source = self.custom
        old, new = self._source_items(source), self._source_items(planned)
        deleted = [key for key in old if key not in new]
        updated = [key for key in new if old.get(key) != new[key]]
        # The same visible text can be restored after a different edit. An
        # earlier confirmation must never apply to that newer revision.
        changed = set(updated)
        epochs = {item["id"]: item["_entry_epoch"] for item in source.items if "_entry_epoch" in item}
        for item in planned.items:
            if item["id"] in changed:
                item["_entry_epoch"] = uuid.uuid4().hex
            elif item["id"] in epochs:
                item["_entry_epoch"] = epochs[item["id"]]
        patches = [patch for section, value in after.items()
                   for patch in self._patches(section, before[section], value)]
        local = {**self.extension.profiles["anima"], **after}
        text = self._source_text(planned)
        if save is not None or self._source_text(source) != text or patches:
            self._trusted(source)
            self._trusted(self.extension)
            values = {"custom": text, "favorites": encode(local)}
            if deleted and hasattr(self, "covers"):
                await self.covers.save_removal(values, removed=[old[key] for key in deleted])
            else:
                write = save or source.documents.save
                await write(values, removed=[old[key] for key in deleted],
                            keep=self.extension.retained_items(after))
            # All work that can reject the edits, including building the catalog,
            # has already been performed on the private plan.
            source.items, source.groups = planned.items, planned.groups
            source.source_completeness = planned.source_completeness
            source.catalog.set_custom_items(source.items)
            source.load_state = "loaded"
            self.extension.profiles["anima"] = local
        return {"updatedItemIds": updated, "deletedItemIds": deleted,
                "favoritesSync": {"state": "complete",
                                  "updatedCount": sum(p["after"] is not None for p in patches),
                                  "deletedCount": sum(p["after"] is None for p in patches)}}

    def with_identity(self, item):
        item = {k: v for k, v in item.items() if k != "_entry_epoch"}
        identity = item.get("id")
        current = self.custom.catalog.get(identity) if identity else None
        if current and not current.get("builtin"):
            return {**item, "origin": "custom", "source_id": "local", "entry_revision": revision(current)}
        return item
