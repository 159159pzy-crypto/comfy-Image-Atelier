"""Wire-level tests for the two LoRA Manager metadata endpoints and shared feed."""
import asyncio
import unittest
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestServer

from anima_webui.comfy import ComfyClient, ComfyTransportError, ResourceScanError


def result(**values):
    return {"success": True, "total": 3, "processed": 2, "updated": 1, "failure_count": 0,
            "skipped_count": 2, "failures": [], **values}


START = {"status": "started", "total": 3, "handled": 1, "success": 0, "failure_count": 0, "skipped_count": 1}
STEP = {**START, "status": "processing", "handled": 2, "success": 1, "current_name": "one"}


class ManagerMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.progress = []
        self.socket = None
        self.frames = []
        self.disconnect = False
        self.redirect = False
        self.reply = result()
        self.cancel_reply = {"status": "success"}
        self.received = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.changed = asyncio.Event()

        async def request(req):
            self.requests.append((req.method, req.path_qs, await req.text()))
            if req.path == "/ws/fetch-progress":
                if self.redirect:
                    raise web.HTTPFound("/unexpected")
                ws = self.socket = web.WebSocketResponse()
                await ws.prepare(req)
                async for _ in ws:
                    pass
                return ws
            if req.path.endswith("/cancel-task"):
                return web.json_response(self.cancel_reply)
            if not req.path.endswith("/fetch-all-civitai"):
                raise web.HTTPNotFound()
            for event in self.frames:
                await self.socket.send_json(event)
            if self.disconnect:
                await self.socket.close()
            self.received.set()
            await self.release.wait()
            if isinstance(self.reply, web.Response):
                return self.reply
            return web.json_response(self.reply)

        app = web.Application()
        app.router.add_route("*", "/{any:.*}", request)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.client = ComfyClient(str(server.make_url("/")))
        self.addAsyncCleanup(self.client.close)
        self.addCleanup(self.release.set)

    def report(self, item):
        self.progress.append(item)
        if item["status"] in ("processing", "unavailable"):
            self.changed.set()

    async def fetch(self, kind="loras"):
        return await self.client.fetch_manager_metadata(kind, self.report)

    async def test_subscribes_before_post_and_only_finishes_on_http_receipt(self):
        self.frames = [START, STEP, {"status": "completed", "success": 300}]
        self.release.clear()
        task = asyncio.create_task(self.fetch())
        await asyncio.wait_for(self.changed.wait(), 3)
        self.assertFalse(task.done())
        self.assertEqual(self.progress, [
            {"status": "submitting"},
            {"status": "started", "handled": 1, "total": 3, "updated": 0, "failure_count": 0,
             "skipped_count": 1, "current_name": ""},
            {"status": "processing", "handled": 2, "total": 3, "updated": 1, "failure_count": 0,
             "skipped_count": 1, "current_name": "one"},
        ])
        self.release.set()
        summary = await task
        self.assertEqual(summary, {"status": "completed", "updated": 1, "total": 3, "processed": 2,
                                   "failure_count": 0, "skipped_count": 2, "unprocessed": 0,
                                   "message": "", "failures": []})
        self.assertEqual(self.requests, [("GET", "/ws/fetch-progress", ""),
                                         ("POST", "/api/lm/loras/fetch-all-civitai", "{}")])

    async def test_all_skipped_and_no_models(self):
        for count in (5, 0):
            self.reply = result(total=count, skipped_count=count, processed=0, updated=0)
            summary = await self.fetch("models")
            self.assertEqual(summary["status"], "completed")
            self.assertEqual(summary["unprocessed"], 0)
            self.assertEqual(self.requests[-1], ("POST", "/api/lm/checkpoints/fetch-all-civitai", "{}"))

    async def test_disconnect_and_other_task_progress_drop_to_indeterminate(self):
        for frames, disconnect in (([START], True), ([START, START], False), ([STEP], False),
                                   ([START, {**STEP, "total": 6}], False), ([START, []], False)):
            with self.subTest(frames=frames):
                self.frames, self.disconnect = frames, disconnect
                self.changed.clear()
                self.progress.clear()
                self.release.clear()
                task = asyncio.create_task(self.fetch())
                await asyncio.wait_for(self.changed.wait(), 3)
                self.assertEqual(self.progress[-1], {"status": "unavailable"})
                self.release.set()
                self.assertEqual((await task)["status"], "completed")

    async def test_redirected_feed_is_not_followed_and_progress_is_optional(self):
        self.redirect = True
        self.assertEqual((await self.fetch())["status"], "completed")
        self.assertEqual(self.progress, [{"status": "unavailable"}, {"status": "submitting"}])
        self.assertEqual(len(self.requests), 2)

    async def test_cancellation_during_handshake_stops_before_post(self):
        def cancelled(event):
            if event["status"] == "submitting":
                raise ResourceScanError("fetch_cancelled", "已停止获取")

        with self.assertRaises(ResourceScanError) as caught:
            await self.client.fetch_manager_metadata("loras", cancelled)
        self.assertEqual(caught.exception.code, "fetch_cancelled")
        self.assertEqual(self.requests, [("GET", "/ws/fetch-progress", "")])

    async def test_cancel_request_is_scoped_to_kind_and_does_not_finish_the_post(self):
        self.reply = result(success=False, total=8, message="Operation cancelled")
        self.release.clear()
        task = asyncio.create_task(self.fetch("models"))
        await asyncio.wait_for(self.received.wait(), 3)
        await self.client.cancel_manager_metadata("models")
        self.assertEqual(self.requests[-1], ("POST", "/api/lm/checkpoints/cancel-task", ""))
        self.assertFalse(task.done())
        self.release.set()
        summary = await task
        self.assertEqual((summary["status"], summary["unprocessed"]), ("cancelled", 5))
        self.cancel_reply = {"success": True}
        with self.assertRaises(ResourceScanError):
            await self.client.cancel_manager_metadata("loras")
        self.assertEqual(self.requests[-1], ("POST", "/api/lm/loras/cancel-task", ""))

    async def test_rate_limit_and_failure_details_exclude_raw_exceptions_and_paths(self):
        self.reply = result(success=False, total=7, skipped_count=1, failure_count=1,
                            message="Rate limit detected; 4 models skipped", failures=[
                                {"name": "C:/private/one", "error": "Rate limited token=private"}])
        summary = await self.fetch()
        self.assertEqual((summary["status"], summary["unprocessed"]), ("rate_limited", 4))
        self.assertEqual(summary["failures"][0]["name"], "one")
        self.assertIn("限流", summary["failures"][0]["error"])
        self.assertNotIn("private", str(summary))
        self.reply = result(skipped_count=1, failure_count=1, failures=[
            {"name": "x", "error": "Missing key: foo in model_data={'note': 'private'}"}])
        summary = await self.fetch()
        self.assertEqual(summary["status"], "completed")
        self.assertNotIn("private", str(summary))
        self.reply["failures"][0]["error"] = "Not found (file=one, sha256=ef429bc)"
        self.assertEqual((await self.fetch())["status"], "completed")
        self.reply["failures"][0]["error"] = "Error fetching metadata: Rate limited (file=one, sha256=abcdef)"
        self.assertEqual((await self.fetch())["status"], "rate_limited")

    async def test_requires_known_endpoint_and_consistent_receipt(self):
        for kind in ("checkpoints", "other"):
            with self.assertRaises(ValueError):
                await self.fetch(kind)
            with self.assertRaises(ValueError):
                await self.client.cancel_manager_metadata(kind)
        self.assertEqual(self.requests, [])
        for self.reply, code in (
            (web.Response(status=404), "fetch_unavailable"),
            (web.Response(status=429), "fetch_rate_limited"),
            (web.Response(status=302, headers={"Location": "/unexpected"}), "fetch_failed"),
            (web.Response(text="oops"), "fetch_failed"),
            ({"success": True}, "fetch_failed"),
            (result(updated=True), "fetch_failed"),
            (result(total=4), "fetch_failed"),
            (result(processed=0), "fetch_failed"),
            (result(skipped_count=-1), "fetch_failed"),
        ):
            with self.assertRaises(ResourceScanError) as caught:
                await self.fetch()
            self.assertEqual(caught.exception.code, code)
        self.assertNotIn("/unexpected", [path for _, path, _ in self.requests])

    async def test_network_timeout_has_a_distinct_code(self):
        error = ComfyTransportError("timeout")
        error.__cause__ = TimeoutError()
        self.client._json = AsyncMock(side_effect=error)
        with self.assertRaises(ResourceScanError) as caught:
            await self.fetch()
        self.assertEqual(caught.exception.code, "fetch_timeout")

    async def test_fetch_drains_an_older_classification_before_new_readback(self):
        pending = asyncio.get_running_loop().create_future()
        self.client._classification_pending["loras", True] = pending
        self.client._json = AsyncMock(return_value=result())
        task = asyncio.create_task(self.fetch())
        async with asyncio.timeout(3):
            while not self.client._json.await_count:
                await asyncio.sleep(0.001)
        self.assertFalse(task.done())
        pending.set_result({})
        self.assertEqual((await task)["status"], "completed")
