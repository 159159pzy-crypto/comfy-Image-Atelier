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
from functools import lru_cache, partial
from pathlib import Path
from typing import Any

from .async_utils import serialized_mutation
from .creative_pools import PoolDocuments
from .entry_identity import EntryConflict, digest
from .http_security import strict_json_loads
from .persistence import StorageProtection, StorageReadOnlyError, backup_for_migration
from .pool_entries import MAX_GROUPS, MAX_IMPORT_BYTES, MAX_IMPORT_ROWS, MAX_PROMPTS, normalize_group_names, normalize_prompt_entry
from .workflow import WorkflowError


COMPOSITION_FIELDS = ("composition_text", "composition_version", "people_min", "people_max", "aspects", "required_zones")
ITEM_FIELDS = {"title", "text", "weight", "favorite", "group_ids", "folder_ids", "author", "adapted", *COMPOSITION_FIELDS}
IMPORT_FIELDS = ("title", "text", "weight", "groups", "favorite", "author", "adapted", *COMPOSITION_FIELDS, "id")
UPDATE_FIELDS = ("title", "text", "author", "adapted", *COMPOSITION_FIELDS)
DEFAULTS_DIR = Path(__file__).with_name("krea_defaults")
_MAX_CACHED_MANIFEST_BYTES = 1024 * 1024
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
    if len(body) > 20000:
        raise WorkflowError("组合正文不能超过 20000 个字符")
    if not body.strip():
        body = ""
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


