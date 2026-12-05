"""User-authored natural-language descriptions for shared catalog entries."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from .async_utils import serialized_mutation
from .catalog import CatalogError, PromptCatalog
from .krea_cast import INTERNAL, UNSUITABLE
from .persistence import StorageProtection, atomic_write_bytes


def normalize_natural_text(value: object) -> str:
    if not isinstance(value, str) or len(value) > 20_000:
        raise CatalogError("适配正文必须是 20000 字以内的文本")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise CatalogError("适配正文包含无效的 Unicode 字符") from error
    if INTERNAL.search(value) or UNSUITABLE.search(value.replace("_", " ")):
        raise CatalogError("适配正文包含内部 ID 或不适用的内容")
    if "{{" in value or "}}" in value:
        raise CatalogError("人物与服装适配正文不支持模板占位符")
    return value.strip()


class CatalogNaturalTextStore(StorageProtection):
    store_name = "catalog_natural_text"

    def __init__(self, path: Path, catalog: PromptCatalog):
        self.path = path
        self.catalog = catalog
        self.values: dict[str, str] = {}
        self.load_warnings: list[str] = []
        self._lock = asyncio.Lock()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(payload, dict) or type(payload.get("version")) is not int
                    or payload["version"] != 1 or not isinstance(payload.get("items"), dict)):
                raise ValueError("适配正文存储格式无效")
            self.values = {key: normalize_natural_text(value) for key, value in payload["items"].items()}
            catalog.apply_natural_overrides(self.values)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            self._protect_storage(f"适配正文读取失败（{exc}）")

    @serialized_mutation
    async def update(self, item_id: str, text: object) -> dict:
        self.ensure_writable()
        item = self.catalog.get(item_id)
        if item is None:
            raise KeyError(item_id)
        if not item.get("builtin") or item["section"] not in {"character", "clothing"}:
            raise CatalogError("此入口只编辑内置人物或服装的适配正文")
        value = normalize_natural_text(text)
        values = dict(self.values)
        if value:
            values[item_id] = value
        else:
            values.pop(item_id, None)
        body = json.dumps({"version": 1, "items": values}, ensure_ascii=False, indent=2) + "\n"
        await asyncio.to_thread(atomic_write_bytes, self.path, body.encode("utf-8"))
        self.values = values
        self.catalog.apply_natural_overrides(values)
        return self.catalog.public_item(self.catalog.get(item_id))
