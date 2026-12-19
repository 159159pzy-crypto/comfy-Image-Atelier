"""Reviewable, identity-bound field updates for community files."""
from __future__ import annotations

import json

from .catalog import CatalogError
from .entry_identity import EntryConflict, digest

_CLASSIFICATION = {"trigger", "tags", "character_parts", "character_no_trigger", "character_status"}
_FIELDS = {"title", "prompt", "subtitle", "gender", "hair", "eye", "copyright", "traits",
           "categories", "natural_text", "trigger"}


def encode_csv(row):
    # Keep normal scalar cells readable. Store lists, literal delimiters and
    # formula-like text as typed JSON cells for exact, non-executable round trips.
    result = {}
    encoded = []
    for key, value in row.items():
        if not isinstance(value, str) or value.lstrip().startswith(("=", "+", "-", "@")):
            result[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            encoded.append(key)
        else:
            result[key] = value
    result["json_columns"] = "|".join(encoded)
    return result


def decode_csv(row):
    encoded = row.pop("json_columns", "")
    if not encoded:
        return
    for key in encoded.split("|"):
        if key not in row or not isinstance(row[key], str):
            raise CatalogError("CSV 结构化字段声明无效")
        try:
            row[key] = json.loads(row[key])
        except ValueError as error:
            raise CatalogError(f"CSV 的 {key} 列内容无效") from error


def clothing_triggers(value) -> list[str]:
    """The dedicated field is not derived from the description or clothing tags."""
    if isinstance(value, str):
        value = value.split("|") if value.strip() else []
    if (not isinstance(value, list) or len(value) > 128
            or any(not isinstance(word, str) or not word.strip() or len(word) > 1000 for word in value)):
        raise CatalogError("服装触发词应为文本或非空文本数组")
    return list(dict.fromkeys(word.strip() for word in value))


def validate_fields(raw: dict) -> None:
    for field in ("section", "title", "prompt", "subtitle", "gender", "hair", "eye", "copyright", "natural_text"):
        if field in raw and not isinstance(raw[field], str):
            raise CatalogError(f"{field} 必须为文本")
    for field in ("traits", "categories", "groups"):
        value = raw.get(field, [])
        if not isinstance(value, str) and (not isinstance(value, list) or any(not isinstance(v, str) for v in value)):
            raise CatalogError(f"{field} 必须为文本或文本数组")


def supplied(raw, prepared):
    keys = _FIELDS.intersection(raw)
    if prepared["section"] == "character":
        keys.update(_CLASSIFICATION | {"prompt"})
    return sorted(keys.intersection(prepared))


def differences(old, prepared, fields):
    if old is None:
        return {"changes": {}, "clears": [], "adaptationWarning": False}
    changes = {}
    for key in fields:
        before = old.get(key, [] if isinstance(prepared[key], list) else "")
        if before != prepared[key]:
            changes[key] = {"before": before, "after": prepared[key]}
    return {"changes": changes,
            "clears": [k for k, change in changes.items() if change["before"] and change["after"] in ("", [])],
            "adaptationWarning": bool(old.get("natural_text") and {"prompt", "tags", "trigger"} & changes.keys())}


def proof(section, rows, groups):
    # Manual role confirmation is an editable part of preview. Validation
    # in the classifier still requires every source token to match the prompt.
    immutable = []
    for row in rows:
        body = row.get("item")
        if section == "character" and isinstance(body, dict):
            body = {k: v for k, v in body.items() if k not in _CLASSIFICATION and k not in {"warnings", "previews"}}
        immutable.append([row.get(k) for k in (
            "row", "status", "existingId", "existingRevision", "groups", "fields", "error",
        )] + [body])
    return digest([section, groups, immutable])


def check_review(section, rows, groups):
    for row in rows:
        if not isinstance(row, dict) or row.get("status") == "error" or row.get("error"):
            raise CatalogError("文件存在无效行，请修正后重新预览，整批未导入")
    if not rows:
        raise CatalogError("没有可核对的导入行")
    token = proof(section, rows, groups)
    if any(row.get("review") != token for row in rows):
        raise EntryConflict("预览内容或目标分组已变化，请重新核对文件")
    for row in rows:
        allowed = "overwrite" if row.get("existingId") else "create"
        if row.get("action") not in ("skip", allowed):
            raise EntryConflict("导入操作与预览目标不符")
