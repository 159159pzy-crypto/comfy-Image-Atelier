"""Exercise scoped deselection with the real catalog, isolated drafts and keyboard UI."""
import importlib
import json
import os
from pathlib import Path
import re
import sys
import unittest

from anima_webui.server import CATALOG_KEY, MANAGER_KEY

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chromium integration")
class PoolDeselectionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile
    hold = _fixture.WorkbenchRaceTests.hold
    entered = _fixture.WorkbenchRaceTests.entered
    release = _fixture.WorkbenchRaceTests.release

    async def press_action(self, drawer, name):
        menu = drawer.locator("details.pool-more-selection")
        summary = menu.locator("summary")
        await summary.focus()
        if await summary.get_attribute("aria-expanded") != "true":
            await summary.press("Enter")
        button = menu.get_by_role("button", name=name, exact=True)
        await self.expect(button).to_be_in_viewport()
        await self.expect(button).to_be_enabled()
        self.assertTrue(await button.evaluate("""button => {
          const r = button.getBoundingClientRect();
          return [r.left + 2, r.right - 2].every(x =>
            button.contains(document.elementFromPoint(x, r.top + r.height / 2)));
        }"""), "Both sides of the menu action must be visible and reachable")
        # Reach the action in document order using only the keyboard.
        for _ in range(await menu.get_by_role("button").count()):
            await self.page.keyboard.press("Tab")
            if await button.evaluate("e => e === document.activeElement"):
                break
        await self.expect(button).to_be_focused()
        await self.page.keyboard.press("Enter")
        await self.expect(summary).to_be_focused()
        await self.expect(summary).to_have_attribute("aria-expanded", "false")

    async def escape_menu(self, drawer):
        menu = drawer.locator("details.pool-more-selection")
        summary = menu.locator("summary")
        await summary.press("Enter")
        await summary.press("Tab")
        action = menu.get_by_role("button", name="取消本页", exact=True)
        await self.expect(action).to_be_focused()
        await action.press("Escape")
        await self.expect(summary).to_have_attribute("aria-expanded", "false")
        await self.expect(action).to_be_hidden()
        await self.expect(summary).to_be_focused()
        await self.expect(drawer).to_be_in_viewport()

    async def assert_stats(self, status, matched, selected_in_matches, total_selected):
        counts = [matched, selected_in_matches, total_selected]
        await self.expect(status).to_contain_text("匹配中已选")
        await self.expect(status).to_contain_text("全池已选")
        await self.expect(status).to_have_text(re.compile(r"^\D*" + r"\D+".join(map(str, counts)) + r"\D*$"))

    async def scroll_list(self, grid):
        top = await grid.evaluate("e => { e.scrollTop = 340; return e.scrollTop; }")
        self.assertGreater(top, 0)
        return top

    def seed_pose_catalog(self):
        catalog = self.app[CATALOG_KEY]
        names = [f"StudioPose {index:02}" for index in range(49)] + ["Outside"]
        entries = [catalog._to_entry("pose", {"id": name, "name": name, "categories": ["Geometry"]}) for name in names]
        catalog._items["pose"] = entries
        catalog._by_id.update({item["id"]: item for item in entries})

    async def open_all_pose_matches(self):
        self.seed_pose_catalog()
        page = self.page
        drawer = page.locator("#poolDrawer")
        await page.locator('[data-manage="pose"]').click()
        await self.expect(drawer.locator("#poolGrid article")).to_have_count(48)
        await self.press_action(drawer, "使用整个词库")
        await drawer.locator("#poolSearch").fill("StudioPose")
        await self.assert_stats(drawer.locator("#poolMeta"), 49, 49, 50)
        return drawer

    async def test_opening_another_pool_fetches_its_page_while_groups_are_in_flight(self):
        page = self.page
        await page.locator('[data-manage="background"]').click()
        grid = page.locator("#poolGrid")
        await self.expect(grid.locator("article")).to_have_count(1)
        await page.locator("#closePool").click()

        groups = self.hold("GET", "/api/custom-groups/clothing")
        query = self.hold("POST", "/api/pools/clothing/query")
        await page.locator('[data-manage="clothing"]').click()
        await self.entered(groups)
        await self.entered(query)
        await self.release(query)
        # Never expose the previous pool's cards or allow edits with stale metadata.
        await self.expect(grid.locator("article")).to_have_count(0)
        await self.expect(page.locator("#poolSearch")).to_be_focused()
        await self.expect(page.locator("#poolMeta")).not_to_contain_text("收藏离线")
        await self.expect(page.locator("#addCustom")).to_be_disabled()
        await self.expect(page.locator("#importCustom")).to_be_disabled()
        await self.release(groups)
        await self.expect(grid.locator('[data-item-id="clothing:coat"]')).to_be_visible()
        await self.expect(page.locator("#addCustom")).to_be_enabled()
        await self.expect(page.locator("#importCustom")).to_be_enabled()
        await self.expect(page.locator("#poolPageLabel")).to_have_text("1 / 1")

    async def test_reopening_after_the_active_custom_group_was_removed_uses_the_full_pool(self):
        page = self.page
        url = self.origin + "/api/custom-groups/background"
        created = await page.request.post(url, data={"name": "Temporary"})
        self.assertTrue(created.ok)
        group_id = (await created.json())["group"]["id"]
        opener = page.locator('[data-manage="background"]')
        await opener.click()
        await page.locator("#poolSidebar .custom-group-tree button").filter(has_text="Temporary").click()
        await self.expect(page.locator("#poolEmpty")).to_be_visible()
        await page.locator("#closePool").click()
        removed = await page.request.delete(f"{url}/{group_id}")
        self.assertTrue(removed.ok)
        await opener.click()
        await self.expect(page.locator('#poolGrid [data-item-id="background:room"]')).to_be_visible()
        await self.expect(page.locator("#poolSidebar .custom-group-tree .active")).to_contain_text("不限分组")

    async def test_first_page_survives_favorites_repaired_during_open(self):
        async def repaired(route):
            response = await route.fetch()
            data = await response.json()
            data["favoritesSync"]["updatedCount"] = 1
            await route.fulfill(response=response, json=data)

        await self.page.route("**/api/favorites/background/reconcile*", repaired, times=1)
        await self.page.locator('[data-manage="background"]').click()
        card = self.page.locator('#poolGrid article[data-item-id="background:room"]')
        await self.expect(card).to_be_visible()
        await card.locator("label").click()
        await self.expect(card.locator("input")).to_be_checked()

    async def test_pose_scoped_deselection_preserves_view_and_draft(self):
        page = self.page
        drawer = await self.open_all_pose_matches()
        grid, meta = drawer.locator("#poolGrid"), drawer.locator("#poolMeta")
        feedback = drawer.locator("#poolSelectionFeedback")
        await drawer.locator("#poolSidebar button").filter(has_text="Geometry").click()
        await self.expect(drawer.locator("#poolSidebar button.active").filter(has_text="Geometry")).to_have_count(1)
        await grid.locator("article label").first.click()
        await self.assert_stats(meta, 49, 48, 49)
        scroll = await self.scroll_list(grid)
        first_card = await grid.locator("article").first.element_handle()
        ids_path = ("POST", "/api/pools/pose/ids")
        ids_before = self.requests.count(ids_path)
        query_path = ("POST", "/api/pools/pose/query")
        queries_before = self.requests.count(query_path)
        await self.escape_menu(drawer)
        await self.press_action(drawer, "取消本页")
        await self.expect(feedback).to_contain_text(re.compile(r"取消\D*47"))
        await self.assert_stats(meta, 49, 1, 2)
        await self.expect(drawer.locator("#deselectPage")).to_be_disabled()
        await self.expect(drawer.locator("#poolPageLabel")).to_have_text("1 / 2")
        self.assertEqual(await grid.evaluate("e => e.scrollTop"), scroll)
        self.assertTrue(await first_card.evaluate("card => card.isConnected"))
        self.assertEqual(self.requests.count(ids_path), ids_before)

        await page.set_viewport_size({"width": 390, "height": 844})
        await self.press_action(drawer, "取消匹配项")
        await self.expect(feedback).to_contain_text(re.compile(r"取消\D*1(?!\d)"))
        await self.assert_stats(meta, 49, 0, 1)
        await self.expect(drawer.locator("#deselectFilteredPool")).to_be_disabled()
        await self.expect(drawer.locator("#poolSearch")).to_have_value("StudioPose")
        await self.expect(drawer.locator("#poolSidebar button.active").filter(has_text="Geometry")).to_have_count(1)
        self.assertEqual(self.requests.count(ids_path), ids_before + 1)
        self.assertEqual(self.requests.count(query_path), queries_before)
        await drawer.locator("#confirmPool").click()
        await page.reload()
        await page.wait_for_function("initialized")
        pool = await page.evaluate("readSettings().pools.pose")
        self.assertEqual(pool["mode"], "all")
        self.assertEqual(set(pool["excluded_ids"]), {f"pose:StudioPose {index:02}" for index in range(49)})

    async def test_pose_selected_only_clamps_and_late_deselection_cannot_cross_pools(self):
        page = self.page
        drawer = await self.open_all_pose_matches()
        await drawer.locator("#selectedOnly").check()
        titles = drawer.locator("#poolGrid article.selected .pool-item-copy strong")
        first_page = [f"StudioPose {index:02}" for index in range(48)]
        await self.expect(titles).to_have_text(first_page)
        await drawer.locator("#poolNext").click()
        await self.expect(drawer.locator("#poolPageLabel")).to_have_text("2 / 2")
        await self.expect(titles).to_have_text(["StudioPose 48"])
        await self.press_action(drawer, "取消本页")
        await self.expect(drawer.locator("#poolSelectionFeedback")).to_contain_text(re.compile(r"取消\D*1(?!\d)"))
        await self.expect(drawer.locator("#poolPageLabel")).to_have_text("1 / 1")
        await self.expect(titles).to_have_text(first_page)
        await self.assert_stats(drawer.locator("#poolMeta"), 48, 48, 49)
        await self.expect(drawer.locator("#selectedOnly")).to_be_checked()
        scroll = await self.scroll_list(drawer.locator("#poolGrid"))

        before = await page.evaluate("readSettings().pools")
        gate = self.hold("POST", "/api/pools/pose/ids")
        # The response is intentionally held while the user changes the active pool.
        menu = drawer.locator("details.pool-more-selection")
        await menu.locator("summary").click()
        await menu.get_by_role("button", name="取消匹配项").click()
        await self.entered(gate)
        await drawer.locator("#closePool").click()
        await page.locator('[data-manage="clothing"]').click()
        await self.expect(drawer.locator('#poolGrid article[data-item-id="clothing:coat"]')).to_be_visible()
        await self.release(gate)
        self.assertEqual(await page.evaluate("readSettings().pools"), before)
        await self.expect(drawer.locator("#poolSelectionFeedback")).to_have_text("")
        await drawer.locator("#closePool").click()
        await page.locator('[data-manage="pose"]').click()
        await self.expect(drawer.locator("#poolSearch")).to_have_value("StudioPose")
        await self.expect(drawer.locator("#selectedOnly")).to_be_checked()
        await self.expect(titles).to_have_text(first_page)
        await page.wait_for_function("top => document.getElementById('poolGrid').scrollTop === top", arg=scroll)

    async def test_shared_character_and_wardrobe_actions_use_the_host_draft(self):
        page = self.page
        for profile, opener, field in (
            ("krea2", "kreaCastCharacters", "character_pool"),
            ("moss_image", "kreaCastClothing", "clothing_pool"),
        ):
            with self.subTest(profile=profile, field=field):
                await self.switch_profile(profile)
                if profile == "moss_image":
                    await page.locator("#mossPromptSource").select_option("krea_cards")
                before = await page.evaluate("readSettings().pools")
                await page.locator("#" + opener).click()
                drawer = page.locator("#poolDrawer")
                await self.assert_stats(drawer.locator("#poolMeta"), 1, 1, 1)
                await self.press_action(drawer, "取消本页")
                await self.assert_stats(drawer.locator("#poolMeta"), 1, 0, 0)
                await drawer.locator("#confirmPool").click()
                settings = await page.evaluate("readSettings()")
                self.assertEqual(settings["pools"], before)
                self.assertEqual(settings["krea_cast"][field]["mode"], "all")
                self.assertEqual(len(settings["krea_cast"][field]["excluded_ids"]), 1)

    @_fixture.empty_motif_fixture
    async def test_motif_deselection_preserves_scope_keyboard_and_scroll(self):
        names = [f"Station {index:02}" for index in range(33)] + ["Harbor"]
        motifs = [{"title": name, "text": f"A view of {name}.", "groups": ["Travel"]} for name in names]
        await self.app[MANAGER_KEY].krea_motifs.import_items({"format": "json", "content": json.dumps(motifs)})
        page = self.page
        for profile, width in (("krea2", 1440), ("moss_image", 390)):
            with self.subTest(profile=profile, width=width):
                await page.set_viewport_size({"width": width, "height": 844})
                await self.switch_profile(profile)
                if profile == "moss_image":
                    await page.locator("#mossPromptSource").select_option("krea_cards")
                await page.locator("#openKreaMotifs").click()
                drawer = page.locator("#kreaMotifsDialog")
                grid, status = drawer.locator("#kreaMotifList"), drawer.locator("#kreaMotifListStatus")
                await drawer.locator("#kreaMotifSelectedOnly").uncheck()
                await drawer.locator("#kreaMotifSearch").fill("Station")
                if profile == "moss_image":
                    # The previous Krea page excluded exactly the last Station.
                    # MOSS shares that exclusion, including after re-opening.
                    await self.assert_stats(status, 33, 32, 33)
                    await self.press_action(drawer, "使用全库")
                await self.assert_stats(status, 33, 33, 34)
                scroll = await self.scroll_list(grid)
                first_card = await grid.locator("article").first.element_handle()
                await self.escape_menu(drawer)
                await self.press_action(drawer, "取消本页")
                await self.assert_stats(status, 33, 1, 2)
                await self.expect(drawer.locator("#kreaMotifSelectionFeedback")).to_contain_text(re.compile(r"取消\D*32"))
                self.assertEqual(await grid.evaluate("e => e.scrollTop"), scroll)
                self.assertTrue(await first_card.evaluate("card => card.isConnected"))
                await self.expect(drawer.locator("details button").filter(has_text="取消本页")).to_be_disabled()
                await self.press_action(drawer, "取消匹配项")
                await self.assert_stats(status, 33, 0, 1)
                await self.expect(drawer.locator("#kreaMotifSelectionFeedback")).to_contain_text(re.compile(r"取消\D*1(?!\d)"))
                await self.expect(drawer.locator("#kreaMotifSearch")).to_have_value("Station")
                await self.press_action(drawer, "使用全库")
                await drawer.locator("#kreaMotifSelectedOnly").check()
                await drawer.locator("#kreaMotifNext").click()
                await self.expect(drawer.locator("#kreaMotifPage")).to_have_text("2 / 2")
                await self.press_action(drawer, "取消本页")
                await self.expect(drawer.locator("#kreaMotifPage")).to_have_text("1 / 1")
                await self.assert_stats(status, 32, 32, 33)
                await drawer.get_by_role("button", name="完成", exact=True).click()
