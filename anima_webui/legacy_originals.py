"""Bind a historical output to its first local match without changing the work's address."""
from __future__ import annotations

import asyncio
from typing import Any

from .artwork_originals import MAX_ORIGINAL_BYTES, read_original, require_reference
from .image_location import ImageLocationError
from .legacy_preview_source import LocalOriginal, legacy_preview_source


class LegacyOriginals:
    def __init__(self, history, client: Any):
        self.history = history
        self.client = client
        self._slots = asyncio.Semaphore(2)
        self._pending: dict[str, asyncio.Task[LocalOriginal]] = {}

    async def read(self, record: dict) -> tuple[bytes, str]:
        if record.get("legacy_access"):
            return (await self.resolve(record)).body, "image/png"
        return await read_original(self.client, record)

    async def resolve(self, record: dict) -> LocalOriginal:
        reference = record["artwork_ref"]
        task = self._pending.get(reference)
        if task is None:
            task = asyncio.create_task(self._resolve(record["id"], reference))
            self._pending[reference] = task
            task.add_done_callback(lambda done: self._completed(reference, done))
        return await asyncio.shield(task)

    def _completed(self, reference: str, task: asyncio.Task) -> None:
        self._pending.pop(reference, None)
        if not task.cancelled():
            task.exception()

    async def close(self) -> None:
        await asyncio.gather(*self._pending.values(), return_exceptions=True)

    async def _resolve(self, image_id: int, reference: str) -> LocalOriginal:
        async with self._slots:
            record = await self.history.get_legacy_preview_record(image_id)
            require_reference(record, reference)
            source = await legacy_preview_source(self.client, record, max_bytes=MAX_ORIGINAL_BYTES)
            if source is None:
                raise ImageLocationError("未找到唯一匹配的原图，请检查原生成环境和输出目录",
                                         code="original_unverified")
            proof = await self.history._call(self._remember, record, source)
            if proof and self.history.notify_previews:
                if self.history.preview_sources:
                    self.history.preview_sources.offer_legacy(source.body, proof)
                self.history.notify_previews()
            return source

    def _remember(self, record: dict, source: LocalOriginal) -> dict | None:
        expected = {"id": record["id"], "artwork_ref": record["artwork_ref"],
                    "environment_id": source.binding.identity, "directory_id": source.directory_id,
                    "size": len(source.body), "sha256": source.sha256}
        self.history.check_identity()
        with self.history.connection as db:
            db.execute("BEGIN" if record["matched_sha256"] else "BEGIN IMMEDIATE")
            if self.history._get_legacy_preview_record(record["id"]) != record:
                raise ImageLocationError("作品记录已变化，请刷新后重试", code="artwork_changed")
            previous = db.execute("""SELECT image_id AS id, artwork_ref, environment_id, directory_id, size, sha256
                FROM legacy_originals WHERE image_id=?""", (record["id"],)).fetchone()
            if previous is None:
                db.execute("""INSERT INTO legacy_originals
                    (image_id, artwork_ref, environment_id, directory_id, size, sha256)
                    VALUES (:id, :artwork_ref, :environment_id, :directory_id, :size, :sha256)""", expected)
            elif dict(previous) != expected:
                raise ImageLocationError("原图内容或来源目录已变化，请恢复原文件", code="original_changed")
            status = db.execute("SELECT status FROM artwork_previews WHERE image_id=?", (record["id"],)).fetchone()
            if status[0] not in ("unverified", "changed", "missing", "damaged", "disk", "environment"):
                return None
            db.execute("UPDATE artwork_previews SET status='pending' WHERE image_id=?", (record["id"],))
            self.history.check_identity()
            return expected
