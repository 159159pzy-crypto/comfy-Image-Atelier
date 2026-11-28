"""Exercise Krea card dependencies and draft persistence through Chromium."""
import importlib
import os
from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chromium integration")
class KreaPoolCardTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile
    resource_fixture = _fixture.WorkbenchRaceTests.resource_fixture

    def card(self, axis):
        return self.page.locator("#kreaCastAxis-" + axis)

    async def mode(self, axis, value):
        await self.card(axis).locator(f'[data-mode="{value}"]').click()

    @_fixture.empty_motif_fixture
    async def test_card_dependencies_and_saved_text(self):
        await self.resource_fixture([])
        await self.switch_profile("krea2")
        start = self.page.locator("#startButton")
        await self.expect(start).to_be_disabled()
        await self.expect(self.page.locator("#kreaCastCreateMotif")).to_be_visible()
        await self.expect(self.page.locator("#kreaCastImportMotif")).to_be_visible()
        await self.mode("character", "fixed")
        people = self.card("character").locator("[data-fixed]")
        await people.fill("Mara, silver hair\nOwen, wavy blond hair")
        await self.mode("motif", "off")
        await self.mode("clothing", "fixed")
        clothes = self.card("clothing").locator("[data-fixed]")
        await clothes.fill("blue coat\nred jacket\ngreen sweater")
        await self.expect(start).to_be_disabled()
        await clothes.fill("blue coat\nred jacket")
        await self.expect(start).to_be_enabled()
        strip = self.page.locator("#kreaCastStripClothing")
        await self.expect(strip).to_be_checked()
        await strip.uncheck()
        await self.mode("character", "off")
        await self.expect(start).to_be_disabled()
        await self.mode("motif", "fixed")
        motif = self.card("motif").locator("[data-fixed]")
        await motif.fill("{{cast}}")
        await self.expect(start).to_be_disabled()
        body = "Morning light.\n\n{{cast}} A quiet city square."
        await motif.fill(body)
        await self.expect(start).to_be_enabled()
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.locator("#randomWorkbenchTab").click()
        await self.page.reload()
        await self.expect(motif).to_have_value(body)
        await self.mode("character", "fixed")
        await self.expect(people).to_have_value("Mara, silver hair\nOwen, wavy blond hair")
        await self.expect(clothes).to_have_value("blue coat\nred jacket")
        await self.expect(strip).not_to_be_checked()
        await self.mode("motif", "off")
        await self.mode("clothing", "off")
        await self.expect(start).to_be_enabled()

    async def test_one_batch_request_for_each_fixed_cast_size(self):
        await self.resource_fixture([])
        await self.switch_profile("krea2")
        await self.mode("character", "fixed")
        await self.mode("clothing", "fixed")
        await self.card("clothing").locator("[data-fixed]").fill("blue jacket")
        await self.mode("motif", "off")
        posts = []

        async def capture(route):
            posts.append(route.request.post_data_json)
            await route.fulfill(status=400, json={"error": "test submission captured"})

        await self.page.route("**/api/batches", capture)
        for index, count in enumerate((1, 2, 3, 6), 1):
            names = "\n".join(f"Painter {n}" for n in range(1, count + 1))
            await self.card("character").locator("[data-fixed]").fill(names)
            async with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/batches")):
                await self.page.locator("#startButton").click()
            await self.expect(self.page.locator("#startButton")).to_be_enabled()
            self.assertEqual(len(posts), index)
            settings = posts[-1]["krea_cast"]
            self.assertEqual(settings["version"], 2)
            self.assertEqual(settings["character_fixed"], names)
            self.assertEqual(settings["clothing_fixed"], "blue jacket")
            self.assertEqual(settings["motif_mode"], "off")
            self.assertFalse(posts[-1]["krea_prompt_pool"]["enabled"])
