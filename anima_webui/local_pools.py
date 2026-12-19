"""Active pool writes. Legacy plugin transactions are never replayed against this store."""
from __future__ import annotations

import asyncio
import copy
import json
import uuid
from pathlib import Path

from .async_utils import serialized_mutation
from .catalog import SECTIONS, CatalogError
from .creative_pools import PoolDocuments, encode
from .entry_identity import revision
from .favorites import FavoritesExtensionStore, _extension_section, favorite_key, normalize_section
from .legacy_favorites import defer_expression_import
from .persistence import StorageProtection, StorageReadOnlyError
from .pool_lifecycle import PoolLifecycleError, PoolLifecycleService


class LocalFavorites(StorageProtection):
    store_name = "favorite_extensions"
    sections = SECTIONS

    def __init__(self, legacy_path: Path, documents: PoolDocuments):
        self.documents = documents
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
                values = {section: legacy.get("anima", section) for section in SECTIONS}
                if defer_expression_import(legacy_path.with_name("favorites-lifecycle-anima.json")):
                    values["expression"] = normalize_section({})
                saved = encode(values)
                documents.seed({"favorites": saved})
            values = json.loads(saved)
            if not isinstance(values, dict) or set(values) != set(SECTIONS):
                raise ValueError("本机收藏分类不完整")
            self.profiles["anima"] = {s: _extension_section(values[s], s) for s in SECTIONS}
            self.load_state = "loaded"
            self.source_trusted = True
        except (ValueError, TypeError, StorageReadOnlyError) as error:
            self._protect_storage(f"本机收藏无法完整读取 ({error})")

    def get(self, profile, section):
        return copy.deepcopy(self.profiles.get(profile, {}).get(section, normalize_section({})))

    def retained_items(self, changes):
        for section, value in changes.items():
            keys = {favorite_key(section, item) for item in value["items"] if item.get("groupIds")}
            if keys:
                yield from (item for item in self.documents.catalog.selected_records(section, {"mode": "all"})
                            if item["favorite_key"] in keys and item.get("origin") == "plugin")

    @serialized_mutation
    async def save(self, value, model_profile="anima", section="expression"):
        self.ensure_writable()
        if model_profile != "anima" or section not in SECTIONS:
            raise CatalogError("本机收藏分类不支持")
        try:
            current = _extension_section(value, section)
        except (ValueError, TypeError) as error:
            raise CatalogError(str(error)) from error
        after = {**self.profiles["anima"], section: current}
        await self.documents.save({"favorites": encode(after)}, keep=self.retained_items({section: current}))
        self.profiles["anima"] = after


class LocalPools(PoolLifecycleService):
    """Use the established validation and planning code with a single local commit."""
    local = True
    _legacy_journal = None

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
        return {s: self.extension.get(profile, s) for s in sections if s in SECTIONS}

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
            write = save or source.documents.save
            await write(
                {"custom": text, "favorites": encode(local)},
                removed=[old[key] for key in deleted],
                keep=self.extension.retained_items(after),
            )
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
