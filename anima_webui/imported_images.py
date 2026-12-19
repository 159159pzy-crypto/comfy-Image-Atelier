"""Serialized image access, with bounded retention for reverse-prompt copies."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path
from typing import Any

from .workflow import WorkflowError
from .asset_files import validate_directory
from .creative import CreativeStore
from .creative_assets import publish_asset, verify_asset
from .prompt_image_cache import PromptImageCache


ASSET_ID = re.compile(r"^[a-f0-9]{64}$")
REVERSE_UPLOAD = re.compile(r"^reverse-([a-f0-9]{64})\.png$")
logger = logging.getLogger(__name__)


class ImportedImageService:
    """Keep file workers serialized until their atomic writes have finished."""

    def __init__(self, history: Any, input_images: Any, prompt_images: Any, comfy: Any, *,
                 creative: CreativeStore | None = None):
        self.history = history
        self.creative = creative
        self.stores = {"input": input_images, "prompt": prompt_images}
        self.comfy = comfy
        self._lock = asyncio.Lock()
        self._workers: set[asyncio.Task] = set()
        self._closed = False
        self.prompt_cache = PromptImageCache(self)
        if self.creative is not None:
            self._check_interrupted_removals()

    def _check_interrupted_removals(self) -> None:
        # A crash between renaming and commit may leave the only copy here.
        # Never re-adopt or erase an unverified pair on startup.
        for kind, store in self.stores.items():
            try:
                validate_directory(store.path)
                leftover = next(store.path.glob(".removing-*"), None)
                if leftover is None:
                    continue
                reason = f"图片清理或撤回未完成，已保留暂存文件，请核对 {leftover}"
            except (OSError, WorkflowError) as error:
                reason = f"无法核对图片暂存目录，请保留原件 ({error})"
            self.creative.load_warnings.append(reason)
            if kind == "prompt":
                self.prompt_cache.suspend(reason)

    async def start(self, manager: Any) -> None:
        self.prompt_cache.manager = manager
        async with self._lock:
            try:
                await self._finish(self.prompt_cache.initialize())
            except Exception as error:
                self.prompt_cache.suspend(str(error))
                logger.warning("反推缓存初始化失败，已暂停自动清理: %s", error)
        self.prompt_cache.start()

    async def _register_prompt(self, asset_id: str, *, uploaded: bool = False) -> None:
        try:
            await self.prompt_cache.register_local(asset_id, uploaded=uploaded)
        except Exception as error:
            self.prompt_cache.suspend(str(error))
            logger.warning("反推缓存登记失败，已暂停自动清理: %s", error)

    def _store(self, kind: str, asset_id: str | None = None) -> Any:
        if self._closed:
            raise WorkflowError("图片服务正在关闭")
        if kind not in self.stores or asset_id is not None and (
            not isinstance(asset_id, str) or not ASSET_ID.fullmatch(asset_id)
        ):
            raise WorkflowError("导入图片类型或 ID 无效")
        return self.stores[kind]

    async def _finish(self, operation: Any) -> Any:
        worker = asyncio.create_task(operation)
        self._workers.add(worker)
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Cancelling the await cannot stop an OS thread. Keep the lock and
            # shutdown wait alive until both image and metadata writes finish.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled():
                worker.exception()
            raise
        finally:
            self._workers.discard(worker)

    async def _thread(self, function: Any, *args: Any, **kwargs: Any) -> Any:
        return await self._finish(asyncio.to_thread(function, *args, **kwargs))

    @staticmethod
    def _checked_path(store: Any, asset_id: str) -> Path:
        root = store.path.resolve(strict=True)
        for suffix in (".png", ".json"):
            path = store.path / f"{asset_id}{suffix}"
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise WorkflowError("导入图片路径超出受管目录")
        return store.path / f"{asset_id}.png"

    async def add(self, kind: str, body: bytes, *, filename: str = "image",
                  source_image_id: int | None = None) -> dict[str, Any]:
        async with self._lock:
            store = self._store(kind)
            (self.creative or self.history).ensure_writable()
            kwargs = {"filename": filename}
            if kind == "input":
                kwargs["source_image_id"] = source_image_id

            async def add() -> dict[str, Any]:
                if self.creative is not None:
                    result = await publish_asset(self, kind, lambda staged: staged.add(body, **kwargs))
                else:
                    result = await self._thread(store.add, body, **kwargs)
                if kind == "prompt":
                    await self._register_prompt(result["id"], uploaded=True)
                return result

            # Keep ownership registration inside the same cancellation-safe
            # operation as the write, including when the HTTP caller leaves.
            return await self._finish(add())

    async def adopt_prompt(self, asset_id: str) -> dict[str, Any]:
        async with self._lock:
            self.history.ensure_writable()
            if self.creative is not None:
                self.creative.ensure_writable()
            source = self._store("prompt", asset_id)
            destination = self._store("input")

            async def operation() -> dict[str, Any]:
                proof = await verify_asset(self, "prompt", asset_id)

                def transfer(target: Any) -> dict[str, Any]:
                    path = self._checked_path(source, asset_id)
                    record = source.get(asset_id, expected_metadata=proof.metadata if proof else None)
                    result = target.adopt_normalized_png(path, record)
                    if proof is not None and result["id"] != proof.digest:
                        raise WorkflowError("反推图片在转为参考图时发生变化，请重新核对")
                    return result

                result = (await publish_asset(self, "input", transfer) if self.creative is not None
                          else await self._thread(transfer, destination))
                await self._register_prompt(asset_id)
                return result

            return await self._finish(operation())

    async def read(self, kind: str, asset_id: str) -> dict[str, Any]:
        async with self._lock:
            store = self._store(kind, asset_id)

            def read(expected_metadata: str | None) -> dict[str, Any]:
                self._checked_path(store, asset_id)
                return store.get(asset_id, expected_metadata=expected_metadata)

            async def operation() -> dict[str, Any]:
                proof = await verify_asset(self, kind, asset_id)
                result = await self._thread(read, proof.metadata if proof else None)
                if kind == "prompt":
                    await self._register_prompt(asset_id)
                return result

            return await self._finish(operation())

    async def read_bytes(self, kind: str, asset_id: str) -> bytes:
        async with self._lock:
            store = self._store(kind, asset_id)

            def read(expected: str | None, expected_metadata: str | None) -> bytes:
                path = self._checked_path(store, asset_id)
                store.get(asset_id, expected_metadata=expected_metadata)
                body = path.read_bytes()
                if expected and hashlib.sha256(body).hexdigest() != expected:
                    raise WorkflowError("导入图片在读取期间发生变化，内容校验失败")
                return body

            async def operation() -> bytes:
                proof = await verify_asset(self, kind, asset_id)
                result = await self._thread(read, proof.digest if proof else None, proof.metadata if proof else None)
                if kind == "prompt":
                    await self._register_prompt(asset_id)
                return result

            return await self._finish(operation())

    async def prepare(self, asset_id: str, width: int, height: int, fit: str) -> bytes:
        async with self._lock:
            store = self._store("input", asset_id)

            def prepare() -> bytes:
                self._checked_path(store, asset_id)
                return store.prepare(asset_id, width, height, fit)

            await verify_asset(self, "input", asset_id)
            return await self._thread(prepare)

    async def upload_comfy(self, body: bytes, filename: str) -> str:
        if self._closed:
            raise WorkflowError("图片服务正在关闭")
        reverse = REVERSE_UPLOAD.fullmatch(filename)
        if reverse:
            async with self._lock:
                self._store("prompt", reverse[1])
                return await self._finish(self.prompt_cache.upload_comfy(body, filename, reverse[1]))
        return await self._finish(self.comfy.upload_image(body, filename))

    async def close(self) -> None:
        self._closed = True
        await self.prompt_cache.stop()
        async with self._lock:
            pass
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        await self.prompt_cache.close()
