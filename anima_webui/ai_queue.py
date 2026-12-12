"""AI work is scheduled independently of the generation/ComfyUI queue."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .prompt_assistant import rewrite_fingerprint
from .prompt_jobs import PromptJobStore
from .workflow import WorkflowError


logger = logging.getLogger(__name__)
CONCURRENCY = 2
MAX_WAITING = 20


@dataclass
class _Entry:
    profile: str | None
    task: asyncio.Task[None] | None = None
    started: bool = False
    cancelled: bool = False
    finishing: bool = False

    def cancel(self) -> None:
        # A task cancelled before its first instruction never runs its finally
        # clause. Let it start and observe the flag so it still records a result.
        if not self.finishing and not self.cancelled:
            self.cancelled = True
            if self.started and self.task is not None:
                self.task.cancel()


class DirectPromptQueue:
    def __init__(self, store: PromptJobStore, wake_cache: Callable[[], None]):
        self.store = store
        self.wake_cache = wake_cache
        self.admission = asyncio.Lock()
        self.reserved_image: str | None = None
        self._slots = asyncio.Semaphore(CONCURRENCY)
        self._entries: dict[str, _Entry] = {}

    def busy(self) -> bool:
        return self.admission.locked() or bool(self._entries)

    def full(self) -> bool:
        return len(self._entries) >= CONCURRENCY + MAX_WAITING

    def recognizing(self, profile: str) -> bool:
        return any(entry.profile == profile for entry in self._entries.values())

    async def submit(self, settings: dict[str, Any], execute: Callable[[], Awaitable[dict[str, Any]]],
                     timeout: float) -> dict[str, Any]:
        # The caller owns admission until the store and in-memory queue agree.
        creating = asyncio.create_task(self.store.create(settings, rewrite_fingerprint(settings)))
        try:
            job = await asyncio.shield(creating)
        except asyncio.CancelledError:
            job = await creating
            await self.store.update(job["id"], status="cancelled", error="提交已取消")
            raise
        entry = _Entry(settings["model_profile"] if settings["kind"] == "reverse" else None)
        self._entries[job["id"]] = entry
        entry.task = asyncio.create_task(self._run(job["id"], entry, execute, timeout))
        return job

    async def _run(self, job_id: str, entry: _Entry,
                   execute: Callable[[], Awaitable[dict[str, Any]]], timeout: float) -> None:
        entry.started = True
        result = None
        dispatched = False
        try:
            if entry.cancelled:
                raise asyncio.CancelledError
            async with self._slots:
                await self.store.update(job_id, status="running")
                dispatched = True
                async with asyncio.timeout(timeout):
                    result = await execute()
                if entry.cancelled:
                    raise asyncio.CancelledError
                status, error = "completed", ""
        except asyncio.CancelledError:
            status = "cancelled"
            error = "已停止本地请求，服务商可能仍在处理" if dispatched else "排队任务已取消，未发送给服务商"
            result = None
        except TimeoutError:
            status, error = "error", f"AI 处理超过 {timeout:g} 秒，已取消本地请求"
        except WorkflowError as exc:
            status, error = "error", str(exc)
        except Exception:
            status, error = "error", "AI 处理失败，请检查图片或启动器中的服务配置"
        # The terminal transition wins over a late cancel, even while SQLite
        # is flushing the write. Only this task can write its terminal state.
        entry.finishing = True
        try:
            await self.store.update(job_id, status=status, result=result, error=error)
        except Exception:
            # Fall back to a small terminal record without provider content.
            # Never resubmit the request just because the result failed to save.
            try:
                await self.store.update(job_id, status="error", error="无法保存 AI 任务结果，请检查历史数据库")
            except Exception:
                logger.error("无法保存 AI 任务状态，请检查历史数据库（任务 %s）", job_id)
        finally:
            self._entries.pop(job_id, None)
            self.wake_cache()

    async def cancel(self, job_id: str) -> dict[str, Any]:
        entry = self._entries.get(job_id)
        if entry and entry.task:
            entry.cancel()
            await asyncio.shield(entry.task)
        return await self.store.get(job_id)

    async def wait(self) -> None:
        while self._entries:
            await asyncio.gather(*(asyncio.shield(item.task) for item in self._entries.values() if item.task))

    async def shutdown(self) -> None:
        async with self.admission:
            for entry in self._entries.values():
                entry.cancel()
        await self.wait()
