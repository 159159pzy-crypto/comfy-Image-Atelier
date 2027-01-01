"""Stable identities shared by the live catalog, batch snapshots and history."""
from __future__ import annotations

import re
import unicodedata

_BUILTIN_NAMES = {"character": "角色", "clothing": "服装", "pose": "姿势", "background": "背景"}
BUILTINS = tuple(_BUILTIN_NAMES)
LEGACY_SECTIONS = (*BUILTINS, "expression")
_CUSTOM = re.compile(r"pool-[0-9a-f]{32}")
_COMMON = ("selection", "favorites", "groups", "covers", "import_export", "fixed", "multiple")
_SPECIAL = {
    "character": ("animadex", "people", "character_lora", "character_classification"),
    "clothing": ("wardrobe", "facets"),
    "pose": ("exclusions", "facets", "edit_facets"),
    "background": ("facets",),
}


def is_custom_id(section: object) -> bool:
    return isinstance(section, str) and _CUSTOM.fullmatch(section) is not None


def validate_custom_pools(value: object) -> list[dict[str, str]]:
    """Validate a complete directory, without relying on a global current library."""
    if not isinstance(value, list):
        raise ValueError("自定义池目录须为列表")
    result = []
    seen = set()
    names = set(_BUILTIN_NAMES.values())
    for row in value:
        if (not isinstance(row, dict) or set(row) != {"id", "name"}
                or not is_custom_id(row["id"]) or row["id"] in seen):
            raise ValueError("自定义池标识无效或重复")
        name = row["name"]
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 64
                or any(unicodedata.category(c) in ("Cc", "Cs") for c in name)):
            raise ValueError("池名应为 1–64 个字符，不能含换行或控制符")
        key = unicodedata.normalize("NFKC", name.strip()).casefold()
        if key in names:
            raise ValueError("此池名已存在，请换一个名称")
        result.append({"id": row["id"], "name": name.strip()})
        seen.add(row["id"])
        names.add(key)
    return result


def capabilities(section: str) -> tuple[str, ...]:
    """The registry is authoritative for behavior as well as the wire definition."""
    return _COMMON + _SPECIAL.get(section, ("facets", "edit_facets"))


def definitions(custom_pools: list[dict], counts: dict) -> list[dict]:
    names = {**_BUILTIN_NAMES, **{pool["id"]: pool["name"] for pool in custom_pools}}
    return [
        {"id": key, "name": name, "kind": "builtin" if key in BUILTINS else "custom",
         "order": order, "capabilities": list(capabilities(key)),
         "count": counts.get(key, 0)}
        for order, (key, name) in enumerate(names.items())
    ]


def sections_for(settings: dict) -> tuple[str, ...]:
    """Use only the frozen directory of this request, including pre-upgrade batches."""
    if "custom_pools" not in settings and (
            "random_expression" in settings or "fixed_expression" in settings
            or "expression" in (settings.get("pools") or {})):
        return LEGACY_SECTIONS
    return (*BUILTINS, *(pool["id"] for pool in settings.get("custom_pools", [])))


def pool_name(settings: dict, section: str) -> str:
    if section in _BUILTIN_NAMES:
        return _BUILTIN_NAMES[section]
    if section == "expression":
        return "表情"
    return next((pool["name"] for pool in settings.get("custom_pools", []) if pool["id"] == section), section)
