"""Check MOSS editing through both workbenches without submitting GPU or provider jobs."""
import asyncio
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import sys
import unittest

from PIL import Image
from anima_webui.artwork_originals import original_receipt
from anima_webui.moss_layout import compile_layout
from anima_webui.server import HISTORY_KEY
from anima_webui.workflow import default_settings_for_profile

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chromium integration")
class MossWorkbenchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile

    async def transfer_layout_only_history(self, button, runtime):
        settings = default_settings_for_profile("moss_image", "single")
        layout = {"items": [{"label": "text", "caption": "blue ink", "text": "NORTH\nGATE", "bbox": [.1, .2, .5, .7]}]}
        settings.update(moss_layout=layout, width=640, height=480, negative_prompt="old draft")
        compiled = compile_layout(layout, "", 640, 480)
        history = self.app[HISTORY_KEY]
        await history.create_batch("moss-layout", 1, settings)
        png = io.BytesIO()
        Image.new("RGB", (32, 32), "blue").save(png, format="PNG")
        record = await history.add_image(
            batch_id="moss-layout", sequence=1, prompt_id="layout", image={"filename": "sign.png"},
            original=original_receipt({"filename": "sign.png"}, self.comfy.environment_id, len(png.getvalue()),
                                      hashlib.sha256(png.getvalue()).hexdigest()),
            sample_seed=11, prompt_seed=12, positive_prompt=compiled, negative_prompt="", settings=settings,
            single_runtime={"positive": "", "negative": "", "effective_positive": {"primary": compiled, "secondary": compiled}}
            if runtime else None,
        )
        async def image_bytes(record, *, max_bytes=None):
            return png.getvalue(), "image/png"

        self.comfy.image_bytes = image_bytes
        await self.page.evaluate("() => loadHistory(1)")
        await self.page.locator(f'#gallery [data-record-id="{record["id"]}"] .image-card-open').click()
        await self.page.locator('#detailDialog [data-detail-action="more"]').click()
        await self.page.locator(button).click()
        await self.expect(self.page.locator("#detailDialog")).to_be_hidden()
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value("")
        await self.expect(self.page.locator("#singleNegative")).to_have_value("")
        restored = await self.page.evaluate("readSettings()")
        self.assertEqual(restored["moss_layout"], layout)
        self.assertEqual(compile_layout(restored["moss_layout"], restored["single"]["positive_prompt"],
                                        restored["width"], restored["height"]), compiled)
        if button == "#useAsInputImage":
            self.assertTrue(restored["single"]["input_image_id"])

    async def test_layout_only_history_sends_editable_caption(self):
        await self.transfer_layout_only_history("#sendToSingle", runtime=True)

    async def test_legacy_layout_only_history_reopens_as_reference(self):
        await self.transfer_layout_only_history("#useAsInputImage", runtime=False)

    async def test_history_editor_keeps_both_lora_stacks_editable(self):
        settings = default_settings_for_profile("moss_image", "single")
        settings["base_mode"] = "dual_sampler"
        settings["single"]["dual"].update(first_pipeline="primary", second_pipeline="secondary")
        settings["loras"] = [{"filename": "ink.safetensors", "enabled": True, "strength": 1.0}]
        settings["single"]["loras_secondary"] = [{"filename": "chalk.safetensors", "enabled": True, "strength": 1.0}]
        history = self.app[HISTORY_KEY]
        await history.create_batch("historical-triggers", 1, settings)
        record = await history.add_image(
            batch_id="historical-triggers", sequence=1, prompt_id="ink", image={"filename": "garden.png"},
            sample_seed=31, prompt_seed=32, positive_prompt="Garden.\nold chalk", negative_prompt="", settings=settings,
            single_runtime={"positive": "Garden.", "negative": "", "effective_positive": {
                "primary": "Garden.\nold ink", "secondary": "Garden.\nold chalk"}},
        )
        await self.page.evaluate("() => loadHistory(1)")
        await self.page.locator(f'#gallery [data-record-id="{record["id"]}"] .image-card-open').click()
        await self.page.locator('#detailDialog [data-detail-action="more"]').click()
        await self.page.locator("#sendToSingle").click()
        await self.expect(self.page.locator("#detailDialog")).to_be_hidden()
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value("Garden.")
        await self.expect(self.page.locator("#singleRestored-primary")).to_have_value("old ink")
        await self.expect(self.page.locator("#singleRestored-secondary")).to_have_value("old chalk")
        await self.page.locator("#singleRestored-secondary").fill("revised chalk")
        restored = await self.page.evaluate("readSettings().single.restored_lora_triggers")
        self.assertEqual(restored["primary"]["words"], ["old ink"])
        self.assertEqual(restored["secondary"]["words"], ["revised chalk"])
        await self.page.locator("#singleUseCurrentTriggers").click()
        await self.expect(self.page.locator("#singleRestoredTriggers")).to_be_hidden()
        self.assertFalse(await self.page.evaluate("'restored_lora_triggers' in readSettings().single"))

    async def test_historical_sampler_stages_show_the_executed_values_in_both_workbenches(self):
        history = self.app[HISTORY_KEY]
        sample = {"steps": 30, "cfg": 3.5, "sampler_name": "euler", "scheduler": "simple",
                  "spectrum_enabled": True, "start_at_step": 0, "end_at_step": 30}
        stages = [{**sample, "stage": "base_first", "seed": 960},
                  {**sample, "stage": "base_second", "seed": 961, "start_at_step": 12, "cfg": 2.25}]
        execution = {"moss_sampling": {"stages": stages, "spectrum": {"order": 2}}}
        await history.create_batch("historical-moss", 2, {})
        png = io.BytesIO()
        Image.new("RGB", (64, 64), "green").save(png, format="PNG")

        async def image_bytes(record, *, max_bytes=None):
            return png.getvalue(), "image/png"

        self.comfy.image_bytes = image_bytes
        for seq, workbench in enumerate(("random", "single"), 1):
            settings = {"model_profile": "moss_image", "workbench": workbench, "base_mode": "dual_sampler", "cfg": 99}
            if workbench == "single":
                settings["moss_layout"] = {"items": [
                    {"label": "text", "caption": "招牌", "text": "Cloud\nTea", "bbox": [0, 0.1, 0.4, 1]},
                ]}
            record = await history.add_image(
                batch_id="historical-moss", sequence=seq, prompt_id=workbench, image={"filename": f"{workbench}.png"},
                sample_seed=960, prompt_seed=123, positive_prompt="Leaf", negative_prompt="",
                settings=settings, execution_context=execution)
            await self.page.evaluate("() => loadHistory(1)")
            card = self.page.locator(f'#gallery [data-record-id="{record["id"]}"] .image-card-open')
            await card.click()
            detail = self.page.locator("#detailDialog")
            await detail.locator('[data-single-detail-group="sampling"] > summary').click()
            actual = detail.locator("[data-moss-sampling]")
            await actual.locator("summary").click()
            first, second = actual.locator("section").nth(0), actual.locator("section").nth(1)
            await self.expect(first).to_contain_text("第一段采样")
            await self.expect(first).to_contain_text("实际种子960")
            for value in ("第二段采样", "实际种子961", "起始步12", "结束步30", "CFG2.25", "采样器euler", "调度器simple", "Spectrum开启"):
                await self.expect(second).to_contain_text(value)
            await self.expect(actual.locator("section").nth(2)).to_contain_text("order2")
            await self.expect(detail.locator("#detailSelection")).not_to_contain_text("CFG99")
            if workbench == "single":
                await detail.locator('[data-single-detail-group="layout"] > summary').click()
                layout = detail.locator("[data-detail-layout]")
                await self.expect(layout).to_be_visible()
                self.assertIn("Cloud\nTea", await layout.text_content())
                await self.expect(layout).to_contain_text("0, 0.1, 0.4, 1")
            else:
                await self.expect(detail.locator("[data-detail-layout]")).to_have_count(0)
            await self.page.keyboard.press("Escape")
            await self.expect(detail).to_be_hidden()

    async def test_moss_people_follow_character_draw_and_archived_history(self):
        page = self.page
        composition = page.locator(".people-section")
        await self.expect(composition).to_be_visible()
        await page.locator("#female_count").fill("4")
        await self.switch_profile("moss_image")
        await self.expect(composition).to_be_hidden()
        character = page.locator('#dimensionList [data-section="character"]')
        await character.locator('[data-mode="pool"]').click()
        await character.locator("[data-count]").fill("3")
        settings = await page.evaluate("readSettings()")
        self.assertEqual(settings["random_character_count"], 3)
        self.assertNotIn("female_count", settings)
        self.assertNotIn("male_count", settings)
        await page.locator("#mossPromptSource").select_option("krea_cards")
        await self.expect(composition).to_be_hidden()
        await page.locator("#mossPromptSource").select_option("anima_tags")
        await self.expect(character.locator("[data-count]")).to_have_value("3")
        await self.switch_profile("anima")
        await self.expect(composition).to_be_visible()
        await self.expect(page.locator("#female_count")).to_have_value("4")

        history = self.app[HISTORY_KEY]
        await history.create_batch("moss-people", 2, {})
        for seq, label in enumerate(("4 女 / 0 男", "抽取 3 人"), 1):
            selected = {"moss_people": [{"source": "draw", "count": 3}]} if seq == 2 else {}
            record = await history.add_image(
                batch_id="moss-people", sequence=seq, prompt_id=str(seq), image={"filename": f"garden-{seq}.png"},
                sample_seed=1, prompt_seed=3, positive_prompt="garden", negative_prompt="",
                settings={"model_profile": "moss_image", "female_count": 4, "male_count": 0},
                resolved_selection=selected)
            await page.evaluate("() => loadHistory(1)")
            await page.locator(f'#gallery [data-record-id="{record["id"]}"] .image-card-open').click()
            await self.expect(page.locator("#detailStats")).to_contain_text(label)
            await page.keyboard.press("Escape")
            await self.expect(page.locator("#detailDialog")).to_be_hidden()

    async def test_pool_switch_and_layout_roundtrip(self):
        await self.switch_profile("moss_image")
        page = self.page
        source = page.locator("#mossPromptSource")
        await self.expect(source).to_have_value("anima_tags")
        await source.select_option("krea_cards")
        await self.expect(page.locator("#kreaCastControls")).to_be_visible()
        motif = page.locator("#kreaCastAxis-motif")
        await motif.locator('[data-mode="fixed"]').click()
        await motif.locator("[data-fixed]").fill("Quiet garden")
        await source.select_option("anima_tags")
        await self.expect(page.locator("#animaPromptPoolControls")).to_be_visible()
        await source.select_option("krea_cards")
        await self.expect(motif.locator("[data-fixed]")).to_have_value("Quiet garden")
        await page.locator("#singleWorkbenchTab").click()
        await page.locator("#mossLayoutPanel summary").click()
        await page.locator("#single_positive_prompt").fill("A garden")
        await page.locator("#mossAdd").click()
        # Both drag paths need room in the viewport after focusing the Add button.
        await page.locator("#mossStage").scroll_into_view_if_needed()
        region = page.locator("#mossStage .moss-region")
        bounds = await region.bounding_box()
        x, y = bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2
        await page.mouse.move(x, y)
        await page.mouse.down()
        await page.mouse.move(x + 12, y + 8)
        await page.mouse.up()
        moved = await page.evaluate("readSettings().moss_layout.items[0].bbox")
        self.assertGreater(moved[0], .25)
        self.assertGreater(moved[1], .25)
        self.assertAlmostEqual(moved[3] - moved[1], .5, places=5)
        resize_handle = region.locator("[data-resize]")
        await resize_handle.hover()
        handle = await resize_handle.bounding_box()
        x, y = handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2
        await page.mouse.down()
        await page.mouse.move(x + 10, y + 14)
        await page.mouse.up()
        resized = await page.evaluate("readSettings().moss_layout.items[0].bbox")
        self.assertEqual(resized[:2], moved[:2])
        self.assertGreater(resized[2], moved[2])
        self.assertGreater(resized[3], moved[3])
        await page.locator("#mossCaption").fill("Blue sign")
        await page.locator("#mossLabel").select_option("text")
        original_text = "欢迎光临！\nWelcome, 朋友。"
        await page.locator("#mossText").fill(original_text)
        await page.locator("#moss-x0").fill("10")
        await page.locator("#moss-x0").press("Tab")
        await page.locator("#mossVariant").select_option("base")
        await page.locator("#mossSpectrum").check()
        settings = await page.evaluate("readSettings()")
        self.assertEqual(settings["moss_layout"]["items"][0]["bbox"][1], .1)
        self.assertEqual(settings["moss_variant"], "base")
        self.assertTrue(settings["spectrum_enabled"])
        self.assertIn("base", settings["model_name"].lower())
        await page.locator("#mossAdd").click()
        await page.locator("#mossCaption").fill("Overlapping region")
        await page.locator("#mossItem").select_option("0")
        await page.locator("#mossForward").press("Enter")
        boxes = page.locator("#mossStage .moss-region")
        await self.expect(boxes.last).to_have_attribute("aria-pressed", "true")
        await self.expect(boxes.last).to_contain_text("Blue sign")
        await page.locator("#mossBackward").press("Space")
        await self.expect(boxes.first).to_contain_text("Blue sign")
        await page.locator("#mossItem").select_option("1")
        await page.locator("#mossDelete").press("Enter")
        async with page.expect_download() as pending:
            await page.locator("#mossExport").click()
        download = await pending.value
        layout = json.loads(Path(await download.path()).read_text(encoding="utf-8"))
        self.assertEqual(layout["bbox_format"], "yxyx")
        self.assertEqual(layout["summary"]["caption"], "A garden")
        self.assertEqual(layout["items"][0]["text"], original_text)
        layout["summary"]["caption"] = "New garden"
        layout["summary"]["palette"] = ["blue", "green"]
        layout["items"][0]["tags"] = ["garden-sign"]
        await page.locator("#mossImportFile").set_input_files({
            "name": "garden.json", "mimeType": "application/json", "buffer": json.dumps(layout).encode(),
        })
        await self.expect(page.locator("#mossCandidate")).to_be_visible()
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("A garden")
        await page.locator("#mossApplyCandidate").click()
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("New garden")
        imported = await page.evaluate("readSettings().moss_layout")
        for old, new, extent in zip(settings["moss_layout"]["items"][0]["bbox"], imported["items"][0]["bbox"],
                                    [settings["height"], settings["width"]] * 2):
            self.assertLessEqual(abs(new - old) * extent, 1)
        await page.locator("#randomWorkbenchTab").click()
        await self.expect(source).to_have_value("krea_cards")
        await self.expect(motif.locator("[data-fixed]")).to_have_value("Quiet garden")
        await page.locator("#singleWorkbenchTab").click()
        await page.reload()
        await page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("New garden")
        await self.expect(page.locator("#mossVariant")).to_have_value("base")
        restored = await page.evaluate("readSettings()")
        self.assertEqual(restored["moss_layout"], imported)
        self.assertEqual(imported["items"][0]["text"], original_text)
        self.assertEqual(imported["summary"]["palette"], ["blue", "green"])
        self.assertEqual(imported["items"][0]["tags"], ["garden-sign"])
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.locator("#mossLayoutPanel summary").click()
        await self.expect(page.locator("#mossStage")).to_be_visible()
        self.assertLessEqual(await page.evaluate("document.documentElement.scrollWidth"), 390)
        region = await page.locator("#mossStage").bounding_box()
        self.assertGreater(region["width"], 200)
        self.assertLessEqual(region["x"] + region["width"], 390)

    async def pending_reference_restore(self):
        page = self.page
        await self.switch_profile("moss_image")
        await page.locator("#singleWorkbenchTab").click()
        stream = io.BytesIO()
        Image.new("RGB", (96, 128), "blue").save(stream, format="PNG")
        await page.locator("#singleInputUpload").set_input_files({
            "name": "reference.png", "mimeType": "image/png", "buffer": stream.getvalue()})
        await page.wait_for_function("singleWorkbenchState.inputImage && singleWorkbenchState.generationMode === 'img2img'")
        image_id = await page.evaluate("singleWorkbenchState.single.input_image_id")
        await page.locator("#randomWorkbenchTab").click()
        gate = _fixture.WorkbenchRaceTests.hold(self, "GET", "/api/input-images/" + image_id)
        await page.locator("#singleWorkbenchTab").click()
        await _fixture.WorkbenchRaceTests.entered(self, gate)
        return gate, image_id, stream.getvalue()

    async def test_failed_replacement_recovers_pending_reference(self):
        page = self.page
        gate, image_id, png = await self.pending_reference_restore()
        await page.route("**/api/input-images", lambda route: route.fulfill(status=503, json={"error": "模拟替换失败"}))
        async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/input-images")):
            await page.locator("#singleInputUpload").set_input_files({
                "name": "replacement.png", "mimeType": "image/png", "buffer": png})
        await _fixture.WorkbenchRaceTests.release(self, gate)
        await page.wait_for_function("!singleWorkbenchState.inputBusy")
        self.assertEqual(await page.evaluate("singleWorkbenchState.single.input_image_id"), image_id)
        self.assertEqual(await page.evaluate("singleWorkbenchState.inputImage?.id"), image_id)
        self.assertFalse(await page.evaluate("singleWorkbenchInputBlocked()"))
        self.assertEqual(await page.evaluate("readSettings().generation_mode"), "img2img")
        await self.expect(page.locator("#singleInputStatus")).to_contain_text("模拟替换失败")
        await self.expect(page.locator("#singleInputPreview")).to_be_visible()

    async def test_late_reference_metadata_cannot_reverse_layout_only_choice(self):
        page = self.page
        gate, image_id, _ = await self.pending_reference_restore()
        use = page.locator("#mossInputUse")
        if not await use.is_visible():
            await page.locator("#mossLayoutPanel summary").click()
        await use.select_option("txt2img")
        self.assertEqual(await page.evaluate("readSettings().generation_mode"), "txt2img")
        await _fixture.WorkbenchRaceTests.release(self, gate)
        await page.wait_for_function("singleWorkbenchState.inputImage !== null && !singleWorkbenchState.inputBusy")
        self.assertEqual(await use.input_value(), "txt2img")
        self.assertEqual(await page.evaluate("readSettings().generation_mode"), "txt2img")
        self.assertEqual(await page.evaluate("singleWorkbenchState.inputImage.id"), image_id)
        await page.locator("#randomWorkbenchTab").click()
        await page.locator("#singleWorkbenchTab").click()
        await page.wait_for_function("singleWorkbenchState.inputImage !== null && !singleWorkbenchState.inputBusy")
        self.assertEqual(await page.evaluate("readSettings().generation_mode"), "txt2img")

    async def test_layout_only_reference_and_visual_draft(self):
        page = self.page
        await self.switch_profile("moss_image")
        await page.locator("#singleWorkbenchTab").click()
        requests = []
        release, started = asyncio.Event(), asyncio.Event()

        async def options(route):
            await route.fulfill(json={
                "available": True, "services": [{"id": "fixture", "name": "Fixture", "models": [{"name": "test-vlm"}]}],
                "templates": [], "defaults": {}, "methods": {},
            })

        async def vision(route):
            requests.append(route.request.post_data_json)
            if len(requests) in (2, 3, 4):
                started.set()
                await release.wait()
            if len(requests) == 5:
                await route.fulfill(json={"id": "layout-test", "status": "failed", "error": "invalid layout JSON"})
                return
            await route.fulfill(json={"id": "layout-test", "status": "completed", "result": {
                "layout": {"items": [{"label": "object", "caption": "a leaf", "bbox": [0, .2, .5, .9]}]},
                "caption": "A leaf on paper", "warnings": ["原始第 3 个框的坐标顺序已校正。", "原始第 4 个框的宽或高为零，已跳过。"],
            }})

        await page.route("**/api/prompt-assistant/options?kind=reverse&include_tagger=0", options)
        await page.route("**/api/prompt-jobs", vision)
        await page.evaluate("promptReverseLoadOptions()")
        stream = io.BytesIO()
        Image.new("RGB", (128, 256), "blue").save(stream, format="PNG")
        await page.locator("#singleInputUpload").set_input_files({
            "name": "reference.png", "mimeType": "image/png", "buffer": stream.getvalue()})
        await page.locator("#mossLayoutPanel summary").click()
        await page.locator("#mossInputUse").select_option("txt2img")
        await self.expect(page.locator("#mossBackground")).to_be_visible()
        for fit in ("pad", "stretch", "crop"):
            await page.locator('[data-single-path="resize_mode"]').select_option(fit)
            await page.wait_for_function("""fit => {
                const image = document.querySelector('#mossBackground');
                return image.src.includes('resize_mode=' + fit) && image.complete &&
                  image.naturalWidth === Number(document.querySelector('#width').value);
            }""", arg=fit)
            background = await page.locator("#mossBackground").bounding_box()
            stage = await page.locator("#mossStage").bounding_box()
            for key in ("x", "y", "width", "height"):
                self.assertAlmostEqual(background[key], stage[key], delta=1)
        await page.locator("#mossVisionStart").click()
        await self.expect(page.locator("#mossCandidate")).to_be_visible()
        await self.expect(page.locator("#mossCandidateText")).to_contain_text("原始第 3 个框的坐标顺序已校正。")
        await self.expect(page.locator("#mossCandidateText")).to_contain_text("原始第 4 个框的宽或高为零，已跳过。")
        self.assertEqual(requests[0]["output_format"], "moss_layout_v1")
        self.assertEqual(requests[0]["input_image_id"], await page.evaluate("singleWorkbenchState.single.input_image_id"))
        self.assertEqual((await page.evaluate("readSettings()"))["moss_layout"]["items"], [])
        await page.locator("#mossApplyCandidate").click()
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("A leaf on paper")
        await page.locator("#mossVisionStart").click()
        await asyncio.wait_for(started.wait(), 10)
        await page.locator("#mossCaption").fill("Edited while recognition was running")
        release.set()
        await page.wait_for_function("mossEditor.job === null")
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        await self.expect(page.locator("#mossCaption")).to_have_value("Edited while recognition was running")
        release.clear()
        started.clear()
        await page.locator("#mossVisionStart").click()
        await asyncio.wait_for(started.wait(), 10)
        await page.locator("#width").fill("672")
        await page.locator("#width").press("Tab")
        release.set()
        await page.wait_for_function("mossEditor.job === null")
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        release.clear()
        started.clear()
        await page.locator("#mossVisionStart").click()
        await asyncio.wait_for(started.wait(), 10)
        previous_image = requests[-1]["input_image_id"]
        replacement = io.BytesIO()
        Image.new("RGB", (256, 128), "green").save(replacement, format="PNG")
        await page.locator("#singleInputUpload").set_input_files({
            "name": "replacement.png", "mimeType": "image/png", "buffer": replacement.getvalue()})
        await page.wait_for_function("old => singleWorkbenchState.single.input_image_id !== old", arg=previous_image)
        await self.expect(page.locator("#mossInputUse")).to_have_value("txt2img")
        self.assertEqual((await page.evaluate("readSettings()"))["generation_mode"], "txt2img")
        await page.locator("#mossInputUse").select_option("txt2img")
        release.set()
        await page.wait_for_function("mossEditor.job === null")
        await self.expect(page.locator("#mossCandidate")).to_be_hidden()
        await page.locator("#mossVisionStart").click()
        await self.expect(page.locator("#mossLayoutStatus")).to_contain_text("invalid layout JSON")
        await self.expect(page.locator("#mossCaption")).to_have_value("Edited while recognition was running")
        await page.locator("#mossVisionStart").click()
        await self.expect(page.locator("#mossCandidate")).to_be_visible()
        await page.locator("#randomWorkbenchTab").click()
        await page.locator("#singleWorkbenchTab").click()
        await page.wait_for_function("singleWorkbenchState.inputImage !== null")
        self.assertEqual((await page.evaluate("readSettings()"))["generation_mode"], "txt2img")

    async def test_prompt_fields_align_and_favorite_source_stays_with_its_actions(self):
        page = self.page
        await self.switch_profile("moss_image")
        await page.locator("#singleWorkbenchTab").click()
        card = page.locator(".single-prompt-section")
        field_ids = ["single_positive_prompt", "singleNegative", "single_prefix", "single_suffix"]
        source = page.get_by_label("收藏目标词库")
        await source.select_option("anima")
        if await page.locator("#themeToggle").get_attribute("aria-pressed") == "false":
            await page.locator("#themeToggle").click()
        for width in (1920, 390):
            await page.set_viewport_size({"width": width, "height": 950})
            boxes = [await page.locator("#" + name).bounding_box() for name in field_ids]
            positive, negative, prefix, suffix = boxes
            if width == 1920:
                self.assertAlmostEqual(positive["y"], negative["y"], delta=1)
                self.assertAlmostEqual(prefix["y"], suffix["y"], delta=1)
                self.assertAlmostEqual(positive["x"], prefix["x"], delta=1)
                self.assertAlmostEqual(negative["x"], suffix["x"], delta=1)
            else:
                for first, second in zip(boxes, boxes[1:]):
                    self.assertLess(first["y"] + first["height"], second["y"])
                self.assertLessEqual(await page.evaluate("document.documentElement.scrollWidth"), width)
            self.assertGreater((await source.bounding_box())["y"], suffix["y"] + suffix["height"])
            group = card.get_by_role("group", name="提示词池与收藏")
            await self.expect(group.get_by_label("收藏目标词库")).to_have_count(1)
            await self.expect(group.locator("#singleFavoriteOpen")).to_be_visible()
            await self.expect(group.locator("#singleFavoriteSave")).to_be_visible()
            await page.locator("#single_positive_prompt").focus()
            for name in field_ids[1:] + ["mossFavoriteSource", "singleFavoriteOpen"]:
                await page.keyboard.press("Tab")
                await self.expect(page.locator("#" + name)).to_be_focused()
            artifacts = _fixture.APP_DIR / "output" / "moss-fixes"
            artifacts.mkdir(parents=True, exist_ok=True)
            await card.screenshot(path=str(artifacts / f"single-prompts-{width}.png"))
        await self.switch_profile("anima")
        await self.expect(source).to_be_hidden()

    @_fixture.empty_motif_fixture
    async def test_single_favorites_write_through_to_the_selected_library(self):
        page = self.page
        prose = "A lighthouse on a hill.\nThe sea glows."
        group = await self.context.request.post(self.origin + "/api/krea-motifs/groups", data={"name": "Coast"})
        self.assertTrue(group.ok, await group.text())
        group_id = (await group.json())["id"]
        response = await self.context.request.post(self.origin + "/api/krea-motifs/items", data={
            "title": "Original lighthouse", "text": prose, "author": "Artist", "group_ids": [group_id], "weight": 7,
        })
        self.assertTrue(response.ok, await response.text())
        original = await response.json()

        await page.locator("#singleWorkbenchTab").click()
        body = page.locator("#single_positive_prompt")
        for profile, source, content, title in [
            ("krea2", "motif", "A new scene.", "New Krea motif"),
            ("moss_image", "motif", prose, "Another title"),
            ("moss_image", "anima", "seated, reading", "Anima pose"),
        ]:
            await self.switch_profile(profile)
            if profile == "moss_image":
                if source == "motif":
                    await self.expect(page.locator("#mossFavoriteSource")).to_have_value("motif")
                await page.locator("#mossFavoriteSource").select_option(source)
            text = f"Before {content} after" if content == prose else content
            await body.fill(text)
            if content == prose:
                await body.evaluate("(field, length) => field.setSelectionRange(7, 7 + length)", len(prose))
            await page.locator("#singleFavoriteSave").click()
            await self.expect(page.locator("#sharedFavoriteText")).to_have_value(content)
            if source == "anima":
                await page.locator("#sharedFavoriteSection").select_option("pose")
            elif content == prose:
                await self.expect(page.locator("#sharedFavoriteGroupLabel")).to_contain_text("个人收藏夹")
                await page.locator("#sharedFavoriteNewGroup").fill("Coast")
                async with page.expect_response(lambda r: r.request.method == "POST"
                                               and r.url.endswith("/api/krea-motifs/folders")) as saved_folder:
                    await page.locator("#sharedFavoriteCreateGroup").click()
                folder = await (await saved_folder.value).json()
                self.assertNotEqual(folder["id"], group_id)
                await self.expect(page.locator("#sharedFavoriteGroups input")).to_be_checked()
            await page.locator("#sharedFavoriteName").fill(title)
            endpoint = ("/api/krea-motifs/favorite-text" if source == "motif"
                        else "/api/favorites/pose/text?model_profile=anima")
            async with page.expect_response(lambda r: r.request.method == "POST" and endpoint in r.url) as pending:
                await page.locator("#sharedFavoriteSave").click()
            saved = await pending.value
            self.assertTrue(saved.ok, await saved.text())
            await self.expect(page.locator("#sharedFavoriteDialog")).to_be_hidden()
            await self.expect(body).to_have_value(text)

        await self.switch_profile("krea2")
        await page.locator("#randomWorkbenchTab").click()
        await page.locator("#openKreaMotifs").click()
        await page.locator("#kreaMotifFavOnly").check()
        await self.expect(page.locator("#kreaMotifList article")).to_have_count(2)
        await self.expect(page.locator("#kreaMotifList")).to_contain_text("New Krea motif")
        await self.expect(page.locator("#kreaMotifList")).to_contain_text("Original lighthouse")
        library = await (await self.context.request.get(self.origin + "/api/krea-motifs")).json()
        self.assertEqual(library["count"], 2)
        self.assertEqual(library["folders"], [folder])
        duplicate = next(item for item in library["items"] if item["text"] == prose)
        self.assertNotEqual(original["entry_revision"], duplicate["entry_revision"])
        self.assertEqual(duplicate, {**original, "favorite": True, "entry_revision": duplicate["entry_revision"],
                                     "folder_ids": [folder["id"]]})
        self.assertFalse(any(path.startswith(("/api/prompt-pools", "/api/favorites/prompt"))
                             for _, path in self.requests))
