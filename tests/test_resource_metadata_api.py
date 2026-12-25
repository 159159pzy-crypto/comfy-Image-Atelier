"""Exercise foreground metadata requests through the real Studio HTTP boundary."""
import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from test_server import APP_DIR, _write_fake_tools
from test_resource_resolution_api import InspectedComfy
from anima_webui.comfy import ComfyError, ResourceScanError
from anima_webui.server import MANAGER_KEY, create_app


PREFIX = "/api/resources/metadata/"
START = {"status": "started", "total": 4, "handled": 1, "updated": 0,
         "skipped_count": 1, "failure_count": 0, "current_name": ""}
RECEIPT = {"status": "completed", "total": 4, "processed": 3, "updated": 2,
           "skipped_count": 1, "failure_count": 1, "unprocessed": 0, "message": "",
           "failures": [{"name": "missing", "error": "资料来源未找到此模型"}]}


class ResourceMetadataApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.comfy = InspectedComfy()
        self.comfy.fetch_manager_metadata = AsyncMock(return_value=RECEIPT)
        self.comfy.cancel_manager_metadata = AsyncMock()
        app = create_app(app_dir=APP_DIR, data_dir=root / "data", comfy=self.comfy,
                         anima_tools_dir=_write_fake_tools(root))
        self.switch = app[MANAGER_KEY].switch
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        status = await (await self.client.get("/api/status")).json()
        self.identity = {key: status[key] for key in ("environment_id", "instance_id", "switch_epoch")}
        self.body = {**self.identity, "kind": "loras", "request_id": "a" * 32}

    async def post(self, action="fetch", **overrides):
        return await self.client.post(PREFIX + action, json={**self.body, **overrides})

    async def assert_error(self, response, status, code=None):
        self.assertEqual(response.status, status, await response.text())
        payload = await response.json()
        self.assertTrue(payload["error"])
        self.assertNotIn("result", payload)
        if code:
            self.assertEqual(payload["code"], code)

    @asynccontextmanager
    async def fetching(self, *, submit=True, receipt=RECEIPT, **overrides):
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(kind, report):
            if submit:
                report({"status": "submitting"})
                report(START)
            entered.set()
            await release.wait()
            if not submit:
                report({"status": "submitting"})
            return receipt

        peer = self.comfy.fetch_manager_metadata
        peer.side_effect = hold
        request = asyncio.create_task(self.post(**overrides))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            yield request, peer.await_args.args[1]
        finally:
            release.set()
            await asyncio.wait_for(request, 5)
            peer.side_effect = None

    async def test_only_explicit_same_origin_posts_with_current_identity_reach_plugin(self):
        for path in ("/api/resources?refresh=1", "/api/loras?refresh=1", "/api/resource-ownership?kind=loras"):
            self.assertEqual((await self.client.get(path)).status, 200)
        for action in ("fetch", "progress", "cancel"):
            self.assertEqual((await self.client.get(PREFIX + action)).status, 405)
            for headers, status in (({"Origin": "https://example.invalid"}, 403),
                                    ({"X-Atelier-Workbench": "stale.0"}, 409)):
                response = await self.client.post(PREFIX + action, json=self.body, headers=headers)
                await self.assert_error(response, status)
            for invalid in ({"kind": "vaes"}, {"kind": []}, {"request_id": "x" * 32},
                            {"request_id": "a" * 31}, {"environment_id": " "},
                            {"url": "https://example.invalid/"}, {"model_profile": "anima"}):
                await self.assert_error(await self.post(action, **invalid), 400)
            for invalid in ({"switch_epoch": False}, {"switch_epoch": 10}, {"instance_id": "old"}):
                await self.assert_error(await self.post(action, **invalid), 409, "scan_environment_changed")
        for key in self.body:
            partial = {k: v for k, v in self.body.items() if k != key}
            await self.assert_error(await self.client.post(PREFIX + "fetch", json=partial), 400)
        await self.assert_error(await self.post(environment_id="previous"), 409, "scan_environment_changed")
        self.comfy.fetch_manager_metadata.assert_not_awaited()
        self.comfy.cancel_manager_metadata.assert_not_awaited()

    async def test_only_active_request_observes_progress_and_receipt_is_authoritative(self):
        async with self.fetching() as (request, report):
            for action in ("progress", "cancel"):
                for stale in ({"kind": "models"}, {"request_id": "b" * 32}, {"environment_id": "old"}):
                    await self.assert_error(await self.post(action, **stale), 409, "fetch_inactive")
            step = {**START, "status": "processing", "handled": 2, "updated": 1, "current_name": "item"}
            for frame in (START, step, {"status": "unavailable"}):
                report(frame)
                self.assertEqual(await (await self.post("progress")).json(), {**self.body, "result": frame})
                self.assertFalse(request.done())
        self.assertEqual(await request.result().json(), {**self.body, "result": RECEIPT})
        for action in ("progress", "cancel"):
            await self.assert_error(await self.post(action), 409, "fetch_inactive")
        self.comfy.cancel_manager_metadata.assert_not_awaited()

    async def test_fetch_and_scan_exclude_each_other_across_the_shared_feed(self):
        async with self.fetching():
            for kind in ("models", "loras"):
                await self.assert_error(await self.post(kind=kind), 409, "scan_busy")
                scan = await self.client.post("/api/resources/scan", json={**self.identity, "kind": kind})
                await self.assert_error(scan, 409, "scan_busy")
        self.assertEqual(self.comfy.scan_calls, [])
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold_scan(kind):
            entered.set()
            await release.wait()

        self.comfy.scan_resources = hold_scan
        scan = asyncio.create_task(self.client.post("/api/resources/scan", json={**self.identity, "kind": "models"}))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            for kind in ("models", "loras"):
                await self.assert_error(await self.post(kind=kind), 409, "scan_busy")
        finally:
            release.set()
            self.assertEqual((await scan).status, 200)
        self.comfy.fetch_manager_metadata.assert_awaited_once()
        self.assertEqual((await self.post(kind="models")).status, 200)

    async def test_cancel_waits_for_receipt_and_only_stops_the_plugin_once(self):
        stopped = {**RECEIPT, "status": "cancelled", "processed": 1, "updated": 1,
                   "failure_count": 0, "unprocessed": 2, "failures": []}
        async with self.fetching(kind="models", receipt=stopped) as (request, _):
            for _ in range(2):
                response = await self.post("cancel", kind="models")
                self.assertEqual((await response.json())["result"], {"status": "cancelling"})
                self.assertFalse(request.done())
            self.comfy.cancel_manager_metadata.assert_awaited_once_with("models")
            await self.assert_error(await self.post(), 409, "scan_busy")
        self.assertEqual((await request.result().json())["result"], stopped)
        self.assertEqual((await self.post()).status, 200)

    async def test_cancel_during_handshake_prevents_submission_without_cancelling_another_job(self):
        async with self.fetching(submit=False) as (request, _):
            self.assertEqual((await (await self.post("progress")).json())["result"]["status"], "waiting")
            self.assertEqual((await self.post("cancel")).status, 200)
        await self.assert_error(request.result(), 409, "fetch_cancelled")
        self.comfy.cancel_manager_metadata.assert_not_awaited()
        self.assertEqual((await self.post()).status, 200)

    async def test_failed_cancel_does_not_replace_the_fetch_receipt_or_release_the_slot(self):
        self.comfy.cancel_manager_metadata.side_effect = ResourceScanError("fetch_cancel_failed", "取消失败")
        async with self.fetching() as (request, _):
            await self.assert_error(await self.post("cancel"), 502, "fetch_cancel_failed")
            await self.assert_error(await self.post(), 409, "scan_busy")
            self.assertFalse(request.done())
        self.assertEqual((await request.result().json())["result"], RECEIPT)
        self.assertEqual((await self.post()).status, 200)

    async def test_cancel_already_on_wire_blocks_a_new_fetch_even_after_receipt(self):
        started, finish, received = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def cancel(kind):
            started.set()
            await finish.wait()

        async def fetch(kind, report):
            report({"status": "submitting"})
            received.set()
            await started.wait()
            return RECEIPT

        self.comfy.cancel_manager_metadata.side_effect = cancel
        self.comfy.fetch_manager_metadata.side_effect = fetch
        original = asyncio.create_task(self.post())
        await asyncio.wait_for(received.wait(), 5)
        stop = asyncio.create_task(self.post("cancel"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            await self.assert_error(await self.post(request_id="b" * 32), 409, "scan_busy")
            self.assertFalse(original.done())
        finally:
            finish.set()
            await asyncio.wait_for(asyncio.gather(original, stop), 5)
        self.assertEqual((await original.result().json())["result"], RECEIPT)
        self.assertEqual((await self.post(request_id="b" * 32)).status, 200)

    async def test_cancel_still_verifying_environment_cannot_stop_the_next_request(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def verify(expected):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return expected

        try:
            async with self.fetching():
                self.comfy.verify_environment = verify
                cancel = asyncio.create_task(self.post("cancel"))
                await asyncio.wait_for(entered.wait(), 5)
            async with self.fetching(request_id="b" * 32):
                release.set()
                await self.assert_error(await cancel, 409, "fetch_inactive")
                self.comfy.cancel_manager_metadata.assert_not_awaited()
        finally:
            release.set()

    async def test_plugin_errors_release_the_slot_and_return_specific_statuses(self):
        peer = self.comfy.fetch_manager_metadata
        for code, status in (("fetch_rate_limited", 429), ("fetch_timeout", 504),
                             ("fetch_unavailable", 503), ("fetch_failed", 502)):
            peer.side_effect = ResourceScanError(code, "plugin") if code != "fetch_failed" else ComfyError("peer")
            await self.assert_error(await self.post(), status, code)
            await self.assert_error(await self.post("progress"), 409, "fetch_inactive")
        self.comfy.fetch_manager_metadata = None
        await self.assert_error(await self.post(), 503, "fetch_unavailable")
        self.comfy.fetch_manager_metadata = peer
        peer.side_effect = None
        self.assertEqual((await self.post()).status, 200)

    async def test_environment_change_discards_progress_cancel_and_completed_result(self):
        self.comfy.verify_environment = AsyncMock(side_effect=ComfyError("listener changed"))
        await self.assert_error(await self.post(), 409, "scan_environment_changed")
        self.comfy.fetch_manager_metadata.assert_not_awaited()
        del self.comfy.verify_environment
        async with self.fetching() as (request, _):
            self.comfy.environment_id = "replacement"
            for action in ("progress", "cancel"):
                await self.assert_error(await self.post(action), 409, "scan_environment_changed")
        await self.assert_error(request.result(), 409, "scan_environment_changed")
        self.comfy.cancel_manager_metadata.assert_not_awaited()
        self.assertEqual((await self.post(environment_id="replacement")).status, 200)

    async def test_launcher_switch_invalidates_inflight_fetch_and_old_epoch(self):
        switch_id = "c" * 32
        async with self.fetching() as (request, _):
            await self.switch.act(switch_id, "wait", lambda: False)
            await self.assert_error(await asyncio.wait_for(request, 5), 409, "scan_environment_changed")
            self.comfy.cancel_manager_metadata.assert_not_awaited()
        await self.switch.act(switch_id, "cancel", lambda: False)
        await self.assert_error(await self.post(), 409, "scan_environment_changed")
        self.assertEqual((await self.post(switch_epoch=self.switch.epoch)).status, 200)
