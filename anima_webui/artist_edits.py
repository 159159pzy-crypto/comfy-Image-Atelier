"""Prepare a complete artist edit before publishing any favorites or catalog changes."""
from __future__ import annotations

import csv
import io
import uuid

from . import artist_catalog as artists
from .entry_identity import EntryConflict, digest
from .favorites import MAX_GROUPS, MAX_ITEMS, normalize_artist_name, normalize_section

MAX_CUSTOM_ARTISTS_IMPORT = 2000
COLUMNS = ("name", "nickname", "customGroup", "groups")
EXAMPLE = {"name": "sample artist", "nickname": "示例画师", "customGroup": "插画/水彩", "groups": ["常用", "收藏/水彩"]}


def prepare_legacy(db, legacy):
    """Resolve literal triggers before interpreting optional legacy prompt prefixes."""
    source = normalize_section(legacy)
    candidates = []
    for row in source["items"]:
        try:
            raw = normalize_artist_name(row.get("name"), literal=True)
            stripped = normalize_artist_name(raw) if raw != "@" else raw
            nickname = str(row.get("nickname") or "")[:300]
            artists.validate_custom({"name": stripped, "nickname": nickname})
        except ValueError:
            continue
        candidates.append((raw, stripped, nickname, row["groupIds"]))
    aliases = artists.resolve_names(db, [value for pair in candidates for value in pair[:2]])
    matched = artists.by_id(db, set(aliases.values()))
    source["items"] = []
    missing = {}
    for raw, stripped, nickname, groups in candidates:
        found = aliases.get(artists.artist_key(raw)) or aliases.get(artists.artist_key(stripped))
        target = matched.get(found)
        if not target:
            key = artists.artist_key(stripped)
            if key not in missing:
                missing[key] = dict(id="custom:artist:" + uuid.uuid4().hex, trigger=stripped, nickname=nickname, local=True)
            target = missing[key]
        source["items"].append(dict(artistId=target["id"], name=target["trigger"], groupIds=groups,
                                    nickname=nickname, isCustom=bool(target["local"])))
    return source, list(missing.values())


def template_csv():
    output = io.StringIO()
    writer = csv.DictWriter(output, COLUMNS)
    writer.writeheader()
    writer.writerow({**EXAMPLE, "groups": "|".join(EXAMPLE["groups"])})
    return "\ufeff" + output.getvalue()


def favorite_selection(db, current, body, *, single=False, one_group=False):
    ids = artists.validated_strings([body.get("artistId")] if single else body.get("ids"), "画师标识")
    targets = artists.by_id(db, ids)
    if not ids or len(targets) != len(ids):
        raise ValueError("选择的画师已变化，请刷新画师库")
    enabled = body.get("favorite", not one_group)
    if not isinstance(enabled, bool) or (one_group and "favorite" not in body):
        raise ValueError("favorite 必须是布尔值")
    groups = artists.validated_strings([body.get("groupId")] if one_group else body.get("groupIds", []), "收藏分组")
    if (not groups and not single) or not set(groups).issubset(g["id"] for g in current["groups"]):
        raise ValueError("请选择有效的收藏分组")
    bound = artists.bind_favorites(db, current["items"])
    created = updated = removed = 0
    drop = set()
    for item_id in ids:
        target = targets[item_id]
        existing = bound.get(item_id)
        old = (existing or {}).get("groupIds", [])
        if not enabled:
            if not existing:
                continue
            kept = [key for key in old if one_group and key not in groups]
            if kept == old:
                continue
            if kept:
                existing["groupIds"] = kept
                updated += 1
            else:
                drop.add(id(existing))
                removed += 1
            continue
        if single:
            memberships = (groups if "groupIds" in body else old) or ["default"]
        else:
            memberships = list(dict.fromkeys([*old, *groups]))
        nickname = (existing or {}).get("nickname", "") or target["nickname"]
        if single and "nickname" in body:
            nickname = body["nickname"]
            if not isinstance(nickname, str) or len(nickname) > 300:
                raise ValueError("画师昵称不能超过 300 个字符")
        record = dict(artistId=item_id, name=target["trigger"], groupIds=memberships,
                      nickname=nickname.strip(), isCustom=bool(target["local"]))
        if existing is None:
            created += 1
            current["items"].append(record)
        else:
            updated += any(existing.get(key) != value for key, value in record.items())
            existing.update(record)
    if drop:
        current["items"] = [item for item in current["items"] if id(item) not in drop]
    return dict(selectedCount=len(ids), createdCount=created, updatedCount=updated, removedCount=removed, groupIds=groups)


def source_rows(body):
    rows = body.get("rows")
    if rows is None and isinstance(body.get("csv"), str):
        try:
            reader = csv.DictReader(io.StringIO(body["csv"].lstrip("\ufeff"), newline=""), strict=True)
            keys = reader.fieldnames or []
            if "name" not in keys or len(keys) != len(set(keys)):
                raise ValueError("CSV 表头需要 name 列，且列名不能重复")
            rows = []
            for row in reader:
                rows.append(row)
                if len(rows) > MAX_CUSTOM_ARTISTS_IMPORT:
                    break
        except csv.Error as exc:
            raise ValueError("画师 CSV 格式无效") from exc
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CUSTOM_ARTISTS_IMPORT:
        raise ValueError("画师导入需要 1–2000 条 JSON/CSV 元数据")
    return rows


