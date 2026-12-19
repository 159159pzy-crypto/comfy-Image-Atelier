"""Local workbench profiles use the same selections, even when some IDs are offline."""
import importlib
import os
import re
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class RandomDraftBrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile
    resource_fixture = _fixture.WorkbenchRaceTests.resource_fixture
    hold = _fixture.WorkbenchRaceTests.hold
    entered = _fixture.WorkbenchRaceTests.entered
    release = _fixture.WorkbenchRaceTests.release
    path = "/api/drafts/random"

    async def test_batch_count_alone_is_saved_before_switch_or_pagehide(self):
        page = self.page
        count = page.locator("#count")
        await count.fill("4")
        await page.evaluate("singleWorkbenchPersist(); singleWorkbenchState.randomDraft.transport.settled()")
        async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(self.path), timeout=4000):
            await count.fill("7")
            await count.press("Tab")
        await page.evaluate("singleWorkbenchState.randomDraft.transport.settled()")
        result = await (await page.request.get(self.origin + self.path)).json()
        self.assertEqual(result["draft"]["settings"]["profiles"]["anima"]["settings"]["count"], 7)
        other = await self.other()
        await self.expect(other.locator("#count")).to_have_value("7")
        await page.locator("#singleWorkbenchTab").click()
        self.assertEqual(await page.evaluate("readSettings().count"), 1)
        await page.locator("#randomWorkbenchTab").click()
        await self.expect(count).to_have_value("7")

    async def test_twenty_minus_five_and_inactive_text_survive_switches_without_leaking_model_fields(self):
        page = self.page
        ids = [f"temporarily_offline_{i}" for i in range(20)]
        phrase = "  first line\n  second line  "
        await page.evaluate("""([ids, phrase]) => {
            draft.modes.character = "off";
            draft.fixed.character = phrase;
            draft.counts.character = 2;
            Object.assign(draft.pools.character, {mode:"include", ids:[], excluded_ids:[]});
            setPoolItemsSelected(draft.pools.character, ids, true);
            renderDimensions();
        }""", [ids, phrase])
        await page.locator("details.advanced-section:has(#extra_prompt) > summary").click()
        await page.locator("#extra_prompt").fill("Only Anima")
        await page.locator("#count").fill("7")
        # Wait for the blur preview before switching. Drafts must keep the authored text.
        await self.expect(page.locator("#extra_prompt")).to_have_value("only anima")
        self.assertEqual(await page.evaluate("readSettings().extra_prompt"), "Only Anima")
        await self.switch_profile("moss_image")
        await self.expect(page.locator("#mossPromptSource")).to_have_value("anima_tags")
        self.assertEqual(await page.evaluate("draft.pools.character.ids"), ids)
        self.assertEqual(await page.evaluate("draft.fixed.character"), phrase)
        self.assertEqual(await page.evaluate("draft.counts.character"), 2)
        self.assertEqual(await page.evaluate("draft.modes.character"), "off")
        self.assertEqual(await page.evaluate("readSettings().fixed_character"), "")
        await self.expect(page.locator("#extra_prompt")).not_to_have_value(re.compile("only anima", re.I))
        self.assertNotEqual(await page.evaluate("readSettings().extra_prompt"), "Only Anima")
        await page.evaluate("ids => setPoolItemsSelected(draft.pools.character, ids, false)", ids[:5])
        await page.locator("#extra_prompt").fill("Only MOSS")
        await page.locator("#count").fill("3")
        await self.switch_profile("anima")
        self.assertEqual(await page.evaluate("draft.pools.character.ids"), ids[5:])
        self.assertEqual(await page.evaluate("draft.fixed.character"), phrase)
        await self.expect(page.locator("#extra_prompt")).to_have_value("only anima")
        self.assertEqual(await page.evaluate("readSettings().extra_prompt"), "Only Anima")
        await self.expect(page.locator("#count")).to_have_value("7")
        await self.resource_fixture([])
        submitted = []

        async def capture(route):
            submitted.append(route.request.post_data_json)
            await route.fulfill(status=400, json={"error": "captured in the browser"})

        await page.route("**/api/batches", capture)
        async with page.expect_response(lambda r: r.url.endswith("/api/batches") and r.request.method == "POST"):
            await page.locator("#startButton").click()
        self.assertEqual(len(submitted), 1)
        payload = submitted[0]
        self.assertEqual(payload["model_profile"], "anima")
        self.assertEqual(payload["extra_prompt"], "Only Anima")
        self.assertEqual(payload["count"], 7)
        self.assertFalse(payload["random_character"])
        self.assertEqual(payload["fixed_character"], "")
        self.assertEqual(payload["pools"]["character"]["ids"], ids[5:])
        self.assertNotIn("krea_cast", payload)
        await self.switch_profile("krea2")
        await page.locator('#kreaCastAxis-character [data-mode="fixed"]').click()
        await page.locator("#kreaCastAxis-character [data-fixed]").fill("Character in a blue coat")
        await self.switch_profile("moss_image")
        await self.expect(page.locator("#mossPromptSource")).to_have_value("krea_cards")
        await self.expect(page.locator("#kreaCastAxis-character [data-fixed]")).to_have_value("Character in a blue coat")
        await self.expect(page.locator("#extra_prompt")).to_have_value("Only MOSS")
        await self.expect(page.locator("#count")).to_have_value("3")
        await page.locator("#kreaCastAxis-character [data-fixed]").fill("Shared Krea and MOSS")
        await page.evaluate("async () => {singleWorkbenchPersist(); await singleWorkbenchState.randomDraft.transport.settled()}")
        await page.reload()
        await page.wait_for_function("initialized")
        await self.expect(page.locator("#mossPromptSource")).to_have_value("krea_cards")
        await self.expect(page.locator("#kreaCastAxis-character [data-fixed]")).to_have_value("Shared Krea and MOSS")
        await page.locator("#mossPromptSource").select_option("anima_tags")
        self.assertEqual(await page.evaluate("draft.pools.character.ids"), ids[5:])
        await self.expect(page.locator("#extra_prompt")).to_have_value("Only MOSS")
        await self.switch_profile("krea2")
        await self.expect(page.locator("#kreaCastAxis-character [data-fixed]")).to_have_value("Shared Krea and MOSS")
        self.assertEqual(await page.evaluate("readSettings().krea_cast.character_fixed"), "Shared Krea and MOSS")
        await self.expect(page.locator("#extra_prompt")).not_to_have_value("Only MOSS")

    async def other(self, script=None):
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
        return page

    async def extra(self, page):
        box = page.locator("#extra_prompt")
        if not await box.is_visible():
            await page.locator("details.advanced-section:has(#extra_prompt) > summary").click()
        return box

    async def read(self):
        response = await self.context.request.get(self.origin + self.path)
        self.assertTrue(response.ok, await response.text())
        return await response.json()

    async def test_cross_browser_concurrent_edits_and_choosing_an_earlier_revision(self):
        first = await self.extra(self.page)
        async with self.page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(self.path)):
            await first.fill("  Local text\n  preserved  ")
        other = await self.other()
        second = await self.extra(other)
        await self.expect(second).to_have_value("  Local text\n  preserved  ")
        async with other.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(self.path)):
            await second.fill("Second browser")
        await first.fill("First browser")
        await self.expect(self.page.locator("#draftStatus")).to_contain_text("已另存副本")
        await self.expect(first).to_have_value("First browser")
        conflict = await self.read()
        self.assertEqual(conflict["draft"]["settings"]["profiles"]["anima"]["settings"]["extra_prompt"], "Second browser")
        self.assertEqual(len(conflict["candidates"]), 1)
        await self.page.locator("#reviewSingleDraft").click()
        dialog = self.page.locator("#singleDraftDialog")
        await self.expect(dialog).to_contain_text("First browser")
        await self.expect(dialog).to_contain_text("Second browser")
        self.page.once("dialog", lambda confirm: confirm.accept())
        await dialog.get_by_role("button", name="恢复这份内容").click()
        await self.expect(dialog).to_be_hidden()
        after = await self.read()
        self.assertEqual(after["draft"]["settings"]["profiles"]["anima"]["settings"]["extra_prompt"], "First browser")
        self.assertEqual(after["candidates"][0]["reason"], "previous")
        await other.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertEqual((await self.read())["revision"], after["revision"])
        await other.reload()
        await other.wait_for_function("initialized")
        await self.expect(other.locator("#extra_prompt")).to_have_value("First browser")

    @_fixture.empty_motif_fixture
    async def test_changed_motif_in_another_window_refuses_the_stale_submission_and_keeps_unsaved_text(self):
        inventory = await self.comfy.resource_inventory()
        inventory["models"].append("krea2_turbo_int8_convrot.safetensors")
        self.comfy.resource_inventory = AsyncMock(return_value=inventory)
        created = await self.context.request.post(self.origin + "/api/krea-motifs/items", data={
            "title": "Courtyard study", "text": "Morning in the courtyard."})
        self.assertEqual(created.status, 201, await created.text())
        motif = await created.json()
        await self.resource_fixture([])
        await self.switch_profile("krea2")
        page = self.page
        await page.evaluate("""() => {
          const settings = readSettings();
          for (const stage of Object.values(settings.upscalers)) stage.enabled = false;
          applySettings({...settings, count:1, base_mode:"normal", sampler_name:"euler",
            scheduler:"karras", loras:[], lora_managed_triggers:[]});
        }""")
        await page.locator('#kreaCastAxis-character [data-mode="off"]').click()
        await page.locator("#openKreaMotifs").click()
        await page.locator("#kreaMotifNone").click()
        await page.locator("#kreaMotifList article").filter(has_text=motif["title"]).locator("label").click()
        await page.locator("#kreaMotifsDialog").get_by_role("button", name="完成", exact=True).click()
        await page.locator("#count").fill("1")
        await page.evaluate("singleWorkbenchPersist()")
        await page.evaluate("singleWorkbenchState.randomDraft.transport.settled()")

        other = await self.other()
        if await other.evaluate("currentProfile()") != "krea2":
            await other.locator("#model_profile").select_option("krea2")
        await other.locator("#openKreaMotifs").click()
        await other.locator("#kreaMotifList article").filter(has_text=motif["title"]).get_by_role("button", name="编辑").click()
        await other.get_by_role("tab", name="原始正文").click()
        await other.locator("#kreaMotifText").fill("Evening in the courtyard.")
        await other.locator("#kreaMotifSave").click()
        await self.expect(other.locator("#kreaMotifEditor")).to_be_hidden()

        field = await self.extra(page)
        await page.route("**" + self.path, lambda route: route.fulfill(status=503, json={"error": "Autosave offline"}))
        authored = "Unsaved window text.\nA folded note."
        await field.fill(authored)
        await self.expect(page.locator("#startButton")).to_be_enabled()
        async with page.expect_response(lambda r: r.url.endswith("/api/batches")) as result:
            await page.locator("#startButton").click()
        self.expected_batch_requests = 1
        response = await result.value
        self.assertEqual(response.status, 409, await response.text())
        self.assertIn("母题", (await response.json())["error"])
        submitted = response.request.post_data_json
        self.assertEqual(submitted["input_revision"]["motifs"], {motif["id"]: motif["entry_revision"]})
        self.assertEqual(submitted["extra_prompt"], authored)
        await self.expect(field).to_have_value(authored)
        self.assertEqual(await page.evaluate("draft.krea_cast.motif_pool.ids"), [motif["id"]])
        self.assertFalse(self.comfy.submissions)
        await page.locator("#openKreaMotifs").click()
        await self.expect(page.locator("#kreaMotifList")).to_contain_text("Evening in the courtyard.")
        await page.locator("#kreaMotifsDialog").get_by_role("button", name="完成", exact=True).click()
        async with page.expect_response(lambda r: r.url.endswith("/api/batches")) as result:
            await page.locator("#startButton").click()
        self.expected_batch_requests = 2
        response = await result.value
        self.assertEqual(response.status, 201, await response.text())
        self.expected_fake_submissions = 1
        self.assertEqual((await self.app[_fixture.MANAGER_KEY].wait())["status"], "completed")
        prompt = self.comfy.submissions[0]["prompt"]["1010:995"]["inputs"]["text"]
        self.assertEqual(prompt, "Evening in the courtyard.\n" + authored)
        latest = (await self.app[_fixture.MANAGER_KEY].history.list_images())["items"][0]
        self.assertEqual(latest["positive_prompt"], prompt)
        saved = (await self.read())["draft"]["settings"]["profiles"]["krea2"]["settings"]
        self.assertNotEqual(saved["extra_prompt"], authored)

    async def test_lost_response_composition_and_caret_never_turn_a_delayed_ack_into_an_edit(self):
        field = await self.extra(self.page)
        await field.dispatch_event("compositionstart")
        await field.fill("composing")
        await self.page.evaluate("singleWorkbenchPersist()")
        self.assertIsNone((await self.read())["draft"])
        gate = self.hold("POST", self.path, error=True)
        await field.dispatch_event("compositionend")
        await self.entered(gate)
        await field.fill("  之后的输入  ")
        await field.evaluate("field => field.setSelectionRange(2, 5)")
        await self.page.evaluate("singleWorkbenchPersist()")
        await self.release(gate)
        await self.page.evaluate("singleWorkbenchState.randomDraft.transport.settled()")
        await self.expect(field).to_have_value("  之后的输入  ")
        self.assertEqual(await field.evaluate("field => [field.selectionStart,field.selectionEnd]"), [2, 5])
        head = await self.read()
        self.assertEqual(head["draft"]["settings"]["profiles"]["anima"]["settings"]["extra_prompt"], "  之后的输入  ")
        self.assertEqual(head["revision"], 2)
        self.assertEqual(self.requests.count(("POST", self.path)), 2)

    async def test_late_local_slots_offer_recovery_and_reviewing_does_not_replace_current_choices(self):
        script = """(() => {
            const entry = (profile, ids, extra) => ({
              settings: {model_profile: profile, workbench:"random", pipeline_version:5, count:12,
                pools:{character:{mode:"include", ids, excluded_ids:[]}}, extra_prompt: extra},
              profileDrafts:{[profile]:{modes:{character:"off"}, fixed:{character:"  kept  "},
                counts:{character:2}, pools:{character:{mode:"include",ids,excluded_ids:[]}}}}
            });
            localStorage.setItem("anima-studio:workbenches:v1", JSON.stringify({version:1, profile:"moss_image",
              mode:"random", drafts:{single:{},random:{
                anima:entry("anima", [], "A"), moss_image:entry("moss_image", ["off-grid"], "M")
              }}}));
        })()"""
        imported = await self.other(script)
        await self.expect(imported.locator("#model_profile")).to_have_value("moss_image")
        self.assertEqual(await imported.evaluate("draft.pools.character.ids"), [])
        self.assertEqual(await imported.evaluate("draft.fixed.character"), "  kept  ")
        await self.expect(imported.locator("#extra_prompt")).to_have_value("M")
        state = await self.read()
        self.assertTrue(any(item["draft"]["settings"].get("five", {}).get("character", {})
                            .get("pool", {}).get("ids") == ["off-grid"] for item in state["candidates"]))
        late = await self.other(script.replace('"A"', '"Another"').replace("off-grid", "elsewhere"))
        await late.locator("#model_profile").select_option("anima")
        await self.expect(late.locator("#extra_prompt")).to_have_value("A")
        later = await self.read()
        self.assertEqual(later["draft"], state["draft"])
        self.assertGreater(len(later["candidates"]), len(state["candidates"]))
        await late.locator("#reviewSingleDraft").click()
        await self.expect(late.locator("#singleDraftDialog")).to_contain_text("Another")
        await late.keyboard.press("Escape")
        self.assertEqual((await self.read())["draft"], state["draft"])

    async def test_legacy_wardrobe_switch_survives_shared_draft_migration_and_switching(self):
        legacy = await self.other("""(() => {
          localStorage.setItem("anima-studio:workbenches:v1", JSON.stringify({version:1, profile:"krea2",
            mode:"random",drafts:{single:{},random:{krea2:{settings:{
              model_profile:"krea2",workbench:"random",pipeline_version:5,
              krea_cast:{version:2,enabled:true,strip_character_clothing:false,character_mode:"fixed",
                character_fixed:"Ari, red jacket",clothing_mode:"off",clothing_fixed:"green coat",motif_mode:"off"}
            }}}}}));
        })()""")
        await self.expect(legacy.locator("#model_profile")).to_have_value("krea2")
        wardrobe = legacy.locator("#kreaCastWardrobe")
        await self.expect(wardrobe).to_be_disabled()
        await legacy.locator('#kreaCastAxis-clothing [data-mode="fixed"]').click()
        await self.expect(wardrobe).to_have_value("overlay")
        await wardrobe.select_option("partial")
        await legacy.locator("#model_profile").select_option("moss_image")
        await legacy.locator("#mossPromptSource").select_option("krea_cards")
        await self.expect(wardrobe).to_have_value("partial")
        await self.expect(legacy.locator("#kreaCastAxis-clothing [data-fixed]")).to_have_value("green coat")
        cards = (await self.read())["draft"]["settings"]["cards"]
        self.assertEqual(cards["wardrobe_mode"], "partial")
        self.assertNotIn("strip_character_clothing", cards)

    async def test_legacy_profile_without_a_range_does_not_preempt_a_real_implicit_all(self):
        legacy = await self.other("""(() => {
          localStorage.setItem("anima-random-studio:draft:v4", JSON.stringify({
            version:4, settings:{model_profile:"moss_image", prompt_source:"anima_tags", pipeline_version:5,
             count:8, random_character:true, extra_prompt:"MOSS legacy"},
            profileDrafts:{anima:{sourceSettings:{model_profile:"anima"}, pipeline_version:5, extra_prompt:"Anima legacy"}}
          }));
        })()""")
        await self.expect(legacy.locator("#model_profile")).to_have_value("moss_image")
        self.assertEqual(await legacy.evaluate("draft.modes.character"), "pool")
        self.assertEqual(await legacy.evaluate("draft.pools.character.mode"), "all")
        saved = await self.read()
        character = saved["draft"]["settings"]["five"]["character"]
        self.assertEqual((character["mode"], character["pool"]["mode"]), ("pool", "all"))
        self.assertEqual(saved["candidates"], [])
        await legacy.locator("#model_profile").select_option("anima")
        await self.expect(legacy.locator("#extra_prompt")).to_have_value("Anima legacy")
        self.assertEqual(await legacy.evaluate("draft.modes.character"), "pool")
        self.assertEqual(await legacy.evaluate("draft.pools.character.mode"), "all")

    async def test_fresh_profile_defaults_are_four_and_one_request_reaches_four_fake_submissions(self):
        page = self.page
        await self.expect(page.locator("#count")).to_have_value("4")
        for name in ["female_count", "male_count"]:
            await self.expect(page.locator("#" + name)).to_have_value("0")
        await self.expect(page.locator("#peopleTotal")).to_contain_text("实抽")
        for profile in ["krea2", "moss_image", "anima"]:
            await self.switch_profile(profile)
            await self.expect(page.locator("#count")).to_have_value("4")
        await self.resource_fixture([])
        await page.evaluate("""() => {
          const settings = readSettings();
          for (const section of SECTIONS) {
            settings["random_" + section] = section === "character";
            settings["fixed_" + section] = "";
          }
          settings.pools.character = {mode:"all", ids:[], excluded_ids:[]};
          for (const stage of Object.values(settings.upscalers)) stage.enabled = false;
          applySettings({...settings, base_mode:"normal", sampler_name:"euler", scheduler:"karras",
              loras:[], lora_managed_triggers:[], quality_prompt:"", manual_artist:"", extra_prompt:"clouds"});
        }""")
        await self.expect(page.locator("#count")).to_have_value("4")
        async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/batches")) as result:
            await page.locator("#startButton").click()
        response = await result.value
        self.assertEqual(response.status, 201, await response.text())
        self.expected_batch_requests = 1
        self.expected_fake_submissions = 4
        self.assertEqual(response.request.post_data_json["count"], 4)
        batch = await self.app[_fixture.MANAGER_KEY].wait()
        self.assertEqual(batch["status"], "completed", batch)
        self.assertEqual(batch["total"], 4)
        metadata = [item["extra_data"]["extra_pnginfo"]["anima_random_webui"] for item in self.comfy.submissions]
        self.assertEqual([item["sequence"] for item in metadata], [1, 2, 3, 4])
        history = await (await self.context.request.get(self.origin + "/api/history")).json()
        self.assertEqual(history["total"], 4)
        self.assertCountEqual([item["sequence"] for item in history["items"]], [1, 2, 3, 4])
        for submitted in self.comfy.submissions:
            text = submitted["prompt"]["1010:995"]["inputs"]["text"]
            self.assertEqual(text.split(", ").count("1girl"), 1)

    async def test_count_mismatch_is_recoverable_and_blocks_only_the_current_anima_draw(self):
        page = self.page
        await self.resource_fixture([])
        await page.evaluate("""() => {
          draft.modes.character = "pool";
          draft.counts.character = 2;
          draft.pools.character = {mode:"all", ids:[], excluded_ids:[]};
          renderDimensions();
        }""")
        await page.locator("#female_count").fill("1")
        await self.expect(page.locator("#startButton")).to_be_disabled()
        await self.expect(page.locator("#peopleTotal")).to_contain_text("冲突")
        await page.evaluate("async () => {singleWorkbenchPersist(); await singleWorkbenchState.randomDraft.transport.settled()}")
        await page.reload()
        await page.wait_for_function("initialized")
        await self.expect(page.locator("#female_count")).to_have_value("1")
        self.assertEqual(await page.evaluate("readSettings().random_character_count"), 2)
        await self.expect(page.locator("#peopleTotal")).to_contain_text("冲突")
        await self.expect(page.locator("#draftStatus")).not_to_contain_text("恢复不完整")
        await self.expect(page.locator("#historyCount")).to_contain_text("张图片")
        await self.expect(page.locator("#batchState")).to_have_text("等待任务")
        await page.locator("#singleWorkbenchTab").click()
        await page.locator("#single_positive_prompt").fill("independent text")
        await self.expect(page.locator("#startButton")).to_be_enabled()
        await page.locator("#randomWorkbenchTab").click()
        await self.switch_profile("krea2")
        await self.expect(page.locator("#startButton")).not_to_have_attribute("title", re.compile(".*手填.*"))
        await self.switch_profile("anima")
        self.assertEqual(await page.evaluate("readSettings().random_character_count"), 2)
        await page.locator("#female_count").fill("2")
        await self.expect(page.locator("#peopleTotal")).to_contain_text("共 2 人")
        await self.expect(page.locator("#startButton")).to_be_enabled()
