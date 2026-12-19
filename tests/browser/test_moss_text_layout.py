"""Exercise the complete local text layout path without a real provider or GPU."""
import asyncio
import importlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
_versions = importlib.import_module("test_moss_versions")
_races = importlib.import_module("test_workbench_races")
from ai_fixture import LocalProvider  # noqa: E402

_TEXT = "  North\n  北  "
_CANDIDATE = {"caption": "  A map\nfor evening  ", "items": [
    {"label": "text", "caption": " pale ink ", "text": _TEXT, "bbox": [.25, 0, .5, .75]},
    {"label": "character", "caption": "traveller", "bbox": [.55, .25, .9, 1]},
]}


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class MossTextTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = _races.WorkbenchRaceTests.asyncTearDown
    switch_profile = _races.WorkbenchRaceTests.switch_profile
    hold = _races.WorkbenchRaceTests.hold
    entered = _races.WorkbenchRaceTests.entered
    release = _races.WorkbenchRaceTests.release
    saved = _versions.MossVersionTests.saved
    reopen = _versions.MossVersionTests.reopen
    import_file = _versions.MossVersionTests.import_file

    async def asyncSetUp(self):
        await _versions.MossVersionTests.asyncSetUp(self)
        self.provider = LocalProvider(self.root / "data")
        self.addAsyncCleanup(self.provider.close)
        self.provider.result = json.dumps(_CANDIDATE)
        await self.provider.start()
        page = self.page
        self.preview = page.locator("#mossCandidateJSON")
        self.start = page.locator("#mossTextStart")
        self.status = page.locator("#mossLayoutStatus")
        await page.locator("#mossTextRefresh").click()
        await self.expect(page.locator("#mossTextModel")).to_have_value("test/model")

    async def test_clearing_layout_model_does_not_reselect_it_or_change_the_rewrite_desk(self):
        page = self.page
        await self.caption.fill("old city")
        await page.locator("#singleCategory_prompt").click()
        await page.locator("#rewriteResult").fill("existing rewrite")
        await self.expect(page.locator("#rewriteModel")).to_have_value("test/model")
        await page.locator("#singleCategory_common").click()
        await page.locator("#mossTextModel").select_option("")
        await self.expect(self.start).to_be_disabled()
        await self.caption.fill("new city")
        await self.expect(page.locator("#mossTextModel")).to_have_value("")
        await self.expect(self.start).to_be_disabled()
        await page.locator("#mossTextModel").select_option("test/model")
        await self.request_text()
        await self.expect(self.preview).to_be_visible(timeout=12000)
        await page.locator("#mossTextModel").select_option("")
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        await self.expect(page.locator("#mossApplyCandidate")).to_be_disabled()
        await page.locator("#singleCategory_prompt").click()
        await self.expect(page.locator("#rewriteModel")).to_have_value("test/model")
        await self.expect(page.locator("#rewriteResult")).to_have_value("existing rewrite")
        await self.expect(page.locator("#rewriteReplace")).to_be_enabled()
        await self.expect(self.caption).to_have_value("new city")

    async def request_text(self):
        async with self.page.expect_request(
                lambda req: req.method == "POST" and req.url == self.origin + "/api/prompt-jobs") as event:
            await self.start.click()
        return (await event.value).post_data_json

    async def test_no_image_preview_is_window_only_then_apply_swap_clear_and_reopen(self):
        page = self.page
        await self.caption.fill(" \n ")
        await self.expect(self.start).to_be_disabled()
        await self.expect(page.locator("#mossTextHint")).to_contain_text("画面描述")
        self.assertEqual(self.provider.requests, [])
        brief = "  map\n  words  "
        await self.caption.fill(brief)
        await page.locator("#single_prefix").fill("private prefix")
        await page.locator("#single_suffix").fill("private suffix")
        await page.locator("#singleNegative").fill("private negative")
        await page.locator("#singleSampleSeed").fill("42")
        await page.locator("#mossAdd").click()
        await page.locator("#mossCaption").fill("original")
        before = await page.evaluate("readSettings()")
        payload = await self.request_text()
        await self.expect(self.preview).to_be_visible(timeout=12000)
        self.assertEqual(json.loads(await self.preview.text_content()), _CANDIDATE)
        self.assertEqual(payload, {"kind": "rewrite", "model_profile": "moss_image", "output_format": "moss_layout_v1",
                                   "source_text": brief, "service_id": "service_1", "model_name": "test/model",
                                   "width": before["width"], "height": before["height"]})
        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(self.provider.requests[0][1]["messages"][1], {"role": "user", "content": brief})
        self.assertEqual(await page.evaluate("readSettings()"), before)
        pending = await self.saved(brief, 1)
        self.assertNotIn("previousLayout", pending)
        self.assertNotIn("traveller", json.dumps(pending))
        self.assertFalse(await page.evaluate("""() => [localStorage,sessionStorage].some(store =>
             Object.values(store).some(value => value.includes("traveller")))"""))
        await self.reopen()
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        await self.expect(self.caption).to_have_value(brief)
        self.assertEqual(len(self.provider.requests), 1)

        stream = io.BytesIO()
        Image.new("RGB", (32, 48), "green").save(stream, format="PNG")
        await page.locator("#singleInputUpload").set_input_files({
            "name": "guide.png", "mimeType": "image/png", "buffer": stream.getvalue()})
        await page.locator("#mossInputUse").select_option("txt2img")
        shared = await page.evaluate("readSettings()")
        self.assertTrue(shared["single"]["input_image_id"])
        self.assertEqual(await self.request_text(), payload)
        await self.expect(self.preview).to_be_visible(timeout=12000)
        self.assertEqual(self.provider.requests[1][1], self.provider.requests[0][1])
        await page.locator("#mossApplyCandidate").click()
        await self.expect(self.caption).to_have_value(_CANDIDATE["caption"])
        await self.expect(page.locator("#mossText")).to_have_value(_TEXT)
        applied = await page.evaluate("readSettings()")
        self.assertEqual(applied, {**shared, "single": {**shared["single"], "positive_prompt": _CANDIDATE["caption"]},
                                   "moss_layout": {"items": _CANDIDATE["items"]}})
        saved = await self.saved(_CANDIDATE["caption"], 2)
        self.assertEqual(saved["seed"], "42")
        await self.reopen()
        await page.locator("#mossSwapLayout").click()
        await self.expect(self.caption).to_have_value(brief)
        await self.expect(page.locator("#mossCaption")).to_have_value("original")
        await page.locator("#mossSwapLayout").click()
        await self.expect(page.locator("#mossText")).to_have_value(_TEXT)
        page.once("dialog", lambda dialog: dialog.accept())
        await page.locator("#mossClearAll").click()
        await self.saved(_CANDIDATE["caption"], 0)
        await self.reopen()
        await self.expect(page.locator("#mossStage .moss-region")).to_have_count(0)
        await self.expect(page.locator("#mossInputUse")).to_have_value("txt2img")
        await self.expect(page.locator("#singleSampleSeed")).to_have_value("42")
        await self.expect(self.caption).to_have_value(_CANDIDATE["caption"])

    async def test_late_cancellation_and_newer_import_protect_both_versions(self):
        page = self.page
        await self.caption.fill("first")
        await self.import_file(_versions.document("second"))
        await page.locator("#mossApplyCandidate").click()
        before = await self.saved("second", 1)
        gate = self.hold("POST", "/api/prompt-jobs")
        await self.request_text()
        await self.entered(gate)
        await self.provider.submitted()
        await page.locator("#mossTextCancel").click()
        await self.release(gate)
        await self.expect(self.start).to_be_enabled(timeout=12000)
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        self.assertTrue(any(path.endswith("/cancel") and method == "POST" for method, path in self.requests))

        self.provider.block = asyncio.Event()
        await self.request_text()
        await self.provider.submitted(2)
        await self.caption.fill("edited")
        await self.caption.fill("second")
        self.provider.block.set()
        await self.expect(self.start).to_be_enabled(timeout=12000)
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        self.provider.block.clear()
        await self.request_text()
        await self.provider.submitted(3)
        await self.import_file(_versions.document("newer file"))
        await self.expect(page.locator("#mossCandidateText")).to_contain_text("newer file")
        self.provider.block.set()
        await self.expect(self.start).to_be_enabled(timeout=12000)
        await self.expect(page.locator("#mossCandidateText")).to_contain_text("newer file")
        await self.expect(self.preview).to_be_hidden()
        self.assertEqual(await self.saved("second", 1), before)
        await page.locator("#mossSwapLayout").click()
        await self.expect(self.caption).to_have_value("first")

    async def test_invalid_timeout_retry_and_stale_preview_do_not_edit_layout(self):
        page = self.page
        await self.caption.fill("first")
        await self.import_file(_versions.document("second"))
        await page.locator("#mossApplyCandidate").click()
        before = await self.saved("second", 1)
        self.provider.result = json.dumps({**_CANDIDATE, "items": [_CANDIDATE["items"][0], {"label": "object"}]})
        await self.request_text()
        await self.expect(self.status).to_contain_text("坐标", timeout=12000)
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        self.provider.block = asyncio.Event()
        with patch("anima_webui.runner.PROMPT_JOB_TIMEOUT", .25):
            await self.request_text()
            await self.expect(self.status).to_contain_text("超过", timeout=12000)
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        self.provider.result = json.dumps(_CANDIDATE)
        self.provider.block.set()
        await self.request_text()
        await self.expect(self.preview).to_be_visible(timeout=12000)
        self.assertEqual(await self.saved("second", 1), before)
        await page.locator("#mossCaption").fill("later edit")
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        await self.expect(page.locator("#mossApplyCandidate")).to_be_disabled()
        await self.expect(self.caption).to_have_value("second")
        await page.locator("#mossSwapLayout").click()
        await self.expect(self.caption).to_have_value("first")
        await page.locator("#mossSwapLayout").click()
        await self.expect(page.locator("#mossCaption")).to_have_value("later edit")
