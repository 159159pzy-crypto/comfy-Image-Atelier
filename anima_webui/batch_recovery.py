"""Inspect old results by their original identity. Only an explicit command can grant fresh work."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .async_utils import finish_mutation
from .batch_attempts import check_reply, valid_prompt_id
from .batch_outputs import counts
from .batch_requests import BatchConflict, BatchUnavailable, DETACHED_VERSION, MAX_QUEUE, RESUMABLE_VERSIONS, _restore_draw
from .comfy import ComfyError, ComfyTransportError
from .draw import DrawSession
from .entry_identity import digest
from .model_load import checked_attempt, executable_graph
from .submission_models import model_attempt
from .workflow_requirements import main_model_loader


@dataclass
class Continuation:
    position: int
    cursor: tuple[str, str] | None
    session: DrawSession | None
    progress: dict
    replacement: dict | None = None


def _verified_prompt(record: dict, entry: dict) -> None:
    prompt_id = record["prompt_id"]
    check_reply(entry, prompt_id, record["attempt_id"])
    prompt = entry.get("prompt")
    evidence = record["evidence"]
    if "checked_graph_digest" in evidence:
        # A protected graph carries the attempt in its sampling dependency.
        # Match that graph even for a failure, which would retire the attempt.
        try:
            graph = executable_graph(prompt[2])
            if prompt[1] == prompt_id and digest(graph) == evidence["checked_graph_digest"]:
                _, attempt, _ = checked_attempt(graph, main_model_loader(graph))
                bound = evidence["details"]["bound_resources"]["resource_resolution"]
                if attempt == model_attempt(bound["model_load"], record["attempt_id"]):
                    return
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, RecursionError) as error:
            raise BatchConflict("无法核对本次派发的主模型核验图") from error
        raise BatchConflict("回执中的主模型核验图与原派发不符，仍待核对")
    if prompt and len(prompt) >= 3:
        extra = prompt[3] if len(prompt) > 3 and isinstance(prompt[3], dict) else {}
        if extra.get("atelier_attempt_id") == record["attempt_id"]:
            return
        graph = prompt[2]
        if isinstance(graph, dict) and graph and digest(graph) == record["evidence"]["graph_digest"]:
            return
    raise BatchConflict("回执缺少能与原派发核对的尝试标识或工作流，仍待核对")


def replacement_settings(record: dict) -> tuple[dict, dict, dict]:
    data = record["evidence"]["details"]
    seeds = {key: record[key] for key in ("sample_seed", "prompt_seed")}
    replay = {
        "mode": "replay",
        "fixed_selection": data["resolved_selection"],
        "frozen_positive_prompt": data["positive_prompt"],
        "frozen_negative_prompt": data["negative_prompt"],
        **{key: data[key] for key in ("single_runtime", "prompt_assembly", "lora_runtime") if key in data},
    }
    context = data.get("execution_context") or {}
    if "post_sampler_seed" in context:
        replay["frozen_post_sampler_seed"] = context["post_sampler_seed"]
    return data["settings"], seeds, replay


class BatchRecovery:
    def __init__(self, manager):
        self.manager = manager
        self.requests = manager.requests
        self.history = manager.history
        self.lock = asyncio.Lock()
        self._verified_sources = set()
        self._data_version = None

    def _pending(self, batch_id):
        return [dict(row) for row in self.history.connection.execute("""SELECT a.attempt_id,a.sequence,a.status,
                   a.prompt_id,a.cancel_requested,
                   NOT EXISTS(SELECT 1 FROM batch_attempts o WHERE o.batch_id=a.batch_id AND o.sequence=a.sequence
                       AND (o.status='completed' OR o.rowid>a.rowid)) AS eligible
                FROM batch_attempts a WHERE a.batch_id=? AND a.status='unknown'
                ORDER BY a.sequence,a.rowid""", (batch_id,))]

    def _describe(self, row, *, verify_cursor=True):
        batch_id = row["id"]
        items = self._pending(batch_id)
        reason = ""
        position = None
        try:
            if row["status"] not in ("paused", "interrupted", "unknown"):
                raise BatchConflict("批次已结束，仅核对原环境的未决派发，不再继续或补图")
            if self.manager.switch.id:
                raise BatchConflict("切换中，请在原环境重新核对后继续")
            if row["input_version"] not in RESUMABLE_VERSIONS:
                raise BatchConflict("旧批次缺少抽取进度，无法可靠续抽")
            if row["input_version"] == DETACHED_VERSION and not self.requests.has_sources(batch_id):
                raise BatchConflict("缺少入队时的候选正文，仅可查证已有派发")
            cursor = self.requests._read_progress(batch_id)
            if verify_cursor:
                _restore_draw(batch_id, *cursor)
            position = cursor[0]
            if any(a["cancel_requested"] for a in items):
                raise BatchConflict("此批次已经请求停止，仅查证已有尝试")
            witness = self.requests.witness
            if not witness or not witness.matches(self.history.connection, batch_id):
                raise BatchConflict("无法证明资料连续，可能是还原或复制的批次。仅允许查证，不会自动重发")
            if getattr(self.manager.comfy, "environment_id", None) != row["environment_id"]:
                raise BatchConflict("未连接原生成环境，请连接后重新核对")
        except BatchConflict as exc:
            reason = str(exc)

        for item in items:
            item["can_replace"] = bool(item.pop("eligible") and not reason)
        can_resume = not reason and position is not None and position < row["total"]
        revision = digest([row["status"], batch_id, row["completed"], row["total"], position, row["error"], reason, items])
        return {**row, "revision": revision, "attempts": items, "can_resume": can_resume,
                "next_sequence": position + 1 if position is not None and position < row["total"] else None,
                "restriction": reason}

    async def refresh(self):
        if not self.history.available:
            self.manager.recovery = []
            return

        def rows():
            return (self.history.connection.execute("PRAGMA data_version").fetchone()[0],
                    [self._describe(row) for row in self.requests._recovery()])

        version, records = await self.requests._call(rows)
        # Detached copies are immutable until retirement. Check each one on
        # first recovery and again if another SQLite connection changed the
        # database. A dispatch always reloads its own copy independently.
        if version != self._data_version:
            self._verified_sources.clear()
            self._data_version = version
        self._verified_sources.intersection_update(item["id"] for item in records)
        for item in records:
            if item["input_version"] != DETACHED_VERSION or item["restriction"] or item["id"] in self._verified_sources:
                continue
            try:
                await self.requests.resume_input(item["id"])
            except (BatchConflict, BatchUnavailable) as error:
                item.update(can_resume=False, restriction=str(error), revision=digest([item["revision"], str(error)]))
                for attempt in item["attempts"]:
                    attempt["can_replace"] = False
            else:
                self._verified_sources.add(item["id"])
        self.manager.recovery = records

    async def startup(self):
        await self.refresh()
        # A disconnected peer must not prevent opening the local library.
        reasons = {}
        try:
            async with asyncio.timeout(3):
                for row in self.manager.recovery:
                    try:
                        if row["attempts"]:
                            await self._check(row["id"])
                        else:
                            await self.manager._verify_environment(row["environment_id"])
                    except (BatchConflict, ComfyError, OSError):
                        reasons[row["id"]] = "未能核对原环境或回执，可稍后重新核对"
        except TimeoutError:
            reasons[row["id"]] = "启动时查证超时，未自动派发"
        await self.refresh()
        for row in self.manager.recovery:
            if row["id"] in reasons:
                row["check_notice"] = reasons[row["id"]]

    async def check_attempt(self, attempt_id: str, *, replacing=False) -> bool:
        """Return true when the original has a verified terminal result."""
        record = await self.manager.attempts.read(attempt_id)
        if record["status"] == "completed":
            return True
        if record["status"] != "unknown":
            raise BatchConflict("原尝试状态已变化，请重新核对")
        original = record["environment_id"]
        await self.manager._verify_environment(original)
        client = self.manager.comfy
        prompt_id = record["prompt_id"]
        if not prompt_id:
            # A lost submission reply cannot be looked up by guessed names or unrelated queue entries.
            return False
        if not valid_prompt_id(prompt_id):
            raise BatchConflict("远端编号格式错误，无法安全查证")
        read = getattr(client, "history_receipt", None)
        if read is None:
            raise BatchConflict("当前客户端不支持按原编号核对")
        result = await read(prompt_id)
        if result is None:
            if replacing:
                queued = getattr(client, "prompt_queued", None)
                if not queued or await queued(prompt_id) is not False:
                    raise BatchConflict("原任务仍在远端队列中或状态不明，请稍后核对")
            return False
        _verified_prompt(record, result)
        await self.manager._verify_environment(original)
        status = result.get("status", {})
        if isinstance(status, dict) and status.get("status_str") == "error":
            await self.requests._call(self._failure, record)
        else:
            await self.manager.outputs.receive(attempt_id, prompt_id, result)
        self.manager.switch.verified(attempt_id)
        await self.requests.release_completed(record["batch_id"])
        return True

    def _failure(self, record):
        """A verified execution error is distinct from an outage or missing remote history."""
        batch_id = record["batch_id"]
        message = f"原环境确认序号 {record['sequence']} 执行失败，未重新派发"
        self.history.ensure_writable()
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            self.history.check_identity()
            if not db.execute("""UPDATE batch_attempts SET status='failed',error=?,updated_at=CURRENT_TIMESTAMP
                    WHERE attempt_id=? AND batch_id=? AND status='unknown' AND prompt_id=?
                    AND evidence_digest=? AND environment_id=?""",
                    (message, record["attempt_id"], batch_id, record["prompt_id"],
                     record["evidence_digest"], record["environment_id"])).rowcount:
                raise BatchConflict("原尝试状态已变化，请重新核对")
            summary = counts(db, batch_id)
            if not summary["unknown_count"]:
                db.execute("""UPDATE batches SET status=CASE WHEN completed=total THEN 'completed'
                           WHEN total>(SELECT sequence FROM batch_progress WHERE batch_id=?) THEN 'interrupted'
                           ELSE 'error' END, error=CASE WHEN completed=total THEN '' ELSE ? END,
                           updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='unknown'""", (batch_id, message, batch_id))

    async def _check(self, batch_id, *, replacing=None):
        attempts = await self.requests._call(self._pending, batch_id)
        conflict = None
        try:
            for item in attempts:
                if replacing and item["attempt_id"] != replacing:
                    continue
                try:
                    await self.check_attempt(item["attempt_id"], replacing=bool(replacing))
                except BatchConflict as error:
                    # A mismatched receipt need not hide a later verified result.
                    if conflict is None:
                        conflict = error
        finally:
            # Each receipt commits separately, even if the next read disconnects.
            await self._sync(batch_id)
        if conflict is not None:
            raise conflict

    async def _sync(self, batch_id):
        manager = self.manager
        state = manager.state
        if state and state["id"] == batch_id and not manager.active():
            saved = await self.history.get_batch(batch_id)
            if state is not manager.state or manager.active():
                return
            state.update({key: saved[key] for key in ("status", "completed", "output_count", "unknown_count", "error")})
            state["generation_phase"] = saved["status"]

    def _require_inactive(self, batch_id):
        # A queued continuation owns a progress snapshot. A stale command from
        # another window must not advance that snapshot behind the runner.
        if (self.manager.active() and (self.manager.state or {}).get("id") == batch_id
                or any(row.get("id") == batch_id for row in self.manager.queue)):
            raise BatchConflict("该批次正在执行或等待执行，请在本次派发结束后核对")

    async def check(self, batch_id):
        async with self.lock:
            self._require_inactive(batch_id)
            environment_id = await self.requests.verification_environment(batch_id)
            before = await self.requests._call(counts, self.history.connection, batch_id)
            problem = None
            try:
                await self.manager._verify_environment(environment_id)
                await self._check(batch_id)
            except (BatchConflict, ComfyError) as error:
                problem = error
            finally:
                await self.refresh()
            saved = await self.history.get_batch(batch_id)
            new_outputs = saved["output_count"] - before["output_count"]
            result = {"id": batch_id, "status": saved["status"], "unknown_count": saved["unknown_count"],
                      "new_outputs": new_outputs}
            if isinstance(problem, ComfyError):
                warning = f"请检查原生成环境后点「重新核对」。{problem}"
                if not new_outputs:
                    raise ComfyError(warning) from problem
                result["warning"] = warning
            elif problem:
                if not new_outputs:
                    raise problem
                result["warning"] = str(problem)
            return result

    def _claim(self, entry, revision, queued, replacement, folder, cursor, confirmation):
        batch_id = entry["id"]
        with self.requests.transition([batch_id]) as db:
            row = next(iter(self.requests._recovery(batch_id)), None)
            if row is None:
                raise BatchConflict("批次已启动或已结束，请刷新队列")
            item = self._describe(row, verify_cursor=False)
            if item["restriction"]:
                raise BatchConflict(item["restriction"])
            if item["revision"] != revision or tuple(self.requests._read_progress(batch_id)) != cursor:
                raise BatchConflict("已找回原结果或批次状态已变化，请重新核对")
            if replacement:
                if not any(o["attempt_id"] == replacement and o["can_replace"] for o in item["attempts"]):
                    raise BatchConflict("原序号已经完成或曾补图，请重新核对")
            elif not item["can_resume"]:
                raise BatchConflict("没有尚未派发的序号")
            if queued and db.execute("SELECT COUNT(*) FROM batches WHERE status='queued'").fetchone()[0] >= MAX_QUEUE:
                raise BatchConflict("队列已满，请稍后继续")
            self.requests.model_consent.accept_continuation(db, entry, revision, replacement, confirmation)
            if folder is not None:
                entry["output_folder"] = self.history._reserve_random_folder(batch_id, folder)
                db.execute("UPDATE batch_requests SET output_folder=? WHERE batch_id=?", (entry["output_folder"], batch_id))
            db.execute("""UPDATE batches SET status=?,error='',updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                       ("queued" if queued else "running", batch_id))
            return counts(db, batch_id)

    async def resume(self, batch_id, revision, *, replacement=None, model_confirmation=""):
        manager = self.manager
        if not isinstance(revision, str) or not revision:
            raise BatchConflict("缺少批次版本，请刷新队列")
        epoch = manager._queue_epoch
        async with self.lock, manager._preflight_lock:
            manager._ensure_accepting()
            self._require_inactive(batch_id)
            entry = await self.requests.resume_input(batch_id)
            await manager._verify_environment(entry["environment_id"])
            try:
                await self._check(batch_id, replacing=replacement)
            except ComfyTransportError:
                if replacement:
                    raise
                # A history outage neither repeats nor frees the position. Fresh
                # work is allowed only if this peer can still prove its identity.
                await manager._verify_environment(entry["environment_id"])
            finally:
                await self.refresh()
            cursor = await self.requests._call(self.requests._read_progress, batch_id)
            position, session = await asyncio.to_thread(_restore_draw, batch_id, *cursor)
            source = await manager.attempts.read(replacement) if replacement else None
            if source is not None and source["batch_id"] != batch_id:
                raise BatchConflict("待补图的尝试与此批次不符")
            if source is not None and not isinstance(source["evidence"]["details"].get("resolved_selection"), dict):
                raise BatchConflict("原派发缺少抽选记录，无法补图。仍可核对原结果。")
            async with manager._start_lock:
                if epoch != manager._queue_epoch:
                    raise BatchConflict("队列已经清除，未继续批次")
                manager._ensure_accepting()
                queued = manager.active()
                if queued and len(manager.queue) >= MAX_QUEUE:
                    raise BatchConflict("队列已满，请稍后继续")
                folder = None
                if not queued and not entry["output_folder"] and entry["settings"]["workbench"] == "random":
                    folder = manager._random_folder()

                async def publish():
                    progress = await self.requests._call(
                        self._claim, entry, revision, queued, replacement, folder, cursor, model_confirmation,
                    )
                    entry["continuation"] = Continuation(
                        position, cursor[1:] if cursor[1] is not None else None, session, progress, source,
                    )
                    manager.recovery = [row for row in manager.recovery if row["id"] != batch_id]
                    return manager._publish(entry, {}, queued)

                return await finish_mutation(publish())
