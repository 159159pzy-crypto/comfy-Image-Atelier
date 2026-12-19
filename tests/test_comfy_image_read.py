"""Bounded reads of current ComfyUI images and historical workbench outputs."""
from __future__ import annotations

import asyncio
from base64 import b64decode
import gzip
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from anima_webui.artwork_originals import capture_original
from anima_webui.comfy import ComfyClient, ComfyError, ComfyImageReadError, extract_images
from anima_webui.image_location import ImageLocationError


class BoundedImageReadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mode = "normal"
        self.body = b"test image bytes" * 16
        self.release = asyncio.Event()
        self.queries = []

        async def view(request):
            self.queries.append(dict(request.query))
            if self.mode == "normal":
                return web.Response(body=self.body, content_type="image/webp")
            if self.mode == "error":
                return web.Response(status=404)
            if self.mode == "retry":
                return web.Response(status=503, text="private upstream diagnostics")
            if self.mode == "gzip":
                return web.Response(body=gzip.compress(self.body), headers={"Content-Encoding": "gzip"})
            if self.mode == "encoding":
                return web.Response(body=self.body, headers={"Content-Encoding": "unknown"})
            if self.mode == "redirect":
                raise web.HTTPFound("/private")
            if self.mode == "partial":
                return web.Response(status=206, body=self.body[:10])
            if self.mode == "empty":
                return web.Response(body=b"")
            if self.mode == "truncated":
                response = web.StreamResponse(headers={"Content-Length": "100"})
                await response.prepare(request)
                await response.write(b"incomplete")
                request.transport.close()
                return response
            headers = {"Content-Type": "image/png"}
            if self.mode == "declared":
                headers["Content-Length"] = "1000000"
            response = web.StreamResponse(headers=headers)
            await response.prepare(request)
            if self.mode == "chunked":
                await response.write(b"x" * 17)
                await response.write(b"y" * 17)
            # The client must fail before the server finishes sending the body.
            await self.release.wait()
            return response

        app = web.Application()
        app.router.add_get("/view", view)
        self.server = TestServer(app)
        await self.server.start_server()
        self.client = ComfyClient(str(self.server.make_url("")))
        self.record = {"filename": "作品 #1.png", "subfolder": "output folder", "file_type": "output"}

    async def asyncTearDown(self):
        self.release.set()
        await self.client.close()
        await self.server.close()

    async def test_declared_oversize_stops_before_waiting_for_body(self):
        self.mode = "declared"
        with self.assertRaisesRegex(ComfyError, "大小限制"):
            await asyncio.wait_for(self.client.image_bytes(self.record, max_bytes=32), 2)

    async def test_chunked_oversize_stops_before_stream_finishes(self):
        self.mode = "chunked"
        with self.assertRaisesRegex(ComfyError, "大小限制"):
            await asyncio.wait_for(self.client.image_bytes(self.record, max_bytes=32), 2)

    async def test_exact_boundary_and_original_read_keep_bytes_type_and_identity(self):
        limited = await self.client.image_bytes(self.record, max_bytes=len(self.body))
        original = await self.client.image_bytes(self.record)
        self.assertEqual(limited, (self.body, "image/webp"))
        self.assertEqual(original, limited)
        self.assertEqual(self.queries, [
            {"filename": "作品 #1.png", "subfolder": "output folder", "type": "output"},
        ] * 2)

    async def test_original_read_has_no_thumbnail_size_limit(self):
        with self.assertRaisesRegex(ComfyError, "大小限制"):
            await self.client.image_bytes(self.record, max_bytes=32)
        self.assertEqual((await self.client.image_bytes(self.record))[0], self.body)

    async def exported(self, limit=4096, timeout=2):
        return b"".join([chunk async for chunk in self.client.stream_image(
            self.record, max_bytes=limit, timeout=timeout
        )])

    async def test_export_stream_preserves_view_entity_and_temp_source(self):
        self.record["file_type"] = "temp"
        for self.mode in ("normal", "gzip"):
            self.assertEqual(await self.exported(limit=len(self.body)), self.body)
        self.assertEqual(self.queries, [{"filename": "作品 #1.png", "subfolder": "output folder", "type": "temp"}] * 2)

    async def test_export_limit_is_checked_before_and_during_body_read(self):
        for self.mode in ("declared", "chunked", "gzip"):
            with self.subTest(mode=self.mode), self.assertRaisesRegex(ComfyImageReadError, "32 字节") as error:
                await self.exported(limit=32)
            self.assertFalse(error.exception.retryable)

    async def test_export_rejects_incomplete_responses_and_classifies_failures(self):
        for self.mode, retryable in (("redirect", False), ("partial", False), ("error", False),
                                     ("encoding", False), ("retry", True), ("empty", True), ("truncated", True)):
            with self.subTest(mode=self.mode), self.assertRaises(ComfyImageReadError) as error:
                await self.exported()
            self.assertEqual(error.exception.retryable, retryable)
            self.assertNotIn("private", error.exception.reason)

    async def test_export_timeout_covers_slow_body(self):
        self.mode = "slow"
        with self.assertRaisesRegex(ComfyImageReadError, "超过") as error:
            await self.exported(timeout=0.05)
        self.assertTrue(error.exception.retryable)

    async def test_http_errors_remain_comfy_errors(self):
        self.mode = "error"
        with self.assertRaisesRegex(ComfyError, "HTTP 404"):
            await self.client.image_bytes(self.record, max_bytes=32)

    def legacy_output(self):
        self.mode = "error"
        self.record["id"] = 5746
        self.client.status = AsyncMock(return_value={"system": {"os": "win32"}})
        path = Path(self.enterContext(TemporaryDirectory())) / self.record["filename"]
        path.write_bytes(b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        ))
        return self.enterContext(patch("anima_webui.image_location.legacy_output_path", return_value=path))

    async def assert_missing_original(self):
        with self.assertRaisesRegex(ComfyError, "HTTP 404"):
            await self.client.image_bytes(self.record)
        with self.assertRaisesRegex(ComfyImageReadError, "找不到原图") as error:
            await self.exported()
        self.assertFalse(error.exception.retryable)

    async def test_history_view_404_reads_exact_legacy_bytes_for_detail_thumbnail_and_export(self):
        resolve = self.legacy_output()
        path = resolve.return_value
        original = path.read_bytes()
        self.assertEqual(await self.client.image_bytes(self.record), (original, "image/png"))
        resolve.assert_called_once_with(self.record, self.client.status.return_value, self.client.base_url)
        self.assertEqual(await self.client.image_bytes(self.record, max_bytes=len(original)), (original, "image/png"))
        self.assertEqual(await self.exported(limit=len(original)), original)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(self.queries), 3)

    async def test_current_capture_never_inherits_an_upstream_legacy_id_when_view_returns_404(self):
        lookup = self.legacy_output()
        self.client.verify_environment = AsyncMock(return_value="owned")
        saved = {**self.record, "type": "output"}
        candidate, = extract_images({"outputs": {"save": {"images": [saved]}}})
        for source in (candidate, saved):
            proof = await capture_original(self.client, source, "owned")
            self.assertEqual(proof["status"], "unverified")
            self.assertEqual(proof["code"], "read_failed")
        self.assertEqual(saved["id"], 5746)
        self.assertEqual(len(self.queries), 2)
        lookup.assert_not_called()

    async def test_legacy_source_respects_thumbnail_and_export_limits(self):
        resolve = self.legacy_output()
        limit = resolve.return_value.stat().st_size - 1
        with self.assertRaisesRegex(ComfyError, "大小限制"):
            await self.client.image_bytes(self.record, max_bytes=limit)
        with self.assertRaisesRegex(ComfyImageReadError, f"{limit} 字节") as error:
            await self.exported(limit=limit)
        self.assertFalse(error.exception.retryable)

    async def test_export_timeout_includes_legacy_location_lookup(self):
        self.legacy_output()
        self.client.status.side_effect = self.release.wait
        with self.assertRaisesRegex(ComfyImageReadError, "超过") as error:
            await asyncio.wait_for(self.exported(timeout=0.2), timeout=2)
        self.client.status.assert_awaited_once()
        self.assertTrue(error.exception.retryable)

    async def test_legacy_lookup_never_replaces_current_output_or_masks_upstream_failure(self):
        resolve = self.legacy_output()
        self.mode = "normal"
        self.assertEqual(await self.client.image_bytes(self.record), (self.body, "image/webp"))
        self.assertEqual(await self.exported(), self.body)
        self.mode = "retry"
        with self.assertRaisesRegex(ComfyError, "HTTP 503"):
            await self.client.image_bytes(self.record)
        with self.assertRaisesRegex(ComfyImageReadError, "HTTP 503") as error:
            await self.exported()
        self.assertTrue(error.exception.retryable)
        # A 404 at the redirect destination is not a missing /view response.
        self.mode = "redirect"
        with self.assertRaisesRegex(ComfyError, "HTTP 404"):
            await self.client.image_bytes(self.record)
        with self.assertRaisesRegex(ComfyImageReadError, "HTTP 302"):
            await self.exported()
        resolve.assert_not_called()

    async def test_legacy_lookup_requires_a_positive_history_id_and_output_type(self):
        resolve = self.legacy_output()
        self.record.pop("id")
        await self.assert_missing_original()
        for invalid in (0, -1, True, "5746"):
            with self.subTest(invalid_id=invalid):
                self.record["id"] = invalid
                await self.assert_missing_original()
        for kind in ("temp", "input"):
            with self.subTest(kind=kind):
                self.record.update(id=5746, file_type=kind)
                await self.assert_missing_original()
        self.record.pop("file_type")
        await self.assert_missing_original()
        resolve.assert_not_called()

    async def test_unverified_or_missing_legacy_path_keeps_original_not_found_errors(self):
        resolve = self.legacy_output()
        resolve.side_effect = ImageLocationError("private location diagnostics")
        await self.assert_missing_original()
        resolve.side_effect = None
        resolve.return_value.write_bytes(b"invalid image data")
        await self.assert_missing_original()
        resolve.return_value = resolve.return_value.with_name("missing.png")
        await self.assert_missing_original()
        resolve.return_value = None
        await self.assert_missing_original()
        self.client.status.side_effect = ComfyError("private status diagnostics")
        await self.assert_missing_original()
