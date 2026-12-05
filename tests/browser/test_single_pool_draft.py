"""Exercise text ownership across editor fields, drafts and actual Chromium reloads."""
import importlib
import os
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class SinglePoolDraftTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown

    async def test_selected_range_cross_field_removal_and_reload(self):
        page = self.page
        await page.locator("#singleWorkbenchTab").click()
        body = page.locator("#single_positive_prompt")
        prefix = page.locator("#single_prefix")
        opening = page.get_by_role("button", name="提示词池", exact=True)
        await body.fill("standing / end")
        await body.evaluate("el => el.setSelectionRange(0, 8)")
        await opening.click()
        await page.locator('[data-pool-section="pose"]').click()
        row = page.locator('#poolGrid [data-item-id="pose:stand"]')
        await row.locator("input").check()
        await self.expect(body).to_have_value("standing, standing / end")
        await self.expect(row).to_have_class(re.compile(r"\bselected\b"))
        await page.keyboard.press("Escape")

        # Verify range shifts using normal textarea editing before the inserted duplicate.
        await body.focus()
        await body.press("Home")
        await page.keyboard.insert_text("ink ")
        await self.expect(body).to_have_value("ink standing, standing / end")
        await prefix.fill("keep prefix")
        await opening.click()
        await self.expect(row.locator("input")).to_be_checked()
        await page.locator("#selectedOnly").check()
        await self.expect(page.locator("#poolGrid article")).to_have_count(1)
        await page.keyboard.press("Escape")
        # Switching workbenches flushes the draft through its normal persistence path.
        await page.locator("#randomWorkbenchTab").click()
        await page.locator("#singleWorkbenchTab").click()
        await page.reload()
        await self.expect(body).to_have_value("ink standing, standing / end")
        await prefix.focus()
        await opening.click()
        await page.locator('[data-pool-section="pose"]').click()
        await self.expect(row.locator("input")).to_be_checked()
        await row.locator("input").uncheck()
        await self.expect(body).to_have_value("ink standing / end")
        await self.expect(prefix).to_have_value("keep prefix")
        await page.keyboard.press("Escape")
        await self.expect(opening).to_be_focused()

    async def test_edited_text_and_mobile_close(self):
        page = self.page
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.locator("#singleWorkbenchTab").click()
        body = page.locator("#single_positive_prompt")
        opening = page.locator("#singleFavoriteOpen")
        await body.fill("word")
        await opening.click()
        await page.locator('[data-pool-section="pose"]').click()
        checkbox = page.locator('#poolGrid [data-item-id="pose:stand"] input')
        await checkbox.check()
        await self.expect(page.locator("#kreaPoolDrawer")).to_have_count(0)
        await self.expect(page.locator("#closePool")).to_be_in_viewport()
        self.assertLessEqual(await page.evaluate("document.documentElement.scrollWidth"), 390)
        await page.locator("#closePool").click()
        await self.expect(body).to_have_value("word, standing")
        await body.focus()
        await body.press("End")
        await body.press("Backspace")
        await page.keyboard.insert_text("g")
        await opening.click()
        await self.expect(checkbox).not_to_be_checked()
        await self.expect(body).to_have_value("word, standing")
        await page.locator("#closePool").click()
        await self.expect(opening).to_be_focused()
