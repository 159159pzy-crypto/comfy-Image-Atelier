"""Durable ordering between a speculative draw, a stop, and a remote submission."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock

from anima_webui.batch_requests import BatchConflict, BatchRequests, BatchUnavailable
from anima_webui.comfy import ComfyAborted, ComfyError, ComfyExecutionError, ComfyTransportError
from anima_webui.history import HistoryStore
from test_batch_admission import BatchFixture


class BatchDispatchTests(BatchFixture):
    def attempts(self):
        with closing(sqlite3.connect(self.history.path, timeout=0.2)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM batch_attempts ORDER BY rowid")]

    async def test_environment_changes_after_resource_review_never_send_or_consume_a_draw(self):
        original = self.manager.resource_resolver

        async def revoke(*args, **kwargs):
            result = await original(*args, **kwargs)
            if "submission" in kwargs:
                self.comfy.environment_id = "other-identity"
            return result

        self.manager.resource_resolver = revoke
        self.comfy.release.set()
        first = await self.submit("swapped", random_pose=True, pools={"pose": {"mode": "all"}})
        await self.manager.wait()
        self.assertFalse(self.comfy.submissions)
        self.assertEqual((await self.manager.requests.progress(first["id"]))[0], 0)
        self.assertFalse(self.attempts())

    async def test_lost_submit_reply_is_not_a_failure_or_permission_to_resend(self):
        send = self.comfy.submit

        async def respond_then_disconnect(payload):
            await send(payload)
            raise ComfyTransportError("reply lost")

        self.comfy.submit = respond_then_disconnect
        first = await self.submit("lost", count=3, seeds={"sample_seed": 1, "prompt_seed": 2})
        result = await self.manager.wait()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(len(self.comfy.submissions), 1)
        attempt, = self.attempts()
        self.assertEqual(attempt["status"], "unknown")
        self.assertFalse(attempt["prompt_id"])
        self.assertEqual((await self.manager.requests.progress(first["id"]))[0], 1)
        await self.close()
        await self.start()
        recalled = await self.submit("lost", count=3, seeds={"sample_seed": 1, "prompt_seed": 2})
        self.assertEqual((recalled["id"], recalled["status"]), (first["id"], "unknown"))
        self.assertFalse(self.comfy.submissions)

    async def test_failed_clear_rolls_back_the_stop_and_keeps_the_same_live_queue(self):
        first = await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        waiting = await self.submit("queued")
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("""CREATE TRIGGER reject_clear BEFORE UPDATE ON batches WHEN NEW.status='cancelled'
                          BEGIN SELECT RAISE(ABORT,'refuse clear'); END""")
        with self.assertRaises(BatchUnavailable):
            await self.manager.request_stop(first["id"])
        self.assertFalse(self.manager.stop_requested)
        self.assertEqual(self.manager.state["status"], "running")
        self.assertEqual([row["id"] for row in self.manager.queue], [waiting["id"]])
        self.assertEqual([row["status"] for row in self.records()], ["running", "queued"])
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_legacy_without_targeted_cancel_never_interrupts_an_unrelated_job(self):
        self.comfy.interrupt = AsyncMock()
        self.comfy.prompt_queued = AsyncMock(return_value=False)
        with self.assertRaises(ComfyError):
            await self.manager._cancel_current_prompt("own-id", "generation")
        self.comfy.interrupt.assert_not_awaited()

    async def reopen_checkpoint(self, name):
        """An independent process opening only bytes committed at this precise boundary."""
        copy = self.root / name
        copy.mkdir()
        with closing(sqlite3.connect(self.history.path)) as db, closing(sqlite3.connect(copy / "history.sqlite3")) as target:
            db.backup(target)
        marker = ".history.sqlite3.atelier"
        (copy / marker).write_bytes((self.data / marker).read_bytes())
        reopened = HistoryStore(copy / "history.sqlite3")
        self.addAsyncCleanup(reopened.close)
        return reopened

    async def test_remote_boundary_has_the_draw_both_seeds_and_proof_before_any_send(self):
        submit = self.comfy.submit
        sampled = {}

        async def inspect(payload):
            attempt, = self.attempts()
            sampled["before"] = attempt
            sampled["read"] = await self.manager.attempts.read(attempt["attempt_id"])
            sampled["before_db"] = await self.reopen_checkpoint("before-ack")
            sampled["progress"] = await self.manager.requests.progress(attempt["batch_id"])
            return await submit(payload)

        self.comfy.submit = inspect
        first = await self.submit("one", seeds={"sample_seed": 0, "prompt_seed": 9},
                                  random_pose=True, pools={"pose": {"mode": "all"}})
        await asyncio.wait_for(self.comfy.entered.wait(), 5)
        before = sampled["before"]
        self.assertEqual((before["batch_id"], before["status"], before["sequence"]), (first["id"], "sending", 1))
        self.assertEqual((before["sample_seed"], before["prompt_seed"]), (0, 9))
        self.assertFalse(before["prompt_id"])
        self.assertEqual(sampled["progress"][0], 1)
        self.assertTrue(sampled["progress"][1].recent_updates())
        proof = json.loads(before["evidence_json"])
        self.assertEqual(proof["attempt_id"], self.comfy.submissions[0]["extra_data"]["atelier_attempt_id"])
        self.assertEqual(sampled["read"]["status"], "sending")
        frozen = sampled["read"]["evidence"]
        self.assertEqual(frozen["attempt_id"], proof["attempt_id"])
        self.assertTrue(frozen["details"]["resolved_selection"]["pose"])
        self.assertTrue(frozen["details"]["positive_prompt"])
        metadata = self.comfy.submissions[0]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
        self.assertEqual(frozen["details"]["resolved_selection"], metadata["resolved_selection"])
        self.assertEqual(frozen["details"]["positive_prompt"], metadata["positive_prompt"])
        self.assertEqual(len(proof["graph_digest"]), 64)
        self.assertNotIn("client_id", proof)
        after = await self.manager.attempts.read(before["attempt_id"])
        self.assertEqual((after["status"], after["prompt_id"]), ("submitted", "prompt-id"))
        for database, prompt_id in ((sampled["before_db"], None), (await self.reopen_checkpoint("waiting"), "prompt-id")):
            batch = await database.get_batch(first["id"])
            self.assertEqual((batch["status"], batch["completed"]), ("unknown", 0))
            with closing(sqlite3.connect(database.path)) as db:
                self.assertEqual(db.execute("SELECT status,prompt_id FROM batch_attempts").fetchall(),
                                 [("unknown", prompt_id)])
            recovery, = await BatchRequests(database).recovery()
            self.assertEqual(recovery["unknown_count"], 1)
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(self.attempts()[0]["status"], "completed")
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_stop_after_grant_before_reply_cancels_only_that_attempt_when_id_arrives(self):
        sent, reply = asyncio.Event(), asyncio.Event()
        submit = self.comfy.submit

        async def delayed(payload):
            remote_id = await submit(payload)
            sent.set()
            await reply.wait()
            return remote_id

        self.comfy.submit = delayed
        self.comfy.wait_for_history = AsyncMock(side_effect=ComfyAborted("cancelled"))
        self.comfy.cancel_prompt = AsyncMock()
        self.comfy.prompt_queued = AsyncMock(return_value=False)
        first = await self.submit("sent", count=2)
        await asyncio.wait_for(sent.wait(), 4)
        stopped = await asyncio.wait_for(self.manager.request_stop(first["id"]), 2)
        self.assertEqual(stopped["status"], "stopping")
        self.comfy.cancel_prompt.assert_not_awaited()
        self.assertEqual(self.attempts()[0]["cancel_requested"], 1)
        reply.set()
        state = await self.manager.wait()
        self.assertEqual(state["status"], "stopped")
        self.comfy.cancel_prompt.assert_awaited_once_with("prompt-id")
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(self.attempts()[0]["status"], "cancelled")
        self.assertEqual((await self.manager.requests.progress(first["id"]))[0], 1)

    async def test_unconfirmed_cancellation_pauses_preserved_queue_without_memory_cleanup(self):
        self.comfy.cancel_prompt = AsyncMock(side_effect=ComfyError("offline"))
        self.comfy.cleanup_memory = AsyncMock()
        self.comfy.queue_idle = AsyncMock(return_value=True)

        async def waiting(*args, **kwargs):
            self.comfy.entered.set()
            await self.comfy.release.wait()
            raise ComfyAborted("cancel requested")

        self.comfy.wait_for_history = waiting
        first = await self.submit("unknown-stop")
        await asyncio.wait_for(self.comfy.entered.wait(), 5)
        second = await self.submit("keep")
        await self.manager.request_stop(first["id"], clear_queue=False)
        self.comfy.release.set()
        state = await self.manager.wait()
        self.assertEqual((state["status"], state["cancel_state"]), ("unknown", "unconfirmed"))
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(self.attempts()[0]["status"], "unknown")
        self.assertEqual((await self.history.get_batch(second["id"]))["status"], "paused")
        self.comfy.cleanup_memory.assert_not_awaited()

    async def test_stop_precedes_a_concurrent_slow_admission_and_invalidates_it(self):
        first = await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        checking, release = asyncio.Event(), asyncio.Event()
        original = self.manager.resource_resolver

        async def blocked(*args, **kwargs):
            checking.set()
            await release.wait()
            return await original(*args, **kwargs)

        self.manager.resource_resolver = blocked
        preparing = asyncio.create_task(self.manager.start({"count": 1}))
        await asyncio.wait_for(checking.wait(), 4)
        try:
            await asyncio.wait_for(self.manager.request_stop(first["id"]), 2)
        finally:
            release.set()
        with self.assertRaises(BatchConflict):
            await preparing
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(len(self.records()), 1)

    async def test_remove_while_checking_queue_head_cannot_resurrect_the_entry(self):
        await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        waiting = await self.submit("waiting")
        checking, release = asyncio.Event(), asyncio.Event()
        read = self.manager.requests.waiting_input

        async def blocked(*args, **kwargs):
            entry = await read(*args, **kwargs)
            checking.set()
            await release.wait()
            return entry

        self.manager.requests.waiting_input = blocked
        self.comfy.release.set()
        await asyncio.wait_for(checking.wait(), 4)
        try:
            self.assertTrue(await asyncio.wait_for(self.manager.remove_queued(waiting["queue_id"]), 2))
        finally:
            release.set()
        await self.manager.wait()
        self.assertEqual((await self.history.get_batch(waiting["id"]))["status"], "cancelled")
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(len(self.attempts()), 1)

    async def test_attempt_insert_failure_rolls_back_draw_and_never_sends(self):
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("""CREATE TRIGGER reject_attempt BEFORE INSERT ON batch_attempts
                          BEGIN SELECT RAISE(ABORT,'refuse attempt'); END""")
        self.comfy.release.set()
        first = await self.submit("disk", random_pose=True, pools={"pose": {"mode": "all"}})
        self.assertEqual((await self.manager.wait())["status"], "error")
        self.assertFalse(self.comfy.submissions)
        self.assertFalse(self.attempts())
        self.assertEqual((await self.manager.requests.progress(first["id"]))[0], 0)
        self.assertFalse(self.manager.draw_store.snapshot())

    async def test_replies_from_another_prompt_or_attempt_never_create_artwork(self):
        self.comfy.release.set()
        outputs = {"save": {"images": [{"filename": "unexpected.png", "type": "output"}]}}
        for index, prompt in enumerate(([0, "someone-else"], [0, "prompt-id", {}, {"atelier_attempt_id": "other"}])):
            self.comfy.wait_for_history = AsyncMock(return_value={"outputs": outputs, "prompt": prompt})
            await self.submit(f"wrong-{index}")
            self.assertEqual((await self.manager.wait())["status"], "unknown")
            self.assertEqual(self.attempts()[-1]["status"], "unknown")
        self.assertEqual((await self.history.list_images())["total"], 0)
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_definite_execution_failure_is_distinct_from_unknown_results(self):
        self.comfy.wait_for_history = AsyncMock(side_effect=ComfyExecutionError("node rejected"))
        await self.submit("failed")
        self.assertEqual((await self.manager.wait())["status"], "error")
        self.assertEqual(self.attempts()[0]["status"], "failed")
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_progress_edited_without_marker_cannot_be_silently_overwritten_at_grant(self):
        resolve = self.manager.resource_resolver

        async def edit(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            if "submission" in kwargs:
                with closing(sqlite3.connect(self.history.path)) as db, db:
                    db.execute("UPDATE batch_progress SET state_json='[]'")
            return result

        self.manager.resource_resolver = edit
        self.comfy.release.set()
        first = await self.submit("edited")
        result = await self.manager.wait()
        self.assertEqual(result["status"], "error")
        self.assertFalse(self.comfy.submissions)
        self.assertFalse(self.attempts())
        with self.assertRaises(BatchConflict):
            await self.manager.requests.progress(first["id"])

    async def test_lost_intermediate_attempt_prevents_resume_even_if_latest_still_exists(self):
        self.comfy.release.set()
        first = await self.submit("history", count=2)
        result = await self.manager.wait()
        self.assertEqual(result["status"], "completed")
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("DELETE FROM batch_attempts WHERE sequence=1")
        self.assertEqual(len(self.attempts()), 1)
        for read in (self.manager.requests.resume_input, self.manager.requests.progress):
            with self.assertRaises(BatchConflict):
                await read(first["id"])

    async def test_ack_failure_retains_known_remote_id_for_manual_verification(self):
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("""CREATE TRIGGER refuse_ack BEFORE UPDATE ON batch_attempts WHEN NEW.status='submitted'
                          BEGIN SELECT RAISE(ABORT,'ack failed'); END""")
        self.comfy.release.set()
        await self.submit("ack-failed", count=2)
        result = await self.manager.wait()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(len(self.comfy.submissions), 1)
        attempt, = self.attempts()
        self.assertTrue(result["prompt_id"])
        self.assertEqual((attempt["status"], attempt["prompt_id"]), ("unknown", result["prompt_id"]))

    async def test_resource_version_invalidated_during_environment_recheck_sends_nothing(self):
        prepare = self.manager.requests.prepare_draw
        epoch = 1
        self.comfy.classification_generation = lambda kind: epoch
        resolve = self.manager.resource_resolver

        async def reviewed(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            if "submission" in kwargs:
                result["resources"].append({"kind": "models", "name": "base", "field": "base",
                                            "fingerprint": "v2:known"})
            return result

        async def superseded(*args, **kwargs):
            nonlocal epoch
            record = await prepare(*args, **kwargs)
            if args[1]:
                epoch += 1
            return record

        self.manager.resource_resolver = reviewed
        self.manager.requests.prepare_draw = superseded
        self.comfy.release.set()
        first = await self.submit("expired")
        result = await self.manager.wait()
        self.assertEqual(result["status"], "error")
        self.assertIn("资源", result["error"])
        self.assertFalse(self.comfy.submissions)
        self.assertEqual((await self.manager.requests.progress(first["id"]))[0], 0)
