"""User-authored Krea motif templates, independent of the natural-language pool."""
from __future__ import annotations

import asyncio
import copy
import csv
import io
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .async_utils import serialized_mutation
from .http_security import strict_json_loads
from .persistence import StorageProtection
from .pool_entries import normalize_group_names, normalize_prompt_entry
from .prompt_pools import MAX_GROUPS, MAX_IMPORT_BYTES, MAX_IMPORT_ROWS, MAX_PROMPTS
from .workflow import WorkflowError


ITEM_FIELDS = {"title", "text", "weight", "favorite", "group_ids"}
IMPORT_FIELDS = ("title", "text", "weight", "groups", "favorite")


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


def _item_fields(raw: Any, valid_groups: set[str]) -> dict[str, Any]:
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
    groups = raw.get("group_ids", [])
    if not isinstance(groups, list) or len(groups) > MAX_GROUPS or any(
        not isinstance(key, str) or key not in valid_groups for key in groups
    ):
        raise WorkflowError("group_ids 必须是当前库中有效的分组 ID 数组")
    return {"title": entry["title"], "text": entry["prompt"], "weight": weight,
            "favorite": favorite, "group_ids": list(dict.fromkeys(groups))}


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
        raise WorkflowError("CSV 表头需要 title 和 text，可选 weight、groups、favorite")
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


def _import_entry(raw: Any, file_format: str) -> dict[str, Any]:
    if isinstance(raw, dict) and None in raw:
        raise WorkflowError("CSV 此行列数多于表头，含逗号或换行的正文请使用双引号")
    _check_fields(raw, set(IMPORT_FIELDS))
    fields = dict(raw)
    groups = fields.pop("groups", [])
    if file_format == "csv":
        for name in ("weight", "favorite"):
            if fields.get(name) in (None, ""):
                fields.pop(name, None)
        if "weight" in fields:
            value = fields["weight"].strip()
            if not value.isascii() or not value.isdecimal() or len(value) > 3:
                raise WorkflowError("母题权重必须为 1–100 之间的整数")
            fields["weight"] = int(value)
        if "favorite" in fields:
            value = fields["favorite"].strip().casefold()
            if value not in {"true", "false", "1", "0"}:
                raise WorkflowError("CSV 的 favorite 应为 true 或 false")
            fields["favorite"] = value in {"true", "1"}
    elif not isinstance(groups, list):
        raise WorkflowError("JSON 的 groups 必须是分组名称数组")
    names = [_group_name(name) for name in normalize_group_names(groups)]
    fields = _item_fields(fields, set())
    fields.pop("group_ids")
    return {**fields, "groups": names}


class MotifImportError(WorkflowError):
    def __init__(self, preview: dict[str, Any]):
        self.preview = preview
        super().__init__(preview["errors"][0]["message"])


