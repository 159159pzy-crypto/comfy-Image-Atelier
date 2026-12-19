"""Stopping future sends must not erase a prior dispatch's unresolved receipt."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

from aiohttp import FormData

from anima_webui.comfy import ComfyExecutionError, ComfyTransportError
from test_batch_recovery import RecoveryFixture
from test_prompt_image_cache_api import source_image


class TerminalRecoveryTests(RecoveryFixture):
    async def check_only(self, batch_id, status, recovery=None):
        if recovery is None:
            recovery = (await (await self.client.get("/api/batches/current")).json())["recovery"]
        self.assertIn(batch_id, [entry["id"] for entry in recovery])
        item = next(entry for entry in recovery if entry["id"] == batch_id)
        self.assertEqual((item["status"], item["unknown_count"]), (status, 1))
        self.assertFalse(item["can_resume"])
        self.assertIsNone(item["next_sequence"])
        self.assertIn("仅", item["restriction"])
        pending, = item["attempts"]
        self.assertFalse(pending["can_replace"])
        await self.post(batch_id, "resume", 409, revision=item["revision"])
        await self.post(batch_id, "replace", 409, revision=item["revision"], attempt_id=pending["attempt_id"])

    async def verify_restart(self, batch_id, status, sent):
        await self.close()
        self.remote["remote-1"] = self.result("remote-1", count=2)
        self.lookups.clear()
        await self.start()
        after = await self.history.get_batch(batch_id)
        self.assertEqual((self.lookups, after["status"], after["completed"], after["output_count"],
                          after["unknown_count"]), (["remote-1"], status, 1, 2, 0))
        self.assertNotIn(batch_id, [item["id"] for item in self.manager.recovery])
        works = [row for row in (await self.history.list_images())["items"] if row["batch_id"] == batch_id]
        self.assertEqual(len(works), 2)
        self.assertTrue(all(row["preview"]["code"] == "unverified" for row in works))
        self.assertTrue(await self.history.delete_image(works[0]["id"]))
        await self.post(batch_id, "check")
        await self.close()
        await self.start()
        self.assertEqual(self.lookups, ["remote-1"])
        remaining = [row for row in (await self.history.list_images())["items"] if row["batch_id"] == batch_id]
        self.assertEqual([row["work_id"] for row in remaining], [works[1]["work_id"]])
        self.assertEqual((await self.history.get_batch(batch_id))["output_count"], 2)
        self.assertEqual(self.positions(), sent)

    async def test_resume_failure_in_a_different_slot_keeps_the_original_receipt_recoverable(self):
        self.missing = {1}
        batch_id = await self.cut(count=3)
        item = await self.recovery(batch_id)
        self.comfy.wait_for_history = AsyncMock(side_effect=ComfyExecutionError("second failed"))
        await self.post(batch_id, "resume", 201, revision=item["revision"])
        await self.manager.wait()
        await self.check_only(batch_id, "error")
        await self.verify_restart(batch_id, "error", [1, 2])

    async def queue_continuation(self):
        self.missing = {1}
        batch_id = await self.cut(count=3)
        item = await self.recovery(batch_id)
        self.delay.clear()
        self.release.clear()
        other = await self.submit("other")
        await asyncio.wait_for(self.delay.wait(), 4)
        queued = await self.post(batch_id, "resume", 201, revision=item["revision"])
        self.assertEqual(queued["status"], "queued")
        return other["id"], queued

    async def test_cancel_waiting_continuation_does_not_discard_the_old_unknown(self):
        try:
            _, queued = await self.queue_continuation()
            response = await self.client.delete("/api/batches/queue/" + queued["queue_id"])
            self.assertEqual(response.status, 200, await response.text())
        finally:
            self.release.set()
        await self.manager.wait()
        await self.check_only(queued["id"], "cancelled", (await response.json())["recovery"])
        await self.verify_restart(queued["id"], "cancelled", [1, 1])

    async def test_clear_queue_keeps_old_unknown_without_resuming_it(self):
        try:
            other, queued = await self.queue_continuation()
            self.comfy.cancel_prompt = AsyncMock()
            payload = await self.post(other, "stop")
        finally:
            self.release.set()
        await self.manager.wait()
        await self.check_only(queued["id"], "cancelled", payload["recovery"])
        self.remote["remote-1"] = self.result("remote-1", count=2)
        first, repeated = await asyncio.gather(*(self.post(queued["id"], "check") for _ in range(2)))
        self.assertEqual(sorted(reply["checked"]["new_outputs"] for reply in (first, repeated)), [0, 2])
        self.assertEqual(self.positions(), [1, 1])
        self.assertEqual((await self.history.get_batch(queued["id"]))["status"], "cancelled")

    async def test_later_failure_check_does_not_report_an_earlier_success_as_a_new_output(self):
        self.missing = {2}
        batch_id = await self.cut(count=2)
        self.remote["remote-2"] = self.result("remote-2", count=0)
        self.remote["remote-2"]["status"] = {"status_str": "error", "completed": False}
        reply = await self.post(batch_id, "check")
        self.assertEqual(reply["checked"], {"id": batch_id, "status": "error", "new_outputs": 0, "unknown_count": 0})
        self.assertEqual((await self.history.get_batch(batch_id))["output_count"], 1)
        self.assertEqual(self.positions(), [1, 2])

    async def test_stale_check_while_queued_cannot_overwrite_the_continuation_progress(self):
        try:
            _, queued = await self.queue_continuation()
            self.remote["remote-1"] = self.result("remote-1")
            await self.post(queued["id"], "check", 409)
            await self.post(queued["id"], "resume", 409, revision="stale")
            self.assertEqual((await self.history.get_batch(queued["id"]))["completed"], 0)
        finally:
            self.release.set()
        await self.manager.wait()
        await self.post(queued["id"], "check")
        self.assertEqual((await self.history.get_batch(queued["id"]))["completed"], 3)
        self.assertEqual(self.positions(), [1, 1, 2, 3])

    async def test_unknown_input_reference_is_not_released_when_its_replacement_stops(self):
        sources = {}
        for kind in ("prompt", "input"):
            data = FormData()
            data.add_field("image", source_image("green"), filename="source.png", content_type="image/png")
            uploaded = await self.client.post(f"/api/{kind}-images", data=data)
            self.assertEqual(uploaded.status, 201, await uploaded.text())
            sources[kind] = await uploaded.json()
        image_id = sources["input"]["id"]
        self.assertEqual(sources["prompt"]["id"], image_id)
        self.missing = {1}
        self.comfy.upload_image = AsyncMock(return_value="AnimaStudio/input.png")
        batch = await self.submit("input", workbench="single", generation_mode="img2img",
                                  single={"positive_prompt": "cube", "input_image_id": image_id})
        state = await self.manager.wait()
        self.assertEqual(state["status"], "unknown", state["error"])
        item = await self.recovery(batch["id"])
        self.delay.clear()
        self.release.clear()
        try:
            await self.post(batch["id"], "replace", 201, revision=item["revision"],
                            attempt_id=item["attempts"][0]["attempt_id"])
            await asyncio.wait_for(self.delay.wait(), 4)
            self.comfy.cancel_prompt = AsyncMock()
            await self.post(batch["id"], "stop")
        finally:
            self.release.set()
        self.assertEqual((await self.manager.wait())["status"], "stopped")
        cache = self.manager.imported_images.prompt_cache
        cache.clock = lambda: 4_200_000_000.0
        cache.max_bytes = 0
        result = await cache.run()
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["deleted_files"], 0)
        await self.check_only(batch["id"], "stopped")
        self.remote["remote-1"] = self.result("remote-1")
        await self.post(batch["id"], "check")
        self.assertEqual((await cache.run())["deleted_files"], 2)
        self.assertEqual((await self.client.get(sources["input"]["image_url"])).status, 200)
        self.assertEqual(self.positions(), [1, 1])

    async def two_unknown_receipts(self):
        self.missing = {1, 2}
        batch_id = await self.cut(count=2)
        item = await self.recovery(batch_id)
        await self.post(batch_id, "resume", 201, revision=item["revision"])
        self.assertEqual((await self.manager.wait())["unknown_count"], 2)
        self.lookups.clear()
        return batch_id

    async def mismatched_and_valid_receipts(self):
        batch_id = await self.two_unknown_receipts()
        self.remote["remote-1"] = deepcopy(self.result("remote-1"))
        self.remote["remote-1"]["prompt"][3]["atelier_attempt_id"] = "not-first"
        self.remote["remote-2"] = self.result("remote-2", count=2)
        return batch_id

    async def test_partial_check_reports_both_the_conflict_and_new_outputs(self):
        batch_id = await self.mismatched_and_valid_receipts()
        result = (await self.post(batch_id, "check"))["checked"]
        self.assertEqual((result["new_outputs"], result["unknown_count"]), (2, 1))
        self.assertIn("不符", result["warning"])
        await self.post(batch_id, "check", 409)
        self.assertEqual(self.positions(), [1, 2])
        self.assertEqual((await self.history.get_batch(batch_id))["output_count"], 2)

    async def test_outage_after_verified_receipt_keeps_the_outputs_visible_and_retryable(self):
        batch_id = await self.two_unknown_receipts()
        self.remote.update({key: self.result(key, count=2) for key in ("remote-1", "remote-2")})
        lookup = self.comfy.history_receipt

        async def interrupted(prompt_id):
            if prompt_id == "remote-2":
                raise ComfyTransportError("查证超时")
            return await lookup(prompt_id)

        self.comfy.history_receipt = interrupted
        reply = await self.post(batch_id, "check")
        checked = reply["checked"]
        self.assertEqual((checked["new_outputs"], checked["unknown_count"]), (2, 1))
        recovery, = reply["recovery"]
        for row in (reply["batch"], recovery, await self.history.get_batch(batch_id)):
            self.assertEqual((row["completed"], row["unknown_count"], row["output_count"]), (1, 1, 2))
        blocked = await self.post(batch_id, "check", 503)
        for reason in (checked["warning"], blocked["error"]):
            self.assertIn("查证超时", reason)
            self.assertIn("重新核对", reason)
        self.comfy.history_receipt = lookup
        finished = await self.post(batch_id, "check")
        self.assertEqual(finished["checked"]["new_outputs"], 2)
        current = finished["batch"]
        self.assertEqual((current["completed"], current["unknown_count"], current["output_count"]), (2, 0, 4))
        self.assertEqual(self.lookups, ["remote-1", "remote-2"])
        self.assertEqual(self.positions(), [1, 2])

    async def test_check_finishing_after_another_batch_starts_cannot_publish_old_counts_to_it(self):
        self.missing = {1}
        batch_id = await self.cut(count=1)
        self.remote["remote-1"] = self.result("remote-1", count=2)
        original = self.history.get_batch
        reading, proceed = asyncio.Event(), asyncio.Event()

        async def pause_read(key):
            saved = await original(key)
            if key == batch_id and not reading.is_set():
                reading.set()
                await proceed.wait()
            return saved

        self.history.get_batch = pause_read
        self.delay.clear()
        self.release.clear()
        checking = asyncio.create_task(self.post(batch_id, "check"))
        try:
            await asyncio.wait_for(reading.wait(), 5)
            fresh = await asyncio.wait_for(self.submit("fresh"), 5)
            await asyncio.wait_for(self.delay.wait(), 5)
            proceed.set()
            reply = await asyncio.wait_for(checking, 5)
            self.assertEqual(reply["checked"]["new_outputs"], 2)
            running = reply["batch"]
            self.assertEqual((running["id"], running["status"], running["completed"], running["output_count"]),
                             (fresh["id"], "running", 0, 0))
        finally:
            proceed.set()
            self.release.set()
            await asyncio.gather(checking, return_exceptions=True)
            await self.manager.wait()
        self.assertEqual(self.positions(), [1, 1])

    async def test_mismatched_first_receipt_does_not_block_a_later_verified_attempt_at_startup(self):
        batch_id = await self.mismatched_and_valid_receipts()
        await self.close()
        await self.start()
        self.assertEqual(self.lookups, ["remote-1", "remote-2"])
        item = await self.recovery(batch_id)
        self.assertEqual((item["completed"], item["output_count"], item["unknown_count"]), (1, 2, 1))
        self.assertEqual([row["sequence"] for row in item["attempts"]], [1])
        self.assertEqual(self.positions(), [1, 2])
