"""Krea motif templates, bundled collections and user library."""
from __future__ import annotations

import asyncio
import copy
import csv
import io
import json
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .async_utils import serialized_mutation
from .http_security import strict_json_loads
from .persistence import StorageProtection, backup_for_migration
from .pool_entries import MAX_GROUPS, MAX_IMPORT_BYTES, MAX_IMPORT_ROWS, MAX_PROMPTS, normalize_group_names, normalize_prompt_entry
from .workflow import WorkflowError


COMPOSITION_FIELDS = ("composition_text", "composition_version", "people_min", "people_max", "aspects", "required_zones")
ITEM_FIELDS = {"title", "text", "weight", "favorite", "group_ids", "author", "adapted", *COMPOSITION_FIELDS}
IMPORT_FIELDS = ("title", "text", "weight", "groups", "favorite", "author", "adapted", *COMPOSITION_FIELDS)
DEFAULTS_DIR = Path(__file__).with_name("krea_defaults")
DEFAULT_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
STORE_VERSION = 4
RETIRED_DEFAULTS = {"cisnow_chalk_ceramic_archive", "cisnow_chalk_pearl_stage", "cisnow_chalk_glass_score"}
PREVIOUS_TITLES = {
    "cisnow_dawn_1abe52e57e27": "豆包与展墙上的影子",
    "cisnow_dawn_88e951eff604": "豆包与闭馆后的穹顶星图",
}


def _check_fields(value: Any, allowed: set[str]) -> None:
    if not isinstance(value, dict):
        raise WorkflowError("母题记录必须是对象")
    if extra := set(value) - allowed:
        raise WorkflowError("未知字段：" + "、".join(sorted(extra)))


def _group_name(value: Any) -> str:
    try:
        name = normalize_group_names([value])[0]
        name.encode("utf-8")
        return name
    except ValueError as error:
        raise WorkflowError(str(error)) from error


def _validate_tree(groups: list[dict]) -> None:
    by_id = {g["id"]: g for g in groups}
    siblings = set()
    for group in groups:
        parent = group["parentId"]
        if parent is not None and (not isinstance(parent, str) or parent not in by_id):
            raise WorkflowError("父文件夹不存在")
        sibling = (parent, group["name"].casefold())
        if sibling in siblings:
            raise WorkflowError("同级文件夹不能重名")
        siblings.add(sibling)
    for group in groups:
        visited = {group["id"]}
        parent = group["parentId"]
        while parent is not None:
            if parent in visited:
                raise WorkflowError("不能将文件夹移到自身或其子文件夹下")
            visited.add(parent)
            parent = by_id[parent]["parentId"]


def _default_group_id(path: list[str]) -> str:
    parts = [name.casefold() for name in path]
    # Root IDs survive the transition from the original flat library.
    key = ("krea-default-group:" + parts[0] if len(parts) == 1
           else "krea-default-path:" + json.dumps(parts, ensure_ascii=False))
    return f"motif_group_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex}"


class _DefaultFolders:
    def __init__(self, groups: list[dict]):
        self.groups = groups
        self.by_id = {g["id"]: g for g in groups}
        self.by_name = {(g["parentId"], g["name"].casefold()): g["id"] for g in groups}

    def existing_root(self, name: str) -> str | None:
        key = _default_group_id([name])
        return key if key in self.by_id else self.by_name.get((None, name.casefold()))

    def assign(self, path: list[str]) -> str:
        parent = None
        for depth, name in enumerate(path, 1):
            key = _default_group_id(path[:depth])
            if key not in self.by_id:
                sibling = (parent, name.casefold())
                key = self.by_name.get(sibling, key)
                if key not in self.by_id:
                    group = {"id": key, "name": name, "parentId": parent}
                    self.groups.append(group)
                    self.by_name[sibling] = key
                    self.by_id[key] = group
            parent = key
        return key

    def migrate_assignments(self, assigned: list[str], paths: list[list[str]]) -> list[str]:
        updated = list(assigned)
        for path in paths:
            if len(path) != 2:
                continue
            series, theme = path
            root, old = self.existing_root(series), self.existing_root(theme)
            if root not in assigned or old not in assigned or self.by_id[old]["name"] != theme:
                continue
            # Only replace the original default association. Keep manually added or renamed folders.
            default_theme = old == _default_group_id([theme])
            if default_theme and old in updated:
                updated.remove(old)
            if root == _default_group_id([series]) and root in updated:
                updated.remove(root)
            updated.append(self.assign(path))
        return list(dict.fromkeys(updated))


