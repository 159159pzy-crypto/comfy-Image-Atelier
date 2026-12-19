"""Exercise history edits against real local storage without any generation."""
from __future__ import annotations

import hashlib
import importlib
import io
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from PIL import Image

from anima_webui.artwork_originals import original_receipt
from anima_webui.moss_layout import compile_layout
from anima_webui.server import ARTWORK_PREVIEWS_KEY, HISTORY_KEY
from anima_webui.workflow import default_settings_for_profile

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")
drafts = importlib.import_module("test_single_drafts_browser")


def png(color):
    with io.BytesIO() as output, Image.new("RGB", (1472, 896), color) as image:
        image.save(output, "PNG")
        return output.getvalue()


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class ArtworkEditTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixture.WorkbenchRaceTests.asyncTearDown
    other = drafts.SingleDraftBrowserTests.other
    saved = drafts.SingleDraftBrowserTests.saved
    hold = fixture.WorkbenchRaceTests.hold
    entered = fixture.WorkbenchRaceTests.entered
    release = fixture.WorkbenchRaceTests.release
    single = "/api/drafts/single/anima"
    path = single
    random = "/api/drafts/random"

    async def asyncSetUp(self):
        await fixture.WorkbenchRaceTests.asyncSetUp(self)
        self.history = self.app[HISTORY_KEY]
        self.body = png("#20765b")
        self.comfy.image_bytes = AsyncMock(return_value=(self.body, "image/png"))
        self.dialog = self.page.locator("#detailDialog")
        self.writes = []

        def track(request):
            path = urlsplit(request.url).path
            if request.method == "POST" and path.startswith("/api/drafts/"):
                self.writes.append((path, request.post_data_json))
        self.page.on("request", track)

    async def seed(self, mode="random", *, missing_reference=False):
        settings = default_settings_for_profile("anima", mode)
        settings.update(model_name="no-longer-installed.safetensors", count=17 if mode == "random" else 1,
                        steps=27, extra_prompt="editable sky", negative_prompt="old settings")
        settings["fixed_character"] = "historical selection"
        if mode == "single":
            settings["single"]["positive_prompt"] = "editable before expansion"
        if missing_reference:
            settings.update(generation_mode="img2img", base_mode="normal")
            settings["single"]["input_image_id"] = ""
        await self.history.create_batch("artwork-edit", 1, settings)
        image = {"filename": "hill.png"}
        self.digest = hashlib.sha256(self.body).hexdigest()
        row = await self.history.add_image(
            batch_id="artwork-edit", sequence=1, prompt_id="hill", image=image,
            original=original_receipt(image, self.comfy.environment_id, len(self.body), self.digest),
            sample_seed=0, prompt_seed=53, settings=settings,
            positive_prompt="final clouds", negative_prompt="final rain",
            prompt_assembly={"encoder_inputs": [{"pipeline": "primary", "slot": "positive", "text": "final clouds"},
                                                {"pipeline": "primary", "slot": "negative", "text": "final rain"}]},
        )
        await self.app[ARTWORK_PREVIEWS_KEY].idle()
        self.before = await self.history.get_image(row["id"])
        self.assertEqual(self.before["preview"]["status"], "ready")
        self.assertEqual(self.before["model_load"]["status"], "unverified")
        await self.page.evaluate("() => loadHistory(1)")

    async def open_detail(self):
        await self.page.locator("#gallery .image-card-open").first.click()
        await self.expect(self.dialog).to_be_visible()
        self.writes.clear()

    async def more(self):
        await self.dialog.locator('[data-detail-action="more"]').click()

    async def check_one_edit(self, path):
        await self.expect(self.dialog).to_be_hidden()
        await self.page.evaluate("""async () => {
          const s = singleWorkbenchState;
          await (s.mode === "single" ? s.sessions.anima : s.randomDraft.transport).settled();
        }""")
        self.assertEqual([(url, data["action"]) for url, data in self.writes], [(path, "replace")])
        self.assertEqual(await self.history.get_image(self.before["id"]), self.before)
        self.assertFalse(any(url.endswith("/regenerate") or url == "/api/batches" for method, url in self.requests
                             if method == "POST"))
        self.assertEqual(self.comfy.submissions, [])

    async def test_random_load_preserves_batch_and_disabled_pool_fields_as_one_edit(self):
        await self.page.evaluate("""async () => {
          ui.count.value = "7";
          draft.modes.character = "off";
          draft.counts.character = 3;
          draft.fixed.character = "keep this hidden text";
          singleWorkbenchPersist();
          await singleWorkbenchState.randomDraft.transport.settled();
        }""")
        await self.seed()
        await self.open_detail()
        await self.dialog.locator("#restoreSettings").click()
        await self.check_one_edit(self.random)
        page = self.page
        await self.expect(page.locator("#count")).to_have_value("7")
        await self.expect(page.locator("#extra_prompt")).to_have_value("editable sky")
        await self.expect(page.locator("#singleSeedMode")).to_have_value("fixed")
        await self.expect(page.locator("#singleSampleSeed")).to_have_value("0")
        self.assertEqual(await page.evaluate("""[draft.counts.character, draft.modes.character,
            draft.fixed.character, singleWorkbenchState.promptSeed]"""), [3, "off", "keep this hidden text", 53])
        await self.page.reload()
        await self.page.wait_for_function("initialized")
        self.assertEqual(await self.page.evaluate("""[readSettings().count, draft.fixed.character,
            singleWorkbenchState.promptSeed, readSettings().steps]"""), [7, "keep this hidden text", 53, 27])

    async def test_changed_original_refuses_reference_but_the_unverified_model_still_allows_text_edit(self):
        await self.seed()
        self.comfy.image_bytes.return_value = (png("red"), "image/png")
        await self.open_detail()
        await self.expect(self.dialog.locator("#detailPreviewState")).to_contain_text("本地预览")
        await self.more()
        before = await self.page.evaluate("singleWorkbenchCapture()")
        async with self.page.expect_response(lambda r: r.url.endswith("/api/input-images/from-history")) as response:
            await self.dialog.locator("#useAsInputImage").click()
        self.assertEqual((await response.value).status, 409)
        await self.expect(self.dialog.locator("#useAsInputImage")).to_be_enabled()
        self.assertEqual(await self.page.evaluate("singleWorkbenchCapture()"), before)
        self.assertEqual(self.writes, [])
        await self.dialog.locator("#sendToSingle").click()
        await self.check_one_edit(self.single)
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value("final clouds")
        await self.expect(self.page.locator("#singleNegative")).to_have_value("final rain")
        other = await self.other()
        self.assertEqual(await other.evaluate("""() => { const s = readSettings(); return [
            s.single.positive_prompt, s.negative_prompt, s.single.input_image_id, s.generation_mode,
            singleWorkbenchState.promptSeed, singleWorkbenchSeeds().sample_seed, s.steps] }"""),
                         ["final clouds", "final rain", "", "txt2img", 53, 0, 27])

    async def test_import_uses_only_verified_full_size_pixels_and_restores_the_reference(self):
        await self.seed("single")
        await self.open_detail()
        await self.more()
        await self.dialog.locator("#useAsInputImage").click()
        await self.check_one_edit(self.single)
        for page in (self.page, await self.other()):
            await page.wait_for_function("singleWorkbenchState.inputImage?.id")
            self.assertEqual(await page.evaluate("""() => {
              const s = readSettings(), image = singleWorkbenchState.inputImage;
              return [s.generation_mode, s.single.input_image_id, image.width, image.height, s.single.positive_prompt];
            }"""), ["img2img", self.digest, 1472, 896, "final clouds"])
        original = await self.page.request.get(self.origin + "/api/input-images/" + self.digest + "/image")
        self.assertEqual(original.status, 200)
        self.assertEqual(hashlib.sha256(await original.body()).hexdigest(), self.digest)

    async def test_closed_detail_cannot_apply_a_late_normalization_or_import(self):
        await self.seed()
        for action, path in (("#restoreSettings", "/api/settings/normalize"),
                             ("#useAsInputImage", "/api/input-images/from-history")):
            await self.open_detail()
            if action == "#useAsInputImage":
                await self.more()
            before = await self.page.evaluate("singleWorkbenchCapture()")
            gate = self.hold("POST", path)
            await self.dialog.locator(action).click()
            await self.entered(gate)
            await self.dialog.locator("#closeDialog").click()
            await self.expect(self.dialog).to_be_hidden()
            await self.release(gate)
            self.assertEqual(await self.page.evaluate("singleWorkbenchCapture()"), before)
            self.assertEqual(self.writes, [])

    async def test_other_window_changes_the_target_during_reference_import(self):
        await self.seed("single")
        other = await self.other()
        await self.open_detail()
        await self.more()
        before = await self.page.evaluate("singleWorkbenchCapture()")
        gate = self.hold("POST", "/api/input-images/from-history")
        await self.dialog.locator("#useAsInputImage").click()
        await self.entered(gate)
        await other.locator("#single_positive_prompt").fill("other window")
        await self.saved(other, "other window")
        await self.release(gate)
        await self.page.wait_for_function("!singleWorkbenchState.historyTransferBusy")
        await self.expect(self.dialog).to_be_visible()
        self.assertEqual(self.writes, [])
        self.assertEqual(await self.page.evaluate("singleWorkbenchCapture()"), before)
        await self.saved(other, "other window")
        self.assertEqual(await self.history.get_image(self.before["id"]), self.before)
        self.assertEqual(self.comfy.submissions, [])

    async def test_focus_read_cannot_approve_a_superseded_history_import(self):
        await self.seed("single")
        other = await self.other()
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.locator("#singlePreviewOpen").click()
        await self.expect(self.dialog).to_be_visible()
        self.writes.clear()
        await self.more()
        before = await self.page.evaluate("singleWorkbenchCapture()")
        importing = self.hold("POST", "/api/input-images/from-history")
        await self.dialog.locator("#useAsInputImage").click()
        await self.entered(importing)
        await other.locator("#single_positive_prompt").fill("other window")
        await self.saved(other, "other window")
        verify = self.hold("GET", self.single)
        focus = self.hold("GET", self.single)
        await self.release(importing)
        await self.entered(verify)
        await self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        await self.entered(focus)
        try:
            await self.release(verify)
            await self.page.wait_for_function("!singleWorkbenchState.historyTransferBusy")
            await self.expect(self.dialog).to_be_visible()
            self.assertEqual(self.writes, [])
            self.assertEqual(await self.page.evaluate("singleWorkbenchCapture()"), before)
        finally:
            await self.release(focus)
        await self.saved(other, "other window")
        self.assertEqual(self.writes, [])
        self.assertEqual(await self.history.get_image(self.before["id"]), self.before)
        self.assertEqual(self.comfy.submissions, [])

    async def test_conflicting_moss_regions_never_import_an_image_or_replace_the_draft(self):
        settings = default_settings_for_profile("moss_image", "single")
        item = {"label": "text", "caption": "blue ink", "text": "NORTH", "bbox": [.1, .2, .5, .7]}
        settings.update(moss_layout={"items": [item]}, width=640, height=480)
        encoded = compile_layout({"items": [{**item, "text": "WEST"}]}, "sky", 640, 480)
        await self.history.create_batch("moss-conflict", 1, settings)
        image = {"filename": "sky.png"}
        row = await self.history.add_image(
            batch_id="moss-conflict", sequence=1, prompt_id="sky", image=image, settings=settings,
            original=original_receipt(image, self.comfy.environment_id, len(self.body), hashlib.sha256(self.body).hexdigest()),
            sample_seed=11, prompt_seed=12, positive_prompt=encoded, negative_prompt="",
        )
        await self.app[ARTWORK_PREVIEWS_KEY].idle()
        before = await self.history.get_image(row["id"])
        await self.page.evaluate("() => loadHistory(1)")
        await self.open_detail()
        await self.more()
        draft = await self.page.evaluate("singleWorkbenchCapture()")
        for button in ("#sendToSingle", "#useAsInputImage"):
            async with self.page.expect_response(lambda r: r.url.endswith("/api/moss-layout/convert")) as response:
                await self.dialog.locator(button).click()
            self.assertEqual((await response.value).status, 200)
            await self.page.wait_for_function("!singleWorkbenchState.historyTransferBusy")
            await self.expect(self.dialog).to_be_visible()
            await self.expect(self.page.locator("#toast")).to_contain_text("历史布局")
            self.assertEqual(await self.page.evaluate("singleWorkbenchCapture()"), draft)
            self.assertEqual(self.writes, [])
        self.assertNotIn(("POST", "/api/input-images/from-history"), self.requests)
        self.assertEqual(await self.history.get_image(row["id"]), before)

    async def test_cancel_from_single_preview_keeps_the_input_being_saved(self):
        await self.seed("single")
        await self.page.locator("#singleWorkbenchTab").click()
        gate = self.hold("POST", self.single)
        await self.page.locator("#single_positive_prompt").fill("still saving")
        await self.entered(gate)
        await self.page.locator("#singlePreviewOpen").click()
        await self.expect(self.dialog).to_be_visible()
        self.writes.clear()
        messages = []

        async def cancel(dialog):
            messages.append(dialog.message)
            await dialog.dismiss()

        self.page.once("dialog", cancel)
        await self.dialog.locator("#restoreSettings").click()
        self.assertEqual(len(messages), 1)
        self.assertIn("尚未保存", messages[0])
        await self.expect(self.dialog).to_be_visible()
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value("still saving")
        await self.release(gate)
        await self.saved(self.page, "still saving")
        self.assertEqual(self.writes, [])
        self.assertEqual(self.comfy.submissions, [])

    async def test_missing_reference_is_explicit_and_removable_after_reopening(self):
        await self.seed("single", missing_reference=True)
        await self.open_detail()
        await self.dialog.locator("#restoreSettings").click()
        await self.check_one_edit(self.single)
        for page in (self.page, await self.other()):
            self.assertEqual(await page.evaluate("""[
                singleWorkbenchState.generationMode, singleWorkbenchState.inputImage, singleWorkbenchInputBlocked()
            ]"""), ["img2img", None, True])
            await self.expect(page.locator("#singleInputRemove")).to_be_visible()
        await page.locator("#singleInputRemove").click()
        self.assertEqual(await page.evaluate("readSettings().generation_mode"), "txt2img")
        self.assertEqual(self.comfy.submissions, [])
