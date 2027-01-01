"""Common sizes in the sampler, with real profile drafts and isolated shared storage."""
import importlib
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class CommonDimensionsBrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    hold = _fixture.WorkbenchRaceTests.hold
    entered = _fixture.WorkbenchRaceTests.entered
    release = _fixture.WorkbenchRaceTests.release
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile

    async def open_sampler(self):
        sampler = self.page.locator("details.advanced-section:has(#width)")
        if await sampler.get_attribute("open") is None:
            await sampler.locator(":scope > summary").click()
        await self.expect(self.page.locator("#commonDimensionsToggle")).to_be_visible()

    async def assert_position(self):
        panel = self.page.locator("#commonDimensionsPopover")
        await self.expect(panel).to_have_attribute("data-motion-state", "open")
        self.assertTrue(await panel.evaluate("""node => {
            const box = node.getBoundingClientRect();
            return box.left >= 7 && box.top >= 7 && box.right <= innerWidth - 7
                && box.bottom <= innerHeight - 7 && box.width <= 301
                && node.clientWidth === node.scrollWidth;
        }"""))

    async def test_read_failure_retry_and_interrupted_animation(self):
        page = self.page
        await page.emulate_media(reduced_motion="no-preference", color_scheme="light")
        await self.open_sampler()
        toggle = page.locator("#commonDimensionsToggle")
        self.assertEqual(await toggle.evaluate("el => el.offsetHeight"),
                         await page.locator("#base_mode").evaluate("el => el.offsetHeight"))
        panel = page.locator("#commonDimensionsPopover")
        gate = self.hold("GET", "/api/common-dimensions", error=True)
        await toggle.click()
        await self.entered(gate)
        await self.assert_position()
        before = await panel.bounding_box()
        await self.release(gate)
        await page.get_by_role("button", name="重新读取常用尺寸").click()
        await self.expect(panel.locator("strong")).to_have_text(
            ["1:1", "4:3", "3:2", "16:9", "21:9", "3:4", "2:3", "9:16"])
        await self.assert_position()
        after = await panel.bounding_box()
        for key in ("height", "x", "y"):
            self.assertAlmostEqual(before[key], after[key], delta=2)
        self.assertLessEqual(after["height"], 335)
        await toggle.dispatch_event("click", {"detail": 1})
        await toggle.dispatch_event("click", {"detail": 1})
        await self.assert_position()
        await self.expect(page.locator("#commonDimensionsClose")).to_be_focused()
        await page.keyboard.press("Escape")
        await self.expect(panel).to_be_hidden()
        await self.expect(toggle).to_be_focused()
        await toggle.click()
        await panel.get_by_role("button", name="应用 1:1 · 1024 × 1024").click()
        await self.expect(panel).to_be_hidden()
        for key in ("width", "height"):
            await self.expect(page.locator("#" + key)).to_have_value("1024")
        await toggle.click()
        await self.expect(panel.locator("[aria-current] strong")).to_have_text("1:1")
        await page.locator("#width").click()
        await self.expect(panel).to_be_hidden()
        await self.expect(page.locator("#width")).to_be_focused()

    async def test_builtin_labels_and_applied_pixels_follow_the_model(self):
        page = self.page
        for profile, short_side in (("anima", 648), ("moss_image", 656), ("krea2", 648)):
            if profile != "anima":
                await self.switch_profile(profile)
            await self.open_sampler()
            for label, width, height in (("21:9", 1264, 544), ("16:9", 1152, short_side),
                                         ("9:16", short_side, 1152)):
                await page.locator("#commonDimensionsToggle").click()
                await page.get_by_role("button", name=f"应用 {label} · {width} × {height}", exact=True).click()
                for key, value in (("width", width), ("height", height)):
                    field = page.locator("#" + key)
                    await self.expect(field).to_have_value(str(value))
                    self.assertTrue(await field.evaluate("el => el.validity.valid"))

    async def test_touch_editing_and_cross_profile_compatibility(self):
        context = await self.browser.new_context(viewport={"width": 390, "height": 694}, has_touch=True,
                                                 reduced_motion="reduce", color_scheme="dark")
        self.addAsyncCleanup(context.close)
        await context.route("**/*", lambda route: route.continue_()
                            if route.request.url.startswith(self.origin + "/") else route.abort())
        self.page = page = await context.new_page()
        page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        await page.goto(self.origin)
        await page.wait_for_function("initialized && stylePresetProfile === 'anima'")
        await self.open_sampler()
        toggle = page.locator("#commonDimensionsToggle")
        panel = page.locator("#commonDimensionsPopover")
        await page.locator("#width").fill("840")
        await page.locator("#height").fill("1288")
        await toggle.tap()
        await self.assert_position()
        name = panel.get_by_label("自定义尺寸名称")
        await self.expect(name).to_be_editable()
        await name.fill("自定义长名称" * 9)
        await name.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
        self.assertNotIn(("POST", "/api/common-dimensions"), self.requests)
        await name.press("Enter")
        await panel.get_by_role("button", name="重命名 自定义").tap()
        await self.assert_position()
        edit = panel.get_by_label("新尺寸名称")
        await edit.fill("测试画幅")
        await edit.press("Enter")
        await self.expect(panel.get_by_role("button", name="重命名 测试画幅")).to_be_visible()
        await page.keyboard.press("Escape")
        await self.switch_profile("krea2")
        await self.open_sampler()
        await toggle.tap()
        apply = panel.get_by_role("button", name="应用 测试画幅")
        await apply.tap()
        await self.expect(panel).to_be_hidden()
        await self.expect(page.locator("#width")).to_have_value("840")
        await self.expect(page.locator("#height")).to_have_value("1288")
        await self.switch_profile("moss_image")
        await self.open_sampler()
        before = [await page.locator(k).input_value() for k in ("#width", "#height")]
        await toggle.tap()
        await apply.tap()
        await self.expect(panel.get_by_role("status")).to_contain_text("16 的倍数")
        await self.assert_position()
        self.assertTrue(await apply.evaluate("""el => {
            const row = el.getBoundingClientRect(), list = el.closest("#commonDimensionsList").getBoundingClientRect();
            return row.top >= list.top - 1 && row.bottom <= list.bottom + 1;
        }"""))
        self.assertEqual(before, [await page.locator(k).input_value() for k in ("#width", "#height")])
        remove = panel.get_by_role("button", name="删除 测试画幅", exact=True)
        await remove.tap()
        await page.keyboard.press("Escape")
        await self.expect(apply).to_be_focused()
        await remove.tap()
        await panel.get_by_role("button", name="确认删除 测试画幅").tap()
        await self.expect(apply).to_have_count(0)
        await self.expect(panel.locator(".common-dimensions-apply").last).to_be_focused()
        await self.assert_position()
        saved = await (await page.request.get(self.origin + "/api/common-dimensions")).json()
        self.assertEqual(saved["custom"], [])
