"""Remove retired pool ownership without changing authored text or replay receipts."""
from __future__ import annotations

import json
import sqlite3

from .pool_definitions import is_custom_id

_NOTICE = "pool-upgrade:expression"
_DONE = _NOTICE + ":seen"


def _notice(db: sqlite3.Connection, key: str) -> None:
    # Reuse the per-library migration ledger. Imported content keys are SHA-256.
    db.execute("INSERT OR IGNORE INTO single_draft_imports VALUES('@random',?)", (key,))


def has_notice(db: sqlite3.Connection) -> bool:
    markers = {row[0] for row in db.execute(
        "SELECT fingerprint FROM single_draft_imports WHERE profile='@random' AND fingerprint IN (?,?)",
        (_NOTICE, _DONE))}
    return _NOTICE in markers and _DONE not in markers


def consume_notice(db: sqlite3.Connection) -> bool:
    if not has_notice(db):
        return False
    _notice(db, _DONE)
    return True


def _dict(value):
    return value if isinstance(value, dict) else {}


def _detach(pieces, retired):
    if not isinstance(pieces, list):
        return pieces
    kept = []
    for index, piece in enumerate(pieces):
        if not isinstance(piece, dict) or not retired(piece.get("section")):
            kept.append(piece)
            continue
        for adjacent in pieces[max(0, index - 1):index + 2]:
            if isinstance(adjacent, dict) and not adjacent.get("id"):
                adjacent["nextToEditedText"] = True
    return kept


def _clean(draft: dict, retired) -> bool:
    """Only touch known editor paths. Prompt bodies, seeds and artwork stay intact."""
    settings = _dict(draft.get("settings"))
    five = _dict(settings.get("five"))
    active = _dict(five.get("expression")).get("mode") in ("pool", "fixed")
    for section in list(five):
        if retired(section):
            del five[section]
    for entry in (draft, *_dict(settings.get("profiles")).values()):
        if not isinstance(entry, dict):
            continue
        data = _dict(entry.get("settings"))
        data.pop("custom_pools", None)
        pools = _dict(data.get("pools"))
        for section in list(pools):
            if retired(section):
                del pools[section]
        for values in (data, _dict(entry.get("numericEdits")), _dict(entry.get("promptPreviews"))):
            for key in list(values):
                if key.startswith(("random_", "fixed_")) and retired(key.split("_", 1)[1].removesuffix("_count")):
                    del values[key]
    text = _dict(draft.get("poolText"))
    for field, pieces in list(text.items()):
        kept = _detach(pieces, retired)
        if isinstance(kept, list) and len(kept) != len(pieces):
            if any(_dict(piece).get("id") for piece in kept):
                text[field] = kept
            else:
                del text[field]
    for name in ("layoutUndo", "previousLayout"):
        version = _dict(draft.get(name))
        if "pieces" in version:
            version["pieces"] = _detach(version["pieces"], retired)
    return active


def cleanup_drafts(db: sqlite3.Connection, removed: set[str]) -> None:
    """Run inside the same transaction as a directory migration or deletion."""
    from .single_drafts import _decode, _digest, _encode, _validate

    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    prefixes = tuple(f"五池 · {'表情' if s == 'expression' else s} · " for s in removed)
    for table in ("single_drafts", "single_draft_branches"):
        if table not in tables:
            continue
        for row in db.execute(f"SELECT rowid,* FROM {table}").fetchall():
            # As in pair_references, leave a pre-existing unreadable draft
            # untouched. It must not prevent other profiles from migrating.
            try:
                state = _decode(row)
                draft = state["draft"]
                if draft is None:
                    continue
                _validate(row["profile"], draft)
                if (not isinstance(state.get("clocks", {}), dict)
                        or not isinstance(state.get("groups", []), list)
                        or not all(isinstance(key, str) for key in state.get("groups", []))):
                    continue
            except (ValueError, KeyError, TypeError, RecursionError):
                continue
            before = _encode(state)
            active = _clean(draft, lambda key: isinstance(key, str) and key in removed)
            for key in list(state.get("clocks", {})):
                if key.startswith(prefixes):
                    del state["clocks"][key]
            if "groups" in state:
                state["groups"] = [key for key in state["groups"] if not key.startswith(prefixes)]
            content = _encode(state)
            if content == before:
                continue
            _validate(row["profile"], draft)
            if table == "single_drafts" and active and "expression" in removed:
                _notice(db, _NOTICE)
            bump = ", revision=revision+1" if table == "single_drafts" else ""
            db.execute(f"UPDATE {table} SET contents=?, checksum=?{bump} WHERE rowid=?",
                       (content, _digest(content), row["rowid"]))


def sanitize_command(db: sqlite3.Connection, command: dict) -> bool:
    """Fence writes from old windows, including their 'before' snapshots.

    Called only after fingerprinting the original payload and checking the receipt.
    """
    live = set()
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pool_documents'").fetchone():
        row = db.execute("SELECT content FROM pool_documents WHERE name='custom_pools'").fetchone()
        if row:
            live = {pool["id"] for pool in json.loads(row[0])}

    def retired(key):
        return key == "expression" or is_custom_id(key) and key not in live

    _clean(_dict(command.get("before")), retired)
    return _clean(_dict(command.get("draft")), retired) or _dict(command.get("origin")).get("retiredExpression") is True


def record_notice(db: sqlite3.Connection) -> None:
    _notice(db, _NOTICE)
