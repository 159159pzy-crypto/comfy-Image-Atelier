"""Serialize a launcher switch with admissions, grants and idle shutdown."""
from __future__ import annotations

import asyncio
import re

from .async_utils import finish_mutation
from .batch_requests import BatchConflict
from .workflow import WorkflowError


PAUSE_REASON = "切换生成环境，回到原环境后可手动继续"
MESSAGES = {
    "ready": "已暂停派发，可以切换生成环境",
    "waiting": "已暂停新派发，正在等待当前任务结束",
    "unknown": "无法确认原任务是否结束。请在原环境核对，仍可浏览和编辑",
    "cancelled": "已取消切换，原等待批次仍需手动继续",
}


class WorkbenchSwitch:
    """A freeze is process-local. Paused rows survive closure and cancellation."""

    def __init__(self, manager):
        self.manager = manager
        self.id: str | None = None
        self.epoch = 0
        self._target = None
        self._attempt_id: str | None = None
        self._cancelled: set[str] = set()
        self._reads: set[asyncio.Task] = set()

    def require_current(self, epoch: int) -> None:
        if self.id or epoch != self.epoch:
            raise BatchConflict("生成环境正在切换或已经变化，请重新核对后提交")

    async def read(self, epoch, operation):
        """Discard a switch-bound read, without cancelling the remote plugin."""
        self.require_current(epoch)
        task = asyncio.create_task(operation())
        self._reads.add(task)
        try:
            result = await task
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling() or epoch == self.epoch:
                raise
            raise BatchConflict("生成环境已切换，原检查结果失效") from None
        finally:
            self._reads.discard(task)
        self.require_current(epoch)
        return result

    def status(self, *, export_busy=False) -> str | None:
        if not self.id:
            return None
        manager = self.manager
        target = self._target
        stage = target and (target.get("attempt_status") or target.get("tagger_phase"))
        if (target and stage not in {"completed", "failed", "cancelled"}
                and not (target["kind"] == "prompt_preview" and target.get("cancel_state") == "confirmed")):
            if (stage == "unknown" or target.get("cancel_state") == "unconfirmed"
                    or not manager.active() or target is not manager.state):
                return "unknown"
        if manager.busy() or manager._preflight_lock.locked() or self._reads or export_busy:
            return "waiting"
        return "ready"

    def idle(self) -> bool:
        return not (self.manager.busy() or self.manager._preflight_lock.locked()
                    or self._reads or self.status() == "unknown")

    def _can_stop(self) -> bool:
        target = self._target
        return bool(target and target is self.manager.state and self.manager.active()
                    and target.get("attempt_id") and target["status"] == "running"
                    and target.get("attempt_status") in {"sending", "submitted"}
                    and target.get("generation_phase") != "saving")

    def describe(self, *, export_busy=False) -> dict:
        return {"switch_id": self.id, "switch_epoch": self.epoch,
                "switch_status": self.status(export_busy=export_busy)}

    def verified(self, attempt_id: str) -> None:
        if self._target and self._target.get("attempt_id") == attempt_id:
            self._target = None

    def require_shutdown(self, switch_id: str | None) -> None:
        # Called while the manager owns both admission locks and has checked
        # ordinary idleness. A cancellation can invalidate an earlier ready.
        if switch_id != self.id:
            raise BatchConflict("切换已取消或属于其他窗口，未关闭工作台")
        if self.id and self.status() == "unknown":
            raise BatchConflict(MESSAGES["unknown"])

    async def act(self, switch_id: str, action: str, export_busy, *, attempt_id: str | None = None) -> dict:
        if (not isinstance(switch_id, str) or not re.fullmatch(r"[0-9A-Fa-f]{32}", switch_id)
                or action not in ("wait", "stop", "cancel")):
            raise WorkflowError("切换编号或操作无效")
        manager = self.manager
        async with manager._start_lock:
            if manager.shutting_down:
                raise BatchConflict("工作台正在关闭")
            if self.id and self.id != switch_id:
                raise BatchConflict("已有其他切换请求，请先核对当前工作台")
            # An old stop is never a request to discover a new target. Even if
            # the same window retries it after cancellation, leave new work alone.
            if action == "stop" and (not self.id or not self._attempt_id or self._attempt_id != attempt_id):
                raise BatchConflict("停止目标与本次切换不符，请重新核对当前任务")
            if action == "cancel":
                if self.id:
                    self._cancelled.add(self.id)
                    self.id = self._target = self._attempt_id = None
                    self.epoch += 1
                    await finish_mutation(manager.resume_service.refresh())
                elif switch_id not in self._cancelled:
                    raise BatchConflict("未找到这次切换")
                status = "cancelled"
            else:
                if switch_id in self._cancelled:
                    raise BatchConflict("该次切换已经取消")
                if action == "wait" and not self.id:
                    await finish_mutation(self._freeze(switch_id))
                if action == "stop" and self._can_stop():
                    await finish_mutation(manager._request_stop(
                        self._target["id"], clear_queue=False, switch_attempt=attempt_id,
                    ))
                status = self.status(export_busy=export_busy())
            result = {"switch_id": switch_id, "status": status, "message": MESSAGES[status]}
            if self._can_stop() or status == "unknown" and self._target and self._target.get("attempt_id"):
                result["attempt_id"] = self._target["attempt_id"]
            return result

    async def _freeze(self, switch_id: str) -> None:
        manager = self.manager
        async with manager._dispatch_lock:
            # Unlike generation batches, tagger jobs cannot be resumed after
            # reopening. Never let a switch start or silently discard one.
            state = manager.state
            tagger = (manager.active() and state and state.get("kind") == "prompt_preview"
                      and state.get("settings", {}).get("method") == "tagger"
                      and state.get("status") in {"running", "stopping"})
            if (tagger and not state.get("tagger_phase") or any(
                    item.get("kind") == "prompt_preview" and item.get("settings", {}).get("method") == "tagger"
                    for item in manager.queue)):
                raise BatchConflict("有本地打标反推尚未派发，请先完成或单独取消该反推，再切换生成环境")
            ids = [row["id"] for row in manager.queue if row["kind"] == "generation"]
            if ids:
                await manager.requests.remove(ids, pause=True, reason=PAUSE_REASON)
                manager.queue[:] = [row for row in manager.queue if row["kind"] != "generation"]
            self.id = switch_id
            self.epoch += 1
            manager._queue_epoch += 1
            for read in self._reads:
                read.cancel()
            if tagger:
                self._target = state
            elif (manager.active() and state and state.get("kind") == "generation"
                    and state.get("status") in {"running", "stopping"}
                    and state.get("attempt_status") in {"sending", "submitted"}):
                self._target = state
                self._attempt_id = state["attempt_id"]
        await manager.resume_service.refresh()
