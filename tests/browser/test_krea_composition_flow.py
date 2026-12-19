"""Exercise dual-body editing, live compatibility and generated history in Chrome."""
import importlib
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from anima_webui.model_profiles import get_model_profile
from anima_webui.server import HISTORY_KEY, MANAGER_KEY
from generation_client import approved_fixture_models

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")
from test_single_backend import png  # noqa: E402


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chrome")
class CompositionFlowTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = fixture.WorkbenchRaceTests.switch_profile

    async def asyncSetUp(self):
        async def inventory(peer):
            data = await fixture.FakeComfy.resource_inventory(peer)
            rows = []
            for profile in ("anima", "krea2", "moss_image"):
                model = get_model_profile(profile)
                for kind, field, role in (("models", "model_name", "model"), ("clips", "clip_name", "clip"),
                                          ("vaes", "vae_name", "vae")):
                    name = model[field]
                    values = data.setdefault(kind, [])
                    if name not in values:
                        values.append(name)
                    roles = [profile + "." + role]
                    if profile == "moss_image" and role == "model":
                        roles.append("moss_image.sft")
                    existing = next((row for row in rows if row["kind"] == kind and row["name"] == name), None)
                    if existing:
                        existing["roles"].extend(roles)
                        continue
                    rows.append({"kind": kind, "name": name, "roles": roles, "status": "recognized",
                                 "source": "header", "fingerprint": "v1:" + name})
            data.update(resource_inspection={"items": rows}, clip_types=["stable_diffusion", "krea2", "moss_image"])
            data["samplers"].append("er_sde")
            return data

        self.enterContext(patch.object(fixture.BrowserComfy, "resource_inventory", inventory))
        await fixture.WorkbenchRaceTests.asyncSetUp(self)
        models = (await inventory(self.comfy))["resource_inspection"]["items"]
        await approved_fixture_models(self.app, fingerprints={
            row["name"]: row["fingerprint"] for row in models if row["kind"] == "models"
        })

        async def image_bytes(entry, *, max_bytes=None):
            return png(32, 32), "image/png"

        self.comfy.image_bytes = image_bytes

    async def fixed(self, axis, value):
        card = self.page.locator("#kreaCastAxis-" + axis)
        await card.locator('[data-mode="fixed"]').click()
        await card.locator("[data-fixed]").fill(value)

    @fixture.empty_motif_fixture
    async def test_edit_filter_submit_and_inspect_both_models(self):
        await self.switch_profile("krea2")
        page = self.page
        title = "Courtyard studies"
        standalone = "Sunlight crosses an empty courtyard."
        composition = "At the courtyard in {{aspect}}.\n{{character}}\n{{outfit:upper}}\n{{outfit:shoes}}"
        await page.locator("#kreaCastCreateMotif").click()
        await page.locator("#kreaMotifTitle").fill(title)
        await page.locator("#kreaMotifText").fill("A garden study.")
        await page.get_by_role("tab", name="组合正文").click()
        await page.locator("#kreaMotifComposition").fill("A garden. {{cast}}")
        await page.locator("#kreaMotifSave").click()
        await self.expect(page.locator("#kreaMotifEditor")).to_be_hidden()
        await page.locator("#openKreaMotifs").click()
        await page.locator("#kreaMotifList article").filter(has_text=title).get_by_role("button", name="编辑").click()
        await page.get_by_role("tab", name="原始正文").click()
        await page.locator("#kreaMotifText").fill(standalone)
        await page.get_by_role("tab", name="组合正文").click()
        await page.locator("#kreaMotifComposition").fill(composition)
        await page.locator("#motifConditions summary").click()
        await page.locator("#motifPeopleMin").fill("2")
        await page.locator("#motifPeopleMax").fill("2")
        await page.locator('[name="motifAspect"][value="horizontal"]').check()
        for zone in ("upper", "shoes"):
            await page.locator(f'[name="motifZone"][value="{zone}"]').check()
        await page.locator("#kreaMotifSave").click()
        await self.expect(page.locator("#kreaMotifEditor")).to_be_hidden()
        await page.locator("#kreaMotifsDialog").get_by_role("button", name="完成", exact=True).click()

        for profile in ("krea2", "moss_image"):
            if profile == "moss_image":
                await self.switch_profile(profile)
                await page.locator("#mossPromptSource").select_option("krea_cards")
            await self.fixed("character", "Mira, silver hair\nOwen, green eyes")
            await self.fixed("clothing", "a blue coat\nblack boots")
            extra = page.locator("details.advanced-section:has(#extra_prompt)")
            if not await extra.evaluate("element => element.open"):
                await extra.locator(":scope > summary").click()
            authored = "Handwritten note: Blue_Coat."
            await page.locator("#extra_prompt").fill(authored)
            await page.locator("#count").fill("1")
            sampling = page.locator("details.advanced-section:has(#width)")
            if not await sampling.evaluate("element => element.open"):
                await sampling.locator(":scope > summary").click()
            await page.locator("#width").fill("640")
            await page.locator("#height").fill("800")
            await page.locator("#height").press("Tab")
            issue = page.locator("#kreaCastIssue-motif")
            await self.expect(issue).to_contain_text("画幅")
            await self.expect(page.locator("#startButton")).to_be_disabled()
            await page.locator("#width").fill("1024")
            await page.locator("#height").fill("768")
            await page.locator("#height").press("Tab")
            await self.fixed("clothing", "a blue coat\nnavy vest")
            await self.expect(issue).to_contain_text("服装部位")
            await self.fixed("clothing", "a blue coat\nblack boots")
            await self.expect(page.locator("#kreaCastAxis-motif .mode-note")).to_contain_text("1 篇可用")
            await self.expect(page.locator("#startButton")).to_be_enabled()
            async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/batches")) as result:
                await page.locator("#startButton").click()
            response = await result.value
            self.assertEqual(response.status, 201, await response.text())
            status = await self.app[MANAGER_KEY].wait()
            self.assertEqual(status["status"], "completed", status)
            self.expected_fake_submissions = getattr(self, "expected_fake_submissions", 0) + 1
            record = (await self.app[HISTORY_KEY].list_images())["items"][0]
            graph = self.comfy.submissions[-1]["prompt"]
            encoder = "moss:primary:positive" if profile == "moss_image" else "1010:995"
            prompt = graph[encoder]["inputs"]["text"]
            self.assertEqual(prompt, record["positive_prompt"])
            cast = record["resolved_selection"]["krea_cast"][0]
            self.assertEqual(cast["motif"]["text"], standalone)
            self.assertEqual(cast["motif"]["effective_text"], composition)
            self.assertEqual(cast["final_prompt"], prompt)
            self.assertTrue(prompt.endswith("\n" + authored))
            self.assertEqual(cast["trigger_sources"][0]["source"], "manual")
            for actor, name, appearance in zip(cast["actors"], ("Mira", "Owen"), ("silver hair", "green eyes")):
                character = actor["character"]
                self.assertEqual(character["name"], name)
                self.assertIn(appearance, character["appearance"])
                self.assertEqual(character["confirmed_triggers"], [])
                self.assertEqual(character["signature_accessories"], [])
            self.assertIn("horizontal 4:3", prompt)
            self.assertNotIn(standalone, prompt)
            await page.locator(f'#gallery [data-record-id="{record["id"]}"] .image-card-open').click()
            await self.expect(page.locator("#detailPositive")).to_have_value(prompt)
            detail = page.locator("#detailSelection")
            await self.expect(detail).to_contain_text("组合正文 · v2")
            await self.expect(detail).to_contain_text("手写附加词")
            await self.expect(detail).to_contain_text(authored)
            await detail.locator(".cast-history-body summary").click()
            await self.expect(detail.locator(".cast-history-body p")).to_have_text(composition)
            for index, values in enumerate((("Mira", "a blue coat"), ("Owen", "black boots")), 1):
                row = detail.locator("span").filter(has=page.get_by_text(f"第 {index} 位", exact=True))
                for value in values:
                    await self.expect(row).to_contain_text(value)
            if profile == "krea2":
                await page.keyboard.press("Escape")
