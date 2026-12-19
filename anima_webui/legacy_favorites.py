"""Protect the local expression list from an unfinished legacy transaction.

Only inspect the legacy journal when initially reading an old data directory.
Never apply its patches or try to infer their outcome from a connected plugin.
"""
from __future__ import annotations

import json
from pathlib import Path


def defer_expression_import(path: Path) -> bool:
    try:
        journal = json.loads(path.read_bytes())
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return (not isinstance(journal, dict) or type(journal.get("version")) is not int
            or journal["version"] != 1 or journal.get("profile") != "anima"
            or not isinstance(journal.get("favorites"), dict)
            or type(journal.get("commit_decided", False)) is not bool
            or "expression" in journal["favorites"])
