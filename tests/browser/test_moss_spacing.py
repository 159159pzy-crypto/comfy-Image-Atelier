"""MOSS model controls use the width of their card in either workbench."""
import importlib
import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chromium integration")
class MossModelSpacingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = fixture.WorkbenchRaceTests.switch_profile

    async def test_model_controls_reflow_with_the_card(self):
        page = self.page
        artifacts = fixture.APP_DIR / "output" / "moss-fixes"
        artifacts.mkdir(exist_ok=True, parents=True)
        group = page.locator("#mossModelControls")
        switch = page.locator("#mossSpectrum")
        await self.switch_profile("moss_image")
        measurements = []
        for mode in ("random", "single"):
            await page.locator(f"#{mode}WorkbenchTab").click()
            await self.expect(group).to_be_visible()
            for width in (390, 1440, 1920):
                with self.subTest(mode=mode, width=width):
                    await page.set_viewport_size({"width": width, "height": 960})
                    await switch.check()
                    await self.expect(switch).to_be_checked()
                    await switch.uncheck()
                    rects = await group.evaluate("""el => {
                        const hint = document.querySelector('#modelProfileHint');
                        const previous = hint.getBoundingClientRect().height ? hint : document.querySelector('#model_profile');
                        const variant = document.querySelector('#mossVariant').getBoundingClientRect();
                        const toggle = el.querySelector('.switch-row').getBoundingClientRect();
                        const control = el.querySelector('input').getBoundingClientRect();
                        const caption = document.createRange();
                        caption.selectNodeContents(el.querySelector('.switch-row > span'));
                        const bounds = el.getBoundingClientRect();
                        const next = el.nextElementSibling.getBoundingClientRect();
                        const stacked = toggle.top >= variant.bottom;
                        return {
                            groupWidth: bounds.width, stacked, lines: caption.getClientRects().length,
                            above: bounds.top - previous.getBoundingClientRect().bottom,
                            below: next.top - bounds.bottom,
                            between: stacked ? toggle.top - variant.bottom : toggle.left - variant.right,
                            bottomOffset: toggle.bottom - variant.bottom,
                            labelToSwitch: control.left - caption.getBoundingClientRect().right,
                            withinViewport: bounds.left >= 0 && bounds.right <= innerWidth,
                            switchContained: control.right <= bounds.right && control.left >= bounds.left,
                        };
                    }""")
                    measurements.append({"workbench": mode, "viewport": width, **rects})
                    self.assertEqual(rects["lines"], 1)
                    for gap in ("above", "below", "between"):
                        self.assertGreaterEqual(rects[gap], 11.9, (gap, rects))
                    if not rects["stacked"]:
                        self.assertAlmostEqual(rects["bottomOffset"], 0, delta=1)
                    self.assertGreaterEqual(rects["labelToSwitch"], 11.9)
                    self.assertTrue(rects["withinViewport"] and rects["switchContained"])
                    if width in (390, 1920):
                        await page.locator(".model-repair-section").screenshot(
                            path=artifacts / f"model-controls-{mode}-{width}.png")
        self.assertTrue(all(m["stacked"] for m in measurements if m["viewport"] == 390))
        self.assertTrue(any(not m["stacked"] for m in measurements))
        for profile in ("anima", "krea2"):
            await self.switch_profile(profile)
            await self.expect(group).to_be_hidden()
            self.assertIsNone(await group.bounding_box())
        (artifacts / "model-controls-spacing.json").write_text(
            json.dumps(measurements, indent=2), encoding="utf-8")