def _item_fields(raw: Any, valid_groups: set[str], *, valid_folders: set[str] | None = None,
                 old_store: bool = False, packaged_text: str | None = None) -> dict[str, Any]:
    from .krea_cast import validate_template

    _check_fields(raw, ITEM_FIELDS)
    try:
        entry = normalize_prompt_entry({"title": raw.get("title"), "text": raw.get("text")}, require_title=True)
        # Validation and duplicate matching may trim. The authored text itself is never trimmed.
        if len(raw["text"]) > 20000:
            raise ValueError("母题正文不能超过 20000 个字符")
        entry["prompt"] = raw["text"]
        entry["title"].encode("utf-8")
        entry["prompt"].encode("utf-8")
        # Only an exact match to the already validated package can reuse its text check.
        if entry["prompt"] != packaged_text:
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
    folders = raw.get("folder_ids", [])
    if not isinstance(folders, list) or len(folders) > MAX_GROUPS or any(
        not isinstance(key, str) or not valid_folders or key not in valid_folders for key in folders
    ):
        raise WorkflowError("folder_ids 必须是当前母题库中有效的个人收藏夹 ID 数组")
    if folders and not favorite:
        raise WorkflowError("请先收藏母题，再选择个人收藏夹")
    return {"title": entry["title"], "text": entry["prompt"], "weight": weight,
            "favorite": favorite, "group_ids": list(dict.fromkeys(groups)), "folder_ids": list(dict.fromkeys(folders)),
            "author": author.strip(), "adapted": adapted,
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
    if (len(set(headers)) != len(headers) or set(headers) - set(IMPORT_FIELDS)
            or "id" not in headers and not {"title", "text"}.issubset(headers)):
        raise WorkflowError("CSV 表头需要 title 和 text 或原条目 id；可用字段：" + "、".join(IMPORT_FIELDS))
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
    fields.pop("id", None)
    groups = fields.pop("groups", [])
    if file_format == "csv":
        # A missing trailing column isn't an instruction to clear that value.
        fields = {k: v for k, v in fields.items() if v is not None}
        for name in ("weight", "favorite", "adapted"):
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
        for name in UPDATE_FIELDS:
            if name in fields:
                continue
            if name == "composition_version" and fields["composition_text"] != previous["composition_text"]:
                continue
            fields[name] = previous[name]
    names = [_group_name(name) for name in normalize_group_names(groups)]
    fields = _item_fields(fields, set())
    fields.pop("group_ids")
    if previous:
        return {key: fields[key] for key in UPDATE_FIELDS}
    return {**fields, "groups": names}


class MotifImportError(WorkflowError):
    def __init__(self, preview: dict[str, Any]):
        self.preview = preview
        super().__init__(preview["errors"][0]["message"])


def _entry_revision(item: dict, revisions: dict) -> str:
    return digest([item, revisions.get(item["id"])])


class _ImportPlan:
    """A preview is rebuilt at commit time. No draft changes reach the live library."""

    def __init__(self, state: dict, source: dict):
        _check_fields(source, {"format", "mode", "content"})
        self.mode = source.get("mode", "append")
        if self.mode == "replace":
            raise WorkflowError("已停用母题整库替换。请选择追加或按条更新，原库未改动。")
        if self.mode not in ("append", "update"):
            raise WorkflowError("母题导入模式必须为 append 或 update")
        self.source = source
        self.revisions = state["revisions"]
        items, groups = state["items"], state["groups"]
        self.by_id = {r["id"]: r for r in items}
        self.by_text = {r["text"].strip().casefold(): r for r in items}
        self.roots = {g["name"].casefold(): g["id"] for g in groups if g["parentId"] is None}
        self.group_count = len(groups)
        self.group_targets: dict[str, str | None] = {}
        self.checked: dict[str, str] = {}
        self.claimed: dict[str, str | None] = {}
        self.additions: list[dict] = []
        self.changes: list[dict] = []
        self.skipped: list[dict] = []

    def _match(self, raw: Any) -> dict | None:
        if not isinstance(raw, dict):
            raise WorkflowError("母题记录必须是对象")
        if "id" in raw and not (self.source["format"] == "csv" and raw["id"] in (None, "")):
            if not isinstance(raw["id"], str) or raw["id"] not in self.by_id:
                raise WorkflowError("母题 ID 不存在或已删除，请核对原条目")
            return self.by_id[raw["id"]]
        # Legacy files have no ID. A title never identifies a record.
        value = raw.get("text")
        return self.by_text.get(value.strip().casefold()) if isinstance(value, str) else None

    def _row(self, number: int, raw: Any) -> None:
        previous = self._match(raw)
        entry = _import_entry(raw, self.source["format"], previous)
        key = entry["text"].strip().casefold()
        owner = previous["id"] if previous else None
        if key in self.by_text and self.by_text[key] is not previous:
            raise WorkflowError("正文与另一条本机母题重复")
        if key in self.claimed and self.claimed[key] != owner:
            raise WorkflowError("文件内不同母题不能采用相同正文")
        repeated = key in self.claimed
        self.claimed[key] = owner

        if previous:
            if owner in self.checked and self.mode == "update":
                raise WorkflowError("同一条母题在更新文件中重复出现")
            self.checked[owner] = _entry_revision(previous, self.revisions)
            if self.mode == "update":
                fields = [{"key": k, "before": previous[k], "after": v,
                           "action": "clear" if v in (None, "", []) else "change"}
                          for k, v in entry.items() if previous[k] != v]
                if fields:
                    self.changes.append({"row": number, "id": owner, "title": previous["title"],
                                         "entry_revision": self.checked[owner], "fields": fields})
                    return
        elif not repeated:
            for name in entry["groups"]:
                self.group_targets[name.casefold()] = self.roots.get(name.casefold())
            self.additions.append(entry)
            return
        self.skipped.append({"row": number, "id": owner, "title": entry["title"],
                             "reason": "已存在" if previous else "文件内正文重复"})

    def preview(self) -> dict:
        total = 0
        errors = []
        try:
            rows = _import_rows(self.source.get("format"), self.source.get("content"))
            if not rows:
                raise WorkflowError("导入文件内没有母题")
            total = len(rows)
            for number, raw in rows:
                try:
                    self._row(number, raw)
                except ValueError as error:
                    title = raw.get("title") if isinstance(raw, dict) else None
                    label = f"「{title[:200]}」" if isinstance(title, str) and title else ""
                    errors.append({"row": number, "message": f"第 {number} 行{label}：{error}"})
            new_groups = sum(target is None for target in self.group_targets.values())
            if len(self.by_id) + len(self.additions) > MAX_PROMPTS or self.group_count + new_groups > MAX_GROUPS:
                raise WorkflowError(f"导入后最多 {MAX_PROMPTS} 条母题、{MAX_GROUPS} 个分组")
        except (ValueError, csv.Error) as error:
            errors.append({"row": 0, "message": str(error)})
        result = {"valid": not errors, "errors": errors, "items": self.additions, "changes": self.changes,
                  "skipped": self.skipped, "summary": {"total": total, "new": len(self.additions),
                                                       "duplicates": len(self.skipped), "updates": len(self.changes)}}
        if not errors:
            result["preview_id"] = digest([self.source, self.checked, self.group_targets, result])
        return result


def _parse_default_manifest(content: bytes, max_prompts: int, max_groups: int,
                            retired: frozenset[str]) -> dict[str, dict[str, Any]]:
    manifest = strict_json_loads(content.decode("utf-8"))
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] not in (1, 2, 3):
        raise WorkflowError("内置母题包版本无效")
    rows = manifest.get("items")
    if not isinstance(rows, list) or len(rows) > max_prompts:
        raise WorkflowError("内置母题包条目无效")
    entries = {}
    texts = set()
    for row in rows:
        folder_field = "groups" if manifest["version"] == 1 else "group_paths"
        _check_fields(row, {"id", "title", "text", "author", "adapted", folder_field, "sources", "source_note", "cover",
                            *COMPOSITION_FIELDS})
        key = row.get("id")
        if not isinstance(key, str) or not DEFAULT_ID.fullmatch(key) or key in entries:
            raise WorkflowError("内置母题 ID 无效或重复")
        if key in retired:
            continue
        fields = _import_entry({k: v for k, v in row.items() if k in IMPORT_FIELDS}, "json")
        if manifest["version"] == 3 and (not row.get("composition_text") or not fields["composition_text"]):
            raise WorkflowError(f"内置母题 {key} 缺少组合正文")
        paths = [[name] for name in fields.pop("groups")] if manifest["version"] == 1 else row.get("group_paths")
        if not isinstance(paths, list) or not paths or len(paths) > max_groups or any(
            not isinstance(p, list) or not 1 <= len(p) <= max_groups for p in paths
        ):
            raise WorkflowError(f"内置母题 {key} 的文件夹路径无效")
        fields["group_paths"] = [[_group_name(name) for name in path] for path in paths]
        text_key = fields["text"].strip().casefold()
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
        if row.get("cover") != filename:
            raise WorkflowError(f"内置母题 {key} 的封面缺失或无效")
        note = row.get("source_note", "")
        if not isinstance(note, str) or len(note) > 500 or any(not c.isprintable() for c in note):
            raise WorkflowError(f"内置母题 {key} 的来源说明无效")
        entries[key] = {**fields, "sources": sources, "source_note": note, "cover": filename}
    return entries


