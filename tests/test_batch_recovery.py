"""Recovery can observe an accepted dispatch, but never repeat it implicitly."""
from __future__ import annotations

import asyncio
from contextlib import closing
import copy
import json
import shutil
import sqlite3
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from generation_client import approved_fixture_models

from anima_webui.comfy import ComfyResultUnavailable, ComfyTransportError
from anima_webui.data_pair import paired_directory
from anima_webui.workbench_directory import directory_writer
from anima_webui.server import create_app, HISTORY_KEY, MANAGER_KEY
from test_batch_admission import BatchFixture, GatedComfy


class RecoveryFixture(BatchFixture):
    async def start(self):
        self.client = None
        if not hasattr(self, "sent"):
            self.state_root = self.root / "independent-state"
            self.environment_id = "environment-original"
            self.sent, self.remote, self.lookups = [], {}, []
            self.missing = {6}
            self.delay, self.release = asyncio.Event(), asyncio.Event()
            self.release.set()

        self.comfy = GatedComfy()
        self.comfy.environment_id = self.environment_id

        async def submit(payload):
            self.sent.append(copy.deepcopy(payload))
            return f"remote-{len(self.sent)}"

        async def wait(prompt_id, **_):
            self.delay.set()
            await self.release.wait()
            if len(self.sent) in self.missing:
                raise ComfyResultUnavailable(prompt_id)
            return self.result(prompt_id)

        async def lookup(prompt_id):
            self.lookups.append(prompt_id)
            return copy.deepcopy(self.remote.get(prompt_id))

        self.comfy.submit = submit
        self.comfy.wait_for_history = wait
        self.comfy.history_receipt = lookup
        self.comfy.prompt_queued = AsyncMock(return_value=False)
        app = create_app(data_dir=self.data, comfy=self.comfy, anima_tools_dir=self.tools,
                         witness_root=self.state_root)
        self.manager = app[MANAGER_KEY]
        self.history = app[HISTORY_KEY]
        await approved_fixture_models(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    def result(self, prompt_id, count=1):
        index = int(prompt_id.split("-")[1])
        sent = self.sent[index - 1]
        return {"prompt": [index, prompt_id, sent["prompt"], sent["extra_data"]],
                "status": {"status_str": "success", "completed": True},
                "outputs": {"output": {"images": [
                    {"filename": f"render-{index}-{n}.png", "type": "output"} for n in range(count)]}}}

    def positions(self):
        return [item["extra_data"]["extra_pnginfo"]["anima_random_webui"]["sequence"] for item in self.sent]

    async def post(self, batch_id, action, status=200, **kwargs):
        response = await self.client.post(f"/api/batches/{batch_id}/{action}", json=kwargs)
        payload = await response.json()
        self.assertEqual(response.status, status, payload)
        return payload

    async def recovery(self, batch_id):
        payload = await (await self.client.get("/api/batches/current")).json()
        return next(item for item in payload["recovery"] if item["id"] == batch_id)

    async def cut(self, *, count=20):
        batch = await self.submit("cut", count=count, random_pose=True, pools={"pose": {"mode": "all"}},
                                  seeds={"sample_seed": 0, "prompt_seed": 23})
        status = await self.manager.wait()
        self.assertEqual(status["status"], "unknown")
        self.assertEqual(status["completed"], min(self.missing) - 1)
        return batch["id"]


class BatchRecoveryTests(RecoveryFixture):
    async def test_twenty_restart_skips_unknown_and_late_two_outputs_complete_once(self):
        batch_id = await self.cut()
        self.assertEqual(self.positions(), list(range(1, 7)))
        await self.close()
        await self.start()
        item = await self.recovery(batch_id)
        self.assertEqual((item["completed"], item["unknown_count"], item["next_sequence"]), (5, 1, 7))
        self.assertTrue(item["can_resume"])
        self.assertEqual(item["environment_id"], "environment-original")
        self.assertEqual(len(self.sent), 6)
        self.assertIn("remote-6", self.lookups)
        await self.post(batch_id, "resume", 201, revision=item["revision"])
        await self.manager.wait()
        item = await self.recovery(batch_id)
        self.assertEqual((item["completed"], item["unknown_count"], item["output_count"]), (19, 1, 19))
        self.assertEqual(self.positions(), list(range(1, 21)))
        self.assertFalse(item["can_resume"])
        self.remote["remote-6"] = self.result("remote-6", count=2)
        for _ in range(2):
            await self.post(batch_id, "check")
            status = await self.history.get_batch(batch_id)
            self.assertEqual((status["status"], status["completed"], status["output_count"]), ("completed", 20, 21))
        self.assertEqual(len(self.sent), 20)
        actual = (await self.history.list_images(limit=100))["items"]
        self.assertEqual(sum(row["sequence"] == 6 for row in actual), 2)
        self.assertTrue(all(row["original"]["status"] == "unverified" for row in actual if row["sequence"] == 6))
        self.assertTrue(all(row["original"]["status"] == "verified" for row in actual if row["sequence"] != 6))
        self.assertEqual((await self.manager.requests.progress(batch_id))[0], 20)

    async def test_manual_replacement_rechecks_and_keeps_the_old_sequence(self):
        self.missing = {1}
        batch_id = await self.cut(count=2)
        item = await self.recovery(batch_id)
        unresolved, = item["attempts"]
        self.assertTrue(unresolved["can_replace"])
        self.assertEqual(unresolved["sequence"], 1)
        command = {"revision": item["revision"], "attempt_id": unresolved["attempt_id"]}
        await self.post(batch_id, "replace", 201, **command)
        await self.manager.wait()
        self.assertIn("remote-1", self.lookups)
        self.assertEqual(self.positions(), [1, 1])
        self.assertEqual((await self.manager.requests.progress(batch_id))[0], 1)
        a, b = [submission["extra_data"]["extra_pnginfo"]["anima_random_webui"] for submission in self.sent]
        self.assertNotEqual(a["attempt_id"], b["attempt_id"])
        for key in ("resolved_selection", "positive_prompt", "negative_prompt", "prompt_seed", "sample_seed"):
            self.assertEqual(a[key], b[key], key)
        await self.post(batch_id, "replace", 409, **command)
        self.assertEqual(len(self.sent), 2)
        self.remote["remote-1"] = self.result("remote-1", count=2)
        await self.post(batch_id, "check")
        item = await self.recovery(batch_id)
        self.assertEqual((item["completed"], item["output_count"], item["unknown_count"]), (1, 3, 0))
        await self.post(batch_id, "resume", 201, revision=item["revision"])
        await self.manager.wait()
        self.assertEqual(self.positions(), [1, 1, 2])
        status = await self.history.get_batch(batch_id)
        self.assertEqual((status["status"], status["completed"], status["output_count"]), ("completed", 2, 4))

    async def test_late_result_found_at_manual_recheck_cancels_replacement(self):
        self.missing = {1}
        batch_id = await self.cut(count=1)
        item = await self.recovery(batch_id)
        self.remote["remote-1"] = self.result("remote-1")
        await self.post(batch_id, "replace", 409, revision=item["revision"],
                        attempt_id=item["attempts"][0]["attempt_id"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((await self.history.get_batch(batch_id))["status"], "completed")

    async def waiting_backup(self):
        self.missing = {1}
        self.release.clear()
        try:
            first = await self.submit("hold")
            await asyncio.wait_for(self.delay.wait(), 8)
            deferred = await self.submit("waiting", count=2, extra_prompt="fixture-private-prompt")
            self.assertEqual(deferred["status"], "queued")
            old = self.root / "earlier.sqlite3"
            with closing(sqlite3.connect(self.history.path)) as db, closing(sqlite3.connect(old)) as copy_db:
                db.backup(copy_db)
            return first, deferred, old
        except BaseException:
            self.release.set()
            raise

    async def restore_bytes(self, old):
        await self.close()
        file = self.history.path
        previous = file.stat()
        with file.open("r+b") as target:
            target.write(old.read_bytes())
            target.truncate()
        self.assertEqual(previous.st_ino, file.stat().st_ino)
        await self.start()

    async def assert_quarantined(self, batch_id):
        before = len(self.sent)
        item = await self.recovery(batch_id)
        self.assertFalse(item["can_resume"])
        self.assertIn("连续", item["restriction"])
        self.assertFalse(any(row["can_replace"] for row in item["attempts"]))
        await self.post(batch_id, "resume", 409, revision=item["revision"])
        self.assertEqual(len(self.sent), before)

    async def test_overwriting_same_file_with_undispatched_backup_does_not_grant_old_work(self):
        _, deferred, old = await self.waiting_backup()
        self.release.set()
        await self.manager.wait()
        self.assertEqual(self.positions(), [1, 1, 2])
        await self.restore_bytes(old)
        await self.assert_quarantined(deferred["id"])
        await self.submit("fresh")
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertEqual(len(self.sent), 4)
        outside = self.manager.requests.witness.path.read_bytes()
        for text in ("fixture-private-prompt", self.environment_id, str(self.data), deferred["request_id"]):
            self.assertNotIn(text.encode(), outside)

    async def test_queue_removal_also_retires_the_earlier_backup(self):
        _, deferred, old = await self.waiting_backup()
        try:
            response = await self.client.delete("/api/batches/queue/" + deferred["queue_id"])
            self.assertEqual(response.status, 200, await response.text())
        finally:
            self.release.set()
        await self.manager.wait()
        await self.restore_bytes(old)
        await self.assert_quarantined(deferred["id"])
        self.assertEqual(self.positions(), [1])

    async def test_clear_before_release_also_retires_the_earlier_backup(self):
        first, deferred, old = await self.waiting_backup()
        self.comfy.cancel_prompt = AsyncMock()
        try:
            reply = await self.client.post(f"/api/batches/{first['id']}/stop")
            self.assertEqual(reply.status, 200, await reply.text())
        finally:
            self.release.set()
        await self.manager.wait()
        await self.restore_bytes(old)
        await self.assert_quarantined(deferred["id"])
        await self.assert_quarantined(first["id"])
        self.assertEqual(self.positions(), [1])

    async def test_clone_at_a_different_location_cannot_inherit_send_permission(self):
        self.missing = {1}
        batch_id = await self.cut(count=2)
        await self.close()
        self.data = shutil.copytree(self.data, self.root / "copy")
        await self.start()
        await self.assert_quarantined(batch_id)
        self.assertEqual(len(self.sent), 1)

    async def test_legacy_pair_round_trip_invalidates_saved_permission(self):
        await self.close()
        self.data = self.root / "paired-data"
        self.data.mkdir()

        def select(target):
            with directory_writer(self.data), paired_directory(self.data, target, verify=True) as pair:
                return pair.storage

        before = select("current")
        await self.start()
        self.missing = {1}
        batch_id = await self.cut(count=2)
        await self.close()
        select("legacy")
        self.assertEqual(select("current"), before)
        await self.start()
        await self.assert_quarantined(batch_id)
        self.assertEqual(len(self.sent), 1)

    async def test_missing_external_state_prohibits_resume_without_blocking_new_batches(self):
        self.missing = {1}
        batch_id = await self.cut(count=2)
        file = self.manager.requests.witness.path
        await self.close()
        file.rename(file.with_suffix(".offline"))
        await self.start()
        await self.assert_quarantined(batch_id)
        await self.submit("new")
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertEqual(self.positions(), [1, 1])

    async def test_mismatched_environment_neither_reads_nor_sends(self):
        self.missing = {1}
        batch_id = await self.cut(count=2)
        await self.close()
        self.environment_id = "changed"
        await self.start()
        item = await self.recovery(batch_id)
        self.assertFalse(item["can_resume"])
        self.assertIn("原生成环境", item["restriction"])
        await self.post(batch_id, "resume", 503, revision=item["revision"])
        self.assertEqual(self.positions(), [1])
        self.assertFalse(self.lookups)

    async def test_unacknowledged_submission_consumes_position_and_never_guesses_an_id(self):
        submit = self.comfy.submit

        async def lose_response(payload):
            await submit(payload)
            raise ComfyTransportError("lost reply")

        self.missing = {1}
        self.comfy.submit = lose_response
        batch_id = await self.cut(count=2)
        await self.close()
        await self.start()
        item = await self.recovery(batch_id)
        unknown, = item["attempts"]
        self.assertFalse(unknown["prompt_id"])
        await self.post(batch_id, "resume", 201, revision=item["revision"])
        status = await self.manager.wait()
        self.assertEqual((status["completed"], status["unknown_count"]), (1, 1))
        self.assertEqual(self.positions(), [1, 2])
        self.assertEqual(self.lookups, [])

    async def test_queued_resume_and_draw_cursor_match_uninterrupted_batch(self):
        self.missing = {2}
        batch_id = await self.cut(count=5)
        await self.close()
        await self.start()
        self.delay.clear()
        self.release.clear()
        try:
            await self.submit("blocker")
            await asyncio.wait_for(self.delay.wait(), 8)
            item = await self.recovery(batch_id)
            second = await self.post(batch_id, "resume", 201, revision=item["revision"])
            self.assertEqual(second["status"], "queued")
            await self.post(batch_id, "resume", 409, revision=item["revision"])
        finally:
            self.release.set()
        await self.manager.wait()
        self.assertEqual(self.positions(), [1, 2, 1, 3, 4, 5])
        await self.submit("reference", count=5, random_pose=True, pools={"pose": {"mode": "all"}},
                          seeds={"sample_seed": 0, "prompt_seed": 23})
        await self.manager.wait()
        metadata = [item["extra_data"]["extra_pnginfo"]["anima_random_webui"] for item in self.sent]
        for actual, expected in zip(metadata[:2] + metadata[3:6], metadata[6:], strict=True):
            for field in ("resolved_selection", "positive_prompt", "prompt_seed", "sample_seed"):
                self.assertEqual(actual[field], expected[field], field)
        with closing(sqlite3.connect(self.history.path)) as db:
            prefixes = [json.loads(row[0])["output_prefix"] for row in db.execute(
                "SELECT evidence_json FROM batch_attempts WHERE batch_id=?", (batch_id,))]
        self.assertEqual(len(set(prefixes)), 5)
        self.assertEqual(len({prefix.rsplit("/", 1)[0] for prefix in prefixes}), 1)

    async def test_external_mark_committed_before_history_commit_cut_can_only_quarantine(self):
        self.missing.clear()
        before = self.root / "pre-dispatch.sqlite3"
        grant = self.manager.attempts.grant
        blocked = []

        def reject_commit(action, name, *args):
            if action == sqlite3.SQLITE_TRANSACTION and name == "COMMIT":
                blocked.append(True)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        async def fail_local_commit(*args, **kwargs):
            with closing(sqlite3.connect(self.history.path)) as db, closing(sqlite3.connect(before)) as target:
                db.backup(target)
            await self.history._call(self.history.connection.set_authorizer, reject_commit)
            try:
                await grant(*args, **kwargs)
            finally:
                await self.history._call(self.history.connection.set_authorizer, None)

        self.manager.attempts.grant = fail_local_commit
        batch = await self.submit("disconnected-commit")
        status = await self.manager.wait()
        self.assertEqual(blocked, [True])
        self.assertEqual(status["status"], "error")
        self.assertFalse(self.sent)
        self.assertEqual((await self.manager.requests.progress(batch["id"]))[0], 0)
        await self.restore_bytes(before)
        await self.assert_quarantined(batch["id"])

    async def test_concurrent_witness_writer_prevents_publication_and_send(self):
        original = self.manager.attempts.grant
        conflicts = []

        async def busy(*args, **kwargs):
            with closing(sqlite3.connect(self.manager.requests.witness.path)) as db:
                db.execute("BEGIN EXCLUSIVE")
                conflicts.append(True)
                await original(*args, **kwargs)

        self.manager.attempts.grant = busy
        batch = await self.submit("writer-busy")
        status = await self.manager.wait()
        self.assertEqual(conflicts, [True])
        self.assertEqual(status["status"], "error")
        self.assertFalse(self.sent)
        self.assertEqual((await self.manager.requests.progress(batch["id"]))[0], 0)

    async def test_inaccessible_witness_root_allows_new_work_but_never_enables_old_resume(self):
        await self.close()
        self.state_root = self.root / "not-a-directory"
        self.state_root.write_bytes(b"preserve")
        await self.start()
        self.missing = {1}
        batch_id = await self.cut(count=2)
        await self.close()
        await self.start()
        await self.assert_quarantined(batch_id)
        await self.submit("new-job")
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertEqual(self.positions(), [1, 1])
        self.assertEqual(self.state_root.read_bytes(), b"preserve")

    async def test_remote_can_arrive_after_replacement_click_but_before_its_grant(self):
        self.missing = {1}
        batch_id = await self.cut(count=1)
        item = await self.recovery(batch_id)

        async def arrives(prompt_id):
            self.lookups.append(prompt_id)
            if len(self.lookups) == 1:
                return None
            return self.result(prompt_id)

        self.comfy.history_receipt = arrives
        await self.post(batch_id, "replace", 201, revision=item["revision"],
                        attempt_id=item["attempts"][0]["attempt_id"])
        status = await self.manager.wait()
        self.assertEqual(self.lookups, ["remote-1", "remote-1"])
        self.assertEqual(self.positions(), [1])
        self.assertEqual((status["status"], status["completed"]), ("completed", 1))

    async def test_unrelated_late_result_does_not_authorize_a_replacement_or_history(self):
        self.missing = {1}
        batch_id = await self.cut(count=1)
        item = await self.recovery(batch_id)
        self.remote["remote-1"] = self.result("remote-1")
        self.remote["remote-1"]["prompt"][3]["atelier_attempt_id"] = "unrelated"
        await self.post(batch_id, "replace", 409, revision=item["revision"],
                        attempt_id=item["attempts"][0]["attempt_id"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual((await self.history.list_images())["total"], 0)

    async def test_recovery_shows_a_verified_late_failure_instead_of_claiming_unknown(self):
        self.missing = {1}
        batch_id = await self.cut(count=1)
        self.remote["remote-1"] = self.result("remote-1", count=0)
        self.remote["remote-1"]["status"] = {"status_str": "error", "completed": False}
        await self.post(batch_id, "check")
        item = await self.history.get_batch(batch_id)
        self.assertEqual((item["status"], item["unknown_count"], item["completed"]), ("error", 0, 0))
        self.assertEqual(len(self.sent), 1)

    async def test_an_invalid_cursor_is_reported_before_continuation_is_offered(self):
        self.missing = {1}
        batch_id = await self.cut(count=2)
        await self.close()
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("UPDATE batch_progress SET state_json='[]'")
        await self.start()
        item = await self.recovery(batch_id)
        self.assertFalse(item["can_resume"])
        self.assertIn("进度", item["restriction"])
        self.assertEqual(len(self.sent), 1)

    async def test_history_outage_cannot_reissue_an_unknown_slot_or_block_a_verified_fresh_position(self):
        self.missing = {1}
        batch_id = await self.cut(count=2)
        self.comfy.history_receipt = AsyncMock(side_effect=ComfyTransportError("history offline"))
        item = await self.recovery(batch_id)
        await self.post(batch_id, "replace", 503, revision=item["revision"],
                        attempt_id=item["attempts"][0]["attempt_id"])
        self.assertEqual(self.positions(), [1])
        await self.post(batch_id, "resume", 201, revision=item["revision"])
        status = await self.manager.wait()
        self.assertEqual((status["completed"], status["unknown_count"]), (1, 1))
        self.assertEqual(self.positions(), [1, 2])

    async def test_pointer_replaced_while_live_cannot_grant_even_a_new_batch(self):
        await self.close()
        self.data = self.root / "live-pair"
        self.data.mkdir()
        with directory_writer(self.data), paired_directory(self.data, "current", verify=True):
            pass
        await self.start()
        pointer = self.data / ".atelier-pairs/pair.json"
        substitute = pointer.with_name("restored.json")
        substitute.write_bytes(pointer.read_bytes())
        substitute.replace(pointer)
        await self.submit("after-switch", 409)
        self.assertFalse(self.sent)
