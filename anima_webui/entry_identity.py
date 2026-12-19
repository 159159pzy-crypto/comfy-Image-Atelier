"""Stable source bindings for pool entries. A display name is never a write key."""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from pathlib import Path

from .creative import CreativeStore


class EntryConflict(ValueError):
    def __init__(self, message: str = "词条或关联资料已变化，请保留当前编辑并重新核对"):
        super().__init__(message)
        self.payload = {"error": message, "code": "entry_changed"}


def digest(value) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf8")).hexdigest()


def revision(item: dict) -> str:
    """Revision of the editable record, independent of the current filter/page."""
    return digest({k: v for k, v in item.items() if k not in {
        "entry_revision", "preview", "post_count", "cover", "retained", "legacy_favorite_key",
    }})


def require_revision(item: dict | None, expected: str) -> None:
    if item is None:
        raise EntryConflict("词条已删除或当前来源不可用，请重新核对")
    if not expected or revision(item) != expected:
        raise EntryConflict()


def plugin_source(directory: Path | None) -> str:
    if directory is None:
        return ""
    resolved = directory.resolve(strict=True)
    info = resolved.stat()
    # A different directory mounted at an old path is a different collection.
    # Keep absolute user paths out of API responses and exported selections.
    return digest(["plugin", os.path.normcase(str(resolved)), info.st_dev, info.st_ino,
                   getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else 0)])


def bind_entries(catalog, creative: CreativeStore) -> None:
    """Reserve old unambiguous IDs once. Never copy an entire plugin's prompt library.

    Only the association is retained by default. Text is retained separately when
    the user edits an adaptation, keeps a favorite or adds an individual cover.
    """
    source = plugin_source(catalog.tools_dir)
    catalog.plugin_source_id = source
    catalog.ambiguous_ids = set()
    entries = [entry for items in catalog._items.values() for entry in items if entry.get("builtin")]
    counts = Counter(entry["id"] for entry in entries)
    keys = Counter((item["section"], item["favorite_key"]) for item in entries)
    candidates = []
    for item in entries:
        legacy = item["id"]
        origin = item["origin"]
        owner = source if origin == "plugin" else "atelier"
        item.update(source_id=owner, legacy_id=legacy, legacy_favorite_key=item["favorite_key"])
        # A published native ID is scoped to its plugin. Names, and IDs
        # duplicated in a single source, need evidence of the actual content.
        item["has_native_id"] = item.pop("_native_id", False)
        weak = not item["has_native_id"] or counts[legacy] != 1
        if counts[legacy] > 1:
            catalog.ambiguous_ids.add(legacy)
        key = digest([owner, origin, legacy, revision(item) if weak else ""])
        candidates.append((item, key))

    def reserve(db):
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "entry_bindings" not in tables and "pool_schema" in tables:
            raise ValueError("词条来源记录缺失，已停止重新分配标识")
        db.execute("""CREATE TABLE IF NOT EXISTS entry_bindings (
            binding TEXT PRIMARY KEY, entry_id TEXT UNIQUE NOT NULL,
            source_id TEXT NOT NULL, legacy_id TEXT NOT NULL)""")
        known = dict(db.execute("SELECT binding,entry_id FROM entry_bindings"))
        used = set(known.values())
        prior = {row[0] for row in db.execute("SELECT DISTINCT legacy_id FROM entry_bindings")}
        additions = []
        for item, key in candidates:
            if key in known:
                continue
            legacy = item["legacy_id"]
            if counts[legacy] == 1 and legacy not in used and legacy not in prior:
                identity = legacy
            else:
                identity = f"entry:{key}"
            known[key] = identity
            used.add(identity)
            additions.append((key, identity, item["source_id"], legacy))
        if additions:
            db.executemany("INSERT INTO entry_bindings VALUES(?,?,?,?)", additions)
        return known

    bindings = creative.initialize(reserve)
    seen = set()
    for item, key in candidates:
        item["id"] = bindings[key]
        if (item["section"] == "character" or item["id"] != item["legacy_id"]
                or keys[item["section"], item["favorite_key"]] > 1):
            item["favorite_key"] = item["id"]
        if item["id"] in seen:
            catalog.ambiguous_ids.add(item["id"])
        seen.add(item["id"])
    if catalog.ambiguous_ids:
        catalog.load_warnings.append(f"有 {len(catalog.ambiguous_ids)} 个旧词条标识对应多个来源，请重新核对选择")
    for section, items in catalog._items.items():
        # Identical duplicate definitions cannot form distinct, stable targets.
        # Present their content once and leave the ambiguous old key unresolved.
        catalog._items[section] = list({item["id"]: item for item in items}.values())
    catalog._rebuild_index()
