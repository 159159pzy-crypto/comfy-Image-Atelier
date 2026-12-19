"""Real editor, two isolated browser profiles, two tabs, one local creative database."""
import asyncio
import importlib
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class SingleDraftBrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    hold = _fixture.WorkbenchRaceTests.hold
    entered = _fixture.WorkbenchRaceTests.entered
    release = _fixture.WorkbenchRaceTests.release
    path = "/api/drafts/single/anima"

    async def other(self, *, same_browser=False, script=None):
        context = self.context
        if not same_browser:
            context = await self.browser.new_context(reduced_motion="reduce")
            self.addAsyncCleanup(context.close)

            async def local_only(route):
                if route.request.url.startswith(self.origin + "/"):
                    await route.continue_()
                else:
                    await route.abort()
            await context.route("**/*", local_only)

        page = await context.new_page()
        page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        if script:
            await page.add_init_script(script)
        await page.goto(self.origin)
        await page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(page.locator("#appError")).to_be_hidden()
        if not await page.locator("#single_positive_prompt").is_visible():
            await page.locator("#singleWorkbenchTab").click()
        return page

    async def saved(self, page, expected):
        deadline = asyncio.get_running_loop().time() + 8
        while True:
            response = await page.request.get(self.origin + self.path)
            self.assertEqual(response.status, 200)
            data = await response.json()
            actual = (data.get("draft") or {}).get("settings", {}).get("single", {}).get("positive_prompt")
            if actual == expected or asyncio.get_running_loop().time() >= deadline:
                self.assertEqual(actual, expected)
                return
            await asyncio.sleep(0.1)

    async def test_two_browser_profiles_resume_exact_text_zero_seeds_and_a_clear(self):
        await self.page.locator("#singleWorkbenchTab").click()
        text = "  Cloud  cloud\n  North  "
        await self.page.locator("#single_positive_prompt").fill(text)
        await self.saved(self.page, text)
        second = await self.other()
        await self.expect(second.locator("#single_positive_prompt")).to_have_value(text)
        await self.expect(second.locator("#singleSampleSeed")).to_have_value("0")
        await second.locator("#single_positive_prompt").fill("")
        await self.saved(second, "")
        await self.page.reload()
        await self.page.wait_for_function("initialized")
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value("")

    async def test_parallel_tabs_keep_the_last_actual_edit_without_review(self):
        page = self.page
        await page.locator("#singleWorkbenchTab").click()
        await page.locator("#single_positive_prompt").fill("first")
        await self.saved(page, "first")
        other = await self.other(same_browser=True)
        await other.locator("#single_positive_prompt").fill("new head")
        await self.saved(other, "new head")
        prompt = page.locator("#single_positive_prompt")
        await prompt.fill("conflicting edit")
        await self.saved(page, "conflicting edit")
        await self.expect(prompt).to_have_value("conflicting edit")
        await self.expect(page.locator("#draftStatus")).not_to_contain_text("版")
        await other.reload()
        await other.wait_for_function("initialized")
        await self.expect(other.locator("#single_positive_prompt")).to_have_value("conflicting edit")
        self.assertEqual((await (await page.request.get(self.origin + self.path)).json())["candidates"], [])

    async def test_debounced_old_text_is_not_redated_by_a_seed_change_or_delayed_post(self):
        page = self.page
        await page.locator("#singleWorkbenchTab").click()
        other = await self.other(same_browser=True)
        # Keep both changes in one debounce interval, then deliver them out
        # of order. No sleep or dependence on scheduler speed.
        await page.evaluate("""() => {
            const timeout = window.setTimeout;
            window.setTimeout = (fn, ms, ...args) => fn === persistNow ? 0 : timeout(fn, ms, ...args);
        }""")
        prompt = page.locator("#single_positive_prompt")
        await prompt.fill("left")
        await other.locator("#single_positive_prompt").fill("right")
        await page.locator("#singleSampleSeed").fill("42")
        await other.evaluate("persistNow(); singleWorkbenchState.sessions.anima.settled()")
        await self.saved(other, "right")
        await page.evaluate("persistNow(); singleWorkbenchState.sessions.anima.settled()")
        head = await (await page.request.get(self.origin + self.path)).json()
        self.assertEqual(head["draft"]["settings"]["single"]["positive_prompt"], "right")
        self.assertEqual(head["draft"]["seed"], "42")
        self.assertEqual(head["candidates"], [])

        # Even changing back to the original text before the debounce fires
        # must supersede the edit made between the two keystrokes.
        await prompt.fill("intermediate")
        await other.locator("#single_positive_prompt").fill("middle")
        await prompt.fill("left")
        await other.evaluate("persistNow(); singleWorkbenchState.sessions.anima.settled()")
        await self.saved(other, "middle")
        await page.evaluate("persistNow(); singleWorkbenchState.sessions.anima.settled()")
        await self.saved(page, "left")

    async def test_lost_reply_keeps_newer_text_and_does_not_retry_committed_write(self):
        await self.page.locator("#singleWorkbenchTab").click()
        gate = self.hold("POST", self.path, error=True)
        prompt = self.page.locator("#single_positive_prompt")
        await prompt.fill("one")
        await self.entered(gate)
        await prompt.fill("two")
        await prompt.evaluate("field => field.setSelectionRange(1, 2)")
        await self.release(gate)
        await self.saved(self.page, "two")
        await self.expect(prompt).to_have_value("two")
        self.assertEqual(await prompt.evaluate("p => [p.selectionStart,p.selectionEnd]"), [1, 2])
        await self.expect(self.page.locator("#draftStatus")).to_contain_text("已保存")
        self.assertEqual(self.requests.count(("POST", self.path)), 2)
        self.assertEqual(await self.page.evaluate("document.activeElement.id"), "single_positive_prompt")

    async def test_pool_anchor_survives_browser_change_and_manual_edits_relinquish_it(self):
        first = self.page
        await first.locator("#singleWorkbenchTab").click()
        start = first.locator("#single_positive_prompt")
        await start.fill("northsouth")
        await start.evaluate("p => p.setSelectionRange(5, 5)")

        async def clothing(page):
            await page.locator("#singleFavoriteOpen").click()
            await page.locator('[data-pool-section="clothing"]').click()
            card = page.locator("#poolGrid article label").filter(has_text="red coat")
            await self.expect(card).to_have_count(1)
            return card

        await (await clothing(first)).click()
        await first.keyboard.press("Escape")
        await self.expect(start).to_have_value("north, red coat, south")
        await self.saved(first, "north, red coat, south")
        second = await self.other()
        target = second.locator("#single_positive_prompt")
        card = await clothing(second)
        await self.expect(card.locator("input")).to_be_checked()
        await card.click()
        await second.keyboard.press("Escape")
        await self.expect(target).to_have_value("northsouth")
        await target.focus()
        await target.evaluate("p => p.setSelectionRange(5, 5)")
        await (await clothing(second)).click()
        await second.keyboard.press("Escape")
        await target.focus()
        await target.evaluate("p => p.setSelectionRange(7, 10)")
        await second.keyboard.insert_text("blue")
        await self.expect(target).to_have_value("north, blue coat, south")
        await self.saved(second, "north, blue coat, south")
        await first.reload()
        await first.wait_for_function("initialized")
        card = await clothing(first)
        await self.expect(card.locator("input")).not_to_be_checked()
        await first.keyboard.press("Escape")
        await self.expect(start).to_have_value("north, blue coat, south")

    async def test_unavailable_write_is_visible_and_the_actual_input_is_retried(self):
        page = self.page
        await page.locator("#singleWorkbenchTab").click()
        async def fail_write(route):
            if route.request.method == "POST":
                await route.fulfill(status=503, json={"error": "临时无法写入"})
            else:
                await route.continue_()
        await page.route("**/api/drafts/single/anima", fail_write)
        await page.locator("#single_positive_prompt").fill("held in this window")
        await self.expect(page.locator("#draftStatus")).to_contain_text("临时无法写入")
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("held in this window")
        await page.unroute("**/api/drafts/single/anima", fail_write)
        await self.saved(page, "held in this window")
        await self.expect(page.locator("#draftStatus")).to_contain_text("已保存")
        await page.reload()
        await page.wait_for_function("initialized")
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("held in this window")

    async def test_late_old_browser_is_archived_and_pagehide_does_not_edit(self):
        first = self.page
        await first.locator("#singleWorkbenchTab").click()
        await first.locator("#single_positive_prompt").fill("live")
        await self.saved(first, "live")
        older = await self.other(script="""(() => {
          if (localStorage.getItem("anima-studio:workbenches:v1")) return;
          localStorage.setItem("anima-studio:workbenches:v1", JSON.stringify({
            version: 1, mode: "single", profile: "anima", savedAt: "2025-07-22",
            drafts: {single:{anima:{settings:{pipeline_version: 5, workbench:"single", model_profile:"anima",
              single:{positive_prompt:"  legacy original  "}}}}}
          }));
        })()""")
        await self.expect(older.locator("#single_positive_prompt")).to_have_value("live")
        await self.expect(older.locator("#reviewSingleDraft, #singleDraftDialog")).to_have_count(0)
        await older.reload()
        await older.wait_for_function("initialized")
        await older.evaluate("window.dispatchEvent(new Event('pagehide'))")
        result = await (await older.request.get(self.origin + self.path)).json()
        self.assertEqual(result["revision"], 2)
        self.assertEqual(result["candidates"][0]["draft"]["settings"]["single"]["positive_prompt"],
                         "  legacy original  ")
        self.assertEqual(self.requests.count(("POST", self.path)), 2)

    async def test_lost_clear_reply_recognizes_committed_clear(self):
        page = self.page
        await page.locator("#singleWorkbenchTab").click()
        prompt = page.locator("#single_positive_prompt")
        await prompt.fill("teapot to discard")
        await self.saved(page, "teapot to discard")
        await page.evaluate("singleWorkbenchState.sessions.anima.settled()")
        gate = self.hold("POST", self.path, error=True)
        page.once("dialog", lambda confirm: confirm.accept())
        await page.locator("#clearDraft").click()
        await self.entered(gate)
        await self.release(gate)
        await page.wait_for_function("!ui.settingsForm.inert && !ui.count.inert")
        await self.expect(prompt).to_have_value("")
        self.assertIsNone((await (await page.request.get(self.origin + self.path)).json())["draft"])

    async def test_failed_clear_unblocks_editor_and_preserves_input(self):
        page = self.page
        await page.locator("#singleWorkbenchTab").click()
        prompt = page.locator("#single_positive_prompt")
        await prompt.fill("teapot before clear")
        await self.saved(page, "teapot before clear")
        await page.evaluate("singleWorkbenchState.sessions.anima.settled()")
        async def reject_clear(route):
            if route.request.method == "POST":
                await route.fulfill(status=503, json={"error": "清除失败"})
            else:
                await route.continue_()

        await page.route("**" + self.path, reject_clear)
        page.once("dialog", lambda confirm: confirm.accept())
        async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(self.path)):
            await page.locator("#clearDraft").click()
        await page.wait_for_function("!ui.settingsForm.inert && !ui.count.inert")
        await page.unroute("**" + self.path, reject_clear)
        self.assertIsNotNone((await (await page.request.get(self.origin + self.path)).json())["draft"])
        await self.expect(prompt).to_have_value("teapot before clear")
        await prompt.fill("teapot after error")
        await page.locator("#randomWorkbenchTab").click()
        await page.locator("#singleWorkbenchTab").click()
        await self.expect(prompt).to_have_value("teapot after error")

    async def test_clear_owns_editor_until_acknowledged_in_both_workbenches(self):
        page = self.page
        for mode, path, other in (("single", self.path, "random"), ("random", "/api/drafts/random", "single")):
            await page.locator(f"#{mode}WorkbenchTab").click()
            if mode == "single":
                await page.locator("#single_positive_prompt").fill("blue teapot")
                await self.saved(page, "blue teapot")
                await page.evaluate("singleWorkbenchState.sessions.anima.settled()")
            else:
                await page.locator("#count").fill("4")
                await page.evaluate("singleWorkbenchPersist(); singleWorkbenchState.randomDraft.transport.settled()")
            gate = self.hold("POST", path)
            page.once("dialog", lambda confirm: confirm.accept())
            await page.locator("#clearDraft").click()
            await self.entered(gate)
            try:
                await page.locator(f"#{other}WorkbenchTab").click(force=True)
                self.assertEqual(await page.evaluate("singleWorkbenchState.mode"), mode)
                self.assertTrue(await page.locator("#count").evaluate("node => node.inert"))
                await self.expect(page.locator("#startButton")).to_be_disabled()
                self.assertFalse(await page.locator("#stopButton").evaluate("node => !!node.closest('[inert]')"))
                await page.evaluate("ui.settingsForm.requestSubmit()")
                self.assertFalse(await page.evaluate("submitInFlight"))
                self.assertNotIn(("POST", "/api/batches"), self.requests)
            finally:
                await self.release(gate)
            await page.wait_for_function("!ui.settingsForm.inert && !ui.count.inert")
            await page.locator(f"#{other}WorkbenchTab").click()
            self.assertEqual(await page.evaluate("singleWorkbenchState.mode"), other)
            self.assertIsNone((await (await page.request.get(self.origin + path)).json())["draft"])

    async def test_both_workbenches_autosave_without_a_review_button_or_dialog(self):
        for mode in ("single", "random"):
            await self.page.locator(f"#{mode}WorkbenchTab").click()
            await self.expect(self.page.locator("#reviewSingleDraft, #singleDraftDialog")).to_have_count(0)
            await self.expect(self.page.locator("#clearDraft")).to_be_enabled()

    async def test_explicit_clear_is_preserved_after_switch_and_reopen(self):
        page = self.page
        await page.locator("#singleWorkbenchTab").click()
        prompt = page.locator("#single_positive_prompt")
        await prompt.fill("clear me")
        await self.saved(page, "clear me")
        page.once("dialog", lambda confirm: confirm.accept())
        await page.locator("#clearDraft").click()
        await self.expect(prompt).to_have_value("")
        await page.locator("#randomWorkbenchTab").click()
        await page.locator("#singleWorkbenchTab").click()
        await page.reload()
        await page.wait_for_function("initialized")
        await self.expect(prompt).to_have_value("")
        result = await (await page.request.get(self.origin + self.path)).json()
        self.assertIsNone(result["draft"])
        self.assertEqual(result["candidates"], [])