class KreaMotifStore(StorageProtection):
    store_name = "krea_motifs"

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = asyncio.Lock()
        self.load_warnings: list[str] = []
        self._state: dict[str, Any] = {"version": 1, "items": [], "groups": []}
        self._load()

    def _load(self) -> None:
        try:
            raw = strict_json_loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or type(raw.get("version")) is not int:
                raise WorkflowError("缺少有效的母题库版本号")
            if raw["version"] != 1:
                self._protect_storage(f"无法读取母题库版本 {raw['version']}，请使用对应版本的工作台")
                return
            groups, items = raw.get("groups"), raw.get("items")
            for records, maximum in ((groups, MAX_GROUPS), (items, MAX_PROMPTS)):
                if not isinstance(records, list) or len(records) > maximum:
                    raise WorkflowError("母题库记录数组无效")
                if any(not isinstance(r, dict) or not isinstance(r.get("id"), str) or not r["id"].strip() for r in records):
                    raise WorkflowError("母题或分组缺少有效 ID")
                if len({r["id"] for r in records}) != len(records):
                    raise WorkflowError("母题或分组 ID 重复")
            groups = [{"id": g["id"], "name": _group_name(g.get("name"))} for g in groups]
            if len({g["name"].casefold() for g in groups}) != len(groups):
                raise WorkflowError("母题分组名称重复")
            ids = {g["id"] for g in groups}
            items = [{"id": r["id"], **_item_fields({k: v for k, v in r.items() if k != "id"}, ids)} for r in items]
            if len({r["text"].casefold() for r in items}) != len(items):
                raise WorkflowError("母题库正文重复")
            self._state = {"version": 1, "items": items, "groups": groups}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            self._recover_load_failure(error)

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
        await asyncio.to_thread(self._write, state)
        self._state = state

    def resolve_records(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._state["items"])

    def list(self, query: str = "") -> dict[str, Any]:
        query = query.strip().casefold()
        items = self._state["items"]
        if query:
            items = [r for r in items if query in r["title"].casefold() or query in r["text"].casefold()]
        return {"items": copy.deepcopy(items), "groups": copy.deepcopy(self._state["groups"]), "count": len(items)}

    @serialized_mutation
    async def save_item(self, fields: dict[str, Any], item_id: str | None = None) -> dict[str, Any]:
        self.ensure_writable()
        _check_fields(fields, ITEM_FIELDS)
        items = self._state["items"]
        previous = {}
        if item_id is not None:
            previous = next((r for r in items if r["id"] == item_id), None)
            if previous is None:
                raise KeyError(item_id)
            previous = {k: v for k, v in previous.items() if k != "id"}
        elif len(items) >= MAX_PROMPTS:
            raise WorkflowError(f"母题库最多支持 {MAX_PROMPTS} 条")
        merged = {**previous, **fields}
        try:
            values = _item_fields(merged, {g["id"] for g in self._state["groups"]})
        except WorkflowError as error:
            title = merged.get("title")
            if isinstance(title, str) and title.strip():
                raise WorkflowError(f"母题「{title[:200]}」：{error}") from error
            raise
        if any(r["id"] != item_id and r["text"].casefold() == values["text"].casefold() for r in items):
            raise WorkflowError("母题库中已有相同正文")
        item = {"id": item_id or f"motif_{uuid.uuid4().hex}", **values}
        updated = [item if r["id"] == item_id else r for r in items] if item_id else [*items, item]
        await self._save(items=updated)
        return copy.deepcopy(item)

    @serialized_mutation
    async def delete_item(self, item_id: str) -> None:
        self.ensure_writable()
        items = self._state["items"]
        updated = [r for r in items if r["id"] != item_id]
        if len(updated) == len(items):
            raise KeyError(item_id)
        await self._save(items=updated)

    @serialized_mutation
    async def save_group(self, fields: dict[str, Any], group_id: str | None = None) -> dict[str, str]:
        self.ensure_writable()
        _check_fields(fields, {"name"})
        name = _group_name(fields.get("name"))
        groups = self._state["groups"]
        if group_id is not None and not any(g["id"] == group_id for g in groups):
            raise KeyError(group_id)
        if any(g["id"] != group_id and g["name"].casefold() == name.casefold() for g in groups):
            raise WorkflowError("已存在同名母题分组")
        if group_id is None and len(groups) >= MAX_GROUPS:
            raise WorkflowError(f"母题分组最多 {MAX_GROUPS} 个")
        group = {"id": group_id or f"motif_group_{uuid.uuid4().hex}", "name": name}
        updated = [group if g["id"] == group_id else g for g in groups] if group_id else [*groups, group]
        await self._save(groups=updated)
        return dict(group)

    @serialized_mutation
    async def delete_group(self, group_id: str) -> None:
        self.ensure_writable()
        groups = self._state["groups"]
        updated = [g for g in groups if g["id"] != group_id]
        if len(updated) == len(groups):
            raise KeyError(group_id)
        items = [{**r, "group_ids": [g for g in r["group_ids"] if g != group_id]} for r in self._state["items"]]
        await self._save(items=items, groups=updated)

    def preview_import(self, body: dict[str, Any]) -> dict[str, Any]:
        _check_fields(body, {"format", "mode", "content"})
        file_format, mode = body.get("format"), body.get("mode", "append")
        if mode not in ("append", "replace"):
            raise WorkflowError("导入模式必须为 append 或 replace")
        errors: list[dict[str, Any]] = []
        entries: list[dict[str, Any]] = []
        items = self._state["items"] if mode == "append" else []
        seen = {r["text"].casefold() for r in items}
        group_names = {g["name"].casefold() for g in self._state["groups"]}
        total = duplicates = 0
        try:
            rows = _import_rows(file_format, body.get("content"))
            if not rows:
                raise WorkflowError("导入文件内没有母题")
            total = len(rows)
            for row, raw in rows:
                try:
                    entry = _import_entry(raw, file_format)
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
                group_names.update(name.casefold() for name in entry["groups"])
                entries.append(entry)
            if len(seen) > MAX_PROMPTS or len(group_names) > MAX_GROUPS:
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
        group_ids = {g["name"].casefold(): g["id"] for g in groups}
        old_ids = {r["text"].casefold(): r["id"] for r in existing}
        imported = []
        for entry in preview["items"]:
            fields = dict(entry)
            assigned = []
            for name in fields.pop("groups"):
                key = name.casefold()
                if key not in group_ids:
                    group_ids[key] = f"motif_group_{uuid.uuid4().hex}"
                    groups.append({"id": group_ids[key], "name": name})
                assigned.append(group_ids[key])
            item_id = old_ids.get(entry["text"].casefold()) or f"motif_{uuid.uuid4().hex}"
            items.append({"id": item_id, **fields, "group_ids": assigned})
            imported.append(item_id)
        await self._save(items=items, groups=groups)
        return {**self.list(), "imported_ids": imported}


def import_template(file_format: str) -> str:
    example = {"title": "雨后的花房", "text": "At dusk, {{cast}} visits a glass greenhouse.\n"
               "Raindrops on the glass scatter the last light.", "weight": 1, "groups": ["日常"], "favorite": False}
    if file_format == "json":
        return json.dumps({"items": [example]}, ensure_ascii=False, indent=2) + "\n"
    if file_format != "csv":
        raise WorkflowError("模板格式必须为 json 或 csv")
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=IMPORT_FIELDS)
    writer.writeheader()
    writer.writerow({**example, "groups": "|".join(example["groups"]), "favorite": "false"})
    return "\ufeff" + buffer.getvalue()
