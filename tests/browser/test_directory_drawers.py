"""Browser regression for the real drawer, SQLite queries and native nested dialogs."""
import importlib
import io
import os
from pathlib import Path
import sys
import unittest

from PIL import Image

from anima_webui.server import ANIMADEX_KEY

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class DirectoryDrawers(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    hold = _fixture.WorkbenchRaceTests.hold
    entered = _fixture.WorkbenchRaceTests.entered
    release = _fixture.WorkbenchRaceTests.release

    async def asyncSetUp(self):
        await _fixture.WorkbenchRaceTests.asyncSetUp(self)
        library = self.app[ANIMADEX_KEY]
        library.directory.apply_export(
            "character,copyright,trigger,core_tags,count,url\n"
            'hatsune_miku,vocaloid,miku,"1girl, aqua hair, aqua eyes, very long hair",301,\n' +
            "".join(f"girl_{i},story_{i},girl {i},1girl,{i},\n" for i in range(1, 131)),
            "artist,trigger,count,url,score,fav_count,rating_up,rating_down\n" +
            "".join(f"id_{i},artist {i},{i},,0.74,69,7,2\n" for i in range(1, 45)),
            {}, "drawer-fixture", prefixes={})
        library.apply_character_snapshot()
        await self.page.reload()
        await self.page.wait_for_function("initialized")

    async def test_delayed_artist_results_staging_and_escape(self):
        page = self.page
        await page.locator("#manual_artist").fill("(@artist 44:1.2), @a/b")
        await page.locator("#openArtistLibrary").click()
        cards = page.locator(".artist-card")
        await self.expect(cards).to_have_count(36)
        await self.expect(cards.first.locator(".artist-card-content")).to_have_text("artist 44")
        await self.expect(cards.first.locator(".artist-card-metrics")).to_have_text("评分 74%")
        await self.expect(cards.locator(".artist-card-categories, .artist-card-content p")).to_have_count(0)
        self.assertTrue(await cards.evaluate_all("""cards => cards.every(card => {
            const preview = card.querySelector('.artist-card-placeholder').getBoundingClientRect();
            const actions = card.querySelector('.artist-card-actions').getBoundingClientRect();
            const bounds = card.getBoundingClientRect();
            return Math.abs(preview.width * 1.5 - preview.height) < 1
                && actions.bottom <= bounds.bottom && bounds.bottom - preview.bottom < 95;
        })"""))
        await cards.first.locator("input").check()
        await page.locator("#artistNextPage").click()
        await self.expect(cards).to_have_count(8)
        await cards.first.locator("input").check()
        await page.locator("#artistOnlySelected").check()
        await self.expect(cards).to_have_count(1)
        await page.locator("#artistAppendStaged").click()
        await self.expect(page.locator("#artistConfirmText")).to_contain_text("新增 1 位")
        await page.locator("#artistConfirm button[value=confirm]").click()
        await self.expect(page.locator("#manual_artist")).to_have_value("(@artist 44:1.2), @a/b, @artist 8")
        await page.locator("#artistClearFilters").click()
        await self.expect(cards).to_have_count(36)
        query = page.locator("#artistLibrarySearch")
        gate = self.hold("POST", "/api/animadex/artists/query", error=True)
        await query.fill("artist 42")
        await self.entered(gate)
        await query.fill("artist 27")
        await self.expect(cards.locator("h3")).to_have_text(["artist 27"])
        await self.release(gate)
        await self.expect(cards.locator("h3")).to_have_text(["artist 27"])
        await self.expect(page.locator("#artistLibraryError")).to_be_hidden()
        await query.press("Escape")
        await self.expect(page.locator("#artistLibraryDialog")).to_be_hidden()
        await self.expect(page.locator("#openArtistLibrary")).to_be_focused()
        await page.locator("#openArtistLibrary").click()
        await self.expect(cards.locator("h3")).to_have_text(["artist 27"])

    async def test_page_changes_do_not_wait_for_unfinished_previews(self):
        library = self.app[ANIMADEX_KEY]
        library.directory.apply_export(
            "character,copyright,trigger,core_tags,count,url\n" +
            "".join(f"person_{i},story_{i},person {i},1girl,{i},\n" for i in range(1, 97)),
            "artist,trigger,count,url\n" +
            "".join(f"art_{i},artist {i},{i},\n" for i in range(1, 73)),
            {}, "slow-images", prefixes={"char_thumb": "https://blobs.animadex.net/chars",
                                         "artist_thumb": "https://blobs.animadex.net/artists"})
        image = io.BytesIO()
        Image.new("RGB", (20, 30)).save(image, "WEBP")
        library.cache.transport = lambda *_: image.getvalue()
        library.apply_character_snapshot()
        page = self.page
        for kind, opener, grid, next_page, prefix, size in (
            ("character", '[data-manage="character"]', "#poolGrid", "#poolNext", "person", 48),
            ("artist", "#openArtistLibrary", "#artistLibraryGrid", "#artistNextPage", "art", 36),
        ):
            held = [self.hold("GET", f"/api/animadex/thumb/{kind}/{prefix}_{i}")
                    for i in range(size + 1, size * 2 + 1)]
            await page.locator(opener).click()
            cards = page.locator(grid + " article")
            await self.expect(cards).to_have_count(size)
            await self.entered(held[-1])
            await cards.first.locator("input").check()
            await page.wait_for_function("g => document.querySelectorAll(g + ' img[src]').length >= 5", arg=grid)
            queued = cards.locator("img[data-preview]:not([src])").first
            await self.expect(queued).to_have_css("visibility", "hidden")
            self.assertGreater(await queued.evaluate("img => img.offsetHeight"), 0)
            images = await cards.locator("img").element_handles()
            sidebar = await page.locator("#character-facet-series input").element_handle() if kind == "character" else None
            # The previous page never finishes. A new query and its images must
            # still arrive over the same HTTP/1.1 origin without releasing gates.
            await page.locator(next_page).click()
            await page.wait_for_function("g => document.querySelector(g + ' img')?.naturalWidth === 20",
                                         arg=grid, timeout=5000)
            await self.expect(cards.first.locator("img")).to_be_visible()
            self.assertTrue(await page.evaluate("imgs => imgs.every(i => !i.hasAttribute('src'))", images))
            self.assertLessEqual(sum(g.claimed for g in held), 5)
            if sidebar:
                self.assertTrue(await sidebar.evaluate("node => node.isConnected"))
            await cards.last.scroll_into_view_if_needed()
            await page.wait_for_function("g => document.querySelector(g + ' article:last-child img')?.naturalWidth === 20",
                                         arg=grid)
            for gate in held:
                gate.release.set()
            await page.locator("#poolPrev" if sidebar else "#artistPreviousPage").click()
            await self.expect(cards.first.locator("input")).to_be_checked()
            await page.keyboard.press("Escape")
            await self.expect(page.locator(grid)).to_be_hidden()

    async def test_empty_group_then_move_and_filter_independently_of_favorites(self):
        page = self.page
        await page.locator("#openArtistLibrary").click()
        sidebar = page.locator("#artistSidebar")
        cards = page.locator(".artist-card")
        await self.expect(cards).to_have_count(36)
        new_group = sidebar.get_by_role("button", name="新建自定义分组")
        await new_group.click()
        await page.locator("#artistGroupName").fill("线稿")
        await page.locator("#artistGroupForm button[type=submit]").click()
        group = sidebar.locator(".custom-group-section .group-select").filter(has_text="线稿")
        await self.expect(group).to_be_visible()
        await self.expect(new_group).to_be_focused()
        await group.click()
        await self.expect(page.locator("#artistLibraryGrid .pool-empty")).to_be_visible()
        await self.expect(sidebar.locator('[data-artist-source=""].active')).to_have_count(0)
        await self.expect(page.locator("#artistAppendFiltered")).to_be_disabled()
        await sidebar.locator('[data-artist-source=""]').click()
        await cards.first.locator(".favorite-settings").click()
        await page.locator("#artistGroupTarget").select_option(label="线稿")
        await page.locator("#artistMoveStaged").click()
        await self.expect(group.locator("small")).to_have_text("1")
        await self.expect(cards.first.locator(".favorite-settings")).to_be_focused()
        await group.click()
        await self.expect(cards.locator("h3")).to_have_text(["artist 44"])
        await sidebar.locator('[data-artist-source="favorites"]').click()
        await self.expect(page.locator("#artistLibraryGrid .pool-empty")).to_be_visible()
        await page.locator("#artistClearFilters").click()
        await self.expect(cards).to_have_count(36)

    async def test_series_search_and_wrapping_survive_language_and_reload(self):
        page = self.page
        await page.evaluate("""() => Object.assign(poolViews.character.filters,
            {hair: "floating hair", eye: "hair between eyes"})""")
        await page.locator('[data-manage="character"]').click()
        toggles = page.locator(".character-facet h3 button")
        await self.expect(toggles).to_have_count(5)
        await self.expect(toggles.locator("small")).to_have_count(0)
        self.assertTrue(await toggles.evaluate_all("els => els.every(el => !el.title)"))
        series_option = page.locator('#character-facet-series [data-value="vocaloid"]')
        await series_option.click()
        await self.expect(series_option).to_have_attribute("aria-pressed", "true")
        await self.expect(toggles.nth(1)).to_have_text("作品系列")
        self.assertTrue(await toggles.nth(1).get_attribute("aria-description"))
        await toggles.nth(1).click()
        await self.expect(toggles.nth(1)).to_have_text("作品系列")
        await toggles.nth(1).click()
        await series_option.click()
        await self.expect(series_option).to_have_attribute("aria-pressed", "false")
        await self.expect(page.locator(".character-card").first).to_contain_text("初音未来")
        self.assertEqual(await page.evaluate("() => [currentView().filters.hair, currentView().filters.eye]"), ["", ""])
        self.assertEqual(await toggles.evaluate_all("els => els.map(e=>e.ariaExpanded)"),
                         ["true", "true", "false", "false", "false"])
        series = page.locator("#character-facet-series input")
        await series.fill("story 1")
        await self.expect(page.locator('#character-facet-series [data-value="story_1"]')).to_have_count(0)
        await page.locator(".character-facet-more").click()
        await self.expect(page.locator('#character-facet-series [data-value="story_1"]')).to_be_visible()
        await page.emulate_media(reduced_motion="no-preference")
        await toggles.nth(2).evaluate("b => { b.click(); b.click(); b.click(); }")
        await self.expect(page.locator("#character-facet-hair")).to_be_visible()
        await page.locator("#poolLanguage").select_option("bilingual")
        await self.expect(page.locator(".character-card").first).to_contain_text("初音未来")
        await self.expect(page.locator(".character-card").first).to_contain_text("aqua eyes")
        self.assertTrue(await page.locator(".character-card").evaluate_all("""cards => cards.every(card =>
            [...card.querySelectorAll('strong,small,em')].every(tag =>
              tag.getBoundingClientRect().bottom <= card.getBoundingClientRect().bottom + 1
              && tag.scrollWidth <= tag.clientWidth + 1))"""))
        await page.reload()
        await page.locator('[data-manage="character"]').click()
        await self.expect(toggles.nth(2)).to_have_attribute("aria-expanded", "true")
