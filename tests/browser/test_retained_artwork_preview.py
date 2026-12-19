"""Chromium, local HTTP, real SQLite and WebP, with a controlled generator."""
import errno
import hashlib
import importlib
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")
from test_artwork_previews import picture  # noqa: E402
from anima_webui.artwork_originals import original_receipt  # noqa: E402
from anima_webui.comfy import ComfyError  # noqa: E402
from anima_webui.server import ARTWORK_PREVIEWS_KEY, HISTORY_KEY, create_app  # noqa: E402


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "opt in to Chromium acceptance")
class RetainedArtworkBrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixture.WorkbenchRaceTests.asyncTearDown
    hold = fixture.WorkbenchRaceTests.hold
    entered = fixture.WorkbenchRaceTests.entered
    release = fixture.WorkbenchRaceTests.release

    async def asyncSetUp(self):
        await fixture.WorkbenchRaceTests.asyncSetUp(self)
        self.history = self.app[HISTORY_KEY]
        self.service = self.app[ARTWORK_PREVIEWS_KEY]
        await self.history.create_batch("preview", 1, {"model_profile": "anima"})
        self.body = picture((1536, 960))
        self.comfy.image_bytes = AsyncMock(return_value=(self.body, "image/png"))
        self.state = self.page.locator("#detailPreviewState")
        self.image = self.page.locator("#detailImage")
        self.card = self.page.locator("#gallery .image-card")

    async def seed(self):
        image = {"filename": "lake.png"}
        row = await self.history.add_image(
            batch_id="preview", sequence=1, prompt_id="lake", image=image, positive_prompt="lake", negative_prompt="",
            original=original_receipt(image, self.comfy.environment_id, len(self.body), hashlib.sha256(self.body).hexdigest()),
            sample_seed=42, prompt_seed=43, settings={"workbench": "single", "model_profile": "anima"},
        )
        self.path = f"/api/images/{row['id']}"
        self.original = self.path + "?artwork=" + row["artwork_ref"]
        self.preview = self.path + "/preview?artwork=" + row["artwork_ref"]
        await self.service.idle()

    async def open_detail(self):
        await self.expect(self.card).to_have_attribute("data-thumbnail-state", "loaded")
        await self.card.locator(".image-card-open").click()
        await self.expect(self.page.locator("#detailDialog")).to_be_visible()

    async def test_reopened_workbenches_fetch_a_cold_preview_when_chromium_reports_offline(self):
        await self.seed()
        self.assertEqual(self.comfy.image_bytes.await_count, 1)
        self.assertNotIn(("GET", self.path), self.requests)
        await self.page.goto("about:blank")
        await self.server.close()
        self.comfy = fixture.BrowserComfy()
        self.comfy.local_only_reason = "临时隔离测试，原环境离线"
        self.comfy.environment_id = None
        self.comfy.status = AsyncMock(side_effect=ComfyError("offline"))
        self.comfy.image_bytes = AsyncMock(side_effect=AssertionError("no original reads"))
        self.app = create_app(app_dir=fixture.APP_DIR, comfy=self.comfy, data_dir=self.root / "data",
                              anima_tools_dir=self.root / "tools")
        self.server = TestServer(self.app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.origin = str(self.server.make_url(""))
        session = await self.context.new_cdp_session(self.page)
        await session.send("Network.enable")
        await session.send("Network.setCacheDisabled", {"cacheDisabled": True})
        # Disconnect the browser's connectivity indicator while leaving the
        # actual loopback transport reachable, as on a machine without WAN.
        await session.send("Network.overrideNetworkState", {
            "offline": True, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1,
        })
        reads = []
        self.page.on("request", lambda req: reads.append(urlsplit(req.url).path))
        await self.page.goto(self.origin)
        await self.page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        self.assertFalse(await self.page.evaluate("navigator.onLine"))
        await self.open_detail()
        await self.expect(self.image).to_have_attribute("src", self.preview)
        await self.image.evaluate("image => image.decode()")
        await self.expect(self.state).to_contain_text("本地预览")
        await self.expect(self.page.locator('[data-detail-value="output-size"] dd')).to_have_text("1536 × 960")
        self.assertEqual(await self.image.evaluate("image => image.naturalWidth"), 1280)
        await self.image.click()
        overlay = self.page.locator("#imagePreviewDialog")
        await self.expect(overlay.locator("#imagePreviewImage")).to_be_visible()
        await self.expect(overlay.locator("#imagePreviewTitle")).to_have_text("本地预览 · lake.png")
        await self.expect(overlay.locator("#imagePreviewImage")).to_have_attribute("alt", "本地预览 · lake.png")
        await self.expect(overlay.locator(".image-preview-local")).to_be_visible()
        await self.page.keyboard.press("Escape")
        await self.expect(overlay).to_be_hidden()
        await self.page.keyboard.press("Escape")
        await self.page.locator('[data-workbench="single"]').click()
        canvas = self.page.locator("#singlePreviewImage")
        await self.expect(canvas).to_have_attribute("src", self.preview)
        await canvas.evaluate("image => image.decode()")
        await self.expect(self.page.locator("#singlePreviewStatus")).to_contain_text("本地预览")
        self.assertIn(self.path + "/thumbnail", reads)
        self.assertIn(self.path + "/preview", reads)
        self.assertNotIn(self.path, reads)
        self.comfy.image_bytes.assert_not_awaited()

    async def test_replaced_original_displays_only_the_saved_preview_and_can_be_rechecked(self):
        await self.seed()
        self.comfy.image_bytes.return_value = (picture((1536, 960), "red"), "image/png")
        await self.page.evaluate("() => loadHistory(1)")
        await self.open_detail()
        await self.expect(self.image).to_have_attribute("src", self.preview)
        await self.image.evaluate("image => image.decode()")
        await self.expect(self.state).to_contain_text("本地预览")
        self.assertIn(("GET", self.path), self.requests)
        self.assertIn(("GET", self.path + "/preview"), self.requests)
        self.comfy.image_bytes.return_value = (self.body, "image/png")
        await self.state.get_by_role("button", name="重试原图").click()
        await self.expect(self.image).to_have_attribute("src", self.original)
        await self.image.evaluate("image => image.decode()")
        await self.expect(self.state).to_be_hidden()

    async def test_keyboard_zoom_opened_before_original_failure_follows_the_same_saved_preview(self):
        await self.seed()
        self.comfy.image_bytes.return_value = (picture((1536, 960), "red"), "image/png")
        gate = self.hold("GET", self.path)
        await self.page.evaluate("() => loadHistory(1)")
        await self.open_detail()
        await self.entered(gate)
        await self.image.press("Enter")
        zoom = self.page.locator("#imagePreviewImage")
        await self.expect(zoom).to_have_attribute("src", self.original)
        await self.release(gate)
        await self.expect(zoom).to_have_attribute("src", self.preview)
        await self.expect(zoom).to_be_visible()
        await self.expect(self.image).to_have_attribute("src", self.preview)
        await self.expect(self.page.locator("#imagePreviewTitle")).to_have_text("本地预览 · lake.png")

    async def test_disk_failure_is_visible_and_manual_retry_repairs_only_that_work(self):
        with patch("anima_webui.preview_files.move_exclusive", side_effect=OSError(errno.ENOSPC, "disk")):
            await self.seed()
        await self.page.evaluate("() => loadHistory(1)")
        await self.open_detail()
        await self.expect(self.state).to_contain_text("磁盘空间")
        async with self.page.expect_response(lambda res: "/preview/retry?" in res.url) as sent:
            await self.state.get_by_role("button", name="补齐预览").click()
        self.assertEqual((await sent.value).status, 202)
        await self.expect(self.state).to_be_hidden()
        self.assertEqual((await self.history.get_image(1))["preview"]["status"], "ready")
        self.assertEqual(self.requests.count(("POST", self.path + "/preview/retry")), 1)
        self.assertEqual(len(list(self.service.directory.glob("*.webp"))), 1)
