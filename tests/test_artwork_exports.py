"""Export lifecycle, resource ownership and native HTTP attachment contracts."""
import asyncio
import errno
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, PngImagePlugin

from anima_webui import artwork_exports as exports
from anima_webui.artwork_originals import original_receipt
from anima_webui.comfy import ComfyImageReadError
from anima_webui.server import _json_body, error_middleware


def png():
    out = io.BytesIO()
    tag = PngImagePlugin.PngInfo()
    tag.add_text("workflow", "private generation settings")
    Image.new("RGBA", (3, 4), (80, 1, 2, 40)).save(out, format="PNG", pnginfo=tag)
    return out.getvalue()


class Originals:
    def __init__(self):
        self.environment_id = "owned"
        self.records = {}
        self.data = {}
        self.transient = set()
        self.reads = []
        self.blocked = None
        self.entered = asyncio.Event()
        self.closed = asyncio.Event()

    def add(self, image_id, filename, body):
        self.records[image_id] = {"id": image_id, "filename": filename, "subfolder": "生成目录", "type": "output"}
        record = self.records[image_id]
        digest = hashlib.sha256(body).hexdigest()
        record["original"] = original_receipt(record, self.environment_id, len(body), digest)
        record["artwork_ref"] = f"{'a' * 32}.{image_id:032x}.{digest}"
        self.data[image_id] = body

    async def get_image_file(self, image_id):
        return self.records[image_id]

    async def stream_image(self, record, *, max_bytes, timeout):
        image_id = record["id"]
        self.reads.append(image_id)
        if image_id in self.transient:
            raise ComfyImageReadError("ComfyUI 暂时不可用", retryable=True)
        data = self.data[image_id]
        try:
            for offset in range(0, len(data), 64 * 1024):
                yield data[offset:offset + 64 * 1024]
                if image_id == self.blocked:
                    self.entered.set()
                    await asyncio.Event().wait()
        finally:
            self.closed.set()


class ExportServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = Originals()
        self.manager = SimpleNamespace(shutting_down=False, _start_lock=asyncio.Lock())
        self.service = exports.ArtworkExportService(self.root, self.source, self.source, self.manager)
        await self.service.start()
        self.addAsyncCleanup(self.service.close)
        app = web.Application(middlewares=[error_middleware])
        exports.register_export_routes(app, self.service, _json_body)
        self.browser = TestClient(TestServer(app))
        await self.browser.start_server()
        self.addAsyncCleanup(self.browser.close)
        self.body = png()

    async def submit(self, ids, kind="batch", mode="original"):
        references = {str(i): self.source.records.get(i, {}).get("artwork_ref", f"{'a' * 32}.{i:032x}.{'0' * 64}")
                      for i in ids}
        result = await self.browser.post("/api/exports", json={"kind": kind, "image_ids": ids, "mode": mode,
                                                              "artworks": references})
        payload = await result.json()
        self.assertEqual(result.status, 202, payload)
        return self.service.jobs[payload["id"]]

    async def finish(self, job):
        await asyncio.wait_for(job.worker, 6)
        return job.snapshot()

    async def test_native_original_single_and_verified_clean_copy(self):
        self.source.add(1, "作品 #100.png", self.body)
        for mode in ("original", "clean"):
            job = await self.submit([1], "single", mode)
            state = await self.finish(job)
            self.assertEqual((state["kind"], state["image_id"], state["succeeded"]), ("single", 1, 1))
            result = await self.browser.get(state["download_url"])
            self.assertEqual(result.status, 200)
            self.assertEqual(result.content_type, "image/png")
            self.assertEqual(result.content_disposition.filename, "作品 #100.png")
            data = await result.read()
            if mode == "original":
                self.assertEqual(data, self.body)
            else:
                self.assertNotIn(b"workflow", data)
                with Image.open(io.BytesIO(data)) as im:
                    self.assertEqual(im.getpixel((0, 0)), (80, 1, 2, 40))
        self.assertEqual(len((await (await self.browser.get("/api/exports")).json())["tasks"]), 2)

    async def test_partial_zip_names_manifest_and_retry_keep_parent(self):
        self.assertEqual(exports.safe_filename("../CON.png", 1), "_CON.png")
        for name in ("CONIN$", "conout$.png", "COM².jpg", "lpt¹", "CON .jpeg"):
            self.assertEqual(exports.safe_filename(name, 1), "_" + name)
        self.assertEqual(exports.safe_filename("COM10.jpg", 1), "COM10.jpg")
        records = ((1, "_CON.png"), (2, "_con.PNG"), (3, "_con-2.png"), (4, "失败清单.json"),
                   (5, "不可读取.png"), (8, "损坏.png"))
        self.source.add(3, records[2][1], self.body)
        for image_id, name in records:
            self.source.add(image_id, name, b"broken" if image_id == 8 else self.body)
        self.source.transient.add(5)
        job = await self.submit([1, 3, 2, 4, 5, 99, 8, 1], mode="clean")
        state = await self.finish(job)
        self.assertEqual((state["status"], state["processed"], state["succeeded"], state["failed"]), ("ready", 7, 4, 3))
        expected = ["_CON.png", "_con-2.png", "_con-2-2.PNG", "失败清单-4.json", exports.MANIFEST]
        response = await self.browser.get(state["download_url"])
        original_zip = await response.read()
        with zipfile.ZipFile(io.BytesIO(original_zip)) as zf:
            self.assertEqual(zf.namelist(), expected)
            self.assertIsNone(zf.testzip())
            report = json.loads(zf.read(exports.MANIFEST))
            self.assertEqual([r["image_id"] for r in report], [5, 99, 8])
            self.assertTrue(all(set(r) == {"image_id", "filename", "reason"} for r in report))
            self.assertNotIn(b"workflow", zf.read("_CON.png"))
        self.source.transient.clear()
        retry = await self.browser.post(f"/api/exports/{job.id}/retry", json={})
        retry_job = self.service.jobs[(await retry.json())["id"]]
        self.assertEqual((retry_job.ids, retry_job.mode), ((5,), "clean"))
        await self.finish(retry_job)
        self.assertEqual(retry_job.status, "ready")
        self.assertEqual(await (await self.browser.get(state["download_url"])).read(), original_zip)

    async def test_export_rejects_anonymous_changed_and_unverifiable_originals(self):
        self.source.add(1, "a.png", self.body)
        anonymous = await self.browser.post("/api/exports", json={"kind": "single", "image_ids": [1]})
        self.assertEqual(anonymous.status, 409)
        self.assertEqual((await anonymous.json())["code"], "artwork_changed")
        self.source.add(2, "b.png", self.body)
        self.source.add(3, "c.png", self.body)
        self.source.records[2]["filename"] = "../outside.png"
        self.source.records[3]["original"] = {}
        self.source.data[1] = self.body[:-1] + b"!"
        for mode in ("original", "clean"):
            self.source.reads.clear()
            job = await self.submit([1, 2, 3], mode=mode)
            result = await self.finish(job)
            self.assertEqual(result["failed"], 3)
            self.assertEqual(self.source.reads, [1])
            self.assertIsNone(result["download_url"])
            self.assertFalse(list(self.service.directory.iterdir()))

    async def test_retry_cannot_pick_up_a_different_artwork_or_changed_environment(self):
        self.source.add(1, "a.png", self.body)
        self.source.add(2, "b.png", self.body)
        self.source.transient.add(1)
        self.source.transient.add(2)
        job = await self.submit([1, 2])
        self.assertEqual((await self.finish(job))["failed"], 2)
        self.source.transient.clear()
        self.source.add(1, "a.png", self.body + b"!")
        self.source.environment_id = "changed"
        retry = await self.service.retry(job.id)
        self.assertEqual((await self.finish(retry))["failed"], 2)
        self.assertEqual(self.source.reads, [1, 2])
        self.assertIsNone(retry.artifact)

    async def test_reject_invalid_input_all_failed_and_limits(self):
        invalid = [
            {"kind": "batch", "image_ids": list(range(1, 502))},
            {"kind": "single", "image_ids": [1, 2]},
            {"kind": "batch", "image_ids": [True]},
            {"kind": "batch", "image_ids": [2**63]},
            {"kind": "single", "image_ids": [1], "url": "http://localhost/"},
            {"kind": "batch", "image_ids": [1], "mode": []},
        ]
        for request in invalid:
            with self.subTest(request=str(request)[:80]):
                self.assertEqual((await self.browser.post("/api/exports", json=request)).status, 400)
        self.source.add(1, "too-large.png", b"x" * 200)
        self.service.max_image_bytes = 100
        job = await self.submit([1, 99])
        state = await self.finish(job)
        self.assertEqual((state["status"], state["download_url"], state["failed"]), ("failed", None, 2))
        self.assertIn("100", state["failures"][0]["reason"])
        self.assertFalse(any(row["retryable"] for row in state["failures"]))
        self.assertEqual((await self.browser.get(f"/api/exports/{job.id}/download")).status, 409)
        self.assertEqual((await self.browser.post(f"/api/exports/{job.id}/retry", json={})).status, 409)
        self.assertFalse(list(self.service.directory.iterdir()))

    async def test_batch_slot_cancel_releases_source_and_allows_single(self):
        self.source.add(1, "卡住.png", self.body)
        self.source.add(2, "good.png", self.body)
        self.source.blocked = 1
        waiting = await self.submit([1])
        await asyncio.wait_for(self.source.entered.wait(), 2)
        self.assertTrue(self.service.busy())
        concurrent = await self.browser.post("/api/exports", json={"kind": "batch", "image_ids": [2]})
        self.assertEqual(concurrent.status, 409)
        single = await self.submit([2], "single")
        self.assertEqual((await self.finish(single))["status"], "ready")
        await self.browser.post(f"/api/exports/{waiting.id}/cancel", json={})
        state = await self.finish(waiting)
        self.assertTrue(self.source.closed.is_set())
        self.assertEqual((state["status"], state["download_url"]), ("cancelled", None))
        self.assertFalse(self.service.busy())
        self.assertEqual(set(self.service.directory.iterdir()), {single.artifact})

    async def test_worker_drains_cancelled_clean_call_before_freeing_slot(self):
        self.source.add(1, "w.png", self.body)
        started, release = threading.Event(), threading.Event()
        def slow_clean(src, dest, *, max_bytes, max_pixels):
            started.set()
            release.wait(5)
            dest.write_bytes(self.body)
            return "image/png"
        with mock.patch.object(exports, "clean_image", side_effect=slow_clean):
            job = await self.submit([1], mode="clean")
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            try:
                self.service.cancel(job.id)
                await asyncio.sleep(0.02)
                self.assertEqual(job.status, "cancelling")
                self.assertTrue(self.service.busy())
                self.assertTrue(list(self.service.directory.glob("*.source")))
                with self.assertRaises(web.HTTPConflict):
                    await self.service.create("batch", "original", [1])
            finally:
                release.set()
            self.assertEqual((await self.finish(job))["status"], "cancelled")
        self.assertFalse(list(self.service.directory.iterdir()))
        self.assertEqual(self.service._used, 0)

    async def test_quota_counts_held_download_and_partial_failure_report(self):
        self.service.max_temp_bytes = 4096
        self.source.add(1, "留存.gif", b"GIF89a" + b"z" * 990)
        self.source.add(2, "ok.png", self.body)
        self.source.add(3, "大图.png", b"x" * 2800)
        held = await self.submit([1], "single")
        await self.finish(held)
        job = await self.submit([2, 3])
        state = await self.finish(job)
        self.assertEqual((state["status"], state["succeeded"], state["failed"]), ("ready", 1, 1))
        self.assertTrue(state["failures"][0]["retryable"])
        self.assertIn("4096", state["failures"][0]["reason"])
        with zipfile.ZipFile(job.artifact) as bundle:
            self.assertEqual(bundle.namelist(), ["ok.png", exports.MANIFEST])
        self.assertEqual(self.service._used, sum(f.stat().st_size for f in self.service.directory.iterdir()))

    async def test_expiry_protects_in_flight_body_and_prevents_new_downloads(self):
        started, release = asyncio.Event(), asyncio.Event()
        write = web.StreamResponse.write
        async def hold(response, data):
            started.set()
            await release.wait()
            return await write(response, data)
        self.source.add(1, "native.png", self.body)
        job = await self.submit([1], "single")
        state = await self.finish(job)
        path = job.artifact
        with mock.patch.object(web.StreamResponse, "write", hold):
            response = await self.browser.get(state["download_url"])
            await asyncio.wait_for(started.wait(), 2)
            try:
                self.assertTrue(self.service.busy())
                job.expires = time.time() - 1
                await self.service.reap()
                self.assertTrue(path.exists())
                self.assertEqual((await self.browser.get(state["download_url"])).status, 410)
            finally:
                release.set()
            self.assertEqual(await response.read(), self.body)
        for _ in range(100):
            if not path.exists() and not self.service.busy():
                break
            await asyncio.sleep(0.01)
        self.assertFalse(path.exists())
        self.assertFalse(self.service.busy())

    async def test_archive_validation_and_disk_full_fail_without_half_zip(self):
        self.source.add(1, "w.png", self.body)
        for name, exception, reason in [
            ("_write_entry", OSError(errno.ENOSPC, "private drive path"), "磁盘空间不足"),
            ("_check_archive", exports.ArchiveFailure("ZIP 成品未通过完整性校验"), "完整性校验"),
        ]:
            with self.subTest(name=name), mock.patch.object(exports, name, side_effect=exception):
                job = await self.submit([1])
                state = await self.finish(job)
                self.assertEqual((state["status"], state["download_url"], state["succeeded"]), ("failed", None, 0))
                self.assertIn(reason, state["failures"][0]["reason"])
                self.assertTrue(state["failures"][0]["retryable"])
                self.assertFalse(list(self.service.directory.iterdir()))

    async def test_client_disconnect_releases_download_lease(self):
        self.source.add(1, "native.gif", b"GIF89a" + b"g" * (4 * 1024**2))
        job = await self.submit([1], "single")
        await self.finish(job)
        start, release = asyncio.Event(), asyncio.Event()
        write = web.StreamResponse.write

        async def slow_write(response, data):
            start.set()
            await release.wait()
            return await write(response, data)

        with mock.patch.object(web.StreamResponse, "write", slow_write):
            response = await self.browser.get(job.snapshot()["download_url"])
            await asyncio.wait_for(start.wait(), 2)
            self.assertTrue(self.service.busy())
            response.close()
            release.set()
            await asyncio.wait_for(self.service._transfers_done.wait(), 3)
        self.assertFalse(self.service.busy())
        self.assertTrue(job.artifact.exists())

    async def test_restart_removes_stale_run_keeps_live_sibling_and_user_files(self):
        self.source.add(1, "w.png", self.body)
        job = await self.submit([1], "single")
        await self.finish(job)
        abandoned = self.service.root / ("run-" + "0" * 32)
        abandoned.mkdir()
        (abandoned / "dead.part").write_bytes(b"leftover")
        orphan = self.service.root / ("run-" + "e" * 32 + ".lock")
        orphan.write_bytes(b"orphan")
        unmanaged = self.service.root / "user.txt"
        unmanaged.write_text("private")
        other = exports.ArtworkExportService(self.root, self.source, self.source, self.manager)
        await other.start()
        try:
            self.assertFalse(abandoned.exists())
            self.assertFalse(orphan.exists())
            self.assertEqual(job.artifact.read_bytes(), self.body)
            self.assertTrue(unmanaged.exists())
            self.assertEqual(other.list(), {"tasks": []})
        finally:
            await other.close()

    async def test_unwritable_export_root_reports_controlled_error_and_later_recovers(self):
        other = exports.ArtworkExportService(self.root, self.source, self.source, self.manager)
        self.addAsyncCleanup(other.close)
        self.source.add(1, "w.png", self.body)
        with mock.patch.object(exports, "_open_workspace", side_effect=PermissionError(errno.EACCES, "private path")):
            await other.start()
            self.assertFalse(other.busy())
            self.assertEqual(other.list(), {"tasks": []})
            with self.assertRaises(web.HTTPServiceUnavailable) as failure:
                await other.create("single", "original", [1], artworks={"1": self.source.records[1]["artwork_ref"]})
            self.assertIn("权限", failure.exception.reason)
            self.assertNotIn("private path", failure.exception.reason)
        job = await other.create("single", "original", [1], artworks={"1": self.source.records[1]["artwork_ref"]})
        await self.finish(job)
        self.assertEqual(job.artifact.read_bytes(), self.body)
