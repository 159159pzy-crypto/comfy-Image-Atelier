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
        self.description = page.locator("#rewriteResult")
        self.source = page.locator("#rewriteSource")
        self.start = page.locator("#rewriteStart")
        self.status = page.locator("#rewriteStatus")
        self.append = page.locator("#rewriteAppend")
        self.replace = page.locator("#rewriteReplace")
        await page.locator("#singleCategory_prompt").click()
        await page.locator("#rewriteRefresh").click()
        await self.expect(page.locator("#rewriteModel")).to_have_value("test/model")
        await self.select_layout()

    async def select_layout(self):
        template = self.page.locator("#rewriteTemplate")
        await self.expect(template.locator("option")).to_contain_text(["MOSS 构图生成"])
        await template.select_option(label="MOSS 构图生成")

    async def test_text_layout_is_a_rewrite_purpose_and_preserves_normal_preview(self):
        page = self.page
        await self.expect(page.locator("#mossTextService, #mossTextModel, #mossTextStart, #mossSwapLayout")).to_have_count(0)
        await self.expect(self.start).to_be_disabled()
        await self.source.fill("   ")
        await self.expect(self.start).to_be_disabled()
        await page.locator("#rewriteTemplate").select_option("")
        await self.description.fill("existing rewrite")
        await self.select_layout()
        await self.expect(self.description).to_have_value("")
        await self.source.fill("a traveller on a map")
        await self.expect(self.start).to_be_enabled()
        await page.locator("#rewriteModel").select_option("")
        await self.expect(self.start).to_be_disabled()
        await page.locator("#rewriteModel").select_option("test/model")
        await self.request_text()
        await self.expect(self.description).to_have_value(_CANDIDATE["caption"], timeout=12000)
        self.assertEqual(json.loads(await self.preview.input_value()), {"items": _CANDIDATE["items"]})
        await page.locator("#rewriteTemplate").select_option("")
        await self.expect(self.preview).to_be_hidden()
        await self.expect(self.description).to_have_value("existing rewrite")
        await page.locator("#singleCategory_common").click()
        await self.switch_profile("anima")
        await self.expect(page.locator("#rewriteTemplate option", has_text="MOSS 构图生成")).to_have_count(0)

    async def request_text(self):
        async with self.page.expect_request(
                lambda req: req.method == "POST" and req.url == self.origin + "/api/prompt-jobs") as event:
            await self.start.click()
        return (await event.value).post_data_json

    async def test_append_and_undo_survive_manual_edits_and_reopen(self):
        page = self.page
        await page.locator("#singleCategory_common").click()
        await page.locator("#single_prefix").fill("private prefix")
        await page.locator("#single_suffix").fill("private suffix")
        await page.locator("#singleNegative").fill("private negative")
        await page.locator("#singleSampleSeed").fill("42")
        await page.locator("#mossAdd").click()
        await page.locator("#mossCaption").fill("original tree")
        await self.caption.fill("original")
        before = await self.saved("original", 1)
        await page.locator("#singleCategory_prompt").click()
        brief = "  map\n  words  "
        await self.source.fill(brief)
        payload = await self.request_text()
        await self.expect(self.preview).to_be_visible(timeout=12000)
        self.assertEqual(payload, {"kind": "rewrite", "model_profile": "moss_image", "output_format": "moss_layout_v1",
                                   "source_text": brief, "service_id": "service_1", "model_name": "test/model",
                                   "width": before["settings"]["width"], "height": before["settings"]["height"]})
        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(self.provider.requests[0][1]["messages"][1], {"role": "user", "content": brief})
        self.assertEqual(await self.saved("original", 1), before)
        self.assertFalse(await page.evaluate("""() => [localStorage,sessionStorage].some(store =>
             Object.values(store).some(value => value.includes("traveller")))"""))
        await self.description.fill("evening map")
        await self.append.click()
        await self.expect(self.append).to_have_text("撤销")
        after = await self.saved("original\n\nevening map", 3)
        self.assertEqual(after["settings"]["moss_layout"]["items"],
                         before["settings"]["moss_layout"]["items"] + _CANDIDATE["items"])
        self.assertEqual(after["seed"], "42")
        self.assertNotIn("previousLayout", after)
        await page.locator("#singleCategory_common").click()
        await page.locator("#mossClearAll").click()
        await page.locator("#mossAdd").click()
        await page.locator("#mossCaption").fill("new tree")
        await page.locator("#singleSampleSeed").fill("111")
        await self.caption.fill("manual after append")
        await self.saved("manual after append", 1)
        await self.reopen()
        await page.locator("#singleCategory_prompt").click()
        await self.expect(self.append).to_have_text("撤销")
        await self.append.click()
        await self.expect(self.append).to_have_text("追加到正文")
        restored = await self.saved("original", 1)
        self.assertEqual(restored["settings"], before["settings"])
        self.assertNotIn("layoutUndo", restored)
        self.assertEqual(restored["seed"], "111")
        self.assertEqual(len(self.provider.requests), 1)

    async def test_replace_validates_edited_json_and_keeps_undo_until_next_application(self):
        page = self.page
        await page.locator("#singleCategory_common").click()
        stream = io.BytesIO()
        Image.new("RGB", (32, 48), "green").save(stream, format="PNG")
        await page.locator("#singleInputUpload").set_input_files({
            "name": "guide.png", "mimeType": "image/png", "buffer": stream.getvalue()})
        await page.locator("#mossInputUse").select_option("txt2img")
        await self.import_file(_versions.document("old map"))
        await page.locator("#mossApplyCandidate").click()
        before = await self.saved("old map", 1)
        await page.locator("#singleCategory_prompt").click()
        await self.source.fill("a traveller standing on the right")
        payload = await self.request_text()
        self.assertNotIn("input_image_id", payload)
        await self.expect(self.preview).to_be_visible(timeout=12000)
        await self.description.fill("right-hand subject")
        await self.preview.fill("not json")
        await self.replace.click()
        await self.expect(self.status).to_contain_text("JSON 格式")
        self.assertEqual(await self.saved("old map", 1), before)
        # Each region fits by itself. The saved composition would exceed the UTF-8 draft budget.
        await self.preview.evaluate("""field => {
            const box = {label:"object", bbox:[0,0,1,1], caption:"树".repeat(18000)};
            field.value = JSON.stringify({items:Array(40).fill(box)});
            field.dispatchEvent(new Event("input", {bubbles:true}));
        }""")
        await self.replace.click()
        await self.expect(self.status).to_contain_text("2 MiB")
        self.assertEqual(await self.saved("old map", 1), before)
        edited = {"items": [{"label": "character", "bbox": [.1, .6, .9, .92], "caption": "traveller"}]}
        await self.preview.fill(json.dumps(edited))
        await self.replace.click()
        await self.expect(self.replace).to_have_text("撤销")
        await self.expect(self.description).to_have_value("right-hand subject")
        await self.expect(self.preview).to_be_visible()
        await self.expect(self.preview).not_to_be_editable()
        await self.expect(self.description).not_to_be_editable()
        self.assertEqual(json.loads(await self.preview.input_value()), edited)
        after = await self.saved("right-hand subject", 1)
        self.assertEqual(after["settings"], {**before["settings"], "moss_layout": edited,
                         "single": {**before["settings"]["single"], "positive_prompt": "right-hand subject"}})
        await self.description.focus()
        await page.locator("#singleCategory_common").click()
        await page.locator("#singleFavoriteSave").click()
        favorite = page.locator("#sharedFavoriteText")
        await self.expect(favorite).to_have_value("right-hand subject")
        await favorite.fill("edited only inside favorites")
        await page.keyboard.press("Escape")
        await page.locator("#singleCategory_prompt").click()
        await self.expect(self.description).to_have_value("right-hand subject")
        await self.replace.click()
        await self.expect(self.preview).to_be_editable()
        await self.expect(self.description).to_be_editable()
        await self.expect(self.append).to_be_enabled()
        self.assertEqual(json.loads(await self.preview.input_value()), edited)
        await self.replace.click()
        await self.expect(self.replace).to_have_text("撤销")
        self.assertEqual(len(self.provider.requests), 1)
        await self.request_text()
        await self.expect(self.preview).to_be_editable(timeout=12000)
        await self.expect(page.locator("#rewriteUndo")).to_be_visible()
        await self.preview.fill('{"items":[]}')
        await self.append.click()
        await self.expect(self.status).to_contain_text("区域 JSON")
        await page.locator("#rewriteUndo").click()
        restored = await self.saved("old map", 1)
        self.assertEqual(restored["settings"], before["settings"])
        await self.expect(self.preview).to_have_value('{"items":[]}')
        await self.request_text()
        await self.expect(self.preview).to_be_editable(timeout=12000)
        await self.replace.click()
        await self.expect(self.replace).to_have_text("撤销")
        await self.request_text()
        await self.expect(self.preview).to_be_editable(timeout=12000)
        await self.append.click()
        await self.expect(self.append).to_have_text("撤销")
        # The restored text/count match an older save. Observe the intervening save first.
        caption = _CANDIDATE["caption"]
        combined = await self.saved(caption.rstrip() + "\n\n" + caption.strip(), 4)
        self.assertEqual(combined["layoutUndo"]["action"], "append")
        self.assertEqual(combined["layoutUndo"]["caption"], _CANDIDATE["caption"])
        await self.append.click()
        restored = await self.saved(_CANDIDATE["caption"], 2)
        self.assertEqual(restored["settings"]["moss_layout"], {"items": _CANDIDATE["items"]})
        self.assertNotIn("layoutUndo", restored)

    async def test_cancellation_edit_and_newer_import_discard_late_text_proposals(self):
        page = self.page
        await page.locator("#singleCategory_common").click()
        await self.import_file(_versions.document("second"))
        await page.locator("#mossApplyCandidate").click()
        before = await self.saved("second", 1)
        await page.locator("#singleCategory_prompt").click()
        await self.source.fill("anywhere")
        gate = self.hold("POST", "/api/prompt-jobs")
        await self.request_text()
        await self.entered(gate)
        await self.provider.submitted()
        await page.locator("#rewriteCancel").click()
        await self.release(gate)
        await self.expect(self.start).to_be_enabled(timeout=12000)
        await self.expect(self.preview).to_be_hidden()
        self.assertTrue(any(path.endswith("/cancel") and method == "POST" for method, path in self.requests))

        self.provider.block = asyncio.Event()
        await self.request_text()
        await self.provider.submitted(2)
        await self.source.fill("edited")
        await self.source.fill("anywhere")
        self.provider.block.set()
        await self.expect(self.start).to_be_enabled(timeout=12000)
        await self.expect(self.preview).to_be_hidden()
        self.provider.block.clear()
        await self.request_text()
        await self.provider.submitted(3)
        await page.locator("#singleCategory_common").click()
        await self.import_file(_versions.document("newer file"))
        await self.expect(page.locator("#mossCandidateText")).to_contain_text("newer file")
        self.provider.block.set()
        await self.expect(self.start).to_be_enabled(timeout=12000)
        await self.expect(page.locator("#mossCandidateText")).to_contain_text("newer file")
        await page.locator("#singleCategory_prompt").click()
        await self.expect(self.preview).to_be_hidden()
        self.assertEqual(await self.saved("second", 1), before)

    async def test_invalid_timeout_retry_and_stale_preview_do_not_edit_layout(self):
        page = self.page
        await page.locator("#singleCategory_common").click()
        await self.import_file(_versions.document("second"))
        await page.locator("#mossApplyCandidate").click()
        before = await self.saved("second", 1)
        await page.locator("#singleCategory_prompt").click()
        await self.source.fill("layout request")
        self.provider.result = json.dumps({**_CANDIDATE, "items": [_CANDIDATE["items"][0], {"label": "object"}]})
        await self.request_text()
        await self.expect(self.status).to_contain_text("坐标", timeout=12000)
        await self.expect(self.preview).to_be_hidden()
        self.provider.block = asyncio.Event()
        with patch("anima_webui.runner.PROMPT_JOB_TIMEOUT", .25):
            await self.request_text()
            await self.expect(self.status).to_contain_text("超过", timeout=12000)
        await self.expect(self.preview).to_be_hidden()
        self.provider.result = json.dumps(_CANDIDATE)
        self.provider.block.set()
        await self.request_text()
        await self.expect(self.preview).to_be_visible(timeout=12000)
        self.assertEqual(await self.saved("second", 1), before)
        await page.locator("#singleCategory_common").click()
        await page.locator("#mossCaption").fill("later edit")
        await page.locator("#singleCategory_prompt").click()
        await self.expect(self.preview).to_be_hidden()
        await self.expect(self.replace).to_be_disabled()
        await self.expect(self.caption).to_have_value("second")
