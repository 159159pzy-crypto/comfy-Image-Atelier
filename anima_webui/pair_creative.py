"""Retain all pre-existing creative data while registering assets on an upgrade copy."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from .creative import DATABASE, VERSION, CreativeStore, inspect_creative
from .creative_assets import index_existing
from .pair_sqlite import settle_sidecars, table_columns, table_facts


_LEGACY = {"adaptations": "catalog_natural_text.json", "custom": "custom_prompts.json",
           "favorites": "favorite_extensions.json", "krea_motifs": "krea_motifs.json"}


def _pool_names(db: sqlite3.Connection) -> set[str]:
    from .creative_pools import _load

    required = {"pool_schema", "pool_documents", "entry_tombstones", "personal_entries", "entry_bindings"}
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not required.intersection(tables):
        return set()
    if not required.issubset(tables):
        raise ValueError("创作库词条资料不完整，不以旧文件补写")
    documents, _, _ = _load(db)
    if db.execute("""SELECT 1 FROM personal_entries p LEFT JOIN entry_bindings b
        ON b.entry_id=p.entry_id AND b.source_id=p.source_id WHERE b.entry_id IS NULL LIMIT 1""").fetchone():
        raise ValueError("个人词条无法认回原来源")
    return set(documents)


def _ingest(directory: Path, creative: CreativeStore, pending: dict) -> dict:
    from .legacy_favorites import defer_expression_import

    journal = directory / "favorites-lifecycle-anima.json"
    result = {"imported": sorted(pending), "plugin_journal": "isolated" if journal.exists() else "absent",
              "deferred_expression": "favorites" in pending and defer_expression_import(journal)}
    if not pending:
        return result

    # Do not let whichever plugin happens to be installed now claim an old
    # source. Domain readers import into the private copy and never edit JSON.
    from .catalog import PromptCatalog
    from .catalog_natural_text import CatalogNaturalTextStore
    from .creative_pools import PoolDocuments
    from .custom_prompts import CustomPromptStore
    from .krea_motifs import KreaMotifStore
    from .local_pools import LocalFavorites

    catalog = PromptCatalog(directory, character_tagger_paths=(), builtin_pools=False, discover_plugins=False)
    # Pair verification allows additions only. The first live open retires
    # previous SQL sections and draft references together in one transaction.
    documents = PoolDocuments(creative, catalog, offline_import=True)
    documents.ensure_writable()
    readers = {
        "adaptations": lambda path: CatalogNaturalTextStore(path, catalog, documents=documents),
        "custom": lambda path: CustomPromptStore(path, catalog, documents=documents),
        "favorites": lambda path: LocalFavorites(path, documents),
        "krea_motifs": lambda path: KreaMotifStore(path, documents=documents),
    }
    for name, path in pending.items():
        readers[name](path).ensure_writable()
        if documents.read(name) is None:
            raise ValueError(f"旧资料未能完整转入创作库：{path.name}")
    return result


def _before(db: sqlite3.Connection, migrating: bool) -> tuple:
    columns = table_columns(db)
    append_only = {"assets", "asset_references"}
    if migrating:
        # The checked pool manifest can only gain the newly imported names.
        columns.pop("pool_schema", None)
        append_only.update({"entry_bindings", "pool_documents"}.intersection(columns))
    # Only these registries can gain entries during conversion. Keep their
    # original rows available for a set comparison on the same connection.
    for name in append_only:
        db.execute(f"CREATE TEMP TABLE prior_{name} AS SELECT * FROM main.{name}")
        del columns[name]
    return columns, table_facts(db, columns), append_only


def _after(db: sqlite3.Connection, columns: dict, expected: dict, append_only: set[str]) -> dict:
    if table_facts(db, columns) != expected:
        raise ValueError("创作库原有记录数量或内容摘要不一致")
    for name in append_only:
        if db.execute(f"SELECT * FROM temp.prior_{name} EXCEPT SELECT * FROM main.{name} LIMIT 1").fetchone():
            raise ValueError("创作库原有资产或引用在转换中变化")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("创作库包含无法核对的引用")
    return table_facts(db, table_columns(db))


def convert_creative(directory: Path, library_id: str) -> tuple[str, dict, dict]:
    path = directory / DATABASE
    settle_sidecars(path, version=VERSION)
    creative = CreativeStore(directory, library_id=library_id)
    try:
        creative.ensure_writable()
        known = creative.initialize(_pool_names)
        pending = {key: directory / name for key, name in _LEGACY.items()
                   if key not in known and (directory / name).is_file()}
        initial = creative.initialize(lambda db: _before(db, bool(pending)))
        index_existing(directory, creative, rollback=True)
        sources = _ingest(directory, creative, pending)
        expected = creative.initialize(lambda db: _after(db, *initial))
        identity = creative.database_id
    finally:
        creative.close_unstarted()
    if not identity or inspect_creative(path, library_id, identity) is None:
        raise ValueError("无法重开配套的创作库")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if table_facts(db, table_columns(db)) != expected:
            raise ValueError("重开后创作库条数或内容摘要不一致")
        if _pool_names(db) != known | pending.keys():
            raise ValueError("创作库词条文档清单不一致")
    return identity, expected, sources
