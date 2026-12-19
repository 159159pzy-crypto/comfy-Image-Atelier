"""A missing editor or failed first read cannot activate the old browser-only writer."""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import sys
import unittest
from urllib.parse import urlsplit

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.server import HISTORY_KEY
from anima_webui.workflow import default_settings_for_profile

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")
drafts = importlib.import_module("test_random_drafts_browser")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class EditorStartupTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixture.WorkbenchRaceTests.asyncTearDown
    extra = drafts.RandomDraftBrowserTests.extra
    read = drafts.RandomDraftBrowserTests.read
    path = "/api/drafts/random"

    async def asyncSetUp(self):
        await fixture.WorkbenchRaceTests.asyncSetUp(self)
        history = self.app[HISTORY_KEY]
        settings = default_settings_for_profile("anima", "random")
        await history.create_batch("startup", 1, settings)
        await history.add_image(
            batch_id="startup", sequence=1, prompt_id="sky", settings=settings,
            image={"filename": "sky.png"}, sample_seed=1, prompt_seed=2,
            positive_prompt="readable clouds", negative_prompt="",
        )
        self.legacy = {
            f"anima-random-studio:draft:v{v}": json.dumps({
                "version": v, "settings": {"model_profile": "anima", "workbench": "random",
                                            "pipeline_version": 5, "extra_prompt": f"legacy v{v}"},
            }) for v in (2, 4)
        }
        await self.page.evaluate("""data => {
          localStorage.removeItem(WORKBENCH_DRAFT_KEY);
          for (const [key, value] of Object.entries(data)) localStorage.setItem(key, value);
        }""", self.legacy)
        self.editor = await self.context.new_page()
        self.editor.on("pageerror", lambda error: self.page_errors.append(str(error)))

    async def check_legacy(self):
        self.assertEqual(await self.editor.evaluate("""keys => Object.fromEntries(
            keys.map(key => [key, localStorage.getItem(key)]))""", list(self.legacy)), self.legacy)

    async def open_history(self):
        await self.editor.locator("#gallery .image-card-open").first.click()
        dialog = self.editor.locator("#detailDialog")
        await self.expect(dialog).to_be_visible()
        await self.expect(dialog.locator("#detailPositive")).to_have_value("readable clouds")
        return dialog

    async def test_missing_editor_keeps_existing_history_readable_and_never_consumes_the_old_drafts(self):
        page = self.editor
        for script in ("single-workbench.js", "modules/random-drafts.mjs"):
            path = "**/static/" + script + "*"
            await page.route(path, lambda route: route.abort())
            await page.goto(self.origin)
            await self.expect(page.locator("#appError")).to_contain_text("草稿")
            self.assertFalse(await page.evaluate("initialized"))
            for element in ("#settingsForm", "#count", "#workbenchSwitch"):
                await self.expect(page.locator(element)).to_have_js_property("inert", True)
            await self.expect(page.locator("#startButton")).to_be_disabled()
            dialog = await self.open_history()
            for action in ("#restoreSettings", "#sendToSingle", "#useAsInputImage"):
                await self.expect(dialog.locator(action)).to_be_disabled()
            await page.evaluate("persistNow()")
            await self.check_legacy()
            self.assertEqual((await self.read())["revision"], 0)
            await page.unroute(path)
        await page.reload()
        await page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(page.locator("#appError")).to_be_hidden()
        box = await self.extra(page)
        await self.expect(box).to_have_value("legacy v4")
        async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(self.path)):
            await box.fill("resumed after repair")
        revision = (await self.read())["revision"]
        await page.reload()
        await page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(page.locator("#extra_prompt")).to_have_value("resumed after repair")
        self.assertEqual((await self.read())["revision"], revision)
        await self.check_legacy()

    async def test_failed_first_read_can_retry_without_reloading_or_dropping_local_input(self):
        page = self.editor
        pattern = "**/api/drafts/random*"
        await page.route(pattern, lambda route: route.fulfill(status=503, json={"error": "创作库读取中断"}))
        await page.goto(self.origin)
        await page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(page.locator("#draftStatus")).to_contain_text("未保存")
        await self.expect(page.locator("#reviewSingleDraft")).to_have_text("保存与重试")
        dialog = await self.open_history()
        await dialog.locator("#closeDialog").click()
        box = await self.extra(page)
        await self.expect(box).to_have_value("legacy v4")
        await box.fill("recover this edit")
        await page.locator("#reviewSingleDraft").click()
        await self.check_legacy()
        self.assertEqual((await self.read())["revision"], 0)
        await page.unroute(pattern)
        await page.locator("#singleDraftDialog").get_by_role("button", name="重试保存").click()
        await self.expect(page.locator("#singleDraftDialog")).to_be_hidden()
        await page.evaluate("singleWorkbenchState.randomDraft.transport.settled()")
        saved = (await self.read())["draft"]["settings"]["profiles"]["anima"]["settings"]
        self.assertEqual(saved["extra_prompt"], "recover this edit")
        await self.check_legacy()
        await page.reload()
        await page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(page.locator("#extra_prompt")).to_have_value("recover this edit")

    async def test_single_draft_retries_the_unopened_source_and_post_switch_edit_as_separate_operations(self):
        page = self.editor
        await self.page.evaluate("""() => localStorage.setItem(WORKBENCH_DRAFT_KEY, JSON.stringify({
          version: 1, mode: "single", profile: "anima", drafts: {random: {}, single: {
            anima: {settings: {model_profile: "anima", workbench: "single", count: 1,
              single: {positive_prompt: "old single"}}}
          }}
        }))""")
        path = "/api/drafts/single/anima"
        pattern = "**" + path + "*"
        await page.route(pattern, lambda route: route.fulfill(status=503, json={"error": "无法读取单图稿"}))
        await page.goto(self.origin)
        await page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(page.locator("#draftStatus")).to_contain_text("未保存")
        box = page.locator("#single_positive_prompt")
        await self.expect(box).to_have_value("old single")
        await box.fill("single typed offline")
        await page.locator("#randomWorkbenchTab").click()
        await page.locator("#singleWorkbenchTab").click()
        await self.expect(box).to_have_value("single typed offline")
        await page.unroute(pattern)
        await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        await self.expect(page.locator("#reviewSingleDraft")).to_have_text("保存与重试")
        await page.locator("#reviewSingleDraft").click()
        await page.locator("#singleDraftDialog").get_by_role("button", name="重试保存").click()
        await self.expect(page.locator("#singleDraftDialog")).to_be_hidden()
        await page.evaluate("singleWorkbenchState.sessions.anima.settled()")
        saved = await (await page.request.get(self.origin + path)).json()
        self.assertEqual(saved["draft"]["settings"]["single"]["positive_prompt"], "single typed offline")
        self.assertEqual(saved["candidates"], [])
        self.assertEqual(self.requests.count(("POST", path)), 2)
        await self.check_legacy()

    async def test_address_reuse_before_the_first_read_cannot_import_into_a_different_library(self):
        root = self.root / "other"
        root.mkdir()
        app = fixture.create_app(app_dir=fixture.APP_DIR, comfy=fixture.BrowserComfy(),
                                 data_dir=root / "data", anima_tools_dir=fixture._write_fake_tools(root))
        other = TestClient(TestServer(app, socket_factory=fixture.browser_socket))
        self.addAsyncCleanup(other.close)
        await other.start_server()
        original = await (await self.page.request.get(self.origin + "/api/config")).json()
        alternate = await (await other.get("/api/config")).json()
        self.assertNotEqual(original["library_id"], alternate["library_id"])
        writes = []
        redirected = False

        async def serve(route):
            request = route.request
            if not redirected:
                await route.fulfill(status=503, json={"error": "初次读取中断"})
                return
            target = urlsplit(request.url)
            if request.method == "POST":
                writes.append(request.post_data_json["action"])
            headers = {k: v for k, v in request.headers.items() if k.lower() in ("content-type", "x-atelier-workbench")}
            response = await other.request(request.method, target.path + ("?" + target.query if target.query else ""),
                                           headers=headers, data=request.post_data)
            await route.fulfill(status=response.status, json=await response.json())

        page = self.editor
        path = "**/api/drafts/random*"
        status = "**/api/status*"
        await page.route(path, serve)
        await page.goto(self.origin)
        await page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await (await self.extra(page)).fill("only in A")
        retry = page.locator("#singleDraftDialog").get_by_role("button", name="重试保存")
        redirected = True
        for problem in ("创作库已更换", "资料库已变化"):
            # First hit the new server before a status poll, then after the
            # address change is already known to the rest of the page.
            if problem == "资料库已变化":
                await page.route(status, serve)
                await page.evaluate("refreshConnection()")
                await page.wait_for_function("refreshConnection.foreign")
            await page.locator("#reviewSingleDraft").click()
            await retry.click()
            await self.expect(page.locator("#singleDraftNotice")).to_contain_text(problem)
            await page.keyboard.press("Escape")
            self.assertEqual(writes, [])
            self.assertEqual((await (await other.get(self.path)).json())["revision"], 0)
            await self.check_legacy()
        await page.unroute(status)
        await page.unroute(path)
        await page.evaluate("refreshConnection()")
        await page.wait_for_function("!refreshConnection.foreign")
        await page.locator("#reviewSingleDraft").click()
        await retry.click()
        await self.expect(page.locator("#singleDraftDialog")).to_be_hidden()
        saved = (await self.read())["draft"]["settings"]["profiles"]["anima"]["settings"]
        self.assertEqual(saved["extra_prompt"], "only in A")