def _composition_fields(raw: dict, text: str, *, old_store: bool) -> dict[str, Any]:
    from .krea_cast import SLOT, ZONES, validate_template

    legacy = "composition_text" not in raw and SLOT.search(text) is not None
    body = raw.get("composition_text", text if legacy else "")
    if not isinstance(body, str):
        raise WorkflowError("组合正文必须是文本，留空表示仅独立使用")
    body = body.strip()
    if body:
        try:
            body.encode("utf-8")
            validate_template(body)
        except ValueError as error:
            raise WorkflowError(f"组合正文：{error}") from error
    # An unadapted v1–v3 record remains recognizable if a failed migration is retried after an edit.
    missing_old_body = old_store and "composition_text" not in raw
    version = raw.get("composition_version", 1 if legacy or missing_old_body else 2)
    if type(version) is not int or version not in (1, 2):
        raise WorkflowError("组合正文版本必须为 1 或 2")
    low, high = raw.get("people_min"), raw.get("people_max")
    if any(v is not None and (type(v) is not int or v < 1) for v in (low, high)):
        raise WorkflowError("适用人数必须是正整数，留空表示不限")
    if low is not None and high is not None and low > high:
        raise WorkflowError("最少人数不能超过最多人数")
    result = {"composition_text": body, "composition_version": version, "people_min": low, "people_max": high}
    for key, allowed, label in (("aspects", {"horizontal", "vertical", "square"}, "适用画幅"),
                                ("required_zones", ZONES, "所需服装部位")):
        values = raw.get(key, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or v not in allowed for v in values):
            raise WorkflowError(f"{label}应为以下值组成的数组：{'、'.join(sorted(allowed))}")
        result[key] = list(dict.fromkeys(values))
    return result


def _item_fields(raw: Any, valid_groups: set[str], *, old_store: bool = False) -> dict[str, Any]:
    from .krea_cast import validate_template

    _check_fields(raw, ITEM_FIELDS)
    try:
        entry = normalize_prompt_entry({"title": raw.get("title"), "text": raw.get("text")}, require_title=True)
        entry["title"].encode("utf-8")
        entry["prompt"].encode("utf-8")
        validate_template(entry["prompt"])
    except ValueError as error:
        raise WorkflowError(str(error)) from error
    weight = raw.get("weight", 1)
    if type(weight) is not int or not 1 <= weight <= 100:
        raise WorkflowError("母题权重必须为 1–100 之间的整数")
    favorite = raw.get("favorite", False)
    if type(favorite) is not bool:
        raise WorkflowError("母题收藏状态必须是布尔值")
    author = raw.get("author", "")
    if not isinstance(author, str) or len(author.strip()) > 100 or any(not c.isprintable() for c in author.strip()):
        raise WorkflowError("母题作者名最多 100 个字符，且须为单行文本")
    adapted = raw.get("adapted", False)
    if type(adapted) is not bool:
        raise WorkflowError("母题改编标记必须是布尔值")
    groups = raw.get("group_ids", [])
    if not isinstance(groups, list) or len(groups) > MAX_GROUPS or any(
        not isinstance(key, str) or key not in valid_groups for key in groups
    ):
        raise WorkflowError("group_ids 必须是当前库中有效的分组 ID 数组")
    return {"title": entry["title"], "text": entry["prompt"], "weight": weight,
            "favorite": favorite, "group_ids": list(dict.fromkeys(groups)), "author": author.strip(), "adapted": adapted,
            **_composition_fields(raw, entry["prompt"], old_store=old_store)}


