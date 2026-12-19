"""The private API differentiates previews, ordinary caches and original files."""
from __future__ import annotations

import asyncio
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from anima_webui.artwork_originals import original_receipt
from anima_webui.server import HISTORY_KEY, create_app
from test_artwork_previews import picture
from test_server import APP_DIR, FakeComfy, _write_fake_tools


class PreviewApiTests(unittest.IsolatedAsyncioTestCase):
    async def open(self, peer):
        self.app = create_app(app_dir=APP_DIR, data_dir=self.storage, comfy=peer, anima_tools_dir=self.tools)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.history = self.app[HISTORY_KEY]

    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.storage = root / "data"
        self.tools = _write_fake_tools(root)
        self.body = picture((1500, 750))
        self.peer = FakeComfy()
        self.peer.image_bytes = AsyncMock(return_value=(self.body, "image/png"))
        await self.open(self.peer)
        await self.history.create_batch("lake", 3, {"model_profile": "anima"})
        image = {"filename": "lake.png"}
        self.row = await self.history.add_image(
            batch_id="lake", sequence=1, prompt_id="lake-1", image=image,
            original=original_receipt(image, self.peer.environment_id, len(self.body), hashlib.sha256(self.body).hexdigest()),
            positive_prompt="lake", negative_prompt="", sample_seed=5, prompt_seed=7,
            settings={"model_profile": "anima", "workbench": "single"},
        )
        self.base = f"/api/images/{self.row['id']}"
        self.ref = f"?artwork={self.row['artwork_ref']}"
        self.preview = self.base + "/preview"

    async def asyncTearDown(self):
        await self.client.close()

    async def settle(self):
        from anima_webui.server import ARTWORK_PREVIEWS_KEY
        await asyncio.wait_for(self.app[ARTWORK_PREVIEWS_KEY].idle(), timeout=10)

    async def test_cold_thumbnail_and_local_preview_reopen_offline_without_a_single_original_read(self):
        await self.settle()
        preview = await self.client.get(self.preview + self.ref)
        self.assertEqual((preview.status, preview.content_type), (200, "image/webp"))
        self.assertEqual(preview.headers["Cache-Control"], "no-store")
        expected = await preview.read()
        with Image.open(io.BytesIO(expected)) as image:
            self.assertEqual(image.size, (1280, 640))
        thumbnail = self.base + "/thumbnail" + self.ref
        self.assertEqual((await self.client.get(thumbnail)).status, 200)
        await self.client.close()
        disposable = self.storage / "history-thumbnails"
        cached = list(disposable.glob("*.webp"))
        self.assertTrue(cached)
        for path in cached:
            path.unlink()
        unavailable = FakeComfy()
        unavailable.environment_id = None
        unavailable.image_bytes = AsyncMock(side_effect=AssertionError("unexpected original read"))
        await self.open(unavailable)
        await self.settle()
        info = await (await self.client.get("/api/history?workbench=single")).json()
        self.assertEqual(info["items"][0]["preview"]["status"], "ready")
        self.assertTrue(info["items"][0]["preview"]["prefer_local"])
        self.assertEqual(await (await self.client.get(self.preview + self.ref)).read(), expected)
        card = await self.client.get(thumbnail)
        self.assertEqual(card.status, 200)
        with Image.open(io.BytesIO(await card.read())) as image:
            self.assertEqual(image.size, (512, 256))
        self.assertEqual((await self.client.get(self.base + self.ref)).status, 409)
        self.history._protect_storage("read only")
        self.assertEqual(await (await self.client.get(self.preview + self.ref)).read(), expected)
        self.assertEqual((await self.client.post(self.preview + "/retry" + self.ref, json={})).status, 503)
        unavailable.image_bytes.assert_not_awaited()

    async def test_status_and_retry_are_version_bound_and_a_corrupt_local_preview_can_be_restored(self):
        await self.settle()
        status, retry = self.preview + "/status", self.preview + "/retry"
        for query in ("", self.ref.replace(self.row["artwork_ref"][:32], "e" * 32),
                      self.ref + "&artwork=" + self.row["artwork_ref"]):
            for request in (self.client.get(self.preview + query), self.client.get(status + query),
                            self.client.post(retry + query, json={})):
                self.assertEqual((await request).status, 409)
        self.assertEqual((await self.client.post(retry + self.ref, json={"file": "other"})).status, 400)
        self.assertEqual((await self.client.post(retry + self.ref, json={},
                                                 headers={"Origin": "https://other.invalid"})).status, 403)
        file, = (self.storage / "artwork-previews").glob("*.webp")
        file.write_bytes(b"broken")
        self.assertEqual((await self.client.get(self.preview + self.ref)).status, 409)
        failed = await (await self.client.get(status + self.ref)).json()
        self.assertEqual((failed["code"], failed["retryable"]), ("damaged", True))
        pending = await self.client.post(retry + self.ref, json={})
        self.assertEqual((pending.status, (await pending.json())["status"]), (202, "pending"))
        await self.settle()
        self.assertEqual((await (await self.client.get(status + self.ref)).json())["status"], "ready")
        self.assertEqual((await self.client.get(self.preview + self.ref)).status, 200)
        self.assertEqual(self.peer.image_bytes.await_count, 2)
