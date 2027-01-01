"""Artist identities, indexed filtering and workbench-owned group memberships."""
from __future__ import annotations

import json
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import quote

from .favorites import _descendant_ids, artist_key

CATEGORY_LABELS = {
    "Anime Coloring": "动画上色", "Unique": "独特画风", "Webmaster Curated": "站长精选",
    "__uncategorized__": "未分类",
}
SCORES = {
    "5": ("50% 及以上", "score >= 0.5"), "4": ("40–50%", "score >= 0.4 AND score < 0.5"),
    "3": ("30–40%", "score >= 0.3 AND score < 0.4"), "2": ("20–30%", "score >= 0.2 AND score < 0.3"),
    "1": ("低于 20%", "score < 0.2"),
}
COUNTS = {
    "1000+": ("1,000 及以上", "count >= 1000"), "500-999": ("500–999", "count BETWEEN 500 AND 999"),
    "100-499": ("100–499", "count BETWEEN 100 AND 499"), "0-99": ("少于 100", "count < 100"),
}
SORTS = {
    "count": "count DESC, name COLLATE NOCASE", "name": "name COLLATE NOCASE",
    "score": "score DESC, count DESC, name COLLATE NOCASE",
    "favorite-first": "favorite DESC, count DESC, name COLLATE NOCASE",
}


def initialize(db):
    db.executescript("""
        CREATE INDEX IF NOT EXISTS ix_artist_trigger ON artists(trigger COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS ix_artist_slug ON artists(slug COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS ix_artist_id ON artists('animadex:' || slug);
        CREATE TABLE IF NOT EXISTS artist_groups (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, parentId TEXT REFERENCES artist_groups(id)
        );
        CREATE TABLE IF NOT EXISTS artist_members (
            artist_id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES artist_groups(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS ix_artist_members ON artist_members(group_id, artist_id);
        CREATE TABLE IF NOT EXISTS artist_images (
            artist_id TEXT PRIMARY KEY REFERENCES custom_artists(id) ON DELETE CASCADE, webp BLOB NOT NULL
        );
        CREATE VIEW IF NOT EXISTS artist_catalog AS
            SELECT 'animadex:' || slug AS id, slug, name, trigger, count, score, '' AS nickname, 0 AS local
            FROM artists UNION ALL
            SELECT id, '', name, name, NULL, NULL, nickname, 1 FROM custom_artists;
    """)
    if not db.execute("SELECT 1 FROM meta WHERE key='artist_exact_keys'").fetchone():
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT id,name FROM custom_artists").fetchall()
        db.execute("UPDATE custom_artists SET normalized_name=id")
        db.executemany("UPDATE custom_artists SET normalized_name=? WHERE id=?",
                       [(artist_key(row["name"]), row["id"]) for row in rows])
        db.execute("INSERT INTO meta VALUES ('artist_exact_keys','1')")


def validated_strings(values, label):
    if not isinstance(values, (list, tuple, set)) or any(
            not isinstance(x, str) or not x.strip() for x in values):
        raise ValueError(f"{label}必须是非空字符串列表")
    return list(dict.fromkeys(values))


def resolve_names(db, names, *, remote_only=False):
    """Only accept a unique exact trigger, name or slug. Batch lookup avoids per-favorite scans."""
    keys = {artist_key(n) for n in names if n}
    if not keys:
        return {}
    variants = keys | {k.replace(" ", "_") for k in keys}
    raw = json.dumps(sorted(variants), ensure_ascii=False)
    # SQLite's NOCASE only folds ASCII. Keep its indexed path for ordinary
    # triggers without requiring a new collation on existing snapshots.
    columns = ("slug", "name", "trigger")
    if any(not key.isascii() for key in keys):
        db.create_function("artist_key", 1, artist_key, deterministic=True)
        columns = tuple(f"artist_key({column})" for column in columns)
    clause = " COLLATE NOCASE IN (SELECT value FROM json_each(?))"
    sql = ("SELECT 'animadex:' || slug AS id,slug,name,trigger FROM artists WHERE "
           + " OR ".join(column + clause for column in columns))
    params = [raw] * 3
    if not remote_only:
        sql += " UNION ALL SELECT id,'',name,name FROM custom_artists WHERE normalized_name IN (SELECT value FROM json_each(?))"
        params.append(raw)
    matches = defaultdict(set)
    for row in db.execute(sql, params):
        for key in (row["trigger"], row["name"], row["slug"], row["slug"].replace("_", " ")):
            matches[artist_key(key)].add(row["id"])
    return {key: next(iter(matches[key])) for key in keys if len(matches[key]) == 1}


