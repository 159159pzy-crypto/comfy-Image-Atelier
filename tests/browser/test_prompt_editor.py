"""Exercise offline autocomplete on the existing pages with an isolated data directory."""
import importlib
import asyncio
import json
import math
import os
from pathlib import Path
import socket
import sys
import unittest

from aiohttp.test_utils import TestServer

from anima_webui.comfy import ComfyClient
from anima_webui.server import create_app
from anima_webui.workflow import WorkflowTemplates, validate_settings

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "opt in to Chromium acceptance")
class PromptEditorBrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.WorkbenchRaceTests.asyncSetUp
    switch_profile = fixture.WorkbenchRaceTests.switch_profile
    resource_fixture = fixture.WorkbenchRaceTests.resource_fixture
    hold = fixture.WorkbenchRaceTests.hold
    entered = fixture.WorkbenchRaceTests.entered
    release = fixture.WorkbenchRaceTests.release

    async def asyncTearDown(self):
        if getattr(self, "paused_recorder", False):
            await self.context.tracing.start()
        await fixture.WorkbenchRaceTests.asyncTearDown(self)
        self.assertNotIn(("POST", "/api/prompt-jobs"), self.requests)

    @property
    def popup(self):
        return self.page.locator("#promptEditorSuggestions")

    async def complete_blue(self, selector, key="Tab"):
        field = self.page.locator(selector)
        await field.fill("blue_ey")
        await self.expect(self.popup.get_by_role("option").first).to_contain_text("blue", ignore_case=True)
        await field.press(key)
        await self.expect(field).to_have_value("blue eyes")
        return field

    async def test_candidates_show_dictionary_counts_on_the_right(self):
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.set_viewport_size({"width": 400, "height": 800})
        field = self.page.locator("#single_positive_prompt")
        await field.fill("samus")
        options = self.popup.get_by_role("option")
        first = options.first
        await self.expect(first).to_contain_text("samus_aran")
        await self.expect(first).to_contain_text("萨姆斯")
        await self.expect(first.locator(".prompt-editor-count")).to_have_text("8.4K")
        await self.expect(first.locator(".prompt-editor-count")).to_have_attribute("title", "词典记录使用 8,354 次")
        await self.expect(first).to_have_accessible_description("词典记录使用 8,354 次")
        await self.expect(options.filter(has_text="dark_samus").locator(".prompt-editor-count")).to_have_text("307")
        boxes = await options.locator(".prompt-editor-count").evaluate_all(
            "els => els.map(el => el.getBoundingClientRect().right)"
        )
        self.assertGreater(len(boxes), 1)
        self.assertLessEqual(max(boxes) - min(boxes), 1)
        await self.popup.screenshot(path=fixture.APP_DIR / "output/playwright/prompt-editor-samus-counts.png")
        await field.press("Tab")
        await self.expect(field).to_have_value("samus aran")

        await field.fill("nekomimi")
        await self.expect(first).to_contain_text("别名 nekomimi")
        await self.expect(first).to_contain_text("猫耳")
        await self.expect(first.locator(".prompt-editor-count")).to_have_text("424.4K")
        count_box = await first.locator(".prompt-editor-count").bounding_box()
        for label in ("cat_ears", "别名 nekomimi", "猫耳"):
            box = await first.get_by_text(label, exact=True).bounding_box()
            self.assertLessEqual(box["x"] + box["width"], count_box["x"])

        await field.blur()
        directory = self.root / "data/prompt-editor"
        (directory / "settings.json").write_text('{"show_chinese":false}', encoding="utf-8")
        async with self.page.expect_response(lambda r: "/api/prompt-editor/settings" in r.url):
            await field.focus()
        await field.fill("score_7")
        await self.expect(first).to_contain_text("score_7")
        await self.expect(first).not_to_contain_text("评分")
        await self.expect(first.locator(".prompt-editor-count")).to_have_text("0")

        name = "atelierx_" + "long_tag_" * 12 + "end"
        alias = "atelierx_large_count"
        custom = directory / "custom"
        custom.mkdir(exist_ok=True)
        (custom / "counts.json").write_text(json.dumps([
            {"tag": name, "aliases": [alias], "count": 2**63 - 1}
        ]), encoding="utf-8")
        (directory / "dictionaries.json").write_text(json.dumps({
            "schema_version": 1, "dictionaries": [{"file": "custom/counts.json", "kind": "tags"}]
        }), encoding="utf-8")
        await self.page.set_viewport_size({"width": 320, "height": 800})
        await field.fill(alias)
        await self.expect(first.get_by_text(name, exact=True)).to_be_visible()
        count = first.locator(".prompt-editor-count")
        await self.expect(count).to_have_text("9223372036854.8M")
        await self.expect(first).to_have_accessible_description("词典记录使用 9,223,372,036,854,775,807 次")
        name_box = await first.get_by_text(name, exact=True).bounding_box()
        count_box = await count.bounding_box()
        self.assertLessEqual(name_box["x"] + name_box["width"], count_box["x"])
        self.assertLessEqual(count_box["x"] + count_box["width"], 320)

    async def test_editors_preserve_text_focus_and_drafts(self):
        page = self.page
        await page.locator("details:has(#quality_prompt) > summary").click()
        tags = await self.complete_blue("#quality_prompt")
        original = "sky, (blue_ey hair:1.3), trees"
        await tags.fill(original)
        await tags.evaluate("(el, p) => el.setSelectionRange(p, p)", original.index(" hair"))
        await page.keyboard.insert_text("e")
        await self.expect(self.popup.get_by_role("option").first).to_contain_text("blue_eyes")
        await tags.press("Tab")
        await self.expect(tags).to_have_value("sky, (blue eyes:1.3), trees")
        await page.locator("#themeToggle").click()
        await page.locator('[data-manage="pose"]').click()
        await page.locator("#addCustom").click()
        field = await self.complete_blue("#customPrompt", "Enter")
        await self.expect(page.locator("#customDialog")).to_be_visible()
        await field.press("Control+z")
        await self.expect(field).to_have_value("blue_ey")
        await page.locator("#closeCustom").click()
        await page.locator("#closePool").click()
        await page.locator("#singleWorkbenchTab").click()
        body = page.locator("#single_positive_prompt")
        before = "blue sky, (蓝眼:1.3), blue sky"
        await body.fill(before)
        await body.evaluate("(el, p) => el.setSelectionRange(p, p)", before.index(":"))
        # Trigger a real editing event at the middle occurrence.
        await page.keyboard.insert_text("睛")
        await self.expect(self.popup.get_by_role("option").first).to_contain_text("blue_eyes")
        await body.press("Enter")
        await self.expect(body).to_have_value("blue sky, (blue eyes:1.3), blue sky")
        await body.press("Control+z")
        await self.expect(body).to_have_value(before.replace("蓝眼:", "蓝眼睛:"))
        await body.fill("Sno falls, rain returns")
        await body.evaluate("(el) => el.setSelectionRange(3, 3)")
        await page.keyboard.insert_text("w")
        await self.popup.get_by_text("snowflakes", exact=True).click()
        await self.expect(body).to_have_value("snowflakes falls, rain returns")
        await page.locator("#singleCategory_prompt").click()
        await self.complete_blue("#rewriteResult")
        self.assertEqual(await page.evaluate("promptAssistantDraft().result"), "blue eyes")
        await page.locator("#promptDeskReverse").click()
        await self.complete_blue("#reverseResult")
        self.assertEqual(await page.evaluate("promptReverseDraft().result"), "blue eyes")
        await page.locator("#reverseReplace").click()
        await self.expect(body).to_have_value("blue eyes")

    async def test_weights_and_popup_geometry(self):
        await self.resource_fixture([])
        await self.page.locator("#singleWorkbenchTab").click()
        field = self.page.locator("#single_positive_prompt")
        await field.fill("sky, blue eyes")
        await self.expect(self.popup.get_by_role("option").first).to_be_visible()
        await field.press("Control+ArrowUp")
        await self.expect(field).to_have_value("sky, (blue eyes:1.1)")
        await field.press("Control+ArrowDown")
        await self.expect(field).to_have_value("sky, blue eyes")
        await field.fill("clouds,\n" * 22 + "blue_ey")
        await self.expect(self.popup.get_by_role("option").first).to_be_visible()
        await field.scroll_into_view_if_needed()
        box = await self.popup.bounding_box()
        self.assertTrue(0 <= box["x"] and box["x"] + box["width"] <= 1441)
        self.assertTrue(0 <= box["y"] and box["y"] + box["height"] <= 1001)
        options = self.popup.get_by_role("option")
        await field.press("ArrowDown")
        await self.expect(options.nth(1)).to_have_attribute("aria-selected", "true")
        await field.press("ArrowUp")
        await self.expect(options.first).to_have_attribute("aria-selected", "true")
        await self.page.screenshot(path=fixture.APP_DIR / "output/playwright/prompt-editor-candidates.png")
        await options.first.click()
        await self.expect(field).to_have_value("clouds,\n" * 22 + "blue eyes")

    async def test_profiles_ime_and_prose(self):
        page = self.page
        await self.switch_profile("moss_image")
        await page.locator("details:has(#quality_prompt) > summary").click()
        field = page.locator("#extra_prompt")
        await field.fill("blue_ey")
        await self.expect(self.popup.get_by_role("option").first).to_be_visible()
        await field.press("Escape")
        await self.expect(self.popup).to_be_hidden()
        await field.press("Control+ArrowUp")
        await self.expect(field).to_have_value("blue_ey")
        await self.switch_profile("krea2")
        await page.locator("#singleWorkbenchTab").click()
        body = page.locator("#single_positive_prompt")
        await body.fill("blue_ey")
        await body.press("Enter")
        await self.expect(body).to_have_value("blue_ey\n")
        directory = self.root / "data/prompt-editor"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "settings.json").write_text(json.dumps({"models": {"krea2": True}}), encoding="utf-8")
        await body.blur()
        async with page.expect_response(lambda r: "/api/prompt-editor/settings" in r.url):
            await body.focus()
        phrase = "Paint {{cast}} beside a blue_ey in the rain."
        await body.fill(phrase)
        await body.evaluate("(el, p) => el.setSelectionRange(p, p)", phrase.index(" in the"))
        await page.keyboard.insert_text("e")
        await self.expect(self.popup.get_by_role("option").first).to_be_visible()
        await body.press("Tab")
        await self.expect(body).to_have_value("Paint {{cast}} beside a blue eyes in the rain.")
        await body.dispatch_event("compositionstart", {"data": ""})
        await body.fill("蓝眼")
        await body.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
        await self.expect(body).to_have_value("蓝眼")
        await self.expect(self.popup).to_be_hidden()
        await body.dispatch_event("compositionend", {"data": "蓝眼"})
        await self.expect(self.popup.get_by_role("option").first).to_be_visible()
        # Chromium's input-method pipeline also emits trusted composition events.
        await body.fill("")
        ime = await self.context.new_cdp_session(page)
        try:
            await ime.send("Input.imeSetComposition", {"text": "蓝眼", "selectionStart": 2, "selectionEnd": 2})
            await self.expect(body).to_have_value("蓝眼")
            await self.expect(self.popup).to_be_hidden()
            await ime.send("Input.insertText", {"text": "蓝眼睛"})
            await self.expect(self.popup.get_by_role("option").first).to_contain_text("blue_eyes")
            await body.press("Tab")
            await self.expect(body).to_have_value("blue eyes")
        finally:
            await ime.detach()

    async def test_moss_descriptions_accept_only_tab_or_click_and_reach_encoder(self):
        page = self.page
        await self.switch_profile("moss_image")
        await page.locator("#mossPromptSource").select_option("krea_cards")
        await page.locator("#singleWorkbenchTab").click()
        await page.set_viewport_size({"width": 390, "height": 850})
        templates = WorkflowTemplates.load(fixture.APP_DIR / "templates")
        body = page.locator("#single_positive_prompt")
        first = self.popup.get_by_role("option").first
        expected = "Blue_Coat, blue hair, keep_this"
        for field in (body, page.locator("#mossCaption")):
            if field is not body:
                await page.locator("#mossLayoutPanel summary").click()
                await page.locator("#mossAdd").click()
                await page.locator("#mossLabel").select_option("text")
            await field.fill("blue_ha")
            await self.expect(first).to_contain_text("blue_hair")
            await field.press("Enter")
            await self.expect(field).to_have_value("blue_ha\n")
            await self.expect(self.popup).to_be_hidden()
            await field.fill("Blue_Coat, 蓝发, keep_this")
            await field.evaluate("(el) => el.setSelectionRange(11, 13)")
            await self.expect(first).to_contain_text("blue_hair")
            box = await self.popup.bounding_box()
            self.assertTrue(0 <= box["x"] and box["x"] + box["width"] <= 390)
            if field is body:
                await field.press("Tab")
            else:
                await first.click()
            await self.expect(field).to_have_value(expected)
            await self.expect(field).to_be_focused()
            self.assertEqual(await field.evaluate("el => el.selectionStart"), len("Blue_Coat, blue hair"))

            if field is not body:
                literal = page.locator("#mossText")
                await literal.fill("BLUE_HAIR")
                await literal.press("Enter")
                await page.keyboard.insert_text("蓝发")
                await literal.press("Tab")
                await self.expect(literal).to_have_value("BLUE_HAIR\n蓝发")
            settings = validate_settings(await page.evaluate("readSettings()"))
            graph = templates.submission(settings, 123, 234, "moss/editor", "test", 1)["prompt"]
            positive = graph["moss:primary:positive"]["inputs"]["text"]
            if field is body:
                self.assertEqual(positive, expected)
            else:
                layout = json.loads(graph[positive[0]]["inputs"]["value"])
                self.assertEqual(layout["summary"]["caption"], expected)
                self.assertEqual(layout["items"][0]["caption"], expected)
                self.assertEqual(layout["items"][0]["text"], "BLUE_HAIR\n蓝发")
        self.assertEqual(self.requests.count(("POST", "/api/prompt-editor/accept")), 2)

    async def test_moss_composition_and_late_results_respect_edit_target(self):
        page = self.page
        await self.switch_profile("moss_image")
        await page.locator("#singleWorkbenchTab").click()
        await page.locator("#mossLayoutPanel summary").click()
        await page.locator("#mossAdd").click()
        first = self.popup.get_by_role("option").first
        body, region = page.locator("#single_positive_prompt"), page.locator("#mossCaption")
        ime = await self.context.new_cdp_session(page)
        try:
            for field in (body, region):
                await field.focus()
                await ime.send("Input.imeSetComposition", {"text": "蓝发", "selectionStart": 2, "selectionEnd": 2})
                await field.dispatch_event("keydown", {"key": "Tab", "isComposing": True})
                await self.expect(self.popup).to_be_hidden()
                await ime.send("Input.insertText", {"text": "蓝发"})
                await self.expect(first).to_contain_text("blue_hair")
                await field.press("Escape")
                await self.expect(field).to_have_value("蓝发")
        finally:
            await ime.detach()
        # Two regions reuse one textarea and can contain identical text.
        await page.locator("#mossAdd").click()
        await region.fill("蓝发")
        await self.expect(first).to_contain_text("blue_hair")
        await page.locator("#mossItem").select_option("0")
        await page.keyboard.press("Tab")
        self.assertEqual(await page.evaluate("readSettings().moss_layout.items.map(x => x.caption)"), ["蓝发", "蓝发"])
        gate = self.hold("GET", "/api/prompt-editor/search")
        await body.fill("blue_ey")
        await self.entered(gate)
        await region.fill("sunflow")
        await self.expect(first).to_contain_text("sunflower")
        await self.release(gate)
        await self.expect(first).to_contain_text("sunflower")
        await region.press("Tab")
        await self.expect(body).to_have_value("blue_ey")
        await self.expect(region).to_have_value("sunflower")

    async def test_moss_other_fields_keep_their_original_completion_rules(self):
        page = self.page
        await self.switch_profile("moss_image")
        await page.locator("details:has(#quality_prompt) > summary").click()

        async def accept_tag(field):
            await field.fill("blue_ey")
            await self.expect(self.popup.get_by_role("option").first).to_contain_text("blue_eyes")
            await field.press("Enter")
            await self.expect(field).to_have_value("blue_eyes")

        await accept_tag(page.locator("#extra_prompt"))
        await page.locator("#mossPromptSource").select_option("krea_cards")
        motif = page.locator("#kreaCastAxis-motif")
        await motif.locator('[data-mode="fixed"]').click()
        # Advance the editor debounce, including for inputs that must not search.
        await page.clock.install()
        searches = self.requests.count(("GET", "/api/prompt-editor/search"))
        await motif.locator("[data-fixed]").fill("blue_ey")
        await page.clock.run_for(100)
        await page.locator("#singleWorkbenchTab").click()
        for selector in ("#singleNegative", "#single_prefix", "#single_suffix"):
            await page.locator(selector).fill("blue_ey")
            await page.clock.run_for(100)
            await self.expect(self.popup).to_be_hidden()
        self.assertEqual(self.requests.count(("GET", "/api/prompt-editor/search")), searches)
        await page.locator("#singleCategory_prompt").click()
        await page.locator("#promptDeskReverse").click()
        await page.evaluate("""() => {
          promptReverseApplyResult(promptReverseDraft(), {source: "tagger", text: "sky"});
          promptReverseRender();
        }""")
        await accept_tag(page.locator("#reverseResult"))

    async def test_real_workbench_with_comfy_offline(self):
        # Reserve a loopback port without listening so no installed Comfy service is contacted.
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            peer = ComfyClient(f"http://127.0.0.1:{reserved.getsockname()[1]}")
            app = create_app(data_dir=self.root / "separate-install", comfy=peer,
                             anima_tools_dir=self.root / "no-tools")
            async with TestServer(app) as offline_server:
                origin = str(offline_server.make_url(""))
                self.origin = origin  # existing browser route permits only this local origin
                status = await self.context.request.get(origin + "/api/status")
                self.assertFalse((await status.json())["online"])
                await self.page.goto(origin)
                await self.page.wait_for_function("initialized")
                await self.page.locator("#singleWorkbenchTab").click()
                await self.complete_blue("#single_positive_prompt")

    async def test_cold_and_warm_input_to_visible_latency(self):
        # Measure the normal localhost transport. Playwright's full request interception
        # and snapshot recorder add their own round trips to every request in this fixture.
        await self.page.evaluate("""() => {
          const policy = document.createElement('meta');
          policy.httpEquiv = 'Content-Security-Policy';
          policy.content = "connect-src 'self'; img-src 'self' data: blob:";
          document.head.append(policy);
        }""")
        await self.context.unroute_all(behavior="wait")
        await self.context.tracing.stop()
        self.paused_recorder = True
        asyncio.get_running_loop().set_debug(False)
        await self.page.locator("details:has(#quality_prompt) > summary").click()
        field = self.page.locator("#quality_prompt")
        await field.focus()
        # Time from the input event through the first frame displaying the new list.
        await self.page.evaluate("""() => {
          window.completionLatencies = [];
          const field = document.getElementById('quality_prompt');
          field.addEventListener('input', () => {
            const start = performance.now();
            const measure = () => {
              if (document.querySelector('#promptEditorSuggestions [role="option"]')?.getClientRects().length) {
                window.completionLatencies.push(performance.now() - start);
              } else if (performance.now() - start < 20000) requestAnimationFrame(measure);
            };
            requestAnimationFrame(measure);
          }, true);
        }""")
        queries = ["blue_ey", "watercol", "sunflow", "rainbo", "longhair", "蓝眼", "snowfl"]
        for i in range(22):
            await field.fill(queries[i % len(queries)])
            await self.page.wait_for_function("n => completionLatencies.length === n", arg=i + 1, timeout=22000)
            await field.press("Escape")
            await self.expect(self.popup).to_be_hidden()
        cold, *samples = await self.page.evaluate("completionLatencies")
        p95 = sorted(samples)[math.ceil(len(samples) * .95) - 1]
        result = {"cold_ms": round(cold, 1), "warm_p95_ms": round(p95, 1), "warm_samples": samples}
        out = fixture.APP_DIR / "output/playwright/prompt-editor-latency.json"
        out.parent.mkdir(exist_ok=True, parents=True)
        out.write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"Offline dictionary: cold {cold:.1f} ms, warm P95 {p95:.1f} ms")
        self.assertLessEqual(p95, 100)
