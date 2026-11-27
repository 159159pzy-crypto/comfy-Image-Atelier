"""Krea pool selection shared by generation, preflight, and read-only drawer tools."""
from __future__ import annotations

import json
import random
import sqlite3
from dataclasses import replace
from typing import Any

from .draw import DrawPolicy, DrawSession
from .prompt_pools import PromptPoolStore
from .workflow import WorkflowError

SCOPE = "krea_prompt_pool"
EMPTY_POOL = "Krea 2 自然语言提示词池为空，请先导入提示词"
EXCLUDED_POOL = "可用的 Krea 2 提示词已全部排除，请调整抽选范围"


def eligible_records(store: PromptPoolStore, pool: dict, *, allow_empty: bool = False) -> list[dict]:
    records = store.resolve_records("krea2", pool.get("ids"))
    excluded = set(pool.get("excluded_ids") or ())
    eligible = [item for item in records if item["id"] not in excluded] if excluded else records
    if not eligible and not allow_empty:
        raise WorkflowError(EXCLUDED_POOL if records else EMPTY_POOL)
    return eligible


def choose_record(
    candidates: list[dict], *, pool: dict, prompt_seed: int, session: DrawSession | None,
) -> tuple[dict, dict]:
    policy = DrawPolicy.parse(pool.get("draw"), path="krea_prompt_pool.draw", default_mode="bag")
    if policy.mode == "uniform":
        chosen = random.Random(prompt_seed).choice(candidates)
        return chosen, {"mode": "uniform"}
    weights = {item["id"]: item["weight"] for item in candidates if item.get("weight", 1) != 1}
    if weights:
        policy = replace(policy, weights=weights)
    session = session or DrawSession(session_seed=prompt_seed)
    chosen = session.pick(candidates, key=lambda item: item["id"], policy=policy, scope=SCOPE, repeat_seed=prompt_seed)
    return chosen, session.last_draw(SCOPE)


def preview(candidates: list[dict], *, pool: dict, session: DrawSession) -> dict[str, Any]:
    seeds = random.Random(session.session_seed)
    items = []
    for _ in range(5):
        record, meta = choose_record(candidates, pool=pool, prompt_seed=seeds.randrange(2**31), session=session)
        items.append({**record, "draw": meta})
    return {"items": items, "session_seed": session.session_seed}


def coverage(connection: sqlite3.Connection, ids: list[str]) -> dict[str, int]:
    # Each saved Krea image contains exactly one immutable selected-entry snapshot.
    row = connection.execute("""
        WITH eligible(id) AS (SELECT value FROM json_each(?)),
             uses(id) AS (
                SELECT json_extract(resolved_selection_json, '$.krea_prompt_pool[0].id')
                FROM images WHERE json_valid(resolved_selection_json)
             )
        SELECT count(DISTINCT uses.id), count(*)
        FROM uses WHERE uses.id IN (SELECT id FROM eligible)
    """, (json.dumps(ids),)).fetchone() if ids else (0, 0)
    return {"eligible": len(ids), "drawn": row[0], "remaining": len(ids) - row[0], "images": row[1]}