def by_id(db, ids):
    if not ids:
        return {}
    return {row["id"]: dict(row) for row in db.execute(
        "SELECT * FROM artist_catalog WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(list(ids)),))}


def bind_favorites(db, items):
    aliases = resolve_names(db, [x.get("name") for x in items if not x.get("artistId")])
    bound = {}
    for item in items:
        key = item.get("artistId") or aliases.get(artist_key(item.get("name")))
        if key and item.get("groupIds"):
            bound[key] = item
    return bound


def custom_groups(db):
    groups = [dict(row) for row in db.execute("SELECT * FROM artist_groups ORDER BY name COLLATE NOCASE,id")]
    if not groups:
        return []
    counts = dict(db.execute("""SELECT group_id,COUNT(*) FROM artist_members
                                JOIN artist_catalog ON artist_id=id GROUP BY group_id"""))
    for group in groups:
        group["directCount"] = counts.get(group["id"], 0)
        group["totalCount"] = sum(counts.get(key, 0) for key in _descendant_ids(groups, group["id"]))
    return groups


def group_name(name):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise ValueError("分组名称需要 1–100 个字符")
    return name.strip()


def change_group(db, group_id, fields, *, delete=False):
    groups = custom_groups(db)
    existing = next((g for g in groups if g["id"] == group_id), None)
    if group_id and not existing:
        raise KeyError(group_id)
    if delete:
        # Keep the artists. Children retain their own memberships.
        siblings = {artist_key(g["name"]) for g in groups
                    if g["parentId"] == existing["parentId"] and g["id"] != group_id}
        for child in groups:
            if child["parentId"] == group_id and artist_key(child["name"]) in siblings:
                raise ValueError(f"删除后子分组“{child['name']}”会与上级目录中的分组重名，请先改名或移动")
        db.execute("UPDATE artist_groups SET parentId=? WHERE parentId=?", (existing["parentId"], group_id))
        db.execute("DELETE FROM artist_groups WHERE id=?", (group_id,))
        return {"deleted": True, "customGroups": custom_groups(db)}
    name = group_name(fields.get("name"))
    parent = fields.get("parentId", (existing or {}).get("parentId")) or None
    if parent and (parent not in [g["id"] for g in groups] or (existing and parent in _descendant_ids(groups, group_id))):
        raise ValueError("自定义分组的上级无效")
    if any(g["id"] != group_id and g["parentId"] == parent and artist_key(g["name"]) == artist_key(name) for g in groups):
        raise ValueError("同级已有同名自定义分组")
    if not existing:
        group_id = "ag_" + uuid.uuid4().hex
    db.execute("""INSERT INTO artist_groups VALUES (?,?,?) ON CONFLICT(id) DO UPDATE
                  SET name=excluded.name,parentId=excluded.parentId""", (group_id, name, parent))
    result = custom_groups(db)
    return {"group": next(g for g in result if g["id"] == group_id), "customGroups": result}


def move_members(db, ids, group_id):
    ids = validated_strings(ids, "画师标识")
    if not ids or len(by_id(db, ids)) != len(ids):
        raise ValueError("待移动的画师已变化，请重新选择")
    if group_id:
        if not isinstance(group_id, str) or not db.execute("SELECT 1 FROM artist_groups WHERE id=?", (group_id,)).fetchone():
            raise ValueError("自定义分组不存在")
        db.executemany("INSERT OR REPLACE INTO artist_members VALUES (?,?)", ((key, group_id) for key in ids))
    else:
        db.executemany("DELETE FROM artist_members WHERE artist_id=?", ((key,) for key in ids))
    return {"customGroups": custom_groups(db), "updatedCount": len(ids)}


def validate_custom(fields):
    name = fields.get("name")
    nickname = fields.get("nickname", "")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200 or any(c in name for c in ",，､\n\r"):
        raise ValueError("画师名称需要 1–200 个字符且不能包含逗号或换行")
    if not isinstance(nickname, str) or len(nickname.strip()) > 300:
        raise ValueError("画师昵称不能超过 300 个字符")
    return name.strip(), nickname.strip()


def save_custom(db, fields, *, item_id=None, upsert=False, known_local=False, create_id=None):
    current = None
    if item_id:
        current = db.execute("SELECT * FROM custom_artists WHERE id=?", (item_id,)).fetchone()
        if not current:
            raise KeyError(item_id)
    name, _ = validate_custom({**dict(current or {}), **fields})
    key = artist_key(name)
    same = db.execute("SELECT * FROM custom_artists WHERE normalized_name=?", (key,)).fetchone()
    if same and (item_id and item_id != same["id"] or not item_id and not upsert):
        raise ValueError("画师名称已由另一条本地记录使用")
    if not current and same:
        current = same
    if not known_local and (not current or key != current["normalized_name"]) and resolve_names(db, [name], remote_only=True):
        raise ValueError(f"画师“{name}”已存在于 AnimaDex 目录")
    previous = dict(current or {})
    name, nickname = validate_custom({**previous, **fields})
    preview = fields.get("preview_path", previous.get("preview_path", ""))
    if not isinstance(preview, str) or len(preview) > 2048:
        raise ValueError("画师预览路径无效")
    now = datetime.now(timezone.utc).isoformat()
    item_id = previous.get("id") or create_id or "custom:artist:" + uuid.uuid4().hex
    db.execute("""INSERT INTO custom_artists VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET normalized_name=excluded.normalized_name,name=excluded.name,
        nickname=excluded.nickname,preview_path=excluded.preview_path,updated_at=excluded.updated_at""",
               (item_id, key, name, nickname, preview, previous.get("created_at", now), now))
    if "customGroupId" in fields:
        group_id = fields["customGroupId"]
        if not isinstance(group_id, str) or group_id and not db.execute(
                "SELECT 1 FROM artist_groups WHERE id=?", (group_id,)).fetchone():
            raise ValueError("自定义分组不存在")
        if group_id:
            db.execute("INSERT OR REPLACE INTO artist_members VALUES (?,?)", (item_id, group_id))
        else:
            db.execute("DELETE FROM artist_members WHERE artist_id=?", (item_id,))
    return db.execute("SELECT * FROM custom_artists WHERE id=?", (item_id,)).fetchone()


def facet_counts(db):
    categories = dict(db.execute("SELECT category,count(*) FROM artist_categories GROUP BY category"))
    categories["__uncategorized__"] = db.execute("SELECT count(*) FROM artists WHERE categories_json='[]'").fetchone()[0]

    def counts(ranges):
        expressions = ",".join(f"sum({expr})" for _, expr in ranges.values())
        result = db.execute(f"SELECT {expressions} FROM artists").fetchone()
        return [{"value": k, "label": meta[0], "count": n or 0} for (k, meta), n in zip(ranges.items(), result)]

    return {"categories": [{"value": k, "label": CATEGORY_LABELS.get(k, k), "count": n} for k, n in categories.items()],
            "score": counts(SCORES), "count": counts(COUNTS)}


def paged_details(db, owner, ids):
    if not ids:
        return {}
    remote = [key[len("animadex:"):] for key in ids if key.startswith("animadex:")]
    details = {}
    if remote:
        prefix = owner._prefixes(db).get("artist_thumb")
        rows = db.execute("""SELECT a.*,m.fav_count AS cached_fav_count,m.rating_json AS cached_rating
            FROM artists a LEFT JOIN artist_metrics m ON m.slug=a.slug
            WHERE a.slug IN (SELECT value FROM json_each(?))""", (json.dumps(remote),))
        for row in rows:
            item = owner._artist_item(row)
            if prefix and row["thumb_name"]:
                path = f"/api/animadex/thumb/artist/{quote(row['slug'], safe='')}?v={row['image_version']}"
                item["preview"] = item["preview_url"] = path
            item["category_labels"] = [CATEGORY_LABELS.get(c, c) for c in item["categories"]]
            details[item["id"]] = item
    if len(remote) < len(ids):
        for row in db.execute("SELECT * FROM custom_artists WHERE id IN (SELECT value FROM json_each(?))",
                              (json.dumps(ids),)):
            details[row["id"]] = owner._custom_item(row)
    return details


def query_artists(owner, *, query="", categories=(), score_bucket="", count_bucket="", sort="count",
                  page=1, limit=36, selected_names=(), selected_only=False, favorite_keys=(), favorites_only=False,
                  ids_only=False, all_results=False, names_only=False, ids=None, local_only=False, custom_group="",
                  collection="", favorites=None):
    categories = validated_strings(categories, "分类")
    selected_names = validated_strings(selected_names, "固定画师")
    if score_bucket and score_bucket not in SCORES:
        raise ValueError("评分筛选值无效")
    if count_bucket and count_bucket not in COUNTS:
        raise ValueError("作品数量筛选值无效")
    if sort not in SORTS:
        raise ValueError("画师排序方式无效")
    page, limit = max(1, int(page or 1)), min(100, max(1, int(limit or 36)))
    groups = (favorites or {}).get("groups", [])
    with owner._connect() as db:
        db.execute("BEGIN")
        favorites_by_id = bind_favorites(db, (favorites or {}).get("items", []))
        if favorite_keys:
            keys = resolve_names(db, favorite_keys)
            for value in favorite_keys:
                favorites_by_id[keys.get(artist_key(value), value)] = {}
        favorite_ids = set(favorites_by_id)
        matching_favorites = favorite_ids
        if collection:
            descendants = _descendant_ids(groups, collection)
            matching_favorites = {k for k, v in favorites_by_id.items() if descendants.intersection(v["groupIds"])}
        custom = custom_groups(db)
        filters, params = [], []

        def restrict(values, column="id"):
            filters.append(f"{column} IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(list(values)))

        if ids is not None:
            restrict(validated_strings(ids, "画师标识"))
        if favorites_only or collection:
            restrict(matching_favorites)
        if custom_group:
            filters.append("id IN (SELECT artist_id FROM artist_members WHERE group_id IN (SELECT value FROM json_each(?)))")
            params.append(json.dumps(list(_descendant_ids(custom, custom_group))))
        if local_only:
            filters.append("local=1")
        if categories:
            clauses = []
            if "__uncategorized__" in categories:
                clauses.append("local=0 AND slug NOT IN (SELECT slug FROM artist_categories)")
                categories.remove("__uncategorized__")
            if categories:
                clauses.append("slug IN (SELECT slug FROM artist_categories WHERE category IN (SELECT value FROM json_each(?)))")
                params.append(json.dumps(categories))
            filters.append("(" + " OR ".join(clauses) + ")")
        if score_bucket:
            filters.append(SCORES[score_bucket][1])
        if count_bucket:
            filters.append(COUNTS[count_bucket][1])
        query = str(query or "").strip().lower()
        unicode_selected = any(not name.isascii() for name in selected_names)
        if unicode_selected or not query.isascii():
            db.create_function("artist_lower", 1, str.lower, deterministic=True)
        if query:
            alias_ids = [key for key, item in favorites_by_id.items() if query in str(item.get("nickname") or "").lower()]
            lower = "lower" if query.isascii() else "artist_lower"
            filters.append(f"""(instr({lower}(name),?) OR instr({lower}(trigger),?) OR instr({lower}(slug),?)
                                OR instr({lower}(nickname),?) OR id IN (SELECT value FROM json_each(?)))""")
            params.extend([query, query, query, query, json.dumps(alias_ids)])
        selected = set()
        if selected_names:
            trigger = "artist_lower(trigger)" if unicode_selected else "trigger COLLATE NOCASE"
            selected = {r[0] for r in db.execute(f"""SELECT id FROM artist_catalog
                WHERE {trigger} IN (SELECT value FROM json_each(?))""",
                (json.dumps([name.lower() for name in selected_names]),))}
        if selected_only:
            restrict(selected)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        base = " FROM artist_catalog" + where
        total = db.execute("SELECT count(*)" + base, params).fetchone()[0]
        pages = max(1, (total + limit - 1) // limit)
        page = min(page, pages)
        extra, sort_params = "", []
        if sort == "favorite-first":
            extra = ",id IN (SELECT value FROM json_each(?)) AS favorite"
            sort_params.append(json.dumps(list(favorite_ids)))
        sql = "SELECT id,name,trigger" + extra + base + " ORDER BY " + SORTS[sort] + ",id"
        args = [*sort_params, *params]
        if not all_results:
            sql += " LIMIT ? OFFSET ?"
            args.extend([limit, (page - 1) * limit])
        rows = db.execute(sql, args)
        if names_only:
            return {"items": [{"id": r["id"], "name": r["name"], "trigger": r["trigger"]} for r in rows], "total": total}
        visible = [r["id"] for r in rows]
        matched = 0
        if selected:
            sql = "SELECT count(*)" + base + (" AND " if where else " WHERE ") + "id IN (SELECT value FROM json_each(?))"
            matched = db.execute(sql, [*params, json.dumps(list(selected))]).fetchone()[0]
        local = db.execute("SELECT count(*) FROM custom_artists").fetchone()[0]
        pool_total = local + db.execute("SELECT count(*) FROM artists").fetchone()[0]
        stats = {"total": total, "pool_total": pool_total, "selected_total": len(selected), "matched_selected_total": matched}
        if ids_only:
            return {"ids": visible, **stats}
        memberships = dict(db.execute("SELECT * FROM artist_members WHERE artist_id IN (SELECT value FROM json_each(?))",
                                      (json.dumps(visible),)))
        details = paged_details(db, owner, visible)
        items = []
        for key in visible:
            item = details[key]
            favorite = favorites_by_id.get(key, {})
            item.update(favorite=key in favorite_ids, groupIds=favorite.get("groupIds", []),
                        customGroupId=memberships.get(key, ""),
                        nickname=item.get("nickname") or favorite.get("nickname", ""))
            items.append(item)
        return {**stats, "items": items, "page": page, "limit": limit, "pages": pages,
                "favorite_total": len(favorite_ids), "local_total": local, "groups": groups,
                "customGroups": custom, "facets": facet_counts(db), "special_triggers": owner.special_triggers(db)}
