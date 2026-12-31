"""Chromium acceptance for historical facts, original artwork and action ownership."""
import asyncio
import hashlib
from unittest.mock import AsyncMock, patch
import importlib
import io
import json
import os
from pathlib import Path
import sys
import unittest

from PIL import Image, PngImagePlugin

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")
from anima_webui.server import ARTWORK_PREVIEWS_KEY, HISTORY_KEY, MANAGER_KEY  # noqa: E402
from history_peer import archived_image, verified_peer  # noqa: E402
from anima_webui.generation_environment import GenerationEnvironment, Listener  # noqa: E402
from anima_webui.comfy import ComfyError  # noqa: E402
from anima_webui.artwork_originals import original_receipt  # noqa: E402
from anima_webui.thumbnails import make_thumbnail  # noqa: E402
from tests.legacy_preview_fixtures import cache_legacy_thumbnail  # noqa: E402


def solid_png(size, color):
    with Image.new("RGB", size, color) as image, io.BytesIO() as stream:
        image.save(stream, format="PNG")
        return stream.getvalue()


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "opt in to Chromium acceptance")
class HistoryDetailOpenTests(unittest.IsolatedAsyncioTestCase):
    hold = fixture.WorkbenchRaceTests.hold
    entered = fixture.WorkbenchRaceTests.entered
    release = fixture.WorkbenchRaceTests.release
    asyncTearDown = fixture.WorkbenchRaceTests.asyncTearDown

    async def asyncSetUp(self):
        await fixture.WorkbenchRaceTests.asyncSetUp(self)
        history = self.app[HISTORY_KEY]
        await history.create_batch("detail-open", 2, {"model_profile": "anima"})
        self.colors = {"random": (38, 135, 186), "single": (166, 84, 47)}
        self.sizes = {"random": (1024, 1280), "single": (960, 1440)}
        self.thumb_color = (231, 62, 179)
        thumbnail = solid_png((160, 240), self.thumb_color)
        self.paths, self.cards, self.urls, originals = {}, {}, {}, {}
        self.receipts = {}

        async def offline(record, *, max_bytes=None):
            raise ComfyError("This fixture starts without retained previews")

        # Keep this suite's original-only cold, failed and in-flight reads
        # deterministic. The retained-preview suite exercises the fallback.
        self.comfy.image_bytes = offline
        for sequence, (workbench, color) in enumerate(self.colors.items(), start=1):
            filename = f"{workbench}.png"
            originals[filename] = solid_png(self.sizes[workbench], color)
            self.receipts[filename] = original_receipt({"filename": filename}, self.comfy.environment_id,
                                                        len(originals[filename]), hashlib.sha256(originals[filename]).hexdigest())
            record = await history.add_image(
                batch_id="detail-open", sequence=sequence, prompt_id=f"browser-{workbench}",
                image={"filename": filename}, original=self.receipts[filename], sample_seed=sequence, prompt_seed=sequence,
                positive_prompt="browser fixture", negative_prompt="",
                settings={"workbench": workbench, "model_profile": "anima"},
            )
            self.paths[workbench] = f"/api/images/{record['id']}"
            self.urls[workbench] = self.paths[workbench] + "?artwork=" + record["artwork_ref"]
            self.cards[workbench] = self.page.locator(f'#gallery .image-card[data-record-id="{record["id"]}"]')

        await self.app[ARTWORK_PREVIEWS_KEY].idle()

        async def image_bytes(record, *, max_bytes=None):
            name = "random.png" if record["filename"] == "test.png" else record["filename"]
            return originals[name], "image/png"

        # Only the thumbnail encoder is substituted. Both authenticated reads
        # receive identical original bytes. A distinct swatch exposes upscaling.
        encoder = patch("anima_webui.thumbnails.make_thumbnail", return_value=make_thumbnail(thumbnail))
        encoder.start()
        self.addCleanup(encoder.stop)
        self.comfy.image_bytes = image_bytes
        self.dialog = self.page.locator("#detailDialog")
        self.image = self.dialog.locator("#detailImage")
        self.status = self.dialog.locator("#detailImageStatus")

    async def show_gallery(self):
        await self.page.evaluate("() => loadHistory(1)")

    async def add_legacy(self, workbench, *, cached=True, filename=None):
        row = await self.app[HISTORY_KEY].add_image(
            batch_id="detail-open", sequence=3, prompt_id="legacy",
            image={"filename": filename or f"旧作-{workbench}.png"},
            sample_seed=9, prompt_seed=7, positive_prompt="saved text", negative_prompt="",
            settings={"workbench": workbench, "model_profile": "anima", "model_name": "fixture.safetensors",
                      "width": 1024, "height": 640, "base_mode": "normal", "generation_mode": "txt2img"},
        )
        if cached:
            body = make_thumbnail(solid_png((320, 200), self.colors[workbench]))
            cache_legacy_thumbnail(self.root / "data", row, body)
        self.comfy.image_bytes = AsyncMock(wraps=self.comfy.image_bytes)
        self.legacy_path = f"/api/images/{row['id']}"
        self.legacy_url = self.legacy_path + "/legacy-preview?artwork=" + row["artwork_ref"]
        return row

    async def eligible_artwork(self, workbench, *, cached=True, positive="saved text", pnginfo=None):
        install = self.root.resolve() / "install"
        folder = "AnimaSingle" if workbench == "single" else "AnimaRandom"
        row = await self.app[HISTORY_KEY].add_image(
            batch_id="detail-open", sequence=3, prompt_id="old",
            image={"filename": "旧图.png", "subfolder": f"{folder}/2024-02-29/detail-open"},
            sample_seed=9, prompt_seed=7, positive_prompt=positive, negative_prompt="",
            settings={"workbench": workbench, "model_profile": "anima"},
        )
        path = install / "output" / row["subfolder"] / row["filename"]
        path.parent.mkdir(parents=True)
        with Image.new("RGB", self.sizes[workbench], self.colors[workbench]) as image:
            image.save(path, pnginfo=pnginfo)
        for name in ("main.py", "folder_paths.py"):
            (install / name).touch()
        argv = [str(install / "main.py"), "--port", "8188"]
        self.enterContext(patch("anima_webui.generation_environment._listener",
                                return_value=Listener(7, 8, "python", ("python", *argv))))
        self.comfy.environment = GenerationEnvironment(self.comfy.base_url)
        self.comfy.environment_id = self.comfy.environment.confirm({"system": {"os": sys.platform, "argv": argv}})
        if cached:
            cache_legacy_thumbnail(self.root / "data", row, make_thumbnail(solid_png((320, 200), self.thumb_color)))
        self.legacy_path = f"/api/images/{row['id']}"
        return row

    async def assert_original_actions(self, workbench):
        width, height = self.sizes[workbench]
        await self.expect(self.image).to_have_js_property("naturalWidth", width)
        await self.expect(self.dialog.locator('[data-detail-value="output-size"] dd')).to_have_text(f"{width} × {height}")
        await self.expect(self.dialog.locator("#detailPreviewState")).to_be_hidden()
        for selector in ("#detailDownload", "#useAsInputImage", "#revealImageFile"):
            await self.expect(self.dialog.locator(selector)).to_be_enabled()
        await self.assert_pixels(workbench)
        await self.image.click()
        enlarged = self.page.locator("#imagePreviewImage")
        await self.expect(enlarged).to_be_visible()
        await self.expect(enlarged).to_have_js_property("naturalWidth", width)
        await self.expect(enlarged).to_have_js_property("naturalHeight", height)
        await self.page.keyboard.press("Escape")
        await self.expect(self.image).to_be_visible()

    async def test_eligible_gallery_shows_old_cache_before_full_image_and_zoom(self):
        row = await self.eligible_artwork("random")
        gate = self.hold("GET", self.legacy_path)
        await self.show_gallery()
        card = self.page.locator(f'#gallery .image-card[data-record-id="{row["id"]}"]')
        await self.expect(card).to_have_attribute("data-thumbnail-state", "loaded")
        await self.expect(card.locator("img")).to_have_js_property("naturalWidth", 320)
        await card.locator(".image-card-open").focus()
        await self.page.keyboard.press("Enter")
        await self.entered(gate)
        await self.expect(self.image).to_have_js_property("naturalWidth", 320)
        await self.expect(self.status).to_be_hidden()
        await self.expect(self.dialog.locator("#detailStats")).not_to_contain_text("320 × 200")
        await self.release(gate)
        await self.assert_original_actions("random")

    async def test_uncached_prompt_plus_gallery_loads_original_and_zoom(self):
        png = PngImagePlugin.PngInfo()
        png.add_text("anima_random_webui", json.dumps({"resolved_prompt_full": "blue sky", "sequence": 3,
                                                     "sample_seed": 9, "prompt_seed": 7}))
        png.add_text("prompt", json.dumps({"42": {"class_type": "AnimaPromptPlusClipEncode",
                                                 "inputs": {"text": "blue sky, "}}}))
        png.add_text("anima_prompt", json.dumps({"42": {"positive": "blue sky, "}}))
        row = await self.eligible_artwork("random", cached=False, positive="blue sky, ", pnginfo=png)
        await self.show_gallery()
        card = self.page.locator(f'#gallery .image-card[data-record-id="{row["id"]}"]')
        await self.expect(card).to_have_attribute("data-thumbnail-state", "loaded")
        await card.locator(".image-card-open").click()
        await self.assert_original_actions("random")

    async def test_eligible_cached_gallery_keeps_first_screen_and_scroll_offline(self):
        await self.page.set_viewport_size({"width": 1440, "height": 720})
        first = await self.eligible_artwork("random")
        body = make_thumbnail(solid_png((320, 200), self.thumb_color))
        with patch.object(self.comfy, "local_only_reason", "offline", create=True):
            for index in range(23):
                row = await self.app[HISTORY_KEY].add_image(
                    batch_id=first["batch_id"], sequence=4 + index, prompt_id=f"early-{index}",
                    image={"filename": f"image_{index:05}_.png", "subfolder": first["subfolder"]},
                    sample_seed=0, prompt_seed=0, positive_prompt="", negative_prompt="", settings={},
                )
                cache_legacy_thumbnail(self.root / "data", row, body)
            await self.show_gallery()
            cards = self.page.locator("#gallery .image-card")
            await self.expect(cards).to_have_count(24)
            await self.expect(cards.first).to_have_attribute("data-thumbnail-state", "loaded")
            self.assertNotIn(("GET", self.legacy_path + "/legacy-preview"), self.requests)
            for card in (cards.nth(11), cards.last, cards.first, cards.last):
                await card.scroll_into_view_if_needed()
                await self.expect(card).to_have_attribute("data-thumbnail-state", "loaded")
                await self.expect(card.locator("img")).to_have_js_property("naturalWidth", 320)
            self.assertEqual(self.requests.count(("GET", self.legacy_path + "/legacy-preview")), 1)
            self.assertNotIn(("GET", self.legacy_path), self.requests)
            await self.expect(self.page.locator("dialog[open]")).to_have_count(0)

    async def test_eligible_single_retries_when_original_returns_without_disconnect(self):
        row = await self.eligible_artwork("single")
        path = self.root / "install" / "output" / row["subfolder"] / row["filename"]
        original = path.read_bytes()
        path.unlink()
        await self.page.locator('[data-workbench="single"]').click()
        await self.expect(self.page.locator("#singlePreviewImage")).to_have_js_property("naturalWidth", 320)
        path.write_bytes(original)
        await self.page.locator("#singlePreviewOpen").click()
        await self.assert_original_actions("single")
        await self.page.keyboard.press("Escape")
        await self.expect(self.page.locator("#singlePreviewImage")).to_have_js_property("naturalWidth", 960)

    async def test_eligible_single_retries_cached_canvas_and_open_detail_on_reconnect(self):
        await self.eligible_artwork("single")
        with patch.object(self.comfy, "status", side_effect=ComfyError("offline")), patch.object(
                self.comfy, "local_only_reason", "offline", create=True):
            await self.page.wait_for_function("!refreshConnection.pending")
            await self.page.evaluate("refreshConnection()")
            await self.page.locator('[data-workbench="single"]').click()
            await self.expect(self.page.locator("#singlePreviewImage")).to_have_js_property("naturalWidth", 320)
            await self.page.locator("#singlePreviewOpen").click()
            await self.expect(self.image).to_have_js_property("naturalWidth", 320)
            await self.expect(self.dialog.locator('[data-detail-value="output-size"] dd')).to_have_text("—")
        await self.page.wait_for_function("!refreshConnection.pending")
        await self.page.evaluate("refreshConnection()")
        await self.assert_original_actions("single")
        await self.page.keyboard.press("Escape")
        await self.expect(self.page.locator("#singlePreviewImage")).to_have_js_property("naturalWidth", 960)

    async def assert_cached_detail(self, row):
        await self.expect(self.image).to_have_attribute("src", self.legacy_url)
        await self.image.evaluate("img => img.decode()")
        await self.expect(self.status).to_be_hidden()
        await self.expect(self.dialog.locator("#detailPreviewState")).to_be_hidden()
        await self.expect(self.dialog.locator("#detailStats")).not_to_contain_text("原图归属")
        await self.expect(self.dialog.locator('[data-detail-value="output-size"] dd')).to_have_text("—")
        await self.expect(self.image).to_have_accessible_name("放大查看")
        await self.assert_pixels(row["settings"]["workbench"])
        for selector in ("#detailDownload", "#useAsInputImage", "#revealImageFile"):
            await self.expect(self.dialog.locator(selector)).to_be_disabled()
        await self.image.click()
        zoom = self.page.locator("#imagePreviewDialog")
        await self.expect(zoom).to_be_visible()
        await self.expect(zoom.locator("#imagePreviewTitle")).to_have_text(row["filename"])
        await self.expect(zoom.locator(".image-preview-local")).to_be_hidden()
        enlarged = zoom.locator("#imagePreviewImage")
        await self.expect(enlarged).to_have_attribute("src", self.legacy_url)
        await self.expect(enlarged).to_be_visible()
        self.assertEqual(await enlarged.evaluate("img => [img.naturalWidth, img.naturalHeight]"), [320, 200])
        await self.page.keyboard.press("Escape")
        await self.expect(zoom).to_be_hidden()
        await self.expect(self.image).to_be_visible()
        await self.assert_pixels(row["settings"]["workbench"])
        self.assertIn(("GET", self.legacy_path + "/legacy-preview"), self.requests)
        for path in (self.legacy_path, self.legacy_path + "/thumbnail"):
            self.assertNotIn(("GET", path), self.requests)
        reads = [call.args[0]["filename"] for call in self.comfy.image_bytes.await_args_list]
        self.assertNotIn(row["filename"], reads)

    async def test_legacy_cache_opens_from_gallery_without_original_access_or_compatibility_messages(self):
        row = await self.add_legacy("random")
        await self.show_gallery()
        card = self.page.locator(f'#gallery .image-card[data-record-id="{row["id"]}"]')
        await self.expect(card).to_have_attribute("data-thumbnail-state", "loaded")
        await self.expect(card.locator(".image-failure")).to_be_hidden()
        self.assertEqual(await card.locator("img").evaluate("img => img.naturalWidth"), 320)
        await card.locator(".image-card-open").click()
        await self.assert_cached_detail(row)

    async def test_legacy_cache_opens_from_single_canvas_without_original_access_or_compatibility_messages(self):
        row = await self.add_legacy("single")
        await self.page.locator('[data-workbench="single"]').click()
        canvas = self.page.locator("#singlePreviewImage")
        await self.expect(canvas).to_have_attribute("src", self.legacy_url)
        await canvas.evaluate("img => img.decode()")
        await self.expect(self.page.locator("#singlePreviewStatus")).to_have_text(f"{row['filename']} · Seed 9")
        await self.page.locator("#singlePreviewOpen").click()
        await self.assert_cached_detail(row)

    async def test_single_legacy_preview_retries_once_if_pending_response_arrives_after_reconnect(self):
        row = await self.add_legacy("single")
        pending, release = asyncio.Event(), asyncio.Event()

        async def delay_pending(route):
            if release.is_set():
                await route.continue_()
                return
            pending.set()
            await release.wait()
            await route.fulfill(status=503, json={"code": "preview_pending"})

        await self.page.route(self.origin + self.legacy_url, delay_pending)
        try:
            with patch.object(self.comfy, "status", side_effect=ComfyError("offline")):
                await self.page.wait_for_function("!refreshConnection.pending")
                await self.page.evaluate("refreshConnection()")
                await self.expect(self.page.locator("#connection.offline")).to_be_visible()
                await self.page.locator('[data-workbench="single"]').click()
                await asyncio.wait_for(pending.wait(), timeout=10)
            await self.page.wait_for_function("!refreshConnection.pending")
            await self.page.evaluate("refreshConnection()")
            await self.expect(self.page.locator("#connection.online")).to_be_visible()
        finally:
            release.set()
        canvas = self.page.locator("#singlePreviewImage")
        await self.expect(canvas).to_have_js_property("naturalWidth", 320)
        await self.expect(canvas).to_be_visible()
        await self.expect(self.page.locator("#singlePreviewRetry")).to_be_hidden()
        await self.expect(self.page.locator("#singlePreviewStatus")).to_have_text(f"{row['filename']} · Seed 9")
        # The held request was fulfilled in the browser. Only the retry reaches the server.
        self.assertEqual(self.requests.count(("GET", self.legacy_path + "/legacy-preview")), 1)

    async def test_missing_legacy_preview_on_single_canvas_still_opens_details_and_can_retry(self):
        row = await self.add_legacy("single", cached=False)
        await self.page.locator('[data-workbench="single"]').click()
        await self.expect(self.page.locator("#singlePreviewStatus")).to_have_text("暂无预览")
        await self.expect(self.page.locator("#singlePreviewImage")).to_be_hidden()
        await self.page.locator("#singlePreviewOpen").click()
        await self.expect(self.status).to_have_text("暂无预览")
        await self.expect(self.dialog.locator("#detailPositive")).to_have_value("saved text")
        await self.page.keyboard.press("Escape")
        cache_legacy_thumbnail(self.root / "data", row, make_thumbnail(solid_png((320, 200), self.colors["single"])))
        await self.page.locator("#singlePreviewRetry").click()
        canvas = self.page.locator("#singlePreviewImage")
        await canvas.evaluate("img => img.decode()")
        await self.expect(canvas).to_be_visible()
        await self.expect(self.page.locator("#singlePreviewRetry")).to_be_hidden()
        await self.expect(self.page.locator("#singlePreviewStatus")).to_have_text(f"{row['filename']} · Seed 9")

    async def test_missing_legacy_preview_keeps_facts_and_never_opens_the_same_named_original(self):
        history = self.app[HISTORY_KEY]
        row = await self.add_legacy("random", cached=False, filename="single.png")
        await self.show_gallery()
        card = self.page.locator(f'#gallery .image-card[data-record-id="{row["id"]}"]')
        await self.expect(card.locator(".image-failure")).to_have_text("暂无预览")
        await self.expect(card.get_by_role("button", name="重新加载缩略图")).to_be_hidden()
        await card.locator(".image-card-open").click()
        await self.expect(self.dialog).to_be_visible()
        await self.expect(self.status).to_have_text("暂无预览")
        await self.expect(self.dialog.locator("#detailPreviewState")).to_be_hidden()
        await self.expect(self.dialog.locator("#detailStats")).not_to_contain_text("原图归属")
        await self.expect(self.dialog.locator("#detailPositive")).to_have_value("saved text")
        for selector in ("#detailDownload", "#useAsInputImage", "#revealImageFile"):
            await self.expect(self.dialog.locator(selector)).to_be_disabled()
        await self.dialog.locator('[data-detail-action="more"]').click()
        await self.dialog.locator("#deleteRecord").click()
        await self.expect(self.page.locator("#historyDeleteFile")).to_be_disabled()
        await self.page.locator("#historyDeleteRecord").click()
        await self.expect(card).to_have_count(0)
        self.assertIn(("GET", self.legacy_path + "/legacy-preview"), self.requests)
        self.assertNotIn(("GET", self.legacy_path), self.requests)
        self.assertNotIn(("GET", self.legacy_path + "/thumbnail"), self.requests)
        self.assertEqual((await history.list_images())["total"], 2)

    async def open_card(self, workbench):
        card = self.cards[workbench]
        await card.scroll_into_view_if_needed()
        await self.expect(card).to_have_attribute("data-thumbnail-state", "loaded")
        await card.locator(".image-card-open").click()
        await self.expect(self.dialog).to_be_visible()

    async def test_both_workbenches_show_saved_facts_and_never_fill_sparse_rows_from_current_settings(self):
        history = self.app[HISTORY_KEY]
        await history.create_batch("same-facts", 2, {})
        for seq, workbench in enumerate(("random", "single"), 1):
            settings = {
                "workbench": workbench, "model_profile": "anima", "model_name": "requested.safetensors",
                "width": 512, "height": 640, "base_mode": "normal", "steps": 12, "cfg": 0,
                "sampler_name": "euler", "scheduler": "simple", "loras": [], "zero_negative": False,
                "single": {"normal_pipeline": "primary", "zero_negative": False},
                "upscalers": {"face_refine": {"enabled": False}},
            }
            record = await history.add_image(
                batch_id="same-facts", sequence=seq, prompt_id=workbench, image={"filename": "single.png"}, original=self.receipts["single.png"],
                sample_seed=0, prompt_seed=0, positive_prompt="Clouds\n<blue>", negative_prompt="",
                bound_resources={"unet": "real/cloud.safetensors", "loras": []}, settings=settings,
            )
            self.cards[workbench + "-full"] = self.page.locator(f'#gallery .image-card[data-record-id="{record["id"]}"]')
        await self.show_gallery()
        expected = None
        for workbench, label in (("random", "随机工作台"), ("single", "单图工作台")):
            await self.open_card(workbench + "-full")
            await self.expect(self.dialog.locator('[data-detail-value="output-size"] dd')).to_have_text("960 × 1440")
            rows = await self.dialog.locator("#detailStats > div").evaluate_all(
                "rows => rows.map(row => [row.querySelector('dt').textContent, row.querySelector('dd').textContent])")
            facts = dict(rows)
            self.assertEqual(rows[:2], [["来源", label], ["模型档案", "Anima"]])
            await self.expect(self.dialog.locator("#detailMain")).not_to_contain_text("原图归属")
            self.assertEqual(facts["主模型"], "real/cloud.safetensors")
            self.assertEqual(facts["图像种子"], "0")
            self.assertEqual(facts["提示词种子"], "0")
            self.assertEqual(facts["底图尺寸"], "512 × 640")
            self.assertEqual(facts["最终图片尺寸"], "960 × 1440")
            details = self.dialog.locator("#detailSelection")
            await self.expect(details.locator('[data-single-detail-group="sampling"]')).to_contain_text("CFG0")
            await self.expect(details.locator('[data-single-detail-group="loras"]')).to_contain_text("未使用")
            await self.expect(details.locator('[data-single-detail-group="repairs"]')).to_contain_text("脸部细化未启用")
            await self.expect(details.locator('[data-single-detail-group="repairs"]')).not_to_contain_text("SeedVR2")
            await self.expect(details.locator("#detailPositive")).to_have_value("Clouds\n<blue>")
            await self.expect(details.locator("#detailNegative")).to_have_value("")
            shared = [row for row in rows if row[0] != "来源"]
            if expected is not None:
                self.assertEqual(shared, expected)
            expected = shared
            await self.page.keyboard.press("Escape")
            await self.open_card(workbench)
            await self.expect(self.dialog.locator('[data-detail-value="output-size"] dd')).to_have_text(
                " × ".join(map(str, self.sizes[workbench])))
            details = self.dialog.locator("#detailMain")
            self.assertNotIn("主模型", await details.locator("dt").all_text_contents())
            await self.expect(details.locator('[data-detail-value="model"]')).to_have_count(0)
            warning = "未核实主模型，无法直接重生成"
            await self.expect(details.get_by_text(warning, exact=True)).to_have_count(1)
            # A missing value must remain absent, alongside the explicit verification warning.
            content = (await details.text_content()).replace(warning, "", 1)
            for value in ("主模型", "底图尺寸", "CFG", "工作流版本", "未记录", "SeedVR2", "0 女", "负向条件", "未使用"):
                self.assertNotIn(value, content)
            await self.page.keyboard.press("Escape")

    async def test_narrow_keyboard_replay_returns_focus_to_visible_more_and_shows_its_own_reason(self):
        async def options(route):
            ref = route.request.url.split("?artwork=")[1]
            self.assertIn("?artwork=" + ref, [url[url.index("?"):] for url in self.urls.values()])
            await route.fulfill(json={"artwork_ref": ref, "modes": {
                "replay": {"available": False, "reasons": ["历史提示词缺失"]},
                "prompt_variant": {"available": True, "reasons": []},
            }})

        await self.page.route("**/regeneration-options?artwork=*", options)
        await self.show_gallery()
        await self.open_card("random")
        await self.page.set_viewport_size({"width": 320, "height": 568})
        dock = self.dialog.locator(".detail-primary-actions")
        await self.expect(dock.locator("#revealImageFile")).to_be_in_viewport(ratio=1)
        self.assertTrue(await self.dialog.locator(".detail-copy").evaluate("node => node.scrollWidth === node.clientWidth"))
        more = dock.locator('[data-detail-action="more"]')
        await more.press("Enter")
        await more.press("ArrowUp")
        replay = self.dialog.locator("#detailMoreActions #reproduceImage")
        await self.expect(replay).to_be_focused()
        await self.expect(replay).to_be_in_viewport()
        await self.page.keyboard.press("Enter")
        close = self.dialog.locator("#closeReplayDrawer")
        await self.expect(close).to_be_focused()
        await self.expect(close).to_be_in_viewport(ratio=1)
        await self.expect(self.dialog.locator("#replayStatus")).to_contain_text("历史提示词缺失")
        await self.expect(self.dialog.locator("#confirmReplay")).to_be_disabled()
        await self.page.keyboard.press("Escape")
        await self.expect(more).to_be_focused()
        await self.expect(more).to_be_in_viewport()
        await dock.locator("#variantButton").click()
        await self.expect(self.dialog.locator("#confirmVariant")).to_be_enabled()
        await self.expect(self.dialog.locator("#variantStatus")).not_to_contain_text("历史提示词缺失")
        await self.page.keyboard.press("Escape")
        await self.expect(dock.locator("#variantButton")).to_be_focused()
        self.assertFalse(any(path.endswith("/regenerate") for _, path in self.requests))

    async def test_unknown_profile_preserves_the_original_text_and_seeds_for_reading(self):
        history = self.app[HISTORY_KEY]
        await history.create_batch("unknown-profile", 1, {})
        saved = await history.add_image(
            batch_id="unknown-profile", sequence=1, prompt_id="retired", image={"filename": "single.png"}, original=self.receipts["single.png"],
            sample_seed=0, prompt_seed=71, positive_prompt="Moon\ncloud", negative_prompt="grain",
            settings={"workbench": "random", "model_profile": "retired_architecture"},
        )
        self.cards["retired"] = self.page.locator(f'#gallery .image-card[data-record-id="{saved["id"]}"]')
        await self.show_gallery()
        await self.open_card("retired")
        await self.expect(self.dialog.locator('[data-detail-value="profile"] dd')).to_have_text("retired_architecture")
        await self.expect(self.dialog.locator('[data-detail-value="sample-seed"] dd')).to_have_text("0")
        await self.expect(self.dialog.locator('[data-detail-value="prompt-seed"] dd')).to_have_text("71")
        await self.dialog.locator('[data-single-detail-group="prompts"] > summary').click()
        await self.expect(self.dialog.locator("#detailPositive")).to_have_value("Moon\ncloud")
        await self.expect(self.dialog.locator("#detailNegative")).to_have_value("grain")
        self.assertFalse(any(path.endswith("/regenerate") for _, path in self.requests))

    async def test_preview_switch_discards_cached_permissions_and_late_checks_without_any_submit(self):
        await self.show_gallery()
        await self.open_card("single")
        first, second = (self.paths[workbench].rsplit("/", 1)[-1] for workbench in ("single", "random"))
        entered, release = asyncio.Event(), asyncio.Event()
        requests = []

        async def options(route):
            current = route.request.url.split("/")[-2]
            requests.append(current)
            allowed = current == first
            if not allowed:
                entered.set()
                await release.wait()
            ref = route.request.url.split("?artwork=")[1]
            self.assertIn("?artwork=" + ref, [url[url.index("?"):] for url in self.urls.values()])
            await route.fulfill(json={"artwork_ref": ref, "modes": {
                "replay": {"available": allowed},
                "prompt_variant": {"available": allowed, "reasons": [] if allowed else ["旧图限制"]},
            }})

        await self.page.route("**/regeneration-options?artwork=*", options)
        variant = self.dialog.locator("#variantButton")
        confirm = self.dialog.locator("#confirmVariant")
        await variant.click()
        await self.expect(confirm).to_be_enabled()

        async def navigate(button, workbench):
            await self.image.click()
            await self.page.locator(button).click()
            await self.expect(self.dialog.locator("#detailMeta")).to_contain_text(workbench + ".png")
            await self.page.keyboard.press("Escape")
            await self.expect(self.image).to_have_attribute("src", self.urls[workbench])

        try:
            await navigate("#imagePreviewNext", "random")
            await variant.click()
            await self.expect(confirm).to_be_disabled()
            await asyncio.wait_for(entered.wait(), 4)
            await navigate("#imagePreviewPrevious", "single")
            await variant.click()
            await self.expect(confirm).to_be_enabled()
            async with self.page.expect_response(f"**/history/{second}/regeneration-options?artwork=*"):
                release.set()
            await self.page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            await self.expect(self.dialog.locator("#variantStatus")).not_to_contain_text("旧图限制")
            await self.expect(confirm).to_be_enabled()
            self.assertEqual(requests, [first, second, first])
            self.assertFalse(any(path.endswith("/regenerate") for _, path in self.requests))
        finally:
            release.set()

    async def test_motif_only_krea_history_shows_three_actions_and_preserves_snapshot(self):
        settings = {"workbench": "random", "model_profile": "krea2",
                    "krea_cast": {"version": 2, "character_mode": "off", "motif_mode": "fixed",
                                  "motif_fixed": "The lake at dusk."}}
        motif = {"title": "固定母题", "text": "The lake at dusk."}
        recipe = {"version": 2, "character_mode": "off", "motif_source_mode": "fixed", "actors": [], "motif": motif}
        history = self.app[HISTORY_KEY]
        await history.create_batch("motif-only", 1, settings)
        record = await history.add_image(batch_id="motif-only", sequence=1, prompt_id="dusk",
                                         image={"filename": "random.png"}, original=self.receipts["random.png"], sample_seed=21, prompt_seed=42,
                                         positive_prompt=motif["text"], negative_prompt="", settings=settings,
                                         resolved_selection={"krea_cast": [recipe]})
        self.cards["krea"] = self.page.locator(f'#gallery .image-card[data-record-id="{record["id"]}"]')
        await self.show_gallery()
        await self.open_card("krea")
        await self.expect(self.dialog.locator("#detailStats")).to_contain_text("由母题决定")
        await self.expect(self.dialog.locator("#detailSelection")).to_contain_text(motif["text"])
        await self.expect(self.dialog.locator("#reproduceImage")).to_have_text("原样复现")
        await self.dialog.locator("#variantButton").click()
        modes = self.dialog.locator("#variantModes")
        await self.expect(modes.locator("label:visible")).to_have_count(2)
        await self.expect(modes.get_by_text("同提示词换种子", exact=True)).to_be_visible()
        await self.expect(modes.get_by_text("按配置整组重抽", exact=True)).to_be_visible()
        await self.expect(modes.locator('[value="content_redraw"]')).to_be_disabled()

    async def test_future_pipeline_keeps_readable_details_and_explains_blocked_actions(self):
        history = self.app[HISTORY_KEY]
        settings = {"workbench": "random", "model_profile": "anima", "pipeline_version": 6}
        await history.create_batch("future", 1, settings)
        row = await history.add_image(
            batch_id="future", sequence=1, prompt_id="future", image={"filename": "random.png"},
            original=self.receipts["random.png"], positive_prompt="old clock", negative_prompt="",
            sample_seed=0, prompt_seed=0, settings=settings,
        )
        self.cards["future"] = self.page.locator(f'#gallery .image-card[data-record-id="{row["id"]}"]')
        await self.show_gallery()
        await self.open_card("future")
        await self.expect(self.dialog.locator('[data-detail-value="sample-seed"] dd')).to_have_text("0")
        await self.dialog.locator('[data-detail-action="more"]').click()
        await self.dialog.locator("#reproduceImage").click()
        await self.expect(self.dialog.locator("#replayStatus")).to_contain_text("流程版本 6")
        await self.expect(self.dialog.locator("#replayStatus")).to_contain_text("复制提示词")
        await self.expect(self.dialog.locator("#confirmReplay")).to_be_disabled()
        await self.page.keyboard.press("Escape")
        await self.dialog.locator("#variantButton").click()
        await self.expect(self.dialog.locator("#variantStatus")).to_contain_text("流程版本 6")
        await self.expect(self.dialog.locator("#confirmVariant")).to_be_disabled()
        self.assertFalse(any(url.endswith("/regenerate") for _, url in self.requests))
        self.assertEqual((await history.get_image(row["id"]))["settings"], settings)

    async def test_unverified_record_explains_why_a_replay_cannot_be_submitted(self):
        await self.show_gallery()
        await self.open_card("random")
        await self.dialog.locator('[data-detail-action="more"]').click()
        await self.dialog.locator("#reproduceImage").click()
        status = self.dialog.locator("#replayStatus")
        await self.expect(status).to_contain_text("无法核实原主模型")
        await self.expect(status).to_contain_text("载入设置")
        await self.expect(self.dialog.locator("#confirmReplay")).to_be_disabled()
        self.assertFalse(any(method == "POST" and url.endswith("/regenerate") for method, url in self.requests))

    async def test_shared_legacy_sources_must_be_chosen_together_and_singleton_is_hidden(self):
        verified_peer(self.comfy)
        settings = {"random_pose": True, "random_clothing": True, "random_background": True,
                    "pools": {section: {"mode": "all"} for section in ("pose", "clothing", "background")}}
        selected = {"pose": [{"id": "pose:stand", "snapshot_version": 2, "prompt": "window"}],
                    "background": [{"id": "background:old", "snapshot_version": 2, "prompt": "window"}],
                    "clothing": [{"id": "clothing:coat", "snapshot_version": 2, "prompt": "red coat"}]}
        item = await archived_image(self.app, capture=True, settings=settings, prompt_id="legacy",
                                    image={"filename": "random.png"}, sample_seed=0, prompt_seed=0,
                                    resolved_selection=selected, positive_prompt="red coat ,  window, finish",
                                    negative_prompt="  keep, unchanged  ")
        await self.app[ARTWORK_PREVIEWS_KEY].idle()
        item = await self.app[HISTORY_KEY].get_image(item["id"])
        self.assertEqual(item["preview"]["status"], "ready")
        self.cards["shared"] = self.page.locator(f'#gallery .image-card[data-record-id="{item["id"]}"]')
        await self.show_gallery()
        await self.open_card("shared")
        await self.dialog.locator("#variantButton").click()
        await self.dialog.locator("#variantModes").get_by_text("选择内容重抽", exact=True).click()
        choices = self.dialog.locator("#redrawSections")
        status = self.dialog.locator("#variantStatus")
        confirm = self.dialog.locator("#confirmVariant")
        await self.expect(choices.locator("label:visible")).to_have_count(2)
        await self.expect(choices.locator("label", has_text="服装")).not_to_be_visible()
        for label in ("姿势", "背景"):
            await self.expect(status).to_contain_text(label)
        await choices.locator("label", has_text="姿势").click()
        await self.expect(status).to_contain_text("背景")
        await self.expect(confirm).to_be_disabled()
        self.assertFalse(self.comfy.submissions)
        await choices.locator("label", has_text="背景").click()
        await self.expect(confirm).to_be_enabled()
        await self.dialog.locator("#variantDrawerCount").fill("1")
        path = f"/api/history/{item['id']}/regenerate"
        async with self.page.expect_response(self.origin + path) as pending:
            await confirm.click()
        response = await pending.value
        self.assertEqual(response.status, 201, (await response.text())[:400])
        body = response.request.post_data_json
        self.assertEqual((body["mode"], body["artwork"], body["count"]), ("content_redraw", item["artwork_ref"], 1))
        self.assertEqual(body["sections"], ["pose", "background"])
        self.expected_fake_submissions, self.expected_batch_requests = 1, 0
        self.assertEqual((await self.app[MANAGER_KEY].wait())["status"], "completed")
        self.assertEqual(self.requests.count(("POST", path)), 1)
        await self.expect(self.dialog).not_to_be_visible()
        latest = (await self.app[HISTORY_KEY].list_images())["items"][0]
        texts = [n["inputs"].get("text") for n in self.comfy.submissions[0]["prompt"].values()]
        self.assertEqual(latest["positive_prompt"], "red coat ,  sitting, indoors, finish")
        self.assertEqual(latest["negative_prompt"], "  keep, unchanged  ")
        self.assertIn(latest["positive_prompt"], texts)
        self.assertIn(latest["negative_prompt"], texts)
        self.assertEqual(await self.app[HISTORY_KEY].get_image(item["id"]), item)

    async def auxiliary_change_source(self):
        from anima_webui.workflow import DEFAULT_SETTINGS

        inventory = await self.comfy.resource_inventory()
        rows = []
        for kind, role, key in (("vaes", "anima.vae", "vae_name"), ("clips", "anima.clip", "clip_name")):
            name = DEFAULT_SETTINGS[key]
            inventory[kind] = [name]
            rows.append({"kind": kind, "name": name, "status": "recognized", "roles": [role],
                         "source": "header", "fingerprint": "v2:" + "1" * 64})
        inventory["resource_inspection"] = {"version": 1, "supported": True, "items": rows}

        async def resources():
            return inventory

        self.comfy.resource_inventory = resources
        verified_peer(self.comfy)
        manager = self.app[MANAGER_KEY]
        await manager.start({"random_pose": True, "pools": {"pose": {"mode": "all"}}, "count": 1})
        self.expected_batch_requests, self.expected_fake_submissions = 0, 1
        self.assertEqual((await manager.wait())["status"], "completed")
        await self.app[ARTWORK_PREVIEWS_KEY].idle()
        item = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.cards["source"] = self.page.locator(f'#gallery .image-card[data-record-id="{item["id"]}"]')
        for row in rows:
            row["fingerprint"] = "v2:" + "2" * 64
        return item, rows

    async def review_reroll(self):
        await self.show_gallery()
        await self.open_card("source")
        await self.dialog.locator("#variantButton").click()
        modes = self.dialog.locator("#variantModes")
        confirm = self.dialog.locator("#confirmVariant")
        await self.expect(self.dialog.locator("#variantStatus")).to_contain_text("原资源不可用")
        await modes.get_by_text("按此配置再抽", exact=True).click()
        review = self.dialog.locator("[data-resource-review]")
        await self.expect(review).to_be_visible()
        await self.expect(review).to_contain_text("VAE")
        await self.expect(review).to_contain_text("文本编码器")
        await self.expect(review).to_contain_text("同名文件已变化")
        checks = review.get_by_role("checkbox")
        await self.expect(checks).to_have_count(2)
        await checks.nth(0).check()
        await self.expect(confirm).to_be_disabled()
        await checks.nth(1).check()
        await self.expect(confirm).to_be_enabled()
        await self.dialog.locator("#variantDrawerCount").fill("1")
        return review, checks, confirm

    @fixture.launcher_owned
    async def test_lost_reroll_reply_after_switch_and_reload_recalls_only_the_original(self):
        item, _ = await self.auxiliary_change_source()
        _, _, confirm = await self.review_reroll()
        path = f"/api/history/{item['id']}/regenerate"
        lost = asyncio.Event()
        sent = []

        async def lose_reply(route):
            response = await route.fetch()
            sent.append((response.status, await response.json(), route.request.post_data_json))
            await route.abort()
            lost.set()

        await self.page.route(self.origin + path, lose_reply, times=1)
        await confirm.click()
        await asyncio.wait_for(lost.wait(), 12)
        status, first, wire = sent[0]
        self.assertEqual(status, 201, first)
        self.expected_fake_submissions = 2
        self.assertEqual((await self.app[MANAGER_KEY].wait())["status"], "completed")
        await self.page.wait_for_function("!submitInFlight")
        stored = await self.page.evaluate("""() => Object.entries(sessionStorage)
            .filter(([key]) => key.startsWith('atelier-batch-v1:'))""")
        self.assertEqual(len(stored), 1)
        self.assertNotIn(wire["resource_confirmation"], str(stored))
        owner = await (await self.context.request.get(self.origin + "/api/launcher-health")).json()
        for action in ("wait", "cancel"):
            response = await self.context.request.post(self.origin + "/api/launcher-switch", data={
                "token": self.switch_token, "instance_id": owner["instance_id"], "switch_id": "a" * 32,
                "action": action,
            })
            self.assertEqual(response.status, 200, await response.text())

        await self.page.reload()
        await self.page.wait_for_function("initialized && refreshConnection.session?.switch_epoch === 2")
        self.assertEqual(self.requests.count(("POST", path)), 1)
        _, _, confirm = await self.review_reroll()
        async with self.page.expect_response(self.origin + path) as pending:
            await confirm.click()
        reply = await pending.value
        self.assertEqual(reply.status, 201, await reply.text())
        receipt, retry = await reply.json(), reply.request.post_data_json
        self.assertNotEqual(wire["resource_confirmation"], retry["resource_confirmation"])
        self.assertEqual(reply.request.headers["x-atelier-workbench"], "receipt-only")
        self.assertEqual(wire["request_id"], retry["request_id"])
        self.assertEqual((receipt["id"], receipt["recalled"], receipt["status"]), (first["id"], True, "completed"))
        self.assertEqual(self.requests.count(("POST", path)), 2)
        self.assertEqual(len(self.comfy.submissions), 2)
        await self.expect(self.dialog).not_to_be_visible()
        self.assertFalse(await self.page.evaluate("""() => Object.keys(sessionStorage)
            .some(key => key.startsWith('atelier-batch-v1:'))"""))

    async def test_reroll_requires_every_auxiliary_change_and_refreshes_after_a_second_swap(self):
        item, rows = await self.auxiliary_change_source()
        manager = self.app[MANAGER_KEY]
        review, checks, confirm = await self.review_reroll()

        path = f"/api/history/{item['id']}/regenerate"
        rows[0]["fingerprint"] = "v2:" + "3" * 64
        async with self.page.expect_response(self.origin + path) as pending:
            await confirm.click()
        refused = await pending.value
        self.assertEqual(refused.status, 400)
        self.assertIn("刷新", (await refused.json())["error"])
        await self.expect(review).to_contain_text("333333333333")
        await self.expect(confirm).to_be_disabled()
        self.assertEqual(len(self.comfy.submissions), 1)
        for checkbox in await checks.all():
            await self.expect(checkbox).not_to_be_checked()
            await checkbox.check()
        async with self.page.expect_response(self.origin + path) as pending:
            await confirm.click()
        accepted = await pending.value
        self.assertEqual(accepted.status, 201, await accepted.text())
        self.expected_fake_submissions = 2
        self.assertNotEqual(accepted.request.post_data_json["resource_confirmation"],
                            refused.request.post_data_json["resource_confirmation"])
        self.assertEqual((await manager.wait())["status"], "completed")
        self.assertEqual(self.requests.count(("POST", path)), 2)
        await self.expect(self.dialog).not_to_be_visible()
        self.assertEqual(await self.app[HISTORY_KEY].get_image(item["id"]), item)

    async def test_checked_replay_posts_the_displayed_artwork_and_saves_another_work(self):
        verified_peer(self.comfy)
        # Replay owns the archived settings, independently of an unfinished form.
        await self.page.locator("#count").fill("1.5")
        await self.expect(self.page.locator("#numericIssues")).to_contain_text("1.5")
        await self.expect(self.page.locator("#startButton")).to_be_disabled()
        item = await archived_image(self.app, capture=True, settings={"workbench": "random", "model_profile": "anima"},
                                    prompt_id="checked", image={"filename": "random.png"}, sample_seed=0, prompt_seed=0,
                                    positive_prompt="Blue teapot", negative_prompt="blur")
        self.cards["archived"] = self.page.locator(f'#gallery .image-card[data-record-id="{item["id"]}"]')
        await self.show_gallery()
        await self.open_card("archived")
        await self.dialog.locator('[data-detail-action="more"]').click()
        await self.dialog.locator("#reproduceImage").click()
        await self.expect(self.dialog.locator("#confirmReplay")).to_be_enabled()
        path = f"/api/history/{item['id']}/regenerate"
        async with self.page.expect_response(self.origin + path) as pending:
            await self.dialog.locator("#confirmReplay").click()
        response = await pending.value
        self.assertEqual(response.status, 201, (await response.text())[:400])
        body = response.request.post_data_json
        self.assertEqual((body["mode"], body["artwork"]), ("replay", item["artwork_ref"]))
        self.expected_fake_submissions, self.expected_batch_requests = 1, 0
        self.assertEqual((await self.app[MANAGER_KEY].wait())["status"], "completed")
        await self.expect(self.dialog).not_to_be_visible()
        self.assertEqual(self.requests.count(("POST", path)), 1)
        latest = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertNotEqual(latest["artwork_ref"], item["artwork_ref"])
        self.assertEqual(latest["model_load"]["status"], "verified")
        self.assertEqual((latest["positive_prompt"], latest["negative_prompt"]), ("Blue teapot", "blur"))
        self.assertEqual((latest["sample_seed"], latest["prompt_seed"]), (0, 0))
        await self.expect(self.page.locator("#count")).to_have_value("1.5")

    async def test_retired_krea_history_shows_reroll_reason_and_keeps_frozen_actions_available(self):
        inventory = await self.comfy.resource_inventory()
        inventory["models"].append("krea2_turbo_int8_convrot.safetensors")

        async def installed_krea():
            return inventory

        self.comfy.resource_inventory = installed_krea
        settings = {"workbench": "random", "model_profile": "krea2", "extra_prompt": "Authored.",
                    "krea_prompt_pool": {"enabled": True, "ids": ["old-card"]}}
        verified_peer(self.comfy)
        saved_prompt = "Waves under moonlight.\nAuthored."
        record = await archived_image(self.app, capture=True,
            prompt_id="retired", image={"filename": "random.png"},
            sample_seed=75, prompt_seed=17, positive_prompt=saved_prompt, negative_prompt="", settings=settings,
            resolved_selection={"krea_prompt_pool": [{"id": "old-card", "text": "Waves under moonlight."}]},
        )
        self.cards["legacy"] = self.page.locator(f'#gallery .image-card[data-record-id="{record["id"]}"]')
        await self.show_gallery()
        await self.open_card("legacy")
        await self.expect(self.dialog.locator("#detailPositive")).to_have_value(saved_prompt)
        await self.dialog.locator('[data-detail-action="more"]').click()
        await self.dialog.get_by_role("button", name="原样复现", exact=True).click()
        await self.expect(self.dialog.locator("#confirmReplay")).to_be_enabled()
        await self.dialog.locator("#closeReplayDrawer").click()

        await self.dialog.locator("#variantButton").click()
        modes = self.dialog.locator("#variantModes")
        confirm = self.dialog.locator("#confirmVariant")
        status = self.dialog.locator("#variantStatus")
        await modes.get_by_text("按配置整组重抽", exact=True).click()
        await self.expect(modes.locator('[value="settings_reroll"]')).to_be_checked()
        await self.expect(status).to_be_visible()
        await self.expect(status).to_contain_text("独立自然语言提示词池已停用")
        await self.expect(confirm).to_be_disabled()
        await modes.get_by_text("同提示词换种子", exact=True).click()
        await self.expect(modes.locator('[value="prompt_variant"]')).to_be_checked()
        await self.expect(confirm).to_be_enabled()
        await self.expect(status).not_to_contain_text("已停用")

    async def observe_frames(self, opener):
        await opener.evaluate("""button => {
            button.addEventListener("click", () => {
                const dialog = document.getElementById("detailDialog"), figure = dialog.querySelector("figure");
                window.detailOnClick = {open: dialog.open, meta: document.getElementById("detailMeta").textContent};
                const frames = window.detailFrames = [];
                const sample = () => {
                    if (!dialog.open || frames !== window.detailFrames) return;
                    const visibility = {checkOpacity: true, checkVisibilityCSS: true};
                    if (dialog.checkVisibility(visibility))
                        frames.push([...figure.querySelectorAll("img")].filter(image => image.complete &&
                            image.naturalWidth && image.checkVisibility(visibility)).map(image => image.naturalWidth));
                    requestAnimationFrame(sample);
                };
                requestAnimationFrame(sample);
            }, {once: true});
        }""")

    async def assert_reveal(self, workbench, *, warm):
        width, height = self.sizes[workbench]
        await self.page.wait_for_function("width => window.detailFrames?.some(frame => frame.includes(width))", arg=width)
        self.assertEqual(await self.image.evaluate("img => [img.naturalWidth, img.naturalHeight]"), [width, height])
        await self.assert_pixels(workbench)
        frames = await self.page.evaluate("window.detailFrames")
        changes = [frame for index, frame in enumerate(frames) if not index or frame != frames[index - 1]]
        self.assertEqual(changes, [[width]] if warm else [[], [width]])

    async def assert_pixels(self, workbench=None):
        # Sample away from centered loading text and the image's rounded edges.
        capture = await self.dialog.locator("figure").screenshot()
        with Image.open(io.BytesIO(capture)) as screenshot:
            pixel = screenshot.getpixel((screenshot.width // 3, screenshot.height // 3))[:3]
        def matches(color):
            return all(abs(actual - target) <= 8 for actual, target in zip(pixel, color))
        self.assertFalse(matches(self.thumb_color), f"thumbnail painted in detail: {pixel}")
        if workbench:
            self.assertTrue(matches(self.colors[workbench]), (pixel, self.colors[workbench]))
        else:
            self.assertFalse(any(matches(color) for color in self.colors.values()), f"unexpected artwork: {pixel}")

    async def test_cold_gallery_opens_text_immediately_and_only_reveals_the_original(self):
        await self.page.emulate_media(reduced_motion="no-preference")
        gate = self.hold("GET", self.paths["single"])
        await self.show_gallery()
        await self.observe_frames(self.cards["single"].locator(".image-card-open"))
        await self.open_card("single")
        opening = await self.page.evaluate("window.detailOnClick")
        self.assertTrue(opening["open"])
        self.assertIn("single.png", opening["meta"])
        await self.entered(gate)
        await self.assert_pixels()
        size = self.dialog.locator('[data-detail-value="output-size"] dd')
        await self.expect(size).to_have_text("读取中…")
        await self.release(gate)
        await self.expect(size).to_have_text("960 × 1440")
        await self.assert_reveal("single", warm=False)
        self.assertEqual(self.requests.count(("GET", self.paths["single"])), 1)

    async def test_hovered_decoded_original_is_visible_on_first_detail_frame(self):
        await self.page.emulate_media(reduced_motion="no-preference")
        await self.show_gallery()
        card = self.cards["random"]
        await self.expect(card).to_have_attribute("data-thumbnail-state", "loaded")
        gate = self.hold("GET", self.paths["random"])
        # Observe production's actual decode completion, without issuing any
        # test-side load or decode that would itself prewarm the browser.
        await self.page.evaluate("""path => {
            const decode = HTMLImageElement.prototype.decode;
            HTMLImageElement.prototype.decode = function(...args) {
                const result = decode.apply(this, args);
                if (this.src === new URL(path, location.href).href)
                    result.then(() => {window.originalWarmed = true; HTMLImageElement.prototype.decode = decode;}, () => {});
                return result;
            };
        }""", self.urls["random"])
        opener = card.locator(".image-card-open")
        await opener.hover()
        await self.entered(gate)
        await self.release(gate)
        await self.page.wait_for_function("window.originalWarmed")
        await self.observe_frames(opener)
        await opener.click()
        await self.assert_reveal("random", warm=True)
        self.assertEqual(self.requests.count(("GET", self.paths["random"])), 1)

    async def test_failed_original_shows_error_without_thumbnail_and_reopen_recovers(self):
        await self.show_gallery()
        gate = self.hold("GET", self.paths["random"], error=True)
        await self.open_card("random")
        await self.entered(gate)
        await self.release(gate)
        await self.expect(self.status).to_contain_text("失败")
        await self.expect(self.status).to_be_visible()
        await self.assert_pixels()
        await self.page.keyboard.press("Escape")
        await self.expect(self.dialog).to_be_hidden()
        await self.open_card("random")
        await self.page.wait_for_function("document.getElementById('detailImage').naturalWidth === 1024")
        await self.expect(self.status).to_be_hidden()
        await self.assert_pixels("random")

    async def test_late_result_after_close_cannot_reveal_another_artwork(self):
        await self.show_gallery()
        first = self.hold("GET", self.paths["random"])
        second = self.hold("GET", self.paths["single"])
        await self.open_card("random")
        await self.entered(first)
        await self.page.keyboard.press("Escape")
        await self.expect(self.dialog).to_be_hidden()
        await self.observe_frames(self.cards["single"].locator(".image-card-open"))
        await self.open_card("single")
        await self.entered(second)
        await self.release(first)
        await self.assert_pixels()
        await self.release(second)
        await self.assert_reveal("single", warm=False)
        await self.expect(self.status).to_be_hidden()

    async def test_keyboard_opens_fullsize_while_original_is_pending(self):
        await self.page.emulate_media(reduced_motion="no-preference")
        await self.show_gallery()
        gate = self.hold("GET", self.paths["random"])
        await self.cards["random"].locator(".image-card-open").evaluate("""button => {
            button.addEventListener("click", () => {
                const image = document.getElementById("detailImage");
                image.focus();
                const focused = document.activeElement === image;
                image.dispatchEvent(new KeyboardEvent("keydown", {key: "Enter", bubbles: true, cancelable: true}));
                window.earlyDetailZoom = focused && document.getElementById("imagePreviewDialog").open;
            }, {once: true});
        }""")
        await self.open_card("random")
        self.assertTrue(await self.page.evaluate("window.earlyDetailZoom"))
        preview = self.page.locator("#imagePreviewDialog")
        await self.expect(preview.locator("#imagePreviewImage")).to_have_attribute("src", self.urls["random"])
        await self.entered(gate)
        await self.release(gate)
        await self.expect(preview.locator("#imagePreviewImage")).to_be_visible()
        await self.page.keyboard.press("Escape")
        await self.expect(preview).to_be_hidden()
        await self.expect(self.image).to_be_focused()
        await self.assert_pixels("random")

    async def test_single_workbench_opens_the_displayed_original_and_returns_focus(self):
        await self.page.locator('[data-workbench="single"]').click()
        canvas = self.page.locator("#singlePreviewImage")
        await self.expect(canvas).to_have_attribute("src", self.urls["single"])
        await canvas.evaluate("image => image.decode()")
        reads = self.requests.count(("GET", self.paths["single"]))
        opener = self.page.locator("#singlePreviewOpen")
        await self.observe_frames(opener)
        await opener.click()
        await self.expect(self.dialog.locator('[data-detail-value="output-size"] dd')).to_have_text("960 × 1440")
        await self.assert_reveal("single", warm=True)
        await self.page.keyboard.press("Escape")
        await self.expect(opener).to_be_focused()
        await self.expect(canvas).to_be_visible()
        await self.expect(canvas).to_have_attribute("alt", "单图生成预览")
        self.assertTrue(await canvas.evaluate("image => image.complete && image.naturalWidth === 960"))
        self.assertEqual(self.requests.count(("GET", self.paths["single"])), reads)
        await opener.click()
        await self.image.press("Enter")
        await self.expect(self.page.locator("#imagePreviewDialog")).to_be_visible()
        await self.page.keyboard.press("Escape")
        await self.expect(self.image).to_be_focused()
        await self.page.keyboard.press("Escape")
        await self.expect(opener).to_be_focused()
        await self.expect(canvas).to_be_visible()


if __name__ == "__main__":
    unittest.main()