def group_path(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("分组路径不能为空")
    names = [artists.group_name(name) for name in value.split("/")]
    if len(names) > 16:
        raise ValueError("分组路径不能超过 16 层")
    return "/".join(names)


def ensure_path(groups, path, *, custom=False):
    parent = None
    for name in path.split("/"):
        found = [g for g in groups if g.get("parentId") == parent and artists.artist_key(g["name"]) == artists.artist_key(name)]
        if len(found) > 1:
            raise ValueError(f"分组“{path}”有多个同名项")
        if found:
            parent = found[0]["id"]
            continue
        if not custom and len(groups) >= MAX_GROUPS:
            raise ValueError(f"收藏分组总数不能超过 {MAX_GROUPS}")
        group_id = ("ag_" if custom else "g_") + uuid.uuid4().hex
        groups.append(dict(id=group_id, name=name, parentId=parent))
        parent = group_id
    return parent


def prepare_import(db, body, current):
    conflict = body.get("conflict", "skip")
    if conflict not in ("skip", "overwrite"):
        raise ValueError("同名画师处理方式无效")
    rows = source_rows(body)
    remote = artists.resolve_names(db, [row.get("name") for row in rows if isinstance(row, dict)], remote_only=True)
    local = {row["normalized_name"]: dict(row) for row in db.execute("SELECT * FROM custom_artists ORDER BY id")}
    custom = [dict(row) for row in db.execute("SELECT * FROM artist_groups ORDER BY id")]
    initial = len(custom)
    version = digest([rows, conflict, remote, local, custom, current])
    bound = artists.bind_favorites(db, current["items"])
    seen, review, changes = set(), [], []
    for index, raw in enumerate(rows, 1):
        item = dict(row=index, name="", nickname="", customGroup="", groups=[], action="error", message="")
        review.append(item)
        try:
            if not isinstance(raw, dict) or set(raw) - {*COLUMNS, "group"}:
                raise ValueError("请按模板填写画师名称、昵称、自定义分组和收藏分组")
            name, nickname = artists.validate_custom(raw)
            item.update(name=name, nickname=nickname)
            key = artists.artist_key(name)
            if key in seen:
                raise ValueError("与文件中的其他画师重名")
            seen.add(key)
            custom_path = raw.get("customGroup", "")
            if custom_path != "":
                item["customGroup"] = group_path(custom_path)
            groups = raw.get("groups", raw.get("group", []))
            if isinstance(groups, str):
                groups = groups.split("|") if groups.strip() else []
            if not isinstance(groups, list):
                raise ValueError("收藏分组需要数组或 | 分隔的分组路径")
            item["groups"] = list(dict.fromkeys(group_path(x) for x in groups))
            old = local.get(key)
            if not old and key in remote:
                item.update(action="skip", message="已收录在 AnimaDex 目录")
                continue
            if old and conflict == "skip":
                item.update(action="skip", message="本地已有同名画师")
                continue
            fields = {"name": name}
            if "nickname" in raw:
                fields["nickname"] = nickname
            elif old:
                item["nickname"] = old["nickname"]
            if item["customGroup"]:
                fields["customGroupId"] = ensure_path(custom, item["customGroup"], custom=True)
            memberships = [ensure_path(current["groups"], path) for path in item["groups"]]
            item_id = old["id"] if old else "custom:artist:" + uuid.uuid4().hex
            existing = bound.get(item_id)
            if existing or memberships:
                if not existing:
                    if len(current["items"]) >= MAX_ITEMS:
                        raise ValueError("收藏数量超过上限")
                    existing = {"groupIds": []}
                    current["items"].append(existing)
                existing.update(artistId=item_id, name=name, isCustom=True,
                                nickname=fields.get("nickname", existing.get("nickname", item["nickname"])),
                                groupIds=list(dict.fromkeys([*existing["groupIds"], *memberships])))
            item.update(action="update" if old else "create")
            changes.append((fields, item_id, bool(old)))
        except ValueError as exc:
            item["message"] = str(exc)
    summary = {"rows": review, "revision": version}
    for action in ("create", "update", "skip", "error"):
        summary[action + "Count"] = sum(row["action"] == action for row in review)
    return summary, custom[initial:], changes


def apply_import(db, directory, groups, changes):
    new_names = [fields["name"] for fields, _, existed in changes if not existed]
    if artists.resolve_names(db, new_names, remote_only=True):
        raise EntryConflict("目录已变化，请重新预览")
    db.executemany("INSERT INTO artist_groups VALUES (:id,:name,:parentId)", groups)
    return [directory._custom_item(artists.save_custom(db, fields, item_id=item_id if existed else None,
                                                       create_id=item_id, known_local=True))
            for fields, item_id, existed in changes]