# Conversion and live startup can read the same package in one process. Cache
# only its validated metadata, never paths, personal records or a failed parse.
_cached_default_manifest = lru_cache(maxsize=1)(_parse_default_manifest)


def _read_defaults(directory: Path) -> dict[str, dict[str, Any]]:
    content = (directory / "motifs.json").read_bytes()
    limits = MAX_PROMPTS, MAX_GROUPS, frozenset(RETIRED_DEFAULTS)
    if len(content) <= _MAX_CACHED_MANIFEST_BYTES:
        entries = copy.deepcopy(_cached_default_manifest(content, *limits))
    else:
        entries = _parse_default_manifest(content, *limits)
    covers = (directory / "covers").resolve()
    for key, entry in entries.items():
        path = (covers / entry["cover"]).resolve()
        if path.parent != covers or not path.is_file():
            raise WorkflowError(f"内置母题 {key} 的封面缺失或无效")
        entry["cover"] = path
    return entries


class KreaMotifStore(StorageProtection):
    store_name = "krea_motifs"

    def __init__(self, path: str | Path, *, documents: PoolDocuments | None = None):
        self.path = Path(path)
        self.documents = documents
        self.cover_lookup = None
        self._lock = asyncio.Lock()
        self.load_warnings: list[str] = []
        self._state: dict[str, Any] = {"version": STORE_VERSION, "items": [], "groups": [], "folders": [],
                                       "applied_defaults": [], "revisions": {}, "deleted": {}}
        self._defaults: dict[str, dict[str, Any]] = {}
        try:
            stored = documents.read(self.store_name) if documents else None
            try:
                defaults = _read_defaults(DEFAULTS_DIR)
            except (OSError, ValueError) as error:
                defaults = None
                self.load_warnings.append(f"内置母题未加入：{error}")
            self._load(stored, defaults or {})
            if self.read_only_reason:
                return
            if defaults is not None:
                self._defaults = defaults
                try:
                    self._apply_defaults()
                except (OSError, ValueError) as error:
                    self.load_warnings.append(f"内置母题未加入：{error}")
            if documents:
                encoded = self._encode(self._state)
                if encoded != stored:
                    documents.save_initial({self.store_name: encoded})
        except (OSError, ValueError, TypeError, StorageReadOnlyError) as error:
            self._protect_storage(f"无法载入本机母题库，已保留原资料 ({error})")

    @staticmethod
    def _encode(state: dict[str, Any]) -> str:
        return json.dumps({"schema": 1, "library": state}, ensure_ascii=False, allow_nan=False,
                          sort_keys=True, separators=(",", ":"))

    def _load(self, stored: str | None, defaults: dict[str, dict[str, Any]]) -> None:
        try:
            if stored is None:
                raw = strict_json_loads(self.path.read_text(encoding="utf-8"))
            else:
                document = strict_json_loads(stored)
                if not isinstance(document, dict) or type(document.get("schema")) is not int or document["schema"] != 1:
                    raise WorkflowError("本机母题文档版本无效")
                raw = document.get("library")
                if not isinstance(raw, dict) or not {"folders", "revisions", "deleted"}.issubset(raw):
                    raise WorkflowError("本机母题文档缺少个人资料")
            if not isinstance(raw, dict) or type(raw.get("version")) is not int:
                raise WorkflowError("缺少有效的母题库版本号")
            if raw["version"] not in (1, 2, 3, STORE_VERSION):
                self._protect_storage(f"无法读取母题库版本 {raw['version']}，请使用对应版本的工作台")
                return
            applied = raw.get("applied_defaults", []) if raw["version"] == 1 else raw.get("applied_defaults")
            if not isinstance(applied, list) or any(not isinstance(k, str) or not DEFAULT_ID.fullmatch(k) for k in applied):
                raise WorkflowError("母题库缺少有效的内置条目记录")
            groups, items, folders = raw.get("groups"), raw.get("items"), raw.get("folders", [])
            for records, maximum in ((groups, MAX_GROUPS), (items, MAX_PROMPTS), (folders, MAX_GROUPS)):
                if not isinstance(records, list) or len(records) > maximum:
                    raise WorkflowError("母题库记录数组无效")
                if any(not isinstance(r, dict) or not isinstance(r.get("id"), str) or not r["id"].strip() for r in records):
                    raise WorkflowError("母题或分组缺少有效 ID")
                if len({r["id"] for r in records}) != len(records):
                    raise WorkflowError("母题或分组 ID 重复")
            groups = [{"id": g["id"], "name": _group_name(g.get("name")), "parentId": g.get("parentId")} for g in groups]
            _validate_tree(groups)
            folders = [{"id": g["id"], "name": _group_name(g.get("name")), "parentId": g.get("parentId")} for g in folders]
            _validate_tree(folders)
            ids = {g["id"] for g in groups}
            folder_ids = {g["id"] for g in folders}
            if ids & folder_ids:
                raise WorkflowError("母题分组与收藏夹标识冲突")
            items = [{"id": r["id"], **_item_fields(
                {k: v for k, v in r.items() if k != "id"}, ids, valid_folders=folder_ids, old_store=raw["version"] < 4,
                packaged_text=defaults.get(r["id"], {}).get("text"),
            )} for r in items]
            if len({r["text"].strip().casefold() for r in items}) != len(items):
                raise WorkflowError("母题库正文重复")
            revisions, deleted = raw.get("revisions", {}), raw.get("deleted", {})
            active = {r["id"] for r in items}
            if (not isinstance(revisions, dict) or not isinstance(deleted, dict) or not revisions.keys() <= active
                    or deleted.keys() & active or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{32}", v)
                                                      for v in revisions.values())
                    or any(not k or not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v)
                           for k, v in deleted.items())):
                raise WorkflowError("母题修订或删除记录无效")
            self._state = {"version": raw["version"], "items": items, "groups": groups, "folders": folders,
                           "applied_defaults": applied, "revisions": revisions, "deleted": deleted}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            if self.documents:
                self._protect_storage(f"母题记录读取失败，原件未改动 ({error})")
            else:
                self._recover_load_failure(error)

    def _apply_defaults(self) -> None:
        state = self._state
        applied = set(state["applied_defaults"])
        # The archived file utility follows its historical retirement list. On
        # ingestion an ID alone cannot prove that the user kept the original.
        retired = RETIRED_DEFAULTS if self.documents is None else set()
        pending = [key for key in self._defaults if key not in applied and key not in state["deleted"]]
        if not pending and state["version"] == STORE_VERSION and not (applied & retired):
            return
        items = [item for item in state["items"] if item["id"] not in retired]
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
        texts = {r["text"].strip().casefold() for r in items}
        ids = {r["id"] for r in items}
        for key in pending:
            row = self._defaults[key]
            if key in ids or row["text"].strip().casefold() in texts:
                continue
            assigned = list(dict.fromkeys(folders.assign(path) for path in row["group_paths"]))
            items.append({"id": key, **{k: v for k, v in row.items() if k in ITEM_FIELDS}, "group_ids": assigned})
        if len(items) > MAX_PROMPTS or len(groups) > MAX_GROUPS:
            raise WorkflowError(f"加入后会超过 {MAX_PROMPTS} 条母题或 {MAX_GROUPS} 个分组，请整理母题库后重启")
        updated = {**state, "version": STORE_VERSION, "items": items, "groups": groups,
                   "revisions": {k: v for k, v in state["revisions"].items() if k not in retired},
                   "applied_defaults": [key for key in [*state["applied_defaults"], *pending] if key not in retired]}
        # Embedded legacy file tools retain their format. The WebUI never writes the source JSON.
        if not self.documents and self.path.is_file():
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

    async def _save(self, *, save=None, **changed: Any) -> None:
        self.ensure_writable()
        state = {**self._state, **changed}
        if save is None and state == self._state:
            return
        if "items" in changed:
            previous = {item["id"]: item for item in self._state["items"]}
            revisions, deleted = dict(state["revisions"]), dict(state["deleted"])
            for item in state["items"]:
                key = item["id"]
                if key in deleted:
                    raise EntryConflict("已删除的母题标识不能重新使用")
                if previous.pop(key, None) != item:
                    revisions[key] = uuid.uuid4().hex
            for key, item in previous.items():
                deleted[key] = self._revision(item)
                revisions.pop(key, None)
            state.update(revisions=revisions, deleted=deleted)
        if self.documents:
            encoded = await asyncio.to_thread(self._encode, state)
            write = save or self.documents.save
            await write({self.store_name: encoded})
            self._state = state
            return
        # A failed v3 migration must be retried on restart after ordinary edits.
        # v1 has no authors/adaptation fields, so its first successful edit needs a v2 checkpoint.
        if self._state["version"] == 1:
            await asyncio.to_thread(backup_for_migration, self.path, self._state["version"])
            state["version"] = 2
        await asyncio.to_thread(self._write, state)
        self._state = state

    def resolve_records(self) -> list[dict[str, Any]]:
        return [{**copy.deepcopy(item), "entry_revision": self._revision(item)} for item in self._state["items"]]

    def _revision(self, item: dict[str, Any]) -> str:
        return _entry_revision(item, self._state["revisions"])

    def get(self, item_id: str) -> dict[str, Any] | None:
        item = next((item for item in self._state["items"] if item["id"] == item_id), None)
        return self._public_item(item) if item else None

    def matches_revisions(self, expected: dict[str, str]) -> bool:
        return expected == {item["id"]: self._revision(item)
                            for item in self._state["items"] if item["id"] in expected}

    def _builtin(self, item_id: str) -> bool:
        # A packaged motif keeps its identity across edits and temporary loss
        # of the defaults manifest. Its current title and text are user-editable.
        return item_id in self._defaults or item_id in self._state["applied_defaults"]

    def cover_targets(self) -> list[dict[str, str]]:
        return [{"id": item["id"], "title": item["title"], "entry_revision": self._revision(item)}
                for item in self._state["items"] if not self._builtin(item["id"])]

    def cover_path(self, filename: str) -> Path | None:
        key = filename.removesuffix(".webp")
        entry = self._defaults.get(key) if filename == key + ".webp" else None
        return entry["cover"] if entry else None

    def _public_item(self, item: dict[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(item)
        result["entry_revision"] = self._revision(item)
        if self._builtin(item["id"]):
            result["builtin"] = True
        entry = self._defaults.get(item["id"])
        if entry:
            result.update(sources=list(entry["sources"]), cover_url=f"/api/krea-motifs/covers/{item['id']}.webp")
            if entry["source_note"]:
                result["source_note"] = entry["source_note"]
        if self.cover_lookup and (url := self.cover_lookup(item["id"])):
            result["cover_url"] = url
        return result

    def groups(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._state["groups"])

    def folders(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._state["folders"])

    def list(self, query: str = "") -> dict[str, Any]:
        query = query.strip().casefold()
        items = self._state["items"]
        if query:
            items = [r for r in items if any(query in r[k].casefold() for k in ("title", "text", "composition_text", "author"))]
        return {"items": [self._public_item(r) for r in items], "groups": self.groups(),
                "folders": self.folders(), "count": len(items)}

    @serialized_mutation
    async def save_item(self, fields: dict[str, Any], item_id: str | None = None, *, save_with_cover=None) -> dict[str, Any]:
        if save_with_cover is not None:
            if not self.documents or (item_id and self._builtin(item_id)):
                raise WorkflowError("仅允许为自建母题设置封面")
            if item_id and not fields.get("entry_revision"):
                raise EntryConflict()
        return await self._save_item(fields, item_id, save_with_cover=save_with_cover)

    @serialized_mutation
    async def favorite_text(self, fields: dict[str, Any]) -> dict[str, Any]:
        _check_fields(fields, {"title", "text", "group_ids", "folder_ids"})
        return await self._save_item({**fields, "favorite": True}, favorite_by_text=True)

    async def _save_item(
        self, fields: dict[str, Any], item_id: str | None = None, *, favorite_by_text: bool = False,
        save_with_cover=None,
    ) -> dict[str, Any]:
        self.ensure_writable()
        _check_fields(fields, ITEM_FIELDS | {"entry_revision"})
        fields = dict(fields)
        items = self._state["items"]
        previous = {}
        if item_id is not None:
            previous = next((r for r in items if r["id"] == item_id), None)
            if previous is None:
                raise KeyError(item_id)
            if "entry_revision" in fields and fields.pop("entry_revision") != self._revision(previous):
                raise EntryConflict()
            previous = {k: v for k, v in previous.items() if k != "id"}
        merged = {**previous, **fields}
        if fields.get("favorite") is False and "folder_ids" not in fields:
            merged["folder_ids"] = []
        if fields.get("folder_ids") and "favorite" not in fields:
            merged["favorite"] = True
        if ("composition_text" in fields and "composition_version" not in fields and
                (not fields["composition_text"] or fields["composition_text"] != previous.get("composition_text"))):
            merged["composition_version"] = 2
        try:
            values = _item_fields(merged, {g["id"] for g in self._state["groups"]},
                                  valid_folders={g["id"] for g in self._state["folders"]})
        except WorkflowError as error:
            title = merged.get("title")
            if isinstance(title, str) and title.strip():
                raise WorkflowError(f"母题「{title[:200]}」：{error}") from error
            raise
        text_key = values["text"].strip().casefold()
        existing = next((r for r in items if r["id"] != item_id and r["text"].strip().casefold() == text_key), None)
        if existing:
            if not favorite_by_text:
                raise WorkflowError("母题库中已有相同正文")
            item_id = existing["id"]
            item = {**existing, "favorite": True,
                    "folder_ids": list(dict.fromkeys(existing["folder_ids"] + values["folder_ids"]))}
        else:
            if item_id is None and len(items) >= MAX_PROMPTS:
                raise WorkflowError(f"母题库最多支持 {MAX_PROMPTS} 条")
            item = {"id": item_id or f"motif_{uuid.uuid4().hex}", **values}
        updated = [item if r["id"] == item_id else r for r in items] if item_id else [*items, item]
        save = partial(save_with_cover, "motif", item["id"]) if save_with_cover else None
        await self._save(items=updated, save=save)
        return self._public_item(item)

    @serialized_mutation
    async def delete_item(self, item_id: str, *, expected: str | None = None) -> None:
        self.ensure_writable()
        items = self._state["items"]
        updated = [r for r in items if r["id"] != item_id]
        if len(updated) == len(items):
            raise KeyError(item_id)
        if expected is not None and self.get(item_id)["entry_revision"] != expected:
            raise EntryConflict()
        await self._save(items=updated)

    @serialized_mutation
    async def save_group(self, fields: dict[str, Any], group_id: str | None = None, *, personal: bool = False) -> dict[str, Any]:
        self.ensure_writable()
        _check_fields(fields, {"name", "parentId"})
        collection = "folders" if personal else "groups"
        groups = self._state[collection]
        previous = next((g for g in groups if g["id"] == group_id), None)
        if group_id is not None and previous is None:
            raise KeyError(group_id)
        if group_id is None and len(groups) >= MAX_GROUPS:
            raise WorkflowError(f"母题分组最多 {MAX_GROUPS} 个")
        prefix = "motif_folder_" if personal else "motif_group_"
        group = {**(previous or {"id": prefix + uuid.uuid4().hex, "parentId": None}), **fields}
        group["name"] = _group_name(group.get("name"))
        updated = [group if g["id"] == group_id else g for g in groups] if group_id else [*groups, group]
        _validate_tree(updated)
        await self._save(**{collection: updated})
        return dict(group)

    @serialized_mutation
    async def delete_group(self, group_id: str, *, personal: bool = False) -> list[str]:
        self.ensure_writable()
        collection, field = ("folders", "folder_ids") if personal else ("groups", "group_ids")
        groups = self._state[collection]
        if not any(g["id"] == group_id for g in groups):
            raise KeyError(group_id)
        removed = {group_id}
        while children := {g["id"] for g in groups if g["parentId"] in removed} - removed:
            removed.update(children)
        updated = [g for g in groups if g["id"] not in removed]
        items = [{**r, field: [g for g in r[field] if g not in removed]} for r in self._state["items"]]
        await self._save(items=items, **{collection: updated})
        return sorted(removed)

    def preview_import(self, body: dict[str, Any]) -> dict[str, Any]:
        return _ImportPlan(self._state, body).preview()

    @serialized_mutation
    async def import_items(self, body: dict[str, Any]) -> dict[str, Any]:
        self.ensure_writable()
        request = dict(body)
        expected = request.pop("preview_id", None)
        selected = request.pop("selected_ids", [])
        preview = await asyncio.to_thread(self.preview_import, request)
        if "preview_id" in body and (not expected or expected != preview.get("preview_id")):
            raise EntryConflict("文件内容、分组或母题已变化，请重新预览")
        if not preview["valid"]:
            raise MotifImportError(preview)
        if request.get("mode") == "update" and not expected:
            raise WorkflowError("请先预览要更新的母题")
        proposals = {r["id"]: r["fields"] for r in preview["changes"]}
        if (not isinstance(selected, list) or any(not isinstance(k, str) or k not in proposals for k in selected)
                or len(set(selected)) != len(selected)):
            raise WorkflowError("只能选取预览列出的母题，不能重复")
        accepted = {key: {f["key"]: f["after"] for f in proposals[key]} for key in selected}
        items = [{**r, **accepted[r["id"]]} if r["id"] in accepted else r for r in self._state["items"]]
        groups = list(self._state["groups"])
        group_ids = {g["name"].casefold(): g["id"] for g in groups if g["parentId"] is None}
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
            item_id = f"motif_{uuid.uuid4().hex}"
            items.append({"id": item_id, **fields, "group_ids": assigned})
            imported.append(item_id)
        await self._save(items=items, groups=groups)
        return {**self.list(), "imported_ids": imported, "updated_ids": selected}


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
