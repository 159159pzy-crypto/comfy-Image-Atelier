"""Transactional persistence for editable pools, separate from the plugin files.

The existing parsers own the file formats. A checked document becomes the sole
source after import. We never use a stale JSON file to fill a missing SQL row.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable
from typing import Any

from .creative import CreativeStore
from .entry_identity import EntryConflict, bind_entries, revision
from .persistence import StorageReadOnlyError
from .pool_definitions import validate_custom_pools


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _load(db: sqlite3.Connection) -> tuple[dict[str, str], dict[str, int], list[dict]]:
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"pool_documents", "pool_schema", "entry_tombstones", "personal_entries"}
    if not required.intersection(tables):
        db.execute("CREATE TABLE pool_schema (version INTEGER NOT NULL, documents TEXT NOT NULL)")
        db.execute("INSERT INTO pool_schema VALUES(1,'[]')")
        db.execute("""CREATE TABLE pool_documents (
            name TEXT PRIMARY KEY, version INTEGER NOT NULL, content TEXT NOT NULL, sha256 TEXT NOT NULL)""")
        db.execute("""CREATE TABLE entry_tombstones (
            entry_id TEXT PRIMARY KEY, revision TEXT NOT NULL, deleted_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE personal_entries (
            entry_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, content TEXT NOT NULL, sha256 TEXT NOT NULL)""")
    elif not required.issubset(tables):
        raise ValueError("本地词库数据表缺失")
    rows = db.execute("SELECT version,documents FROM pool_schema LIMIT 2").fetchall()
    if len(rows) != 1 or rows[0][0] != 1:
        raise ValueError("本地词库版本不受支持")
    documents, versions = {}, {}
    for name, version, body, checksum in db.execute("SELECT name,version,content,sha256 FROM pool_documents"):
        if (type(version) is not int or version < 1 or not isinstance(body, str)
                or hashlib.sha256(body.encode("utf8")).hexdigest() != checksum):
            raise ValueError("本地词库内容或修订损坏")
        documents[name], versions[name] = body, version
    if sorted(documents) != json.loads(rows[0][1]):
        raise ValueError("本地词库资料缺失")
    kept = []
    for identity, source_id, body, checksum in db.execute("SELECT entry_id,source_id,content,sha256 FROM personal_entries"):
        if not isinstance(body, str) or hashlib.sha256(body.encode("utf8")).hexdigest() != checksum:
            raise ValueError("个人保留词条内容校验失败")
        entry = json.loads(body)
        if (not isinstance(entry, dict) or entry.get("id") != identity or entry.get("source_id") != source_id
                or entry.get("origin") != "plugin" or not entry.get("builtin")):
            raise ValueError("个人保留词条来源无效")
        kept.append(entry)
    return documents, versions, kept


class PoolDocuments:
    def __init__(self, creative: CreativeStore, catalog, *, offline_import=False):
        self.creative = creative
        self.catalog = catalog
        self.documents: dict[str, str] = {}
        self.versions: dict[str, int] = {}
        self.kept: dict[str, dict] = {}
        self.reason = ""
        bound = False
        try:
            creative.ensure_writable()
            bind_entries(catalog, creative)
            bound = True
            self.documents, self.versions, kept = creative.initialize(_load)
            if "custom_pools" in self.documents:
                catalog.set_custom_pools(validate_custom_pools(json.loads(self.documents["custom_pools"])))
            elif not offline_import:
                self._retire_expression()
            self.kept = {item["id"]: item for item in kept}
            refresh = []
            for item in kept:
                current = catalog.get(item["id"])
                if current is None:
                    catalog._items[item["section"]].append({**item, "retained": True})
                elif current["source_id"] != item["source_id"]:
                    raise ValueError("个人词条与当前来源不符")
                elif current != item:
                    refresh.append(current)
            catalog._rebuild_index()
            if refresh:
                self.seed({}, keep=refresh)
        except (OSError, ValueError, TypeError, KeyError, StorageReadOnlyError) as error:
            if not bound:
                # A newly connected plugin cannot take over old IDs while
                # ownership information is unavailable. Keep built-ins usable.
                for section, items in catalog._items.items():
                    catalog._items[section] = [item for item in items if item.get("origin") != "plugin"]
                catalog._rebuild_index()
            self.reason = f"无法核对本机词库，已停止写入 ({error})"
            catalog.load_warnings.append(self.reason)

    def _retire_expression(self):
        """Upgrade a verified SQL manifest once. Preserve the immutable history/queue."""
        from .custom_prompts import CUSTOM_DATA_VERSION, validate_custom_entry_ids
        from .draft_pools import cleanup_drafts
        from .entry_covers import DOCUMENT, detach_covers

        values = {"custom_pools": encode([])}
        removed = []
        if "custom" in self.documents:
            payload = json.loads(self.documents["custom"])
            if (not isinstance(payload, dict) or type(payload.get("version")) is not int
                    or not 0 <= payload["version"] <= CUSTOM_DATA_VERSION
                    or not isinstance(payload.get("items"), list)
                    or not isinstance(payload.get("groups"), dict)):
                raise ValueError("原自定义词库结构或版本无效")
            validate_custom_entry_ids(payload["items"])
            removed = [row for row in payload["items"] if row.get("section") == "expression"]
            if removed or "expression" in payload["groups"]:
                payload["groups"].pop("expression", None)
                payload["items"] = [row for row in payload["items"] if row.get("section") != "expression"]
                values["custom"] = encode(payload)
        if "favorites" in self.documents:
            favorites = json.loads(self.documents["favorites"])
            if not isinstance(favorites, dict):
                raise ValueError("原收藏结构无效")
            if "expression" in favorites:
                del favorites["expression"]
                values["favorites"] = encode(favorites)
        covers = json.loads(self.documents.get(DOCUMENT, "{}"))
        if not isinstance(covers, dict):
            raise ValueError("原词条配图结构无效")
        _, detach = detach_covers(covers, values, sections={"expression"})

        def retire(db):
            detach(db)
            db.execute("DELETE FROM entry_bindings WHERE source_id='atelier' AND legacy_id GLOB 'expression:*'")
            cleanup_drafts(db, {"expression"})

        persist, publish = self._change(values, removed, (), retire)
        self.creative.initialize(persist)
        publish()

    def ensure_writable(self) -> None:
        self.creative.ensure_writable()
        if self.reason:
            raise StorageReadOnlyError(self.creative.path, "pools", self.reason)

    def read(self, name: str) -> str | None:
        self.ensure_writable()
        return self.documents.get(name)

    def _change(self, values: dict[str, str], removed: Iterable[dict], kept: Iterable[dict],
                extra: Callable | None):
        self.ensure_writable()
        changes = {name: text for name, text in values.items() if self.documents.get(name) != text}
        prior = {name: self.versions.get(name, 0) for name in values}
        documents = [(name, prior[name] + 1, body, hashlib.sha256(body.encode("utf8")).hexdigest())
                     for name, body in changes.items()]
        deleted = [(entry["id"], revision(entry)) for entry in removed]
        personal = {}
        for item in kept:
            if item.get("origin") == "plugin" and not item.get("retained"):
                personal[item["id"]] = {k: v for k, v in item.items()
                                        if k not in ("natural_text", "entry_revision", "_entry_epoch", "cover")}
        retained = []
        for key, item in personal.items():
            body = encode(item)
            retained.append((key, item["source_id"], body, hashlib.sha256(body.encode("utf8")).hexdigest()))

        def persist(db):
            versions = dict(db.execute("SELECT name,version FROM pool_documents"))
            if any(versions.get(name, 0) != number for name, number in prior.items()):
                raise EntryConflict()
            db.executemany("""INSERT INTO pool_documents VALUES (?,?,?,?) ON CONFLICT(name)
                DO UPDATE SET version=excluded.version, content=excluded.content, sha256=excluded.sha256""", documents)
            if any(name not in versions for name in changes):
                db.execute("UPDATE pool_schema SET documents=?", (encode(sorted(versions.keys() | changes.keys())),))
            if deleted:
                db.executemany("INSERT INTO entry_tombstones(entry_id,revision) VALUES(?,?)", deleted)
            if retained:
                db.executemany("""INSERT INTO personal_entries VALUES(?,?,?,?) ON CONFLICT(entry_id)
                    DO UPDATE SET content=excluded.content,sha256=excluded.sha256
                    WHERE source_id=excluded.source_id""", retained)
            if extra is not None:
                extra(db)

        def publish():
            for key, version, body, _ in documents:
                self.versions[key], self.documents[key] = version, body
            self.kept.update(personal)

        return persist, publish

    def seed(self, values: dict[str, str], *, keep=()) -> None:
        """One-time ingestion before the workbench starts serving requests."""
        new = {key: value for key, value in values.items() if key not in self.documents}
        self.save_initial(new, keep=keep)

    def save_initial(self, values: dict[str, str], *, keep=()) -> None:
        """Publish a validated startup migration only after its transaction succeeds."""
        if values or keep:
            persist, publish = self._change(values, (), keep, None)
            self.creative.initialize(persist)
            publish()

    async def save(self, values: dict[str, str], *, removed=(), keep=(), extra=None, catalog_path=None) -> None:
        """The caller serializes each domain mutation through memory publication."""
        persist, publish = self._change(values, removed, keep, extra)
        if catalog_path is None:
            await self.creative.write(persist)
        else:
            await self.creative.write_with_catalog(catalog_path, persist)
        publish()
