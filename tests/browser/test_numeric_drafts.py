"""Issue 13: a saved form is allowed to be unfinished."""
from copy import deepcopy
import importlib
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class NumericDraftTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    resource_fixture = _fixture.WorkbenchRaceTests.resource_fixture
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile
    other = importlib.import_module("test_random_drafts_browser").RandomDraftBrowserTests.other

    async def saved(self, page, path="/api/drafts/random"):
        await page.evaluate("persistNow()")
        await self.expect(page.locator("#draftStatus")).to_contain_text("已保存")
        return (await (await page.request.get(self.origin + path)).json())["draft"]

    async def change(self, selector, raw, page=None):
        await (page or self.page).locator(selector).evaluate("""(el, raw) => {
            el.value = raw;
            el.dispatchEvent(new Event("input", {bubbles:true}));
        }""", raw)

    async def test_zero_blank_seed_and_precision_follow_their_mode_across_browsers(self):
        p = self.page
        await self.change("#cfg", "3.14159265")
        await self.change("#base_denoise", "0")
        await self.change("#steps", "41")
        await self.change("#steps", "")
        await self.change("#singleSampleSeed", "-1")
        await self.change("#count", "0")
        doc = await self.saved(p)
        model = doc["settings"]["profiles"]["anima"]
        self.assertEqual(model["settings"]["steps"], 41)
        self.assertEqual(model["settings"]["base_denoise"], 0)
        self.assertEqual(model["settings"]["cfg"], 3.14159265)
        self.assertEqual(model["numericEdits"], {"steps": "", "count": "0", "seed": "-1"})
        self.assertFalse(await p.evaluate("Object.keys(localStorage).some(k => k.startsWith('atelier:pending:'))"))
        other = await self.other()
        for key, value in [("steps", ""), ("count", "0"), ("singleSampleSeed", "-1"), ("cfg", "3.14159265")]:
            await self.expect(other.locator("#" + key)).to_have_value(value)
        await self.change("#count", "1", other)
        mode = other.locator("#base_mode")
        prior = await mode.input_value()
        await self.expand("#base_mode", other)
        await mode.select_option("dual_sampler" if prior == "normal" else "normal")
        await self.expect(other.locator("#numericIssues")).to_be_hidden()
        await self.saved(other)
        await other.reload()
        await other.wait_for_function("initialized")
        await self.expand("#base_mode", other)
        await mode.select_option(prior)
        await self.expect(other.locator("#steps")).to_have_value("")
        await self.expect(other.locator("#singleSampleSeed")).to_have_value("-1")
        await self.change("#steps", "42", other)
        await self.change("#singleSampleSeed", "0", other)
        await self.expect(other.locator("#numericIssues")).to_be_hidden()
        self.assertNotIn("numericEdits", (await self.saved(other))["settings"]["profiles"]["anima"])

    async def test_old_inactive_percentage_and_zero_no_longer_lock_the_other_workbench(self):
        p = self.page
        await p.evaluate("""() => {
            const settings = readSettings();
            settings.count = 0;
            settings.upscalers.pixel_hires.percent = 37.5;
            const stored = {version:1, profile:"anima", mode:"single", drafts:{
              random:{anima:{settings}}, single:{anima:{settings:singleWorkbenchDefaultSettings("anima")}}}};
            localStorage.setItem(WORKBENCH_DRAFT_KEY, JSON.stringify(stored));
        }""")
        bad = []
        p.on("response", lambda r: bad.append(r.url) if r.status == 400 else None)
        await p.reload()
        await p.wait_for_function("initialized")
        self.assertFalse(await p.evaluate("pipelineContractState.persistenceBlocked"))
        await self.expect(p.locator("#numericIssues")).to_be_hidden()
        await self.change("#width", "896")
        saved = await self.saved(p, "/api/drafts/single/anima")
        self.assertEqual(saved["settings"]["width"], 896)
        await p.locator("#randomWorkbenchTab").click()
        await self.expect(p.locator("#count")).to_have_value("0")
        await self.expect(p.locator("#pixel_hires_percent")).to_have_value("37.5")
        p.once("dialog", lambda dialog: dialog.accept())
        await p.locator("#resetSettings").click()
        await self.expect(p.locator("#numericIssues")).to_be_hidden()
        await self.saved(p)
        self.assertEqual(bad, [])

    async def test_five_and_cards_preserve_shared_edits_separately(self):
        p = self.page
        count = '#dimensionList [data-count="character"]'
        await self.change(count, "1.5")
        await self.expect(p.locator("#numericIssues")).to_be_visible()
        data = (await self.saved(p))["settings"]
        self.assertEqual(data["five"]["character"]["numericEdits"], {"count": "1.5"})
        await self.switch_profile("krea2")
        await self.expect(p.locator("#numericIssues")).to_be_hidden()
        await p.locator('#kreaCastAxis-character [data-mode="pool"]').click()
        await self.change("#kreaCastPeopleCount", "")
        data = (await self.saved(p))["settings"]
        self.assertEqual(data["cards"]["numericEdits"], {"people_count": ""})
        await self.switch_profile("moss_image")
        await self.expect(p.locator("#kreaCastPeopleCount")).to_have_value("")
        await self.change("#kreaCastPeopleCount", "2")
        await p.locator("#mossPromptSource").select_option("anima_tags")
        await self.expect(p.locator(count)).to_have_value("1.5")
        await self.change(count, "2")
        await self.expect(p.locator("#numericIssues")).to_be_hidden()
        await self.change("#width", "840")
        await self.expect(p.locator("#numericIssues")).to_contain_text("16")
        await self.saved(p)
        await p.reload()
        await p.wait_for_function("initialized")
        await self.expect(p.locator("#width")).to_have_value("840")
        await self.change("#width", "848")
        await self.expect(p.locator("#numericIssues")).to_be_hidden()
        await self.switch_profile("anima")
        await self.expect(p.locator(count)).to_have_value("2")
        await self.expect(p.locator("#numericIssues")).to_be_hidden()

    async def test_legacy_library_value_reopens_and_can_be_corrected_in_a_fresh_browser(self):
        await self.change("#count", "7")
        await self.saved(self.page)
        url = self.origin + "/api/drafts/random"
        head = await (await self.page.request.get(url)).json()
        original = head["draft"]
        model = original["settings"]["profiles"]["anima"]
        self.assertNotIn("numericEdits", model)
        draft = deepcopy(original)
        draft["settings"]["profiles"]["anima"]["settings"]["upscalers"]["pixel_hires"]["percent"] = 37.5
        old = await self.page.request.post(url, data={
            "action": "edit", "window": "legacy", "operation": "legacy:1", "sequence": 1,
            "base": head["revision"], "database_id": head["database_id"], "before": original,
            "draft": draft,
        })
        self.assertEqual(old.status, 200, await old.text())
        other = await self.other()
        await self.expect(other.locator("#pixel_hires_percent")).to_have_value("37.5")
        await self.expect(other.locator("#numericIssues")).to_contain_text("37.5%")
        self.assertFalse(await other.evaluate("pipelineContractState.persistenceBlocked"))
        await self.change("#pixel_hires_percent", "38", other)
        model = (await self.saved(other))["settings"]["profiles"]["anima"]
        self.assertEqual(model["settings"]["upscalers"]["pixel_hires"]["percent"], 38)
        self.assertEqual(model["settings"]["count"], 7)
        self.assertNotIn("numericEdits", model)

    async def test_old_unconfirmed_save_checks_receipt_before_recovering_seed_and_shared_count(self):
        p = self.page
        await self.change("#count", "7")
        await self.saved(p)
        await p.evaluate("""async () => {
            const head = await (await fetch('/api/drafts/random')).json();
            const before = head.draft, draft = structuredClone(before);
            draft.settings.profiles.anima.seed = "-1";
            draft.settings.five ??= {};
            draft.settings.five.pose = {mode:"pool", fixed:"", count:2.5, pool:{mode:"include", ids:[], excluded_ids:[]}};
            const item = {window:"old", operation:"old:1", action:"edit", sequence:1, database_id:head.database_id,
              base:head.revision, before, draft};
            window.oldKey = "atelier:pending:random:v1:" + head.database_id + ":@random:old";
            localStorage.setItem(oldKey, JSON.stringify([item]));
            localStorage.setItem("confirmedTest", JSON.stringify({key:oldKey,item}));
        }""")
        self.requests.clear()
        await p.reload()
        await p.wait_for_function("initialized")
        await self.expect(p.locator("#singleSampleSeed")).to_have_value("-1")
        await self.expect(p.locator('#dimensionList [data-count="pose"]')).to_have_value("2.5")
        self.assertEqual(self.requests.count(("POST", "/api/drafts/random")), 1)
        await p.evaluate("""() => {
            const {key,item} = JSON.parse(localStorage.getItem("confirmedTest"));
            if (localStorage.getItem(key)) throw new Error("operation still pending");
            localStorage.setItem(key, JSON.stringify([item]));
        }""")
        await p.reload()
        await p.wait_for_function("initialized")
        self.assertEqual(self.requests.count(("POST", "/api/drafts/random")), 1)
        self.assertFalse(await p.evaluate("pipelineContractState.persistenceBlocked"))

    async def test_single_draft_reopens_bad_tiles_dual_steps_and_blank_with_safe_values(self):
        p = self.page
        await p.locator("#singleWorkbenchTab").click()
        await p.locator("#base_mode").select_option("dual_sampler", force=True)
        await self.change("#steps", "24")
        await self.change("#random_dual_switch_step", "24")
        await self.change("#singleSampleSeed", "-1")
        await self.change("#single_denoise", "")
        await self.change("#seedvr2_encode_tile_size", "128")
        await self.change("#seedvr2_encode_overlap", "64")
        await self.change("#face_processing_resolution", "65")
        path = "/api/drafts/single/anima"
        entry = await self.saved(p, path)
        settings = entry["settings"]
        self.assertEqual(settings["upscalers"]["face_refine"]["processing_resolution"], 65)
        self.assertLess(settings["upscalers"]["seedvr2"]["encode"]["overlap"], 64)
        self.assertLess(settings["single"]["dual"]["switch_step"], 24)
        self.assertEqual(entry["numericEdits"]["single.denoise"], "")
        self.assertEqual(entry["numericEdits"]["seed"], "-1")
        response = await p.request.post(self.origin + "/api/settings/normalize", data={"settings": settings})
        self.assertEqual(response.status, 200, await response.text())
        await p.reload()
        await p.wait_for_function("initialized")
        await self.expect(p.locator("#single_denoise")).to_have_value("")
        await self.expect(p.locator("#singleSampleSeed")).to_have_value("-1")
        await self.expect(p.locator("#random_dual_switch_step")).to_have_value("24")
        await self.expect(p.locator("#seedvr2_encode_overlap")).to_have_value("64")
        await self.change("#steps", "25")
        await self.change("#seedvr2_encode_tile_size", "256")
        await self.change("#singleSampleSeed", "0")
        await p.locator("#numericIssues button").filter(has_text="重绘强度").click()
        await p.locator('input[type="number"]:focus').fill("0")
        await self.expect(p.locator("#single_denoise")).to_have_value("0")
        await self.expect(p.locator("#numericIssues")).to_be_hidden()
        self.assertNotIn("numericEdits", await self.saved(p, path))

    async def test_legacy_versions_extract_before_normalizing_and_keep_the_original(self):
        result = await self.page.evaluate("""async () => {
            const {restoreEditorProfiles} = await import("/static/modules/draft-recovery.mjs");
            const report = [];
            for (const version of [1,2,3,4]) {
                const key = "anima-random-studio:draft:v" + version;
                const raw = JSON.stringify({version, settings:{model_profile:"anima", pipeline_version:2,
                  count:0, steps:0, upscalers:{pixel_hires:{percent:37.5}}}});
                localStorage.setItem(key,raw);
                const evidence = {};
                await loadStoredDraft(AbortSignal.timeout(5000),restoreEditorProfiles,[],{},evidence);
                report.push([evidence.numericEdits, localStorage.getItem(key) === raw, pipelineContractState.persistenceBlocked]);
                localStorage.removeItem(key);
            }
            return report;
        }""")
        self.assertEqual(result, [[{"count": "0", "steps": "0", "upscalers.pixel_hires.percent": "37.5"},
                                   True, False]] * 4)

    async def expand(self, selector, page=None):
        await (page or self.page).locator(selector).evaluate("""el => {
            for (let p = el.parentElement; p; p = p.parentElement)
                if (p.tagName === "DETAILS") p.open = true;
        }""")

    async def test_percentage_can_be_reopened_and_repaired_without_enabling_stage(self):
        p = self.page
        await p.evaluate("""() => {
            const s = readSettings();
            for (const axis of SECTIONS) {
                s["random_" + axis] = axis === "character";
                s["fixed_" + axis] = "";
            }
            s.pools.character = {mode:"all", ids:[], excluded_ids:[]};
            for (const stage of Object.values(s.upscalers)) stage.enabled = false;
            applySettings({...s, count:1, base_mode:"normal", sampler_name:"euler", scheduler:"karras", cfg:3.14159265,
              loras:[], lora_managed_triggers:[], quality_prompt:"", manual_artist:"", extra_prompt:"clouds"});
        }""")
        await self.expand("#pixel_hires_percent")
        enable = p.locator("#pixel_hires_enabled")
        await enable.evaluate("el => { if (!el.checked) el.click() }")
        percent = p.locator("#pixel_hires_percent")
        await percent.fill("37")
        await p.wait_for_function("""() => JSON.parse(localStorage.getItem(WORKBENCH_DRAFT_KEY))
            ?.drafts.random.anima?.settings.upscalers.pixel_hires.percent === 37""")
        await percent.fill("37.5")
        async with p.expect_response(lambda r: r.url.endswith("/api/drafts/random") and r.request.method == "POST"):
            await enable.evaluate("el => el.click()")
        await self.expect(p.locator("#draftStatus")).to_contain_text("已保存")
        failed = []
        p.on("response", lambda r: failed.append(r.url) if r.status == 400 else None)
        await p.reload()
        await p.wait_for_function("initialized")
        self.assertEqual(failed, [])
        await self.expect(p.locator("#draftStatus")).not_to_contain_text("原内容已保留")
        await self.expect(percent).to_have_value("37.5")
        await self.expect(p.locator("#startButton")).to_be_disabled()
        await self.expect(p.locator("#numericIssues")).to_contain_text("缩图比例")
        self.requests.clear()
        await p.evaluate("""() => {
            ui.settingsForm.dispatchEvent(new Event("submit", {bubbles:true, cancelable:true}));
            scheduleResourceResolution({immediate:true});
        }""")
        await p.evaluate("fetch('/api/status')")
        self.assertNotIn(("POST", "/api/resources/resolve"), self.requests)
        self.assertNotIn(("POST", "/api/batches"), self.requests)
        await p.locator("#numericIssues button").first.click()
        await self.expect(percent).to_be_focused()
        await percent.press("Control+a")
        await percent.press_sequentially("38")
        await percent.press("Tab")
        await self.expect(percent).to_be_disabled()
        await self.expect(enable).not_to_be_checked()
        await self.expect(p.locator("#numericIssues")).to_be_hidden()
        await p.wait_for_function("""() => JSON.parse(localStorage.getItem(WORKBENCH_DRAFT_KEY))
            .drafts.random.anima.settings.upscalers.pixel_hires.percent === 38""")
        await self.resource_fixture([])
        async with p.expect_response(lambda r: r.url.endswith("/api/batches")) as result:
            await p.locator("#startButton").click(timeout=6000)
        response = await result.value
        self.expected_batch_requests = 1
        self.assertEqual(response.status, 201, await response.text())
        self.expected_fake_submissions = 1
        captured = response.request.post_data_json
        self.assertEqual(captured["upscalers"]["pixel_hires"]["percent"], 38)
        self.assertEqual(captured["cfg"], 3.14159265)
        self.assertNotIn("numericEdits", str(captured))
        batch = await self.app[_fixture.MANAGER_KEY].wait()
        self.assertEqual(batch["status"], "completed", batch)
