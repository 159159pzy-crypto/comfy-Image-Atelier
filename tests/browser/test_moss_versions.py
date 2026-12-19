"""Editing or importing a MOSS layout keeps the canvas and generation controls intact."""
import asyncio
import importlib
import io
import json
import os
import sys
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


def document(caption, text=" North\n  北 ", *, palette="blue"):
    return {"bbox_format": "yxyx", "bbox_coord_space": "abs_centralized",
            "summary": {"caption": caption, "palette": [palette]},
            "items": [{"label": "text", "bbox": [-100, -100, 100, 100],
                       "caption": "painted sign", "text": text}]}


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class MossVersionTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile

    async def asyncSetUp(self):
        await _fixture.WorkbenchRaceTests.asyncSetUp(self)
        await self.switch_profile("moss_image")
        self.caption = self.page.locator("#single_positive_prompt")
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.locator("#mossLayoutPanel summary").click()

    async def import_file(self, data):
        await self.page.locator("#mossImportFile").set_input_files({
            "name": "layout.json", "mimeType": "application/json", "buffer": json.dumps(data).encode()})

    async def saved(self, caption, count):
        deadline = asyncio.get_running_loop().time() + 8
        while True:
            response = await self.page.request.get(self.origin + "/api/drafts/single/moss_image")
            self.assertEqual(response.status, 200)
            result = await response.json()
            entry = result["draft"] or {}
            settings = entry.get("settings", {})
            actual = settings.get("single", {}).get("positive_prompt"), len(settings.get("moss_layout", {}).get("items", []))
            if actual == (caption, count) or asyncio.get_running_loop().time() >= deadline:
                self.assertEqual(actual, (caption, count))
                return entry
            await asyncio.sleep(.1)

    async def reopen(self):
        await self.page.reload()
        await self.page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.page.locator("#mossLayoutPanel summary").click()

    async def test_import_clear_and_reopen_keep_shared_conditions(self):
        page = self.page
        await self.caption.fill("A")
        await page.locator("#single_prefix").fill("prefix")
        await page.locator("#single_suffix").fill("suffix")
        await page.locator("#singleNegative").fill("negative")
        await page.locator("#singleSampleSeed").fill("29")
        stream = io.BytesIO()
        Image.new("RGB", (48, 64), "blue").save(stream, format="PNG")
        await page.locator("#singleInputUpload").set_input_files({
            "name": "blue.png", "mimeType": "image/png", "buffer": stream.getvalue()})
        await self.expect(page.locator("#mossInputUse")).to_have_value("img2img")
        await page.locator("#mossInputUse").select_option("txt2img")
        await page.locator("#mossAdd").click()
        await page.locator("#mossCaption").fill("A box")
        await self.import_file(document("  B  "))
        await page.locator("#mossApplyCandidate").click()
        await self.expect(self.caption).to_have_value("  B  ")
        await self.expect(page.locator("#mossText")).to_have_value(" North\n  北 ")
        await page.locator("#mossAdd").click()
        await page.locator("#mossCaption").fill("new foreground")
        await self.expect(page.locator("#mossSwapLayout")).to_have_count(0)
        await self.caption.fill("pending")
        await self.saved("pending", 2)
        await self.caption.fill("  B  ")
        before = (await self.saved("  B  ", 2))["settings"]
        self.assertEqual(before["moss_layout"]["summary"]["palette"], ["blue"])
        self.assertEqual(before["moss_layout"]["items"][1]["caption"], "new foreground")
        await self.reopen()
        await self.expect(page.locator("#mossStage .moss-region")).to_have_count(2)
        await self.expect(page.locator("#mossText")).to_have_value(" North\n  北 ")
        await self.import_file({"items": []})
        await self.expect(page.locator("#mossLayoutStatus")).to_contain_text("导入失败")
        await page.locator("#mossClearAll").click()
        await self.expect(page.locator("#mossClearAll")).to_be_disabled()
        await self.expect(page.locator("#mossCaption")).to_have_value("")
        await self.expect(page.locator("#mossText")).to_have_value("")
        cleared = await self.saved("  B  ", 0)
        self.assertEqual(cleared["settings"]["moss_layout"], {"items": []})
        self.assertNotIn("previousLayout", cleared)
        self.assertNotIn("layoutUndo", cleared)
        self.assertEqual(cleared["settings"], {**before, "moss_layout": {"items": []}})
        self.assertEqual(cleared["seed"], "29")
        await self.reopen()
        await self.expect(page.locator("#mossInputUse")).to_have_value("txt2img")
        await self.expect(page.locator("#mossStage .moss-region")).to_have_count(0)
        await page.locator("#mossAdd").click()
        await page.locator("#mossCaption").fill("brand new")
        self.assertEqual((await self.saved("  B  ", 1))["settings"]["moss_layout"].keys(), {"items"})
        value = "672" if before["width"] != 672 else "704"
        await page.locator("#width").fill(value)
        await page.locator("#width").press("Tab")
        await self.expect(page.locator("#mossAspectNote")).to_be_visible()
        await self.expect(page.locator("#width")).to_have_value(value)
        await self.expect(page.locator("#mossCaption")).to_have_value("brand new")
        await self.expect(page.locator("#singleSampleSeed")).to_have_value("29")

    async def test_identical_and_repeated_imports_no_longer_ask_to_replace_comparison(self):
        page = self.page
        await self.caption.fill("first")
        await page.locator("#singleCategory_prompt").click()
        await page.locator("#rewriteResult").fill("second")
        await page.locator("#rewriteReplace").click()
        await self.expect(page.locator("#rewriteUndo")).to_be_visible()
        await page.locator("#singleCategory_common").click()
        # The caption is identical. Old caption-only undo still cannot cross the layout replacement.
        await self.import_file(document("second"))
        await page.locator("#mossApplyCandidate").click()
        await page.locator("#singleCategory_prompt").click()
        await self.expect(page.locator("#rewriteResult")).to_be_visible()
        await self.expect(page.locator("#rewriteUndo")).to_be_hidden()
        await page.locator("#singleCategory_common").click()
        await self.caption.press("Control+z")
        await self.expect(self.caption).to_have_value("second")
        await self.import_file(document("second"))
        await page.locator("#mossApplyCandidate").click()
        await self.expect(page.locator("#mossLayoutStatus")).to_contain_text("没有变化")
        await self.import_file(document("third", "Third", palette="cyan"))
        await self.expect(page.locator("#mossCandidateText")).to_contain_text("Third")
        await page.locator("#mossApplyCandidate").click()
        await self.expect(self.caption).to_have_value("third")
        await self.expect(page.locator("#mossText")).to_have_value("Third")

    async def test_original_browser_layout_comes_over_once_and_clear_survives_restart(self):
        draft_fixture = importlib.import_module("test_single_drafts_browser")
        old = await draft_fixture.SingleDraftBrowserTests.other(self, script="""(() => {
          if (localStorage.getItem("anima-studio:workbenches:v1")) return;
          localStorage.setItem("anima-studio:workbenches:v1", JSON.stringify({
            version: 1, mode: "single", profile: "moss_image", savedAt: "2025-07-22",
            drafts: {single: {moss_image: {previousLayout: {caption:"unused", layout:{items:[]}},
              settings: {pipeline_version: 5, workbench:"single",
              model_profile:"moss_image", single:{positive_prompt:"old"}, width:640, height:480,
              moss_layout:{summary:{palette:["green"]},items:[{label:"text", text:"  EARTH  ",
                caption:"green ink", bbox:[0,.25,1,.5]}]}}}}}
          }));
        })()""")
        await old.locator("#mossLayoutPanel summary").click()
        await self.expect(old.locator("#mossText")).to_have_value("  EARTH  ")
        await self.expect(old.locator("#mossSwapLayout")).to_have_count(0)
        await old.locator("#mossClearAll").click()
        cleared = await self.saved("old", 0)
        self.assertEqual(cleared["settings"]["moss_layout"], {"items": []})
        self.assertEqual(cleared["previousLayout"], {"caption": "unused", "layout": {"items": []}})
        self.assertNotIn("layoutUndo", cleared)
        await old.reload()
        await old.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await old.locator("#mossLayoutPanel summary").click()
        await self.expect(old.locator("#mossStage .moss-region")).to_have_count(0)
        await self.expect(old.locator("#single_positive_prompt")).to_have_value("old")

    async def test_second_window_can_edit_composition_without_a_recovery_dialog(self):
        page = self.page
        await self.caption.fill("original")
        await self.import_file(document("second"))
        await page.locator("#mossApplyCandidate").click()
        await self.saved("second", 1)
        other = await self.context.new_page()
        other.on("pageerror", lambda error: self.page_errors.append(str(error)))
        await other.goto(self.origin)
        await other.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await other.locator("#mossLayoutPanel summary").click()
        await self.expect(other.locator("#mossText")).to_have_value(" North\n  北 ")
        await other.locator("#mossClearAll").click()
        await self.saved("second", 0)

        await self.import_file(document("third", "Third", palette="cyan"))
        await page.locator("#mossApplyCandidate").click()
        saved = await self.saved("third", 1)
        self.assertEqual(saved["settings"]["moss_layout"]["items"][0]["text"], "Third")
        self.assertNotIn("previousLayout", saved)
        await other.reload()
        await other.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await other.locator("#mossLayoutPanel summary").click()
        await self.expect(other.locator("#single_positive_prompt")).to_have_value("third")
        await self.expect(other.locator("#mossText")).to_have_value("Third")
        await self.expect(other.locator("#reviewSingleDraft, #singleDraftDialog, #mossSwapLayout")).to_have_count(0)
