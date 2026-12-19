"""Exercise Krea card dependencies and draft persistence through Chromium."""
import importlib
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock

from anima_webui import krea_cast
from anima_webui.batch_requests import BatchRequest
from anima_webui.workflow import validate_settings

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

    async def test_wardrobe_crosses_krea_and_moss_with_live_projection_and_no_five_pool_effect(self):
        await self.switch_profile("moss_image")
        page = self.page
        wardrobe = page.locator("#kreaCastWardrobe")
        source = page.locator("#mossPromptSource")
        await source.select_option("krea_cards")
        await self.expect(wardrobe).to_have_value("partial")
        for axis, text in (("character", "Ari, red coat, blue trousers, black boots"), ("clothing", "white shoes")):
            await self.mode(axis, "fixed")
            await self.card(axis).locator("[data-fixed]").fill(text)
        await self.mode("motif", "off")

        async def prompt(mode):
            await self.expect(wardrobe).to_have_value(mode)
            settings = validate_settings(await page.evaluate("readSettings()"))
            self.assertEqual(settings["krea_cast"]["wardrobe_mode"], mode)
            self.assertNotIn("strip_character_clothing", settings["krea_cast"])
            body = krea_cast.resolve(settings, 1, krea_cast.prepare_sources(settings, None, None))["full_prompt"]
            self.assertIn("white shoes", body)
            self.assertEqual("black boots" in body, mode == "overlay")
            self.assertEqual("red coat" in body, mode != "replace")
            self.assertEqual("blue trousers" in body, mode != "replace")

        await prompt("partial")
        await source.select_option("anima_tags")
        await self.expect(wardrobe).to_be_hidden()
        self.assertNotIn("krea_cast", await page.evaluate("readSettings()"))
        await self.switch_profile("krea2")
        await prompt("partial")
        await wardrobe.select_option("replace")
        await prompt("replace")
        await self.switch_profile("moss_image")
        await source.select_option("krea_cards")
        await prompt("replace")
        await wardrobe.select_option("overlay")
        await self.mode("clothing", "off")
        await self.expect(wardrobe).to_be_disabled()
        await page.locator("#singleWorkbenchTab").click()
        await page.locator("#randomWorkbenchTab").click()
        await page.reload()
        await page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(wardrobe).to_be_disabled()
        await self.mode("clothing", "fixed")
        await prompt("overlay")

    @_fixture.empty_motif_fixture
    async def test_single_motif_cards_across_krea_and_moss(self):
        scene = "At dusk.\n\nThe garden glows."
        for title, text in [("Scene", "{{cast}}\n\n" + scene), ("Slot only", "{{cast}}")]:
            result = await self.context.request.post(self.origin + "/api/krea-motifs/items",
                                                     data={"title": title, "text": text, "weight": 3})
            self.assertTrue(result.ok, await result.text())

        page = self.page
        await page.locator("#singleWorkbenchTab").click()
        body = page.locator("#single_positive_prompt")
        nav = page.locator(".single-pool-navigation")
        motif = page.locator("#kreaMotifList article").filter(has_text="The garden glows.")
        empty = page.locator("#kreaMotifList article").filter(has_text="Slot only")
        prose = "Pale leaves.\n\nClouds gather."
        for profile in ("krea2", "moss_image"):
            await self.switch_profile(profile)
            await body.fill(prose)
            await body.press("Control+End")
            await page.locator("#singleFavoriteOpen").click()
            expected = {"character", "clothing", "motif"}
            if profile == "moss_image":
                expected.update(("pose", "background", "expression", "artist"))
            self.assertEqual(set(await nav.locator("button").evaluate_all(
                "buttons => buttons.map(button => button.dataset.poolSection)")), expected)
            await nav.locator('[data-pool-section="motif"]').click()
            await self.expect(empty.get_by_role("checkbox")).to_be_disabled()
            await self.expect(empty).to_contain_text("没有可插入的正文")
            await self.expect(page.locator("#kreaMotifSelectMatches")).to_be_hidden()
            await motif.locator("label").click()
            await self.expect(body).to_have_value(prose + "\n" + scene)
            await self.expect(motif.get_by_role("checkbox")).to_be_checked()
            await motif.get_by_role("button", name="编辑").click()
            await self.expect(page.locator("#kreaMotifWeight")).to_be_hidden()
            await page.locator("#kreaMotifEditor [data-motif-close]").first.click()
            await page.mouse.click(page.viewport_size["width"] - 4, 480)
            await self.expect(page.locator("#kreaMotifsDialog")).to_be_hidden()
            await page.locator("#singleFavoriteOpen").click()
            await self.expect(motif.get_by_role("checkbox")).to_be_checked()
            if profile == "krea2":
                await motif.get_by_role("checkbox").uncheck()
                await self.expect(body).to_have_value(prose)
            else:
                page.once("dialog", lambda dialog: dialog.accept())
                async with page.expect_response(lambda r: "/api/krea-motifs/items/" in r.url and
                                                r.request.method == "DELETE"):
                    await motif.get_by_role("button", name="删除", exact=True).click()
                await self.expect(motif).to_have_count(0)
                await self.expect(body).to_have_value(prose + "\n" + scene)
            await page.keyboard.press("Escape")
            await self.expect(page.locator("#kreaMotifsDialog")).to_be_hidden()
        await self.expect(page.locator("#kreaPoolDrawer, #openKreaPromptPool")).to_have_count(0)
        self.assertFalse(any(path.startswith("/api/prompt-pools") for _, path in self.requests))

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
        wardrobe = self.page.locator("#kreaCastWardrobe")
        await self.expect(wardrobe).to_have_value("partial")
        await wardrobe.select_option("overlay")
        await self.mode("character", "off")
        await self.expect(wardrobe).to_be_disabled()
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
        await self.page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(motif).to_have_value(body)
        await self.mode("character", "fixed")
        await self.expect(people).to_have_value("Mara, silver hair\nOwen, wavy blond hair")
        await self.expect(motif).to_have_value("")
        await motif.fill("{{cast}} beside an open window.")
        await self.mode("character", "off")
        await self.expect(motif).to_have_value(body)
        await self.mode("character", "fixed")
        await self.expect(motif).to_have_value("{{cast}} beside an open window.")
        await self.expect(clothes).to_have_value("blue coat\nred jacket")
        await self.expect(wardrobe).to_have_value("overlay")
        await self.mode("motif", "off")
        await self.mode("clothing", "off")
        await self.expect(wardrobe).to_be_disabled()
        await self.expect(start).to_be_enabled()

    async def test_local_wardrobe_reaches_encoder_and_history_without_original_boots(self):
        inventory = await self.comfy.resource_inventory()
        inventory["models"].append("krea2_turbo_int8_convrot.safetensors")
        self.comfy.resource_inventory = AsyncMock(return_value=inventory)
        await self.resource_fixture([])
        await self.switch_profile("krea2")
        page = self.page
        await page.evaluate("""() => {
          const settings = readSettings();
          for (const stage of Object.values(settings.upscalers)) stage.enabled = false;
          applySettings({...settings, count:1, base_mode:"normal", sampler_name:"euler",
            scheduler:"karras", loras:[], lora_managed_triggers:[]});
        }""")
        for axis, text in (("character", "Ari, red coat, blue trousers, black boots"), ("clothing", "white shoes")):
            await self.mode(axis, "fixed")
            await self.card(axis).locator("[data-fixed]").fill(text)
        await self.mode("motif", "off")
        async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/batches")) as result:
            await page.locator("#startButton").click()
        self.expected_batch_requests = 1
        response = await result.value
        self.assertEqual(response.status, 201, await response.text())
        self.expected_fake_submissions = 1
        state = await self.app[_fixture.MANAGER_KEY].wait()
        self.assertEqual(state["status"], "completed", state)
        body = self.comfy.submissions[0]["prompt"]["1010:995"]["inputs"]["text"]
        self.assertIn("red coat", body)
        self.assertIn("blue trousers", body)
        self.assertIn("white shoes", body)
        self.assertNotIn("black boots", body)
        history = await (await self.context.request.get(self.origin + "/api/history")).json()
        item = history["items"][0]
        self.assertEqual(item["positive_prompt"], body)
        recipe = item["resolved_selection"]["krea_cast"][0]
        self.assertEqual(recipe["final_prompt"], body)
        self.assertEqual(recipe["wardrobe_mode"], "partial")
        self.assertEqual(recipe["actors"][0]["wardrobe"]["discarded"], ["black boots"])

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
            self.assertNotIn("krea_prompt_pool", posts[-1])

    async def test_inventory_refresh_preserves_prose_through_real_card_submission(self):
        await self.resource_fixture([])
        await self.switch_profile("krea2")
        people = "Mira Chen reads a book. She turns a page.\n阿宁站在窗边"
        wardrobe = "a blue and white jacket"
        for axis, value in (("character", people), ("clothing", wardrobe)):
            await self.mode(axis, "fixed")
            await self.card(axis).locator("[data-fixed]").fill(value)
        await self.mode("motif", "fixed")
        await self.page.locator("details.advanced-section:has(#extra_prompt) > summary").click()
        extra = self.page.locator("#extra_prompt")
        prose = 'A sign reads "One, two".\n\nOn the table,  two paper birds.'
        await extra.fill(prose)
        async with self.page.expect_response(lambda r: "/api/loras?" in r.url and "refresh=1" in r.url):
            await self.page.evaluate("() => loadLoraInventory({ refresh: true })")
        await self.expect(extra).to_have_value(prose)
        posts = []

        async def capture(route):
            posts.append(route.request.post_data_json)
            await route.fulfill(status=400, json={"error": "test submission captured"})

        await self.page.route("**/api/batches", capture)
        for direction, horizontal in (("Do not stand side by side.", False), ("The subjects stand side by side.", True)):
            motif = "{{character}}\n{{outfit:upper}}\n" + direction + " A sign lists {{name}}."
            await self.card("motif").locator("[data-fixed]").fill(motif)
            async with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/batches")):
                await self.page.locator("#startButton").click()
            await self.expect(self.page.locator("#startButton")).to_be_enabled()
            payload = posts[-1]
            self.assertEqual(payload["extra_prompt"], prose)
            self.assertEqual(payload["krea_cast"]["motif_composition_fixed"], motif)
            self.assertEqual(payload["krea_cast"]["motif_fixed"], "")
            body = dict(payload)
            request = BatchRequest.take(body, "generation")
            self.assertEqual(request.request_id, payload["request_id"])
            settings = validate_settings({k: v for k, v in body.items() if k not in {"seeds", "resource_replacements"}})
            sources = krea_cast.prepare_sources(settings, None, None)
            compiled = krea_cast.resolve(settings, 1, sources)["full_prompt"]
            self.assertTrue(compiled.endswith(prose))
            self.assertIn("A sign lists Mira Chen and 阿宁.", compiled)
            self.assertEqual(compiled.count(wardrobe), 2)
            self.assertEqual("The person on the left" in compiled, horizontal)

    async def test_deleted_trigger_stays_cleared_after_a_missing_lora_returns(self):
        await self.resource_fixture([])
        page = self.page
        await self.switch_profile("krea2")
        await page.locator("details.advanced-section:has(#extra_prompt) > summary").click()
        extra = page.locator("#extra_prompt")
        await extra.fill("A short note.")
        item = {"filename": "ink-code.safetensors", "model_profile": "krea2",
                "classification_status": "recognized", "trigger_words": ["Ink_Code"], "default_strength": 0.8}
        result = await page.evaluate("item => addManagedLoras([item])", item)
        self.assertEqual(len(result["added"]), 1)
        await self.expect(extra).to_have_value("A short note.\nInk_Code")
        await extra.fill("A short note.")
        await extra.press("Tab")
        items = []

        async def inventory(route):
            await route.fulfill(json={"items": items, "count": len(items)})

        await page.route("**/api/loras?*", inventory)
        for values in ([], [item]):
            items[:] = values
            await page.evaluate("() => loadLoraInventory({refresh:true})")
            await self.expect(extra).to_have_value("A short note.")
            self.assertEqual(await page.evaluate("readSettings().lora_managed_triggers"), [])
            self.assertEqual(len(await page.evaluate("readSettings().loras")), 1)
        await extra.fill("A short note.\nInk_Code")
        await page.evaluate("filename => removeManagedLoras([filename])", item["filename"])
        await self.expect(extra).to_have_value("A short note.\nInk_Code")
        self.assertEqual(await page.evaluate("readSettings().loras"), [])

    async def test_random_trigger_changes_keep_the_source_of_a_rule_preview(self):
        await self.resource_fixture([])
        for source, target in (("acorn", "oak"), ("oak", "forest")):
            response = await self.context.request.post(self.origin + "/api/prompt-rules", data={
                "from": source, "to": target, "scopes": ["positive"],
            })
            self.assertEqual(response.status, 201, await response.text())
        await self.page.locator("details.advanced-section:has(#extra_prompt) > summary").click()
        extra = self.page.locator("#extra_prompt")
        await extra.fill("acorn")
        await extra.press("Tab")
        await self.expect(extra).to_have_value("oak")
        item = {"filename": "paper-style.safetensors", "model_profile": "anima", "classification_status": "recognized",
                "trigger_words": ["Paper_Style"], "default_strength": 0.8}
        posts = []

        async def capture(route):
            posts.append(route.request.post_data_json)
            await route.fulfill(status=400, json={"error": "test submission captured"})

        await self.page.route("**/api/batches", capture)
        for add, source, shown in ((True, "acorn, Paper_Style", "oak, Paper_Style"), (False, "acorn", "oak")):
            async with self.page.expect_response(lambda r: r.url.endswith("/api/prompts/normalize")):
                if add:
                    result = await self.page.evaluate("item => addManagedLoras([item])", item)
                    self.assertEqual(len(result["added"]), 1)
                else:
                    await self.page.evaluate("name => removeManagedLoras([name])", item["filename"])
            await self.expect(extra).to_have_value(shown)
            async with self.page.expect_response(lambda r: r.url.endswith("/api/batches")):
                await self.page.locator("#startButton").click()
            await self.expect(self.page.locator("#startButton")).to_be_enabled()
            self.assertEqual(posts[-1]["extra_prompt"], source)
            normalized = await self.context.request.post(self.origin + "/api/prompts/normalize", data={
                "fields": {"extra_prompt": posts[-1]["extra_prompt"]}, "managedTriggers": posts[-1]["lora_managed_triggers"],
                "model_profile": "anima", "workbench": "random",
            })
            self.assertEqual((await normalized.json())["fields"]["extra_prompt"], shown)
