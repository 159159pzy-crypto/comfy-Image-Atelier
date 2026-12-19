"""User-authored natural-language descriptions for shared catalog entries."""
from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

from .async_utils import serialized_mutation
from .catalog import CatalogError, PromptCatalog
from .creative_pools import PoolDocuments
from .entry_identity import require_revision
from .krea_cast import INTERNAL, UNSUITABLE
from .persistence import StorageProtection, StorageReadOnlyError, atomic_write_bytes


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

    def __init__(self, path: Path, catalog: PromptCatalog, *, documents: PoolDocuments | None = None):
        self.path = path
        self.catalog = catalog
        self.documents = documents
        self.values: dict[str, str] = {}
        self.epochs: dict[str, str] = {}
        self.load_warnings: list[str] = []
        self._lock = asyncio.Lock()
        try:
            stored = documents.read("adaptations") if documents else None
            if stored is None:
                stored = path.read_text(encoding="utf-8") if path.is_file() else '{"version":1,"items":{}}'
            payload = json.loads(stored)
            if (not isinstance(payload, dict) or type(payload.get("version")) is not int
                    or payload["version"] != 1 or not isinstance(payload.get("items"), dict)):
                raise ValueError("适配正文存储格式无效")
            self.values = {key: normalize_natural_text(value) for key, value in payload["items"].items()}
            if documents and "adaptations" in documents.documents:
                epochs = payload.get("revisions", {})
                if not isinstance(epochs, dict) or any(
                    not isinstance(value, str) or uuid.UUID(hex=value).hex != value for value in epochs.values()
                ):
                    raise ValueError("适配正文修订标识无效")
                self.epochs = epochs
            if documents:
                # The local copy may have been upgraded offline. Preserve the
                # body once a unique source binding exists, never by title.
                kept = [item for key in self.values
                        if key not in documents.kept and key not in catalog.ambiguous_ids
                        and (item := catalog.get(key)) is not None and item.get("origin") == "plugin"
                        and item["source_id"] == catalog.plugin_source_id]
                documents.seed({"adaptations": stored}, keep=kept)
            catalog.apply_natural_overrides(self.values, self.epochs)
        except (OSError, ValueError, TypeError, StorageReadOnlyError) as exc:
            self._protect_storage(f"适配正文读取失败（{exc}）")

    @serialized_mutation
    async def update(self, item_id: str, text: object, *, expected_revision: str | None = None) -> dict:
        self.ensure_writable()
        item = self.catalog.get(item_id)
        if item is None:
            raise KeyError(item_id)
        if not item.get("builtin") or item["section"] not in {"character", "clothing"}:
            raise CatalogError("此入口只编辑内置人物或服装的适配正文")
        value = normalize_natural_text(text)
        if expected_revision is not None:
            require_revision(item, expected_revision)
        values = dict(self.values)
        if value:
            values[item_id] = value
        else:
            values.pop(item_id, None)
        epochs = self.epochs
        if self.documents and self.values != values:
            epochs = {**epochs, item_id: uuid.uuid4().hex}
        body = json.dumps({"version": 1, "items": values, **({"revisions": epochs} if epochs else {})},
                          ensure_ascii=False, indent=2) + "\n"
        if self.documents:
            await self.documents.save({"adaptations": body}, keep=[item])
        else:
            await asyncio.to_thread(atomic_write_bytes, self.path, body.encode("utf-8"))
        self.values = values
        self.epochs = epochs
        self.catalog.apply_natural_overrides(values, epochs)
        return self.catalog.public_item(self.catalog.get(item_id))
