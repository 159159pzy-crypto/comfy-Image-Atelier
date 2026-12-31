"""Real drafts and independently gated startup reads in Chromium."""
import importlib
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")
from anima_webui.server import HISTORY_KEY  # noqa: E402


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class WorkbenchStartupTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    hold = _fixture.WorkbenchRaceTests.hold
    entered = _fixture.WorkbenchRaceTests.entered
    release = _fixture.WorkbenchRaceTests.release

    async def save_single(self):
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.locator("#single_positive_prompt").fill("keep my text")
        await self.page.wait_for_function("""() =>
            JSON.parse(localStorage.getItem(WORKBENCH_DRAFT_KEY))?.drafts.single.anima
                ?.settings.single.positive_prompt === "keep my text"
        """)

    async def assert_live(self):
        await self.page.wait_for_function("initialized || !document.getElementById('appError').hidden")
        await self.expect(self.page.locator("#appError")).to_be_hidden()
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value("keep my text")
        await self.expect(self.page.locator("#historyCount")).to_contain_text("张图片")
        await self.expect(self.page.locator("#batchState")).to_have_text("等待任务")
        for path in ["/api/history", "/api/batches/current", "/api/status"]:
            self.assertIn(("GET", path), self.requests)

    async def test_broken_legacy_key_cannot_mask_current_draft(self):
        await self.save_single()
        await self.page.evaluate("localStorage.setItem(DRAFT_KEY, '{broken')")
        self.requests.clear()
        await self.page.reload()
        await self.assert_live()
        await self.page.locator("#randomWorkbenchTab").click()
        await self.page.locator("#singleWorkbenchTab").click()
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value("keep my text")
        self.assertEqual(await self.page.evaluate("localStorage.getItem(DRAFT_KEY)"), "{broken")

    async def test_legacy_profile_aliases_and_unknown_nested_settings_are_isolated(self):
        await self.page.add_init_script("""(() => {
          localStorage.removeItem("anima-studio:workbenches:v1");
          window.legacy = JSON.stringify({
            version: 4, settings: {model_profile: 'moss', pipeline_version: 5, extra_prompt: "current"},
            profileDrafts: {
              anima: {pipeline_version: 5, sourceSettings: {model_profile: "future"}, extra_prompt: "foreign text"},
              "Krea 2": {pipeline_version: 5, sourceSettings: {model_profile: 'krea-2'}, extra_prompt: "preserved Krea"}
            }
          });
          localStorage.setItem("anima-random-studio:draft:v4", window.legacy);
        })()""")
        await self.page.reload()
        await self.page.wait_for_function("initialized")
        await self.expect(self.page.locator("#draftStatus")).to_contain_text("原内容已保留")
        await self.expect(self.page.locator("#historyCount")).to_contain_text("张图片")
        self.assertEqual(await self.page.evaluate("readSettings().model_profile"), "moss_image")
        await self.page.locator("#model_profile").select_option("krea2")
        self.assertEqual(await self.page.evaluate("readSettings().extra_prompt"), "preserved Krea")
        await self.page.locator("#model_profile").select_option("anima")
        self.assertNotEqual(await self.page.evaluate("readSettings().extra_prompt"), "foreign text")
        await self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertTrue(await self.page.evaluate("localStorage.getItem(DRAFT_KEY) === window.legacy"))
        self.assertIsNone(await self.page.evaluate("localStorage.getItem(WORKBENCH_DRAFT_KEY)"))

    async def test_current_draft_keeps_valid_text_without_importing_another_profiles_editor(self):
        await self.save_single()
        await self.page.add_init_script("""(() => {
          const key = 'anima-studio:workbenches:v1';
          const saved = JSON.parse(localStorage.getItem(key));
          const slot = saved.drafts.random.anima;
          slot.settings.extra_prompt = "valid text";
          slot.profileDrafts = {anima: {sourceSettings: {model_profile: null}, fixed: {pose: "foreign pose"}}};
          window.original = JSON.stringify(saved);
          localStorage.setItem(key, window.original);
        })()""")
        await self.page.reload()
        await self.assert_live()
        await self.expect(self.page.locator("#draftStatus")).to_contain_text("原内容已保留")
        await self.page.locator("#randomWorkbenchTab").click()
        self.assertEqual(await self.page.evaluate("readSettings().extra_prompt"), "valid text")
        self.assertNotEqual(await self.page.evaluate("draft.fixed.pose"), "foreign pose")
        await self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertTrue(await self.page.evaluate("localStorage.getItem(WORKBENCH_DRAFT_KEY) === window.original"))

    async def test_unrecognized_legacy_active_profile_does_not_supply_or_hide_other_profiles(self):
        await self.page.add_init_script("""(() => {
          localStorage.removeItem("anima-studio:workbenches:v1");
          window.legacy = JSON.stringify({
            version: 4, settings: {model_profile: "future", negative_prompt: "foreign negative"},
            profileDrafts: {
              anima1: {pipeline_version: 5, sourceSettings: {model_profile: "anima"}, extra_prompt: "saved Anima"},
              "Krea 2": {pipeline_version: 5, sourceSettings: {model_profile: "krea2"}, extra_prompt: "saved Krea"}
            }
          });
          localStorage.setItem("anima-random-studio:draft:v4", window.legacy);
        })()""")
        await self.page.reload()
        await self.page.wait_for_function("initialized")
        await self.expect(self.page.locator("#draftStatus")).to_contain_text("原内容已保留")
        for profile, text in (("anima", "saved Anima"), ("krea2", "saved Krea")):
            await self.page.locator("#model_profile").select_option(profile)
            settings = await self.page.evaluate("readSettings()")
            self.assertEqual(settings["model_profile"], profile)
            self.assertEqual(settings["extra_prompt"], text)
            self.assertNotEqual(settings["negative_prompt"], "foreign negative")
        await self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertTrue(await self.page.evaluate("localStorage.getItem(DRAFT_KEY) === window.legacy"))
        self.assertIsNone(await self.page.evaluate("localStorage.getItem(WORKBENCH_DRAFT_KEY)"))

    async def test_invalid_inactive_draft_cannot_block_or_replace_other_drafts(self):
        await self.save_single()
        await self.page.add_init_script("""(() => {
          const key = 'anima-studio:workbenches:v1';
          const saved = JSON.parse(localStorage.getItem(key));
          saved.drafts.random.anima.settings.upscalers = [];
          window.invalidSource = JSON.stringify(saved);
          localStorage.setItem(key, window.invalidSource);
        })()""")
        self.requests.clear()
        await self.page.reload()
        await self.assert_live()
        await self.expect(self.page.locator("#draftStatus")).to_contain_text("原内容已保留")
        await self.page.locator("#single_positive_prompt").fill("unsaved local text")
        await self.page.locator("#randomWorkbenchTab").click()
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertTrue(await self.page.evaluate("localStorage.getItem(WORKBENCH_DRAFT_KEY) === window.invalidSource"))
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value("unsaved local text")

    async def test_slow_draft_cannot_block_history_status_or_visibility_polling(self):
        gate = self.hold("POST", "/api/settings/normalize")
        self.requests.clear()
        await self.page.reload()
        await self.entered(gate)
        await self.page.wait_for_function("pollIdleTicks > 0 && !pollBatchPending", timeout=4000)
        await self.expect(self.page.locator("#historyCount")).to_contain_text("张图片")
        for path in ["/api/history", "/api/batches/current", "/api/status"]:
            self.assertIn(("GET", path), self.requests)
        await self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        await self.page.wait_for_function("!pollBatchPending")
        self.assertEqual(self.requests.count(("GET", "/api/batches/current")), 2)
        await self.release(gate)
        await self.page.wait_for_function("initialized")

    async def test_old_history_page_cannot_replace_filter_or_editor(self):
        history = self.app[HISTORY_KEY]
        await history.create_batch("startup", 1, {"workbench": "random", "model_profile": "anima"})
        await history.add_image(
            batch_id="startup", sequence=1, prompt_id="startup",
            image={"filename": "startup.png"}, sample_seed=1, prompt_seed=2,
            positive_prompt="old history", negative_prompt="",
            settings={"workbench": "random", "model_profile": "anima"},
        )
        gate = self.hold("GET", "/api/history")
        await self.page.reload()
        await self.entered(gate)
        await self.page.locator('[data-history-source="single"]').click()
        await self.expect(self.page.locator("#historyCount")).to_have_text("0 张图片")
        await self.page.locator("#singleWorkbenchTab").click()
        prompt = self.page.locator("#single_positive_prompt")
        await prompt.fill("fresh typing")
        await self.release(gate)
        await self.expect(prompt).to_have_value("fresh typing")
        await self.page.locator("#randomWorkbenchTab").click()
        await self.expect(self.page.locator("#historyCount")).to_have_text("0 张图片")
        await self.expect(self.page.locator("#gallery .image-card")).to_have_count(0)
        await self.page.locator('[data-history-source="random"]').click()
        await self.expect(self.page.locator("#historyCount")).to_have_text("1 张图片")

    async def test_storage_unavailable_keeps_workbench_and_history_usable(self):
        await self.page.add_init_script("""Object.defineProperty(window, "localStorage", {
          get() { throw new DOMException("Storage disabled", "SecurityError"); }
        })""")
        self.requests.clear()
        await self.page.reload()
        await self.expect(self.page.locator("#draftStatus")).to_contain_text("本窗口")
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.locator("#single_positive_prompt").fill("keep my text")
        await self.assert_live()

    async def test_late_pagehide_cannot_overwrite_a_newer_window_revision(self):
        await self.save_single()
        other = await self.context.new_page()
        other.on("pageerror", lambda error: self.page_errors.append(str(error)))
        await other.goto(self.origin)
        await self.expect(other.locator("#single_positive_prompt")).to_have_value("keep my text")
        await other.locator("#single_positive_prompt").fill("saved in another window")
        await other.wait_for_function("""() =>
            JSON.parse(localStorage.getItem(WORKBENCH_DRAFT_KEY)).drafts.single.anima
                .settings.single.positive_prompt === "saved in another window"
        """)
        before = await other.evaluate("localStorage.getItem(WORKBENCH_DRAFT_KEY)")
        await self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertEqual(await self.page.evaluate("localStorage.getItem(WORKBENCH_DRAFT_KEY)"), before)
        await self.expect(self.page.locator("#draftStatus")).to_contain_text("其他窗口")
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value("keep my text")

    async def test_unknown_active_selector_does_not_replace_a_valid_random_slot_with_defaults(self):
        await self.save_single()
        await self.page.add_init_script("""(() => {
          const key = "anima-studio:workbenches:v1";
          const saved = JSON.parse(localStorage.getItem(key));
          saved.profile = "future";
          saved.drafts.random.anima.settings.extra_prompt = "saved random";
          window.original = JSON.stringify(saved);
          localStorage.setItem(key, window.original);
        })()""")
        await self.page.reload()
        await self.page.wait_for_function("initialized")
        await self.expect(self.page.locator("#draftStatus")).to_contain_text("原内容已保留")
        await self.page.locator("#singleWorkbenchTab").click()
        await self.assert_live()
        await self.page.locator("#randomWorkbenchTab").click()
        self.assertEqual(await self.page.evaluate("readSettings().extra_prompt"), "saved random")
        await self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertTrue(await self.page.evaluate("localStorage.getItem(WORKBENCH_DRAFT_KEY) === window.original"))