def _import_rows(file_format: str, content: Any) -> list[tuple[int, Any]]:
    if not isinstance(content, str) or not content.strip():
        raise WorkflowError("导入内容不能为空")
    if len(content.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise WorkflowError("导入文件不能超过 5 MiB")
    content = content.removeprefix("\ufeff")
    if file_format == "json":
        try:
            raw = strict_json_loads(content)
        except ValueError as error:
            raise WorkflowError(f"JSON 文件格式有误：{error}") from error
        if isinstance(raw, dict) and set(raw) == {"items"}:
            raw = raw["items"]
        if not isinstance(raw, list):
            raise WorkflowError("JSON 应为母题数组或包含 items 数组的对象")
        if len(raw) > MAX_IMPORT_ROWS:
            raise WorkflowError(f"每次最多导入 {MAX_IMPORT_ROWS} 条母题")
        return list(enumerate(raw, 1))
    if file_format != "csv":
        raise WorkflowError("导入格式必须为 json 或 csv")
    reader = csv.DictReader(io.StringIO(content, newline=""), strict=True)
    headers = reader.fieldnames or []
    if len(set(headers)) != len(headers) or not {"title", "text"}.issubset(headers) or set(headers) - set(IMPORT_FIELDS):
        raise WorkflowError("CSV 表头需要 title 和 text；可用字段：" + "、".join(IMPORT_FIELDS))
    rows = []
    try:
        for row in reader:
            if len(rows) >= MAX_IMPORT_ROWS:
                raise WorkflowError(f"每次最多导入 {MAX_IMPORT_ROWS} 条母题")
            # DictReader.line_num is the last physical line of a quoted multi-line record.
            rows.append((reader.line_num, row))
    except csv.Error as error:
        raise WorkflowError(f"CSV 第 {reader.reader.line_num} 行格式错误：{error}") from error
    return rows


def _import_entry(raw: Any, file_format: str, previous: dict | None = None) -> dict[str, Any]:
    if isinstance(raw, dict) and None in raw:
        raise WorkflowError("CSV 此行列数多于表头，含逗号或换行的正文请使用双引号")
    _check_fields(raw, set(IMPORT_FIELDS))
    fields = dict(raw)
    groups = fields.pop("groups", [])
    if file_format == "csv":
        for name in ("weight", "favorite", "author", "adapted"):
            if fields.get(name) in (None, ""):
                fields.pop(name, None)
        if "weight" in fields:
            value = fields["weight"].strip()
            if not value.isascii() or not value.isdecimal() or len(value) > 3:
                raise WorkflowError("母题权重必须为 1–100 之间的整数")
            fields["weight"] = int(value)
        for name in ("favorite", "adapted"):
            if name not in fields:
                continue
            value = fields[name].strip().casefold()
            if value not in {"true", "false", "1", "0"}:
                raise WorkflowError(f"CSV 的 {name} 应为 true 或 false")
            fields[name] = value in {"true", "1"}
        if fields.get("composition_version") in (None, ""):
            fields.pop("composition_version", None)
        for name in ("people_min", "people_max", "composition_version"):
            if name not in fields:
                continue
            value = (fields[name] or "").strip()
            if value and (not value.isascii() or not value.isdecimal()):
                raise WorkflowError(f"CSV 的 {name} 应为整数")
            fields[name] = int(value) if value else None
        for name in ("aspects", "required_zones"):
            if name in fields:
                fields[name] = [v.strip() for v in (fields[name] or "").split("|") if v.strip()]
    elif not isinstance(groups, list):
        raise WorkflowError("JSON 的 groups 必须是分组名称数组")
    if previous:
        for name in ("author", "adapted", *COMPOSITION_FIELDS):
            if name in raw:
                continue
            if name == "composition_version" and "composition_text" in raw and fields["composition_text"] != previous["composition_text"]:
                continue
            fields[name] = previous[name]
    names = [_group_name(name) for name in normalize_group_names(groups)]
    fields = _item_fields(fields, set())
    fields.pop("group_ids")
    return {**fields, "groups": names}


class MotifImportError(WorkflowError):
    def __init__(self, preview: dict[str, Any]):
        self.preview = preview
        super().__init__(preview["errors"][0]["message"])


def _read_defaults(directory: Path) -> dict[str, dict[str, Any]]:
    manifest = strict_json_loads((directory / "motifs.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] not in (1, 2, 3):
        raise WorkflowError("内置母题包版本无效")
    rows = manifest.get("items")
    if not isinstance(rows, list) or len(rows) > MAX_PROMPTS:
        raise WorkflowError("内置母题包条目无效")
    entries = {}
    texts = set()
    covers = (directory / "covers").resolve()
    for row in rows:
        folder_field = "groups" if manifest["version"] == 1 else "group_paths"
        _check_fields(row, {"id", "title", "text", "author", "adapted", folder_field, "sources", "source_note", "cover",
                            *COMPOSITION_FIELDS})
        key = row.get("id")
        if not isinstance(key, str) or not DEFAULT_ID.fullmatch(key) or key in entries:
            raise WorkflowError("内置母题 ID 无效或重复")
        if key in RETIRED_DEFAULTS:
            continue
        fields = _import_entry({k: v for k, v in row.items() if k in IMPORT_FIELDS}, "json")
        if manifest["version"] == 3 and (not row.get("composition_text") or not fields["composition_text"]):
            raise WorkflowError(f"内置母题 {key} 缺少组合正文")
        paths = [[name] for name in fields.pop("groups")] if manifest["version"] == 1 else row.get("group_paths")
        if not isinstance(paths, list) or not paths or len(paths) > MAX_GROUPS or any(
            not isinstance(p, list) or not 1 <= len(p) <= MAX_GROUPS for p in paths
        ):
            raise WorkflowError(f"内置母题 {key} 的文件夹路径无效")
        fields["group_paths"] = [[_group_name(name) for name in path] for path in paths]
        text_key = fields["text"].casefold()
        if not fields["author"] or text_key in texts:
            raise WorkflowError(f"内置母题 {key} 缺少作者或正文重复")
        texts.add(text_key)
        sources = row.get("sources")
        if not isinstance(sources, list) or not sources or any(
            not isinstance(name, str) or not name or len(name) > 255 or not name.isprintable()
            or any(char in name for char in '/\\:') or name in {".", ".."} for name in sources
        ):
            raise WorkflowError(f"内置母题 {key} 缺少有效的来源文件名")
        filename = f"{key}.webp"
        path = (covers / filename).resolve()
        if row.get("cover") != filename or path.parent != covers or not path.is_file():
            raise WorkflowError(f"内置母题 {key} 的封面缺失或无效")
        note = row.get("source_note", "")
        if not isinstance(note, str) or len(note) > 500 or any(not c.isprintable() for c in note):
            raise WorkflowError(f"内置母题 {key} 的来源说明无效")
        entries[key] = {**fields, "sources": sources, "source_note": note, "cover": path}
    return entries


class KreaMotifStore(StorageProtection):
    store_name = "krea_motifs"

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = asyncio.Lock()
        self.load_warnings: list[str] = []
        self._state: dict[str, Any] = {"version": STORE_VERSION, "items": [], "groups": [], "applied_defaults": []}
        self._defaults: dict[str, dict[str, Any]] = {}
        self._load()
        if not self.read_only_reason:
            try:
                self._defaults = _read_defaults(DEFAULTS_DIR)
                self._apply_defaults()
            except (OSError, ValueError) as error:
                self.load_warnings.append(f"内置母题未加入：{error}")

    def _load(self) -> None:
        try:
            raw = strict_json_loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or type(raw.get("version")) is not int:
                raise WorkflowError("缺少有效的母题库版本号")
            if raw["version"] not in (1, 2, 3, STORE_VERSION):
                self._protect_storage(f"无法读取母题库版本 {raw['version']}，请使用对应版本的工作台")
                return
            applied = raw.get("applied_defaults", []) if raw["version"] == 1 else raw.get("applied_defaults")
            if not isinstance(applied, list) or any(not isinstance(k, str) or not DEFAULT_ID.fullmatch(k) for k in applied):
                raise WorkflowError("母题库缺少有效的内置条目记录")
            groups, items = raw.get("groups"), raw.get("items")
            for records, maximum in ((groups, MAX_GROUPS), (items, MAX_PROMPTS)):
                if not isinstance(records, list) or len(records) > maximum:
                    raise WorkflowError("母题库记录数组无效")
                if any(not isinstance(r, dict) or not isinstance(r.get("id"), str) or not r["id"].strip() for r in records):
                    raise WorkflowError("母题或分组缺少有效 ID")
                if len({r["id"] for r in records}) != len(records):
                    raise WorkflowError("母题或分组 ID 重复")
            groups = [{"id": g["id"], "name": _group_name(g.get("name")), "parentId": g.get("parentId")} for g in groups]
            _validate_tree(groups)
            ids = {g["id"] for g in groups}
            items = [{"id": r["id"], **_item_fields({k: v for k, v in r.items() if k != "id"}, ids,
                                                    old_store=raw["version"] < 4)} for r in items]
            if len({r["text"].casefold() for r in items}) != len(items):
                raise WorkflowError("母题库正文重复")
            self._state = {"version": raw["version"], "items": items, "groups": groups, "applied_defaults": applied}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            self._recover_load_failure(error)

    def _apply_defaults(self) -> None:
        state = self._state
        applied = set(state["applied_defaults"])
        pending = [key for key in self._defaults if key not in applied]
        if not pending and state["version"] == STORE_VERSION and not (applied & RETIRED_DEFAULTS):
            return
        items = [item for item in state["items"] if item["id"] not in RETIRED_DEFAULTS]
        groups = list(state["groups"])
        folders = _DefaultFolders(groups)
        if state["version"] < 3:
            legacy_themes = {path[1] for row in self._defaults.values() for path in row["group_paths"] if len(path) == 2}
            legacy_folders = {(_default_group_id([name]), name) for name in legacy_themes}
            for index, item in enumerate(items):
                key = item["id"]
                if key not in applied or key not in self._defaults:
                    continue
                default = self._defaults[key]
                assigned = folders.migrate_assignments(item["group_ids"], default["group_paths"])
                title = default["title"] if item["title"] == PREVIOUS_TITLES.get(key) else item["title"]
                items[index] = {**item, "title": title, "group_ids": assigned}
            used = {g for item in items for g in item["group_ids"]} | {g["parentId"] for g in groups}
            # Empty old default scene folders can disappear. Renamed, moved or personally used folders survive.
            groups = [g for g in groups if g["id"] in used or g["parentId"] is not None
                      or (g["id"], g["name"]) not in legacy_folders]
            folders = _DefaultFolders(groups)
        if state["version"] < 4:
            for index, item in enumerate(items):
                if item["composition_version"] != 1 or item["composition_text"]:
                    continue
                default = self._defaults.get(item["id"])
                if item["id"] in applied and default and default["text"] == item["text"]:
                    items[index] = {**item, **{k: default[k] for k in COMPOSITION_FIELDS}}
                else:
                    items[index] = {**item, "composition_version": 2}
        texts = {r["text"].casefold() for r in items}
        ids = {r["id"] for r in items}
        for key in pending:
            row = self._defaults[key]
            if key in ids or row["text"].casefold() in texts:
                continue
            assigned = list(dict.fromkeys(folders.assign(path) for path in row["group_paths"]))
            items.append({"id": key, **{k: v for k, v in row.items() if k in ITEM_FIELDS}, "group_ids": assigned})
        if len(items) > MAX_PROMPTS or len(groups) > MAX_GROUPS:
            raise WorkflowError(f"加入后会超过 {MAX_PROMPTS} 条母题或 {MAX_GROUPS} 个分组，请整理母题库后重启")
        updated = {"version": STORE_VERSION, "items": items, "groups": groups,
                   "applied_defaults": [key for key in [*state["applied_defaults"], *pending] if key not in RETIRED_DEFAULTS]}
        # A fresh library can be served directly from the bundle until its first edit.
        if self.path.is_file():
            if state["version"] != STORE_VERSION:
                backup_for_migration(self.path, state["version"])
            self._write(updated)
        self._state = updated

    def _write(self, state: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix="krea-motifs-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    async def _save(self, **changed: Any) -> None:
        self.ensure_writable()
        state = {**self._state, **changed}
        # A failed v3 migration must be retried on restart after ordinary edits.
        # v1 has no authors/adaptation fields, so its first successful edit needs a v2 checkpoint.
        if self._state["version"] == 1:
            await asyncio.to_thread(backup_for_migration, self.path, self._state["version"])
            state["version"] = 2
        await asyncio.to_thread(self._write, state)
        self._state = state

    def resolve_records(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._state["items"])

    def cover_path(self, filename: str) -> Path | None:
        key = filename.removesuffix(".webp")
        entry = self._defaults.get(key) if filename == key + ".webp" else None
        return entry["cover"] if entry else None

    def _public_item(self, item: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(item)
        entry = self._defaults.get(item["id"])
        if entry:
            result.update(sources=list(entry["sources"]), cover_url=f"/api/krea-motifs/covers/{item['id']}.webp")
            if entry["source_note"]:
                result["source_note"] = entry["source_note"]
        return result

    def groups(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._state["groups"])

    def list(self, query: str = "") -> dict[str, Any]:
        query = query.strip().casefold()
        items = self._state["items"]
        if query:
            items = [r for r in items if any(query in r[k].casefold() for k in ("title", "text", "composition_text", "author"))]
        return {"items": [self._public_item(r) for r in items], "groups": self.groups(), "count": len(items)}

    @serialized_mutation
    async def save_item(self, fields: dict[str, Any], item_id: str | None = None) -> dict[str, Any]:
        return await self._save_item(fields, item_id)

    @serialized_mutation
    async def favorite_text(self, fields: dict[str, Any]) -> dict[str, Any]:
        _check_fields(fields, {"title", "text", "group_ids"})
        return await self._save_item({**fields, "favorite": True}, favorite_by_text=True)

    async def _save_item(
        self, fields: dict[str, Any], item_id: str | None = None, *, favorite_by_text: bool = False,
    ) -> dict[str, Any]:
        self.ensure_writable()
        _check_fields(fields, ITEM_FIELDS)
        items = self._state["items"]
        previous = {}
        if item_id is not None:
            previous = next((r for r in items if r["id"] == item_id), None)
            if previous is None:
                raise KeyError(item_id)
            previous = {k: v for k, v in previous.items() if k != "id"}
        merged = {**previous, **fields}
        if ("composition_text" in fields and "composition_version" not in fields and
                (not fields["composition_text"] or fields["composition_text"] != previous.get("composition_text"))):
            merged["composition_version"] = 2
        try:
            values = _item_fields(merged, {g["id"] for g in self._state["groups"]})
        except WorkflowError as error:
            title = merged.get("title")
            if isinstance(title, str) and title.strip():
                raise WorkflowError(f"母题「{title[:200]}」：{error}") from error
            raise
        text_key = values["text"].casefold()
        existing = next((r for r in items if r["id"] != item_id and r["text"].casefold() == text_key), None)
        if existing:
            if not favorite_by_text:
                raise WorkflowError("母题库中已有相同正文")
            if existing["favorite"]:
                return self._public_item(existing)
            item_id = existing["id"]
            item = {**existing, "favorite": True}
        else:
            if item_id is None and len(items) >= MAX_PROMPTS:
                raise WorkflowError(f"母题库最多支持 {MAX_PROMPTS} 条")
            item = {"id": item_id or f"motif_{uuid.uuid4().hex}", **values}
        updated = [item if r["id"] == item_id else r for r in items] if item_id else [*items, item]
        await self._save(items=updated)
        return self._public_item(item)

    @serialized_mutation
    async def delete_item(self, item_id: str) -> None:
        self.ensure_writable()
        items = self._state["items"]
        updated = [r for r in items if r["id"] != item_id]
        if len(updated) == len(items):
            raise KeyError(item_id)
        await self._save(items=updated)

    @serialized_mutation
    async def save_group(self, fields: dict[str, Any], group_id: str | None = None) -> dict[str, Any]:
        self.ensure_writable()
        _check_fields(fields, {"name", "parentId"})
        groups = self._state["groups"]
        previous = next((g for g in groups if g["id"] == group_id), None)
        if group_id is not None and previous is None:
            raise KeyError(group_id)
        if group_id is None and len(groups) >= MAX_GROUPS:
            raise WorkflowError(f"母题分组最多 {MAX_GROUPS} 个")
        group = {**(previous or {"id": f"motif_group_{uuid.uuid4().hex}", "parentId": None}), **fields}
        group["name"] = _group_name(group.get("name"))
        updated = [group if g["id"] == group_id else g for g in groups] if group_id else [*groups, group]
        _validate_tree(updated)
        await self._save(groups=updated)
        return dict(group)

    @serialized_mutation
    async def delete_group(self, group_id: str) -> list[str]:
        self.ensure_writable()
        groups = self._state["groups"]
        if not any(g["id"] == group_id for g in groups):
            raise KeyError(group_id)
        removed = {group_id}
        while children := {g["id"] for g in groups if g["parentId"] in removed} - removed:
            removed.update(children)
        updated = [g for g in groups if g["id"] not in removed]
        items = [{**r, "group_ids": [g for g in r["group_ids"] if g not in removed]} for r in self._state["items"]]
        await self._save(items=items, groups=updated)
        return sorted(removed)

    def preview_import(self, body: dict[str, Any]) -> dict[str, Any]:
        _check_fields(body, {"format", "mode", "content"})
        file_format, mode = body.get("format"), body.get("mode", "append")
        if mode not in ("append", "replace"):
            raise WorkflowError("导入模式必须为 append 或 replace")
        errors: list[dict[str, Any]] = []
        entries: list[dict[str, Any]] = []
        items = self._state["items"] if mode == "append" else []
        replaced = {r["text"].casefold(): r for r in self._state["items"]} if mode == "replace" else {}
        seen = {r["text"].casefold() for r in items}
        root_names = {g["name"].casefold() for g in self._state["groups"] if g["parentId"] is None}
        imported_names = set()
        total = duplicates = 0
        try:
            rows = _import_rows(file_format, body.get("content"))
            if not rows:
                raise WorkflowError("导入文件内没有母题")
            total = len(rows)
            for row, raw in rows:
                try:
                    raw_text = raw.get("text") if isinstance(raw, dict) else None
                    previous = replaced.get(raw_text.strip().casefold()) if isinstance(raw_text, str) else None
                    entry = _import_entry(raw, file_format, previous)
                except ValueError as error:
                    title = raw.get("title") if isinstance(raw, dict) else None
                    label = f"「{title[:200]}」" if isinstance(title, str) and title else ""
                    errors.append({"row": row, "message": f"第 {row} 行{label}：{error}"})
                    continue
                key = entry["text"].casefold()
                if key in seen:
                    duplicates += 1
                    continue
                seen.add(key)
                imported_names.update(name.casefold() for name in entry["groups"])
                entries.append(entry)
            if len(seen) > MAX_PROMPTS or len(self._state["groups"]) + len(imported_names - root_names) > MAX_GROUPS:
                raise WorkflowError(f"导入后最多 {MAX_PROMPTS} 条母题、{MAX_GROUPS} 个分组")
        except (ValueError, csv.Error) as error:
            errors.append({"row": 0, "message": str(error)})
        return {"valid": not errors, "errors": errors, "items": entries,
                "summary": {"total": total, "new": len(entries), "duplicates": duplicates}}

    @serialized_mutation
    async def import_items(self, body: dict[str, Any]) -> dict[str, Any]:
        self.ensure_writable()
        preview = self.preview_import(body)
        if not preview["valid"]:
            raise MotifImportError(preview)
        existing = self._state["items"]
        items = list(existing) if body.get("mode", "append") == "append" else []
        groups = list(self._state["groups"])
        group_ids = {g["name"].casefold(): g["id"] for g in groups if g["parentId"] is None}
        old_ids = {r["text"].casefold(): r["id"] for r in existing}
        imported = []
        for entry in preview["items"]:
            fields = dict(entry)
            assigned = []
            for name in fields.pop("groups"):
                key = name.casefold()
                if key not in group_ids:
                    group_ids[key] = f"motif_group_{uuid.uuid4().hex}"
                    groups.append({"id": group_ids[key], "name": name, "parentId": None})
                assigned.append(group_ids[key])
            item_id = old_ids.get(entry["text"].casefold()) or f"motif_{uuid.uuid4().hex}"
            items.append({"id": item_id, **fields, "group_ids": assigned})
            imported.append(item_id)
        await self._save(items=items, groups=groups)
        return {**self.list(), "imported_ids": imported}


def import_template(file_format: str) -> str:
    example = {"title": "雨后的花房", "text": "At dusk a gardener pauses in a glass greenhouse.\n"
               "Raindrops on the glass scatter the last light.",
               "composition_text": "{{cast}}\nThe glass greenhouse glows at dusk. Raindrops scatter the last light.",
               "composition_version": 2, "people_min": 1, "people_max": None, "aspects": ["horizontal", "vertical"],
               "required_zones": [], "weight": 1, "groups": ["日常"], "favorite": False, "author": "", "adapted": False}
    if file_format == "json":
        return json.dumps({"items": [example]}, ensure_ascii=False, indent=2) + "\n"
    if file_format != "csv":
        raise WorkflowError("模板格式必须为 json 或 csv")
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=IMPORT_FIELDS)
    writer.writeheader()
    row = {**example, "favorite": "false", "adapted": "false"}
    for field in ("groups", "aspects", "required_zones"):
        row[field] = "|".join(example[field])
    writer.writerow(row)
    return "\ufeff" + buffer.getvalue()
