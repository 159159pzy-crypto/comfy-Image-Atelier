"""Only the authenticated owner may freeze one workbench before changing peers."""
from __future__ import annotations

import asyncio
import shutil
import sqlite3
import uuid
from contextlib import closing
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from generation_client import approved_fixture_models

from anima_webui.batch_requests import BatchConflict
from anima_webui.comfy import ComfyAborted, ComfyTransportError
from anima_webui.server import create_app, HISTORY_KEY, MANAGER_KEY
from test_batch_admission import BatchFixture, GatedComfy
from tests.test_data_pair import _switch


class WorkbenchSwitchTests(BatchFixture):
    async def start(self):
        self.client = None
        self.comfy = GatedComfy()
        self.comfy.environment_id = getattr(self, "peer", "peer-A")
        app = create_app(data_dir=self.data, comfy=self.comfy, anima_tools_dir=self.tools,
                         shutdown_token="owner-token", witness_root=self.root / "state")
        self.manager = app[MANAGER_KEY]
        self.history = app[HISTORY_KEY]
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        await approved_fixture_models(app)
        self.instance = (await self.health())["instance_id"]
        self.key = uuid.uuid4().hex

    async def health(self):
        return await (await self.client.get("/api/launcher-health")).json()

    async def switch(self, action="wait", expected=200, **changes):
        body = {"token": "owner-token", "instance_id": self.instance, "action": action, "switch_id": self.key}
        async with asyncio.timeout(3):
            response = await self.client.post("/api/launcher-switch", json={**body, **changes})
        result = await response.json()
        self.assertEqual(response.status, expected, result)
        if expected == 200:
            self.assertEqual((result["switch_id"], result["instance_id"]), (self.key, self.instance))
        return result

    async def test_owner_proof_and_single_switch_identity_gate_all_workbench_windows(self):
        self.assertTrue((await self.health())["switch_supported"])
        await self.switch(expected=403, token="incorrect")
        await self.switch(expected=409, instance_id=uuid.uuid4().hex)
        await self.switch(expected=400, switch_id="../wrong")
        await self.switch("unrelated", expected=400)
        self.assertIsNone((await self.health())["switch_id"])
        for _ in range(2):
            self.assertEqual((await self.switch())["status"], "ready")
        await self.switch(expected=409, switch_id=uuid.uuid4().hex)
        health = await self.health()
        self.assertEqual(health["switch_id"], self.key)
        for path in ("/api/config", "/api/status", "/api/batches/current"):
            status = await (await self.client.get(path)).json()
            self.assertEqual(status["library_id"], health["library_id"])
            self.assertEqual(status["switch_id"], self.key)
        self.assertTrue(health["capabilities"]["local_write"])
        self.assertFalse(health["capabilities"]["generate"])
        self.assertEqual((await self.client.get("/api/config")).status, 200)
        await self.submit("blocked", 409)
        self.assertFalse(self.comfy.submissions)
        self.assertEqual((await self.switch("cancel"))["status"], "cancelled")
        self.assertIsNone((await self.health())["switch_id"])
        self.comfy.release.set()
        await self.submit("after-cancel")
        self.assertEqual((await self.manager.wait())["status"], "completed")

    async def test_freeze_invalidates_slow_preparation_even_if_cancelled_before_review_returns(self):
        entered, release = asyncio.Event(), asyncio.Event()
        resolve = self.manager.resource_resolver

        async def gated(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            if "submission" in kwargs:
                entered.set()
                await release.wait()
            return result

        self.manager.resource_resolver = gated
        self.comfy.release.set()
        active = await self.submit("active", count=2)
        try:
            await asyncio.wait_for(entered.wait(), 8)
            waiting = await self.submit("waiting")
            self.assertEqual((await self.switch())["status"], "waiting")
            self.assertEqual((await self.history.get_batch(waiting["id"]))["status"], "paused")
            self.assertEqual((await self.switch("cancel"))["status"], "cancelled")
        finally:
            release.set()
        await self.manager.wait()
        self.assertFalse(self.comfy.submissions)
        self.assertEqual((await self.history.get_batch(active["id"]))["status"], "paused")
        self.assertEqual((await self.manager.requests.progress(active["id"]))[0], 0)
        self.assertEqual([row["id"] for row in self.manager.recovery], [active["id"], waiting["id"]])

    async def test_wait_only_finishes_granted_sequence_then_requires_original_peer_and_a_user_command(self):
        first = await self.submit("first", count=3)
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        second = await self.submit("second")
        frozen = await self.switch()
        self.assertEqual(frozen["status"], "waiting")
        self.assertEqual(frozen["attempt_id"], self.manager.state["attempt_id"])
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.switch())["status"], "ready")
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual((await self.history.get_batch(first["id"]))["completed"], 1)
        self.assertEqual((await self.history.get_batch(second["id"]))["status"], "paused")
        await self.close()
        self.peer = "peer-B"
        await self.start()
        for item in self.manager.recovery:
            self.assertFalse(item["can_resume"])
            response = await self.client.post(f"/api/batches/{item['id']}/resume", json={"revision": item["revision"]})
            self.assertEqual(response.status, 503)
        self.assertFalse(self.comfy.submissions)
        await self.close()
        self.peer = "peer-A"
        await self.start()
        first_saved, second_saved = self.manager.recovery
        self.assertEqual([first_saved["id"], second_saved["id"]], [first["id"], second["id"]])
        self.assertTrue(first_saved["can_resume"])
        self.assertTrue(second_saved["can_resume"])
        self.assertFalse(self.comfy.submissions)
        self.comfy.release.set()
        response = await self.client.post(f"/api/batches/{first['id']}/resume", json={"revision": first_saved["revision"]})
        self.assertEqual(response.status, 201, await response.text())
        self.assertEqual((await self.manager.wait())["completed"], 3)
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_stop_during_submit_waits_for_the_owned_id_and_never_clears_the_queue(self):
        original = self.comfy.submit

        async def submit(payload):
            await original(payload)
            self.comfy.entered.set()
            await self.comfy.release.wait()
            return "owned-prompt"

        self.comfy.submit = submit
        self.comfy.cancel_prompt = AsyncMock()
        self.comfy.prompt_queued = AsyncMock(return_value=False)
        self.comfy.interrupt = AsyncMock()
        self.comfy.wait_for_history = AsyncMock(side_effect=ComfyAborted("stop"))
        active = await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        waiting = await self.submit("waiting")
        try:
            target = (await self.switch())["attempt_id"]
            first = await self.switch("stop", attempt_id=target)
            self.assertEqual(first["status"], "waiting")
            self.assertEqual(first, await self.switch("stop", attempt_id=target))
            self.comfy.cancel_prompt.assert_not_awaited()
            self.assertEqual((await self.submit("waiting"))["id"], waiting["id"])
            self.assertEqual((await self.history.get_batch(active["id"]))["status"], "stopping")
            self.assertEqual((await self.history.get_batch(waiting["id"]))["status"], "paused")
        finally:
            self.comfy.release.set()
        self.assertEqual((await self.manager.wait())["status"], "stopped")
        self.assertEqual((await self.switch("stop", attempt_id=target))["status"], "ready")
        self.comfy.cancel_prompt.assert_awaited_once_with("owned-prompt")
        self.comfy.prompt_queued.assert_awaited_once_with("owned-prompt")
        self.comfy.interrupt.assert_not_awaited()
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertFalse(self.manager.recovery[0]["can_resume"])
        await self.switch("cancel")
        self.assertTrue(self.manager.recovery[0]["can_resume"])

    async def test_changed_peer_cannot_cancel_or_confirm_an_unresolved_attempt(self):
        async def interrupted(*_args, **_kwargs):
            self.comfy.entered.set()
            await self.comfy.release.wait()
            raise ComfyAborted("unconfirmed")

        self.comfy.wait_for_history = interrupted
        self.comfy.interrupt = AsyncMock()
        self.comfy.cancel_prompt = AsyncMock()
        self.comfy.history_receipt = AsyncMock()
        active = await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        self.comfy.environment_id = "peer-B"
        target = (await self.switch())["attempt_id"]
        await self.switch("stop", attempt_id=target)
        self.comfy.release.set()
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        self.assertEqual((await self.switch("stop", attempt_id=target))["status"], "unknown")
        capabilities = (await self.health())["capabilities"]
        self.assertFalse(capabilities["idle_shutdown"])
        self.assertFalse(capabilities["generate"])
        self.assertTrue(capabilities["creative_write"])
        with self.assertRaises(BatchConflict):
            await self.manager.begin_idle_shutdown(switch_id=self.key)
        path = f"/api/batches/{active['id']}/check"
        self.assertEqual((await self.client.post(path, json={})).status, 503)
        self.comfy.history_receipt.assert_not_awaited()
        self.comfy.cancel_prompt.assert_not_awaited()
        self.comfy.interrupt.assert_not_awaited()
        self.comfy.environment_id = "peer-A"
        submitted, = self.comfy.submissions
        self.comfy.history_receipt.return_value = {
            "prompt": [1, "prompt-id", submitted["prompt"], submitted["extra_data"]],
            "status": {"status_str": "success", "completed": True},
            "outputs": {"out": {"images": [{"filename": "late.png", "type": "output"}]}},
        }
        self.assertEqual((await self.client.post(path, json={})).status, 200)
        self.assertEqual((await self.switch())["status"], "ready")
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_a_failed_pause_is_never_acknowledged_or_partially_published(self):
        await self.submit("running")
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        kept = [await self.submit("first"), await self.submit("last")]
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("""CREATE TRIGGER fail_pause BEFORE UPDATE ON batches
                WHEN NEW.status='paused' AND OLD.request_key='last'
                BEGIN SELECT RAISE(ABORT,'refuse pause'); END""")
        await self.switch(expected=503)
        self.assertIsNone((await self.health())["switch_id"])
        self.assertFalse(self.manager.stop_requested)
        self.assertEqual([r["status"] for r in self.records()], ["running", "queued", "queued"])
        self.assertEqual([r["id"] for r in self.manager.queue], [r["id"] for r in kept])
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 3)

    async def test_shutdown_rechecks_the_same_switch_after_ready(self):
        self.assertEqual((await self.switch())["status"], "ready")
        with self.assertRaises(BatchConflict):
            await self.manager.begin_idle_shutdown()
        with self.assertRaises(BatchConflict):
            await self.manager.begin_idle_shutdown(switch_id=uuid.uuid4().hex)
        await self.switch("cancel")
        await self.switch("cancel")
        await self.switch(expected=409)
        with self.assertRaises(BatchConflict):
            await self.manager.begin_idle_shutdown(switch_id=self.key)
        self.assertFalse(self.manager.shutting_down)
        self.key = uuid.uuid4().hex
        self.assertEqual((await self.switch())["status"], "ready")
        await self.manager.begin_idle_shutdown(switch_id=self.key)
        self.assertTrue(self.manager.shutting_down)

    async def test_freeze_during_slow_dequeue_cannot_start_the_old_queue_head(self):
        entered, release = asyncio.Event(), asyncio.Event()
        waiting_input = self.manager.requests.waiting_input

        async def gated(*args, **kwargs):
            result = await waiting_input(*args, **kwargs)
            entered.set()
            await release.wait()
            return result

        self.manager.requests.waiting_input = gated
        await self.submit("running")
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        waiting = await self.submit("waiting")
        self.comfy.release.set()
        try:
            await asyncio.wait_for(entered.wait(), 8)
            frozen = await self.switch()
            await self.switch("stop", expected=409, attempt_id=uuid.uuid4().hex)
            self.assertNotIn("attempt_id", frozen)
            self.assertEqual(frozen["status"], "waiting")
        finally:
            release.set()
        await self.manager.wait()
        self.assertEqual((await self.switch())["status"], "ready")
        self.assertEqual((await self.history.get_batch(waiting["id"]))["status"], "paused")
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_delayed_admission_cannot_outlive_a_cancelled_switch(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.manager.recall

        async def gated(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        self.manager.recall = gated
        pending = asyncio.create_task(self.submit("delayed", 409))
        try:
            await asyncio.wait_for(entered.wait(), 8)
            await self.switch()
            await self.switch("cancel")
        finally:
            release.set()
        await pending
        self.assertFalse(self.comfy.submissions)
        self.assertFalse(self.records())

    async def test_reopening_past_unknown_does_not_target_or_repeat_it(self):
        self.comfy.wait_for_history = AsyncMock(side_effect=ComfyTransportError("lost"))
        await self.submit("prior")
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        await self.close()
        await self.start()
        self.comfy.cancel_prompt = AsyncMock()
        result = await self.switch()
        await self.switch("stop", expected=409, attempt_id=uuid.uuid4().hex)
        self.assertEqual(result["status"], "ready")
        self.assertNotIn("attempt_id", result)
        self.comfy.cancel_prompt.assert_not_awaited()
        self.assertFalse(self.comfy.submissions)
        self.assertTrue(self.manager.recovery[0]["attempts"])

    async def test_lost_receipt_reopens_in_the_real_pair_but_cannot_dispatch_in_an_earlier_copy(self):
        await self.close()
        current = _switch(self.data)
        backup = shutil.copytree(self.data, self.root / "earlier")
        await self.start()
        self.assertEqual(self.history.path.parent, current)
        library = self.history.library_id
        original = {"X-Atelier-Workbench": self.instance + ".0"}
        body = {"count": 1, "request_id": "lost-at-migration"}
        await self.submit("current")
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        response = await self.client.post("/api/batches", headers=original, json=body)
        self.assertEqual(response.status, 201, await response.text())
        first = await response.json()
        self.assertEqual(first["status"], "queued")
        self.assertEqual((await self.switch())["status"], "waiting")
        self.comfy.release.set()
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertEqual((await self.history.get_batch(first["id"]))["status"], "paused")
        self.assertEqual(len(self.comfy.submissions), 1)
        await self.close()

        for restored in (False, True):
            if restored:
                self.data = backup
            await self.start()
            self.assertEqual(self.history.library_id, library)
            for header in (original, {"X-Atelier-Workbench": "receipt-only"}):
                response = await self.client.post("/api/batches", headers=header, json=body)
                if restored:
                    self.assertEqual(response.status, 409, await response.text())
                    self.assertFalse(self.records())
                else:
                    self.assertEqual(response.status, 201, await response.text())
                    state = await response.json()
                    self.assertEqual((state["id"], state["recalled"], state["status"]),
                                     (first["id"], True, "paused"))
            self.assertFalse(self.comfy.submissions)
            self.assertFalse(self.manager.queue)
            if not restored:
                saved, = self.manager.recovery
                self.assertTrue(saved["can_resume"])
                self.comfy.release.set()
                response = await self.client.post(f"/api/batches/{first['id']}/resume",
                                                  json={"revision": saved["revision"]})
                self.assertEqual(response.status, 201, await response.text())
                self.assertEqual((await self.manager.wait())["status"], "completed")
                self.assertEqual(len(self.comfy.submissions), 1)
            await self.close()

    async def test_previous_window_cannot_send_a_stale_preflight_to_a_reopened_workspace(self):
        old_owner = {"X-Atelier-Workbench": self.instance + ".0"}
        self.comfy.release.set()
        for action in ("wait", "cancel", "reopen"):
            if action == "reopen":
                await self.close()
                self.peer = "peer-B"
                await self.start()
            else:
                await self.switch(action)
            response = await self.client.post("/api/batches", json={"count": 1, "request_id": action},
                                              headers=old_owner)
            self.assertEqual(response.status, 409, await response.text())
            self.assertFalse(self.records())
            self.assertFalse(self.comfy.submissions)

    async def test_switch_cuts_off_inflight_scans_before_readback_and_retains_local_editing(self):
        entered, release = asyncio.Event(), asyncio.Event()
        running = set()

        async def scan(kind):
            running.add(kind)
            if len(running) == 2:
                entered.set()
            await release.wait()

        self.comfy.scan_resources = scan
        body = {"instance_id": self.instance, "environment_id": self.comfy.environment_id,
                "switch_epoch": 0, "model_profile": "anima"}
        path = "/api/resources/scan"
        pending = [asyncio.create_task(self.client.post(path, json={**body, "kind": kind}))
                   for kind in ("models", "loras")]
        try:
            done, _ = await asyncio.wait([*pending, asyncio.create_task(entered.wait())],
                                         timeout=4, return_when=asyncio.FIRST_COMPLETED)
            self.assertTrue(entered.is_set(), [await task.result().text() for task in done if task in pending])
            await self.switch()
            replies = await asyncio.wait_for(asyncio.gather(*pending), 3)
            for response in replies:
                self.assertEqual(response.status, 409)
                self.assertEqual((await response.json())["code"], "scan_environment_changed")
            self.assertFalse(self.comfy.classification_calls)
            current = await (await self.client.get("/api/status")).json()
            self.assertTrue(current["capabilities"]["environment_reachable"])
            self.assertTrue(current["capabilities"]["creative_write"])
            self.assertFalse(current["capabilities"]["generate"])
            self.assertEqual(current["switch_id"], self.key)
            await self.switch("cancel")
            self.assertEqual((await self.client.post(path, json={**body, "kind": "models"})).status, 409)
            self.assertEqual((await self.health())["switch_epoch"], 2)
        finally:
            release.set()
            await asyncio.gather(*pending, return_exceptions=True)

    async def enqueue_tagger(self):
        image_id = "a" * 64
        settings = {"kind": "reverse", "method": "tagger", "image_id": image_id,
                    "model_profile": "anima", "workbench": "single", "tagger": {
                        "model": "local", "general_threshold": .3, "character_threshold": .5, "exclude_tags": ""}}
        self.manager.imported_images.read = AsyncMock(return_value={"id": image_id})
        self.manager.imported_images.upload_comfy = AsyncMock(return_value="tagger.png")
        self.manager._recognition_image = AsyncMock(return_value=b"fixture")
        self.manager.prompt_tagger.prepare = AsyncMock(return_value=settings)
        self.manager.prompt_tagger.transport = AsyncMock(return_value=settings)
        return await self.manager.start_reverse({k: v for k, v in settings.items() if k != "workbench"})

    async def test_switch_never_drops_or_starts_a_waiting_local_tagger(self):
        await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        tagger = await self.enqueue_tagger()
        waiting = await self.submit("waiting")
        response = await self.switch(expected=409)
        self.assertIn("反推", response["error"])
        self.assertIsNone((await self.health())["switch_id"])
        self.assertFalse(self.manager.stop_requested)
        self.assertEqual((await self.manager.prompt_jobs.get(tagger["id"]))["status"], "queued")
        self.assertEqual((await self.history.get_batch(waiting["id"]))["status"], "queued")
        await self.manager.cancel_prompt_preview(tagger["id"])
        await self.switch()
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.switch())["status"], "ready")
        self.assertEqual((await self.history.get_batch(waiting["id"]))["status"], "paused")
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_unverified_tagger_is_not_a_generation_stop_target(self):
        async def wait(*args, **kwargs):
            self.comfy.entered.set()
            await self.comfy.release.wait()
            raise ComfyTransportError("offline")

        self.comfy.wait_for_history = wait
        self.comfy.cancel_prompt = AsyncMock()
        await self.enqueue_tagger()
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        response = await self.switch()
        await self.switch("stop", expected=409, attempt_id=uuid.uuid4().hex)
        self.assertNotIn("attempt_id", response)
        self.assertEqual(response["status"], "waiting")
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.switch())["status"], "unknown")
        self.comfy.cancel_prompt.assert_not_awaited()

    async def test_receipt_reconciliation_precedes_a_stale_window_rejection(self):
        owner = {"X-Atelier-Workbench": self.instance + ".0"}
        body = {"request_id": "lost", "count": 1}
        self.comfy.release.set()
        receipt = await self.submit("lost")
        await self.manager.wait()
        await self.switch()
        await self.switch("cancel")
        retry = await self.client.post("/api/batches", json=body, headers=owner)
        self.assertEqual(retry.status, 201, await retry.text())
        self.assertEqual((await retry.json())["id"], receipt["id"])
        fresh = await self.client.post("/api/batches", json={**body, "request_id": "different"}, headers=owner)
        self.assertEqual(fresh.status, 409)
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_stop_requires_a_prior_freeze_and_the_same_explicit_attempt(self):
        self.comfy.cancel_prompt = AsyncMock()
        self.comfy.prompt_queued = AsyncMock(return_value=False)
        first = await self.submit("active", count=2)
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        queued = await self.submit("queued")
        target = self.manager.state["attempt_id"]
        await self.switch("stop", 409, attempt_id=target)
        self.assertIsNone((await self.health())["switch_id"])
        self.assertEqual((await self.history.get_batch(queued["id"]))["status"], "queued")
        self.assertEqual((await self.switch())["attempt_id"], target)
        await self.switch("stop", 409)
        await self.switch("stop", 409, attempt_id=uuid.uuid4().hex)
        await self.switch("stop", 409, attempt_id=target, switch_id=uuid.uuid4().hex)
        self.assertFalse(self.manager.stop_requested)
        self.assertEqual((await self.history.get_batch(first["id"]))["status"], "running")
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.switch("stop", attempt_id=target))["status"], "ready")
        self.assertEqual((await self.history.get_batch(queued["id"]))["status"], "paused")
        self.assertEqual(len(self.comfy.submissions), 1)
        await self.switch("cancel")
        self.comfy.entered.clear()
        self.comfy.release.clear()
        await self.submit("another")
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        await self.switch("stop", 409, attempt_id=target)
        self.key = uuid.uuid4().hex
        self.assertNotEqual((await self.switch())["attempt_id"], target)
        await self.switch("stop", 409, attempt_id=target)
        self.assertFalse(self.manager.stop_requested)
        self.comfy.cancel_prompt.assert_not_awaited()
        self.comfy.release.set()
        self.assertEqual((await self.manager.wait())["status"], "completed")
