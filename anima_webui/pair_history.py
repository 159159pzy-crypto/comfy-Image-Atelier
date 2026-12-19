"""Checks performed on a private copy, never on a potentially live legacy database."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from . import history_search
from .pair_sqlite import settle_sidecars, table_columns, table_facts
from .history import HistoryMigrationError, HistoryStore, _inspect_history


def _expected_settings(table: str, row: dict) -> None:
    """Account for the one legacy transform allowed to change existing columns."""
    if table not in ("batches", "images"):
        return
    try:
        raw = json.loads(row["settings_json"])
        bound = json.loads(row.get("bound_resources_json", "{}"))
        if any(not isinstance(v, dict) or "model_profile" in v for v in (raw, bound)):
            return
        settings = HistoryStore._canonical_settings(row["settings_json"])
    except (TypeError, ValueError):
        return
    row["settings_json"] = json.dumps(settings, ensure_ascii=False, separators=(",", ":"))
    if "bound_resources_json" in row:
        resources = HistoryStore._canonical_bound_resources(row["bound_resources_json"], settings)
        row["bound_resources_json"] = json.dumps(resources, ensure_ascii=False, separators=(",", ":"))


def _check_reopened(db: sqlite3.Connection, columns: dict, expected: dict) -> None:
    if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute(
        "SELECT 1 FROM images i LEFT JOIN batches b ON b.id=i.batch_id WHERE b.id IS NULL LIMIT 1"
    ).fetchone() or db.execute(
        "SELECT 1 FROM artwork_memberships m LEFT JOIN images i ON m.image_id=i.id "
        "LEFT JOIN artwork_folders f ON m.folder_id=f.id WHERE f.id IS NULL OR i.id IS NULL LIMIT 1"
    ).fetchone():
        raise HistoryMigrationError("历史库有未能核对的引用")
    if table_facts(db, columns) != expected:
        raise HistoryMigrationError("迁移后历史条数或内容摘要不一致")
    if db.execute(
        "SELECT 1 FROM images i LEFT JOIN history_search_documents d ON i.id=d.image_id "
        "WHERE d.image_id IS NULL OR d.index_version!=? LIMIT 1", (history_search.INDEX_VERSION,),
    ).fetchone():
        raise HistoryMigrationError("检索索引缺少作品")
    for image_id, text in db.execute(
        "SELECT id,positive_prompt FROM images WHERE positive_prompt != '' ORDER BY id DESC LIMIT 5"
    ).fetchall():
        clauses, params = history_search.query_conditions(text)
        if clauses and not db.execute("SELECT 1 FROM images WHERE id=? AND " + " AND ".join(clauses),
                                      (image_id, *params)).fetchone():
            raise HistoryMigrationError("作品检索复核未通过")


def convert_history(directory: Path) -> tuple[str, dict, dict]:
    path = directory / "history.sqlite3"
    marker = directory / ".history.sqlite3.atelier"
    settle_sidecars(path, version=0)
    _inspect_history(path, marker)
    columns, expected = {}, {}
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            columns = table_columns(db, exclude=history_search.TABLES)
            expected = table_facts(db, columns, normalize=_expected_settings)
    store = HistoryStore(path, recover=False)
    try:
        if not store.available or not store.library_id:
            raise HistoryMigrationError(store.read_only_reason or "没有可验证的历史库")
        identity = store.library_id
    finally:
        store.close_unstarted()
    # The old cache's absolute paths and private owner still belong to the
    # rollback program. Archive the registrations on the private copy only.
    # The leases remain live. Recheck all original values under their new names.
    archive = ("prompt_image_cache_state", "prompt_image_cache_files")
    if any(table in columns for table in archive):
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            # An exported workbench can already hold archives from an earlier
            # conversion. Preserve them and keep both tables in one generation.
            names = {row[0].casefold() for row in db.execute("SELECT name FROM sqlite_master")}
            generation, suffix = 1, ""
            while any(f"before_pair_{table}{suffix}" in names for table in archive):
                generation += 1
                suffix = f"_{generation}"
            for table in archive:
                if table not in columns:
                    continue
                saved = "before_pair_" + table + suffix
                db.execute(f'ALTER TABLE "{table}" RENAME TO "{saved}"')
                columns[saved] = columns.pop(table)
                expected[saved] = expected.pop(table)
    return identity, columns, expected


def verify_converted(directory: Path, identity: str, columns: dict, expected: dict) -> None:
    path = directory / "history.sqlite3"
    if _inspect_history(path, directory / ".history.sqlite3.atelier") != identity:
        raise HistoryMigrationError("重开后历史库身份变化")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        _check_reopened(db, columns, expected)
