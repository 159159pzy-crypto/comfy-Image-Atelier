"""Use the live catalog drawers in an isolated single-workbench Chromium session."""
import importlib
import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

from anima_webui import builtin_pool_loader
from anima_webui.server import CATALOG_KEY

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


async def _create_pool(self, name):
    page = self.page
    await page.locator("#manageCustomPools").click()
    await page.locator("#customPoolName").fill(name)
    await page.locator("#createCustomPool [type=submit]").click()
    drawer = page.locator("#poolDrawer.open")
    await self.expect(drawer).to_be_visible()
    await page.wait_for_function("poolResultContext === poolSelectionContext() && !ui.poolGrid.inert")
    section = await drawer.get_attribute("data-section")
    self.assertRegex(section, r"^pool-[a-f0-9]{32}$")
    return section


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chromium integration")
class SinglePoolCatalogTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile

    async def open_single(self, text=""):
        await self.page.locator("#singleWorkbenchTab").click()
        prompt = self.page.locator("#single_positive_prompt")
        await prompt.fill(text)
        await self.page.locator("#singleFavoriteOpen").click()
        await self.expect(self.page.locator("#poolDrawer.open")).to_be_visible()
        return prompt

    async def choose(self, section):
        await self.page.locator(f'#poolDrawer [data-pool-section="{section}"]').click()
        await self.expect(self.page.locator("#poolDrawer")).to_have_attribute("data-section", section)
        await self.page.wait_for_function("poolResultContext === poolSelectionContext() && !ui.poolGrid.inert")

    async def test_cross_page_category_and_backdrop_keep_text_and_random_draft(self):
        catalog = self.app[CATALOG_KEY]
        entries = [catalog._to_entry("pose", {"id": f"step-{index:02}", "name": f"Display {index:02}",
                   "tags": f"motion {index:02}"}) for index in range(49)]
        catalog._items["pose"] = entries
        catalog._by_id.update({item["id"]: item for item in entries})
        page = self.page
        await page.locator('[data-manage="pose"]').click()
        await self.expect(page.locator("#poolGrid article")).to_have_count(48)
        await page.locator("#poolGrid article label").nth(2).click()
        await page.locator("#closePool").click()
        random_pools = await page.evaluate("JSON.stringify(draft.pools)")
        prompt = await self.open_single("Handwritten")
        await self.choose("pose")
        card = page.locator("#poolGrid article").first
        loras_before = await page.evaluate("readSettings().loras")
        draw_state = self.root / "data" / "pool_draw_state.json"
        draw_before = draw_state.read_bytes() if draw_state.exists() else None
        await self.expect(card).not_to_have_class(re.compile(r"\bselected\b"))
        await card.locator("label").click(position={"x": 3, "y": 5})
        await self.expect(prompt).to_have_value("Handwritten, motion 00")
        await page.locator("#poolNext").click()
        await self.expect(page.locator("#poolGrid article")).to_have_count(1)
        await card.locator("label").click()
        await self.choose("background")
        await card.locator("label").click()
        await self.expect(prompt).to_have_value("Handwritten, motion 00, motion 48, indoors")
        await self.choose("pose")
        await self.expect(card).to_have_class(re.compile(r"\bselected\b"))
        await card.locator("label").click()
        await self.expect(prompt).to_have_value("Handwritten, motion 48, indoors")
        await self.expect(page.locator("#confirmPool")).to_be_hidden()
        await self.expect(page.locator("#selectPage")).to_be_hidden()
        bounds = await page.locator("#poolDrawer").bounding_box()
        outside_x = (page.viewport_size["width"] + bounds["x"] + bounds["width"]) / 2
        await page.mouse.click(outside_x, bounds["y"] + 70)
        await self.expect(page.locator("#poolDrawer.open")).to_have_count(0)
        await page.locator("#singleFavoriteOpen").click()
        await page.locator("#selectedOnly").check()
        await self.expect(page.locator("#poolGrid article.selected")).to_have_count(1)
        await self.expect(card).to_contain_text("Display 48")
        self.assertEqual(await page.evaluate("readSettings().loras"), loras_before)
        self.assertEqual(draw_state.read_bytes() if draw_state.exists() else None, draw_before)
        await page.keyboard.press("Escape")
        await page.locator("#randomWorkbenchTab").click()
        self.assertEqual(await page.evaluate("JSON.stringify(draft.pools)"), random_pools)

    async def test_favorite_group_custom_edits_and_artist_cards_are_independent_of_insertion(self):
        client = self.context.request
        result = await client.post(self.origin + "/api/custom-prompts", data={
            "section": "pose", "model_profile": "anima", "title": "Window Study", "prompt": "looking outside",
        })
        self.assertTrue(result.ok, await result.text())
        result = await client.put(self.origin + "/api/favorites/artist/item?model_profile=anima", data={
            "name": "studio_ink", "nickname": "工作室画师", "favorite": True,
        })
        self.assertTrue(result.ok, await result.text())
        page = self.page
        prompt = await self.open_single("Original text")
        await self.choose("pose")
        card = page.locator("#poolGrid article").filter(has_text="Window Study")
        await card.locator(".favorite-toggle").click()
        await self.expect(card.locator(".favorite-toggle")).to_have_attribute("aria-label", "取消收藏")
        await page.get_by_role("button", name="新建收藏分组").click()
        await page.locator("#groupName").fill("References")
        await page.locator("#saveGroupButton").click()
        await self.expect(page.locator("#groupDialog")).to_be_hidden()
        await card.locator(".favorite-settings").click()
        await page.locator("#favoriteGroups label").filter(has_text="References").locator("input").check()
        await page.locator("#favoriteForm button[type=submit]").click()
        await self.expect(page.locator("#favoriteDialog")).to_be_hidden()
        await self.expect(prompt).to_have_value("Original text")
        await card.locator("label").click()
        await self.expect(prompt).to_have_value("Original text, looking outside")
        await card.locator(".item-edit").click()
        await page.locator("#customPrompt").fill("looking through glass")
        await self.expect(page.locator("#promptEditorSuggestions [role=option]").first).to_be_visible()
        async with page.expect_response(lambda response: response.request.method == "PUT" and
                                        "/api/custom-prompts/" in response.url) as saved:
            await page.locator("#customForm button[type=submit]").click()
        self.assertTrue((await saved.value).ok)
        await self.expect(page.locator("#customDialog")).to_be_hidden()
        await self.expect(card).to_have_class(re.compile(r"\bselected\b"))
        await self.expect(prompt).to_have_value("Original text, looking outside")
        await card.locator("label").click()
        await self.expect(prompt).to_have_value("Original text")
        await self.choose("artist")
        artist = page.locator("#poolGrid article").filter(has_text="工作室画师")
        await artist.locator("label").click()
        await self.expect(prompt).to_have_value("Original text, @studio_ink")
        await artist.locator(".favorite-settings").click()
        await page.locator("#favoriteNickname").fill("Ink Studio")
        await page.locator("#favoriteForm button[type=submit]").click()
        await self.expect(page.locator("#poolGrid article.selected")).to_contain_text("Ink Studio")
        await page.locator("#poolSearch").fill("studio_ink")
        await self.expect(page.locator("#poolGrid article")).to_have_count(1)
        await page.locator("#poolGrid .favorite-toggle").click()
        await self.expect(page.locator("#poolGrid article")).to_have_count(0)
        await self.expect(prompt).to_have_value("Original text, @studio_ink")
        self.assertNotIn(("GET", "/api/custom-groups/artist"), self.requests)

        await page.keyboard.press("Escape")
        await page.locator("#randomWorkbenchTab").click()
        await page.locator('[data-manage="pose"]').click()
        await self.expect(card.locator(".favorite-toggle")).to_have_attribute("aria-label", "取消收藏")
        await card.locator(".favorite-settings").click()
        await self.expect(page.locator("#favoriteGroups label").filter(has_text="References").locator("input")).to_be_checked()
        await page.keyboard.press("Escape")
        await card.locator(".item-edit").click()
        await self.expect(page.locator("#customPrompt")).to_have_value("looking through glass")
        await page.keyboard.press("Escape")
        await card.locator(".favorite-toggle").click()
        await self.expect(card.locator(".favorite-toggle")).to_have_attribute("aria-label", "加入收藏")
        await page.locator("#closePool").click()
        await page.locator("#singleWorkbenchTab").click()
        await page.locator("#singleFavoriteOpen").click()
        await self.choose("pose")
        await self.expect(card.locator(".favorite-toggle")).to_have_attribute("aria-label", "加入收藏")
        await self.expect(prompt).to_have_value("Original text, @studio_ink")

    async def test_krea_people_and_clothing_use_the_anima_catalog_and_raw_prompt(self):
        await self.switch_profile("krea2")
        requests = []
        self.page.on("request", lambda req: requests.append(req.post_data_json) if
                     req.method == "POST" and "/api/pools/" in req.url and req.url.endswith("/query") else None)
        prompt = await self.open_single()
        page = self.page
        card = page.locator("#poolGrid article").first
        await card.locator("label").click()
        await self.expect(prompt).to_have_value("alpha, 1girl")
        await self.choose("clothing")
        await card.locator("label").click()
        await self.expect(prompt).to_have_value("alpha, 1girl\nred coat")
        await self.expect(page.locator("#kreaPoolDrawer")).to_have_count(0)
        self.assertEqual(await page.evaluate("document.elementFromPoint(innerWidth - 8, innerHeight / 2).id"),
                         "drawerBackdrop")
        self.assertTrue(any(req.get("krea_cast") is True and req.get("model_profile") == "anima" for req in requests))
        await card.locator(".favorite-toggle").click()
        await self.expect(card.locator(".favorite-toggle")).to_have_attribute("aria-label", "取消收藏")
        await self.expect(prompt).to_have_value("alpha, 1girl\nred coat")
        self.assertNotIn(("POST", "/api/prompt-pools/items/ensure-many"), self.requests)

    async def test_shared_natural_text_edit_preserves_tags_favorites_and_selection(self):
        page = self.page
        await self.switch_profile("krea2")
        for button, description in (("kreaCastCharacters", "A traveler with sapphire-blue hair."),
                                    ("kreaCastClothing", "A red wool coat with brass buttons.")):
            await page.locator("#" + button).click()
            row = page.locator("#poolGrid article").first
            edit = row.get_by_role("button", name="编辑自然语言适配正文")
            await self.expect(edit).to_be_visible()
            await row.locator(".favorite-toggle").click()
            await self.expect(row.locator(".favorite-toggle")).to_have_attribute("aria-label", "取消收藏")
            await row.get_by_role("checkbox").uncheck()
            await edit.click()
            natural = page.get_by_label("Krea 2 / MOSS 自然语言适配正文")
            await self.expect(natural).to_be_focused()
            self.assertTrue(await page.locator("#customPrompt").evaluate("e => e.readOnly"))
            raw = await page.locator("#customPrompt").input_value()
            await natural.fill(description)
            async with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/api/catalog/natural-text")) as put:
                await page.locator("#saveCustomEntry").click()
            self.assertTrue((await put.value).ok)
            await self.expect(page.locator("#customDialog")).to_be_hidden()
            await self.expect(row.get_by_role("checkbox")).not_to_be_checked()
            await self.expect(row.locator(".favorite-toggle")).to_have_attribute("aria-label", "取消收藏")
            await self.expect(edit).to_be_focused()
            await page.locator("#confirmPool").click()

            section = "character" if button.endswith("Characters") else "clothing"
            if section == "character":
                await self.switch_profile("anima")
                await page.locator(f'[data-manage="{section}"]').click()
            else:
                await self.switch_profile("moss_image")
                await page.locator("#mossPromptSource").select_option("krea_cards")
                await page.locator("#" + button).click()
            await edit.click()
            await self.expect(natural).to_have_value(description)
            await self.expect(page.locator("#customPrompt")).to_have_value(raw)
            await natural.fill("")
            async with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/api/catalog/natural-text")) as cleared:
                await page.locator("#saveCustomEntry").click()
            self.assertEqual((await (await cleared.value).json())["item"].get("natural_text", ""), "")
            await self.expect(page.locator("#customDialog")).to_be_hidden()
            await page.locator("#confirmPool").click()
            await self.switch_profile("krea2")

        await page.locator("#kreaCastClothing").click()
        await page.locator("#addCustom").click()
        await page.locator("#customTitle").fill("Olive jacket")
        await page.locator("#customPrompt").fill("olive jacket")
        await page.locator("#customNaturalText").fill("An olive jacket with a high collar.")
        await page.locator("#saveCustomEntry").click()
        custom = page.locator("#poolGrid article").filter(has_text="Olive jacket")
        await self.expect(custom).to_be_visible()
        await custom.get_by_role("checkbox").uncheck()
        await custom.locator(".item-edit").click()
        await self.expect(page.locator("#customNaturalText")).to_have_value("An olive jacket with a high collar.")
        await page.locator("#customNaturalText").fill("")
        await page.locator("#saveCustomEntry").click()
        await self.expect(page.locator("#customDialog")).to_be_hidden()
        await self.expect(custom.get_by_role("checkbox")).not_to_be_checked()
        await custom.locator(".item-edit").click()
        await self.expect(page.locator("#customNaturalText")).to_have_value("")
        await self.expect(page.locator("#customPrompt")).to_have_value("olive jacket")

    async def test_single_and_random_tag_and_motif_drawers_have_identical_bounds(self):
        page = self.page
        widths = (1440, 800, 390)

        async def bounds(selector):
            drawer = page.locator(selector)
            await self.expect(drawer).to_be_visible()
            results = {}
            for width in widths:
                await page.set_viewport_size({"width": width, "height": 844})
                await drawer.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                viewport, client_width = await page.evaluate("[innerWidth, document.documentElement.clientWidth]")
                self.assertEqual(viewport, width)
                results[width] = (await drawer.bounding_box(), client_width)
            await page.set_viewport_size({"width": 1440, "height": 844})
            return results

        await self.switch_profile("krea2")
        await page.locator("#kreaCastCharacters").click()
        random_tags = await bounds("#poolDrawer.open")
        await page.locator("#closePool").click()
        await page.locator("#openKreaMotifs").click()
        random_motifs = await bounds("#kreaMotifsDialog[open]")
        await page.locator("#kreaMotifsDialog .drawer-header [data-motif-close]").click()
        await self.open_single()
        single_tags = await bounds("#poolDrawer.open")
        await page.locator('[data-pool-section="motif"]').click()
        single_motifs = await bounds("#kreaMotifsDialog[open]")
        for width in widths:
            box, client_width = random_tags[width]
            right_gap = client_width - box["x"] - box["width"]
            with self.subTest(viewport=width, client_width=client_width, right_gap=right_gap, box=box):
                self.assertEqual(single_tags[width], random_tags[width])
                self.assertEqual(single_motifs[width], random_motifs[width])
                self.assertEqual(random_motifs[width], random_tags[width])
                self.assertEqual(right_gap, {1440: 12, 800: 8, 390: 0}[width])
                if width == 390:
                    self.assertEqual(box, {"x": 0, "y": 0, "width": 390, "height": 844})

    async def test_animated_category_switch_keeps_drawer_navigation_and_backdrop_stationary(self):
        page = self.page
        await page.emulate_media(reduced_motion="no-preference")
        await self.switch_profile("krea2")
        await self.open_single("Keep this text")
        await page.wait_for_function("ui.poolDrawer.dataset.motionState === 'open'")
        self.assertFalse(await page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches"))

        # Arm the recorder at the real click. Waiting for click() to return can miss the first paint.
        async def sample_switch(section):
            await page.evaluate("""() => {
              function layerOpacity(element, pseudo = null) {
                if (!element || element.hidden || (pseudo && !element.matches(':modal'))) return 0;
                const style = getComputedStyle(element, pseudo);
                if (style.display === 'none' || style.visibility === 'hidden') return 0;
                const rgba = style.backgroundColor.match(/[\\d.]+/g);
                return Number(style.opacity) * Number(rgba?.[3] ?? 1);
              }
              function sample() {
                const nav = document.querySelector('.single-pool-navigation');
                const host = nav?.closest('.pool-drawer');
                const rect = host?.getBoundingClientRect();
                const background = document.getElementById('singleFavoriteOpen').getBoundingClientRect();
                const native = layerOpacity(document.querySelector('dialog.pool-drawer:modal'), '::backdrop');
                const veil = layerOpacity(document.getElementById('drawerBackdrop'));
                const hit = document.elementFromPoint(innerWidth - 4, innerHeight / 2);
                return { box: rect ? [rect.x, rect.y, rect.width, rect.height] : [],
                  navY: nav?.getBoundingClientRect().y, shade: 1 - (1 - native) * (1 - veil),
                  shielded: Boolean(hit?.matches('.drawer-backdrop, dialog:modal')),
                  focused: Boolean(host?.contains(document.activeElement)),
                  background: [background.x, background.y, scrollX, scrollY] };
              }
              window.categorySwitchFrames = new Promise(resolve => {
                document.addEventListener('click', () => {
                  const baseline = sample(), frames = [], start = performance.now();
                  function frame(now) {
                    frames.push(sample());
                    if (now - start < 500 || frames.length < 12) requestAnimationFrame(frame);
                    else resolve({ baseline, frames });
                  }
                  requestAnimationFrame(frame);
                }, { capture: true, once: true });
              });
            }""")
            await page.locator(f'.single-pool-navigation [data-pool-section="{section}"]').click()
            result = await page.evaluate("window.categorySwitchFrames")
            await self.expect(page.locator(f'.single-pool-navigation [data-pool-section="{section}"]')).to_have_attribute("aria-pressed", "true")
            return result["baseline"], result["frames"]

        # Record both directions even if one direction drifts.
        for section in ("motif", "clothing"):
            baseline, frames = await sample_switch(section)
            with self.subTest(section=section):
                self.assertTrue(all(len(frame["box"]) == 4 for frame in frames), "The visible drawer vanished")
                drift = max(abs(value - initial) for frame in frames
                            for value, initial in zip(frame["box"], baseline["box"]))
                nav_drift = max(abs(frame["navY"] - baseline["navY"]) for frame in frames)
                shade_drift = max(abs(frame["shade"] - baseline["shade"]) for frame in frames)
                self.assertLessEqual(drift, 1, f"Drawer drift {drift:.2f}px, navigation {nav_drift:.2f}px, backdrop alpha change {shade_drift:.3f}")
                self.assertLessEqual(nav_drift, 1, "The category row moved vertically")
                self.assertGreater(baseline["shade"], 0.1)
                self.assertLessEqual(shade_drift, 0.025, "The backdrop flashed or darkened during the switch")
                self.assertTrue(all(frame["shielded"] for frame in frames), "Backdrop stopped receiving pointer events")
                self.assertTrue(all(frame["focused"] for frame in frames), "Focus escaped to the workbench")
                self.assertTrue(all(frame["background"] == baseline["background"] for frame in frames), "Background scrolled")
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("Keep this text")

    async def test_mobile_moss_rapid_switches_preserve_scrolled_navigation_and_button_focus(self):
        page = self.page
        # Keep this a real overflow case even with just four built-in tag pools.
        await _create_pool(self, "构图与光影效果")
        await page.locator("#closePool").click()
        await self.switch_profile("moss_image")
        await page.emulate_media(reduced_motion="no-preference")
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.locator("#singleWorkbenchTab").click()
        await page.locator("#singleFavoriteOpen").click()
        nav = page.locator(".single-pool-navigation")
        motif = nav.locator('[data-pool-section="motif"]')
        await self.expect(motif).to_be_visible()
        await page.wait_for_function("document.querySelector('.single-pool-navigation').closest('.pool-drawer').dataset.motionState === 'open'")
        dimensions = await nav.evaluate("""nav => {
          nav.scrollLeft = nav.scrollWidth;
          return [nav.clientWidth, nav.scrollWidth, nav.scrollLeft];
        }""")
        self.assertGreater(dimensions[1], dimensions[0], "MOSS categories must exercise real horizontal overflow")
        self.assertGreater(dimensions[2], 0)
        await self.expect(motif).to_have_attribute("aria-pressed", "true")
        coords = {}
        for section in ("artist", "motif"):
            button = nav.locator(f'[data-pool-section="{section}"]')
            bounds = await button.bounding_box()
            coords[section] = (bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
            self.assertTrue(await page.evaluate(
                "([x,y,key]) => document.elementFromPoint(x,y)?.closest('button')?.dataset.poolSection === key",
                [*coords[section], section]))
        await page.evaluate("""() => {
          window.mossCategoryClicks = [];
          document.addEventListener('click', event => {
            if (!event.isTrusted || !event.target.closest('[data-pool-section]')) return;
            const nav = document.querySelector('.single-pool-navigation');
            window.mossCategoryClicks.push({ time: performance.now(),
              selected: nav.querySelector('[aria-pressed="true"]').dataset.poolSection,
              focused: document.activeElement.dataset.poolSection,
              scroll: nav.scrollLeft, bodyWidth: document.documentElement.scrollWidth });
          });
        }""")
        # Send native clicks without intervening locator checks or auto-scroll.
        # Document's bubbling listener samples each click after the navigation handler.
        sections = ("artist", "motif") * 4
        mouse = await self.context.new_cdp_session(page)
        try:
            for section in sections:
                x, y = coords[section]
                for event_type, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
                    await mouse.send("Input.dispatchMouseEvent", {
                        "type": event_type, "x": x, "y": y, "button": "left", "buttons": buttons, "clickCount": 1,
                    })
        finally:
            await mouse.detach()
        states = await page.evaluate("window.mossCategoryClicks")
        self.assertEqual(len(states), len(sections))
        for section, state in zip(sections, states):
            self.assertEqual(state["selected"], section, state)
            self.assertEqual(state["focused"], section, state)
            self.assertEqual(state["scroll"], dimensions[2], state)
            self.assertEqual(state["bodyWidth"], 390, state)
        # Native dialog close events and previous catalog loads can finish later.
        await self.expect(page.locator("#kreaMotifsDialog[open] #kreaMotifList article").first).to_be_visible()
        await self.expect(motif).to_be_focused()
        self.assertEqual(await nav.evaluate("nav => nav.scrollLeft"), dimensions[2])

@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chromium integration")
class PackagedPoolBrowserTests(unittest.IsolatedAsyncioTestCase):
    """Packaged poses in the live drawer."""

    async def asyncSetUp(self):
        loader = builtin_pool_loader.load_pool_default
        real = getattr(loader, "__wrapped__", loader)
        with patch.object(builtin_pool_loader, "load_pool_default", real):
            await _fixture.WorkbenchRaceTests.asyncSetUp(self)

    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile

    async def open_random_pool(self, section):
        page = self.page
        await page.locator(f'[data-manage="{section}"]').click()
        await self.expect(page.locator("#poolDrawer.open")).to_be_visible()
        await self.expect(page.locator("#poolDrawer")).to_have_attribute("data-section", section)
        await page.wait_for_function("poolResultContext === poolSelectionContext() && !ui.poolGrid.inert")

    async def test_pose_rating_column_filters_packaged_poses(self):
        page = self.page
        await self.open_random_pool("pose")
        await self.expect(page.locator("#poolMeta")).to_contain_text("匹配 636 项")
        rating = page.locator("#poolSidebar .facet-section").filter(has_text="姿势分级")
        await self.expect(rating).to_be_visible()
        buttons = rating.locator("button")
        await self.expect(buttons).to_have_count(5)
        await self.expect(buttons.nth(0)).to_contain_text("1级 全年齢")
        await self.expect(buttons.nth(4)).to_contain_text("5级 R-18(硬派)")
        await buttons.nth(0).click()
        await page.wait_for_function("poolResultContext === poolSelectionContext() && !ui.poolGrid.inert && poolItems.length > 0")
        await self.expect(page.locator("#poolMeta")).to_contain_text("匹配 131 项")
        await self.expect(page.locator("#poolPageLabel")).to_have_text("1 / 3")
        await self.expect(buttons.nth(0)).to_have_class(re.compile(r"\bactive\b"))
        await page.locator("#poolGrid article").first.locator("label").click()
        await self.expect(page.locator("#poolSelectionLabel")).to_contain_text("已选择 · 1 项")
        selected = await page.evaluate("draft.pools.pose.ids")
        self.assertEqual(len(selected), 1)
        self.assertTrue(selected[0].startswith("pose:atelier-pose-L1-"), selected)
        await page.locator("#closePool").click()


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chromium integration")
class CustomPoolBrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown

    async def test_custom_pool_manual_entry_filters_and_single_insertion(self):
        page = self.page
        self.assertEqual(await page.evaluate("SECTIONS"), ["character", "clothing", "pose", "background"])
        section = await _create_pool(self, "光影")
        await page.locator("#addCustom").click()
        await page.locator("#customTitle").fill("灯光")
        await page.locator("#customSubtitle").fill("试验")
        await page.locator("#customPoolCategories").fill("室内，户外")
        await page.locator("#customPoolTraits").fill("明亮, 暖色")
        await page.locator("#customPrompt").fill("warm light")
        await page.locator("#saveCustomEntry").click()
        await self.expect(page.locator("#customDialog")).not_to_be_visible()
        await self.expect(page.locator("#poolGrid article")).to_have_count(1)
        await page.locator("#closePool").click()
        self.assertEqual(await page.evaluate("id => [draft.modes[id], draft.counts[id]]", section), ["off", 1])
        original = await page.evaluate("JSON.stringify(draft.pools)")
        await page.locator("#singleWorkbenchTab").click()
        prompt = page.locator("#single_positive_prompt")
        await prompt.fill("Handwritten")
        await page.locator("#singleFavoriteOpen").click()
        await self.expect(page.locator("#poolDrawer.open")).to_be_visible()
        await page.locator(f'#poolDrawer [data-pool-section="{section}"]').click()
        await page.wait_for_function("poolResultContext === poolSelectionContext() && !ui.poolGrid.inert")
        for value in ["室内", "户外", "明亮", "暖色"]:
            await self.expect(page.locator("#poolSidebar .facet-section button").filter(has_text=value).first).to_be_visible()
        card = page.locator("#poolGrid article").filter(has_text="灯光")
        await card.locator("label").click()
        await self.expect(prompt).to_have_value("Handwritten, warm light")
        self.assertNotIn("custom_pools", await page.evaluate("readSettings()"))
        await page.keyboard.press("Escape")
        await page.locator("#randomWorkbenchTab").click()
        self.assertEqual(original, await page.evaluate("JSON.stringify(draft.pools)"))
        self.assertTrue(any(path.endswith(f"/api/pools/{section}/query") for method, path in self.requests))
        await page.locator("#singleWorkbenchTab").click()
        await page.locator("#singleFavoriteOpen").click()
        await self.expect(page.locator("#poolDrawer.open")).to_have_attribute("data-section", section)
        await page.wait_for_function("poolOpening === null && !ui.poolGrid.inert")
        # Simulate a directory change made outside of this browser context.
        await page.evaluate("""async id => {
            const path = '/api/custom-pools/' + id;
            const {impact_revision} = await request(path + '/impact');
            await request(path + '/delete', {method:'POST', body:JSON.stringify({
                revision:config.pool_revision, impact_revision})});
        }""", section)
        await page.evaluate("window.dispatchEvent(new Event('focus'))")
        await self.expect(page.locator("#poolDrawer.open")).to_have_count(0)
        await self.expect(prompt).to_have_value("Handwritten, warm light")
        self.assertEqual(await page.evaluate("id => SinglePoolText.ids('anima', id)", section), [])

    async def test_custom_pool_directory_reorder_focus_rename_delete_and_recreate(self):
        page = self.page
        a = await _create_pool(self, "光影")
        await page.locator("#closePool").click()
        b = await _create_pool(self, "风格")
        await page.locator("#closePool").click()
        await page.locator(f'[data-section="{a}"] [data-mode="fixed"]').click()
        field = page.locator(f'[data-fixed="{a}"]')
        await field.fill("unpublished draft")
        await field.evaluate("field => field.setSelectionRange(3, 8)")
        peer = await self.context.new_page()
        peer.on("pageerror", lambda error: self.page_errors.append(str(error)))
        await peer.goto(self.origin)
        await peer.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await peer.locator("#manageCustomPools").click()
        row = peer.locator(f'#customPoolList [data-pool-id="{a}"]')
        grip = row.locator("[data-action=drag]")
        await grip.press("ArrowDown")
        await self.expect(grip).to_be_focused()
        await page.wait_for_function("id => SECTIONS.at(-1) === id", arg=a)
        await self.expect(field).to_be_focused()
        self.assertEqual(await field.evaluate("f => [f.selectionStart, f.selectionEnd]"), [3, 8])
        other = peer.locator(f'#customPoolList [data-pool-id="{b}"]')
        await grip.drag_to(other)
        await page.wait_for_function("id => SECTIONS.at(-1) === id", arg=b)
        await row.locator("[data-action=down]").click()
        await page.wait_for_function("id => SECTIONS.at(-1) === id", arg=a)
        await row.locator("[data-action=rename]").click()
        name = "<灯光> & " + "长" * 50
        await row.locator("input").fill(name)
        # A stale save refreshes the directory but must preserve the local edit.
        await page.evaluate("""id => request('/api/custom-pools/' + id + '/rename', {
            method:'POST', body:JSON.stringify({revision:config.pool_revision, name:'外部改名'})})""", a)
        await row.locator("input").press("Enter")
        await self.expect(peer.locator("#customPoolFeedback.error")).to_be_visible()
        await self.expect(row.locator("input")).to_have_value(name)
        await self.expect(row.locator("input")).to_be_focused()
        await row.locator("input").press("Enter")
        await self.expect(row.locator("[data-name]")).to_have_text(name)
        await self.expect(page.locator(f'[data-section="{a}"] .dimension-heading strong')).to_have_text(name)
        await self.expect(field).to_have_value("unpublished draft")
        self.assertEqual(await page.evaluate("readSettings().custom_pools"), [{"id": b, "name": "风格"}, {"id": a, "name": name}])
        await peer.set_viewport_size({"width": 390, "height": 844})
        self.assertTrue(await peer.locator("#customPoolList").evaluate("l => l.scrollWidth <= l.clientWidth"))
        controls = row.locator("[data-action=up], [data-action=down], [data-action=rename], [data-action=delete]")
        self.assertEqual(await controls.evaluate_all("nodes => new Set(nodes.map(n => n.offsetTop)).size"), 1)
        await row.locator("[data-action=delete]").click()
        await self.expect(peer.locator("#deletePoolSummary")).to_contain_text("0 个词条")
        await page.evaluate("""id => request('/api/custom-prompts', {
            method:'POST', body:JSON.stringify({section:id, model_profile:'anima', title:'新词', prompt:'rays'})})""", a)
        await peer.locator("#deletePoolDialog [type=submit]").click()
        await self.expect(peer.locator("#customPoolFeedback.error")).to_contain_text("重新核对")
        await self.expect(field).to_have_value("unpublished draft")
        await row.locator("[data-action=delete]").click()
        await self.expect(peer.locator("#deletePoolSummary")).to_contain_text("1 个词条")
        await peer.locator("#deletePoolDialog [type=submit]").click()
        await self.expect(field).to_have_count(0)
        self.assertFalse(await page.evaluate("id => id in draft.modes || id in draft.pools || id in draft.fixed", a))
        new_id = await _create_pool(self, name)
        self.assertNotEqual(new_id, a)
        self.assertEqual(await page.evaluate("id => [draft.modes[id], draft.fixed[id]]", new_id), ["off", ""])
        await peer.close()

    async def test_storage_refresh_cannot_silently_overwrite_a_concurrent_rename(self):
        page = self.page
        section = await _create_pool(self, "光影")
        await page.locator("#closePool").click()
        await page.locator("#manageCustomPools").click()
        selector = f'#customPoolList [data-pool-id="{section}"]'
        row = page.locator(selector)
        await row.locator("[data-action=rename]").click()
        await row.locator("input").fill("本地命名")
        peer = await self.context.new_page()
        try:
            await peer.goto(self.origin)
            await peer.wait_for_function("typeof initialized !== 'undefined' && initialized")
            await peer.locator("#manageCustomPools").click()
            other = peer.locator(selector)
            await other.locator("[data-action=rename]").click()
            await other.locator("input").fill("另一窗口")
            await other.locator("input").press("Enter")
            await self.expect(row.locator("[data-name]")).to_have_text("另一窗口")
            await row.locator("input").press("Enter")
            await self.expect(page.locator("#customPoolFeedback.error")).to_contain_text("另一窗口")
            await self.expect(row.locator("input")).to_have_value("本地命名")
            await self.expect(row.locator("input")).to_be_focused()
            await self.expect(other.locator("[data-name]")).to_have_text("另一窗口")
            await row.locator("[data-action=save]").click()
            await self.expect(other.locator("[data-name]")).to_have_text("本地命名")
        finally:
            await peer.close()

    async def test_rename_updates_open_drawer_labels_without_resetting_forms(self):
        page = self.page
        section = await _create_pool(self, "光影")

        async def rename(name):
            await page.evaluate("""async ([id, name]) => {
                await request('/api/custom-pools/' + id + '/rename', {
                    method:'POST', body:JSON.stringify({revision:config.pool_revision, name})});
                window.dispatchEvent(new Event('focus'));
            }""", [section, name])
            await self.expect(page.locator("#poolTitle")).to_have_text(name + "池")
            all_items = page.locator("#poolSidebar .collections .favorite-all-row .group-select span")
            await self.expect(all_items).to_have_text("全部" + name)

        async def check_long_name(dialog):
            original = page.viewport_size
            await page.set_viewport_size({"width": 390, "height": 844})
            await rename("W" * 64)
            self.assertTrue(await page.locator(dialog).evaluate("d => d.scrollWidth <= d.clientWidth"))
            await page.set_viewport_size(original)

        await page.locator("#importCustom").click()
        await check_long_name("#importDialog")
        await rename("光线")
        await self.expect(page.locator("#importHint")).to_contain_text("目标池为「光线」")
        await page.locator("#importFile").set_input_files({
            "name": "old.json", "mimeType": "application/json",
            "buffer": b'{"items":[{"section":"expression","title":"Smile","prompt":"smiling"}]}',
        })
        await self.expect(page.locator("#importHint")).to_contain_text("old.json · 已完成校验")
        await page.locator("#importBundleName").fill("保持未提交内容")
        await rename("微光")
        await self.expect(page.locator("#importDialogTitle")).to_have_text("微光池批量导入")
        await self.expect(page.locator("#importHint")).to_contain_text("old.json · 已完成校验")
        await self.expect(page.locator("#importBundleName")).to_have_value("保持未提交内容")
        await page.locator("#commitImport").click()
        await self.expect(page.locator("#importDialog")).not_to_be_visible()
        await page.locator("#poolGrid article label").click()
        await page.locator("#favoriteSelection").click()
        await page.locator("#favoriteSelectionGroupName").fill("保留的分组名")
        await check_long_name("#favoriteSelectionDialog")
        await rename("新名")
        await self.expect(page.locator("#favoriteSelectionTitle")).to_contain_text("新名池")
        await self.expect(page.locator("#favoriteSelectionSummary")).to_contain_text("当前新名池已选择的 1 项")
        await self.expect(page.locator("#favoriteSelectionGroupName")).to_have_value("保留的分组名")

    async def test_custom_pool_is_shared_only_by_anima_and_moss_tags(self):
        page = self.page
        section = await _create_pool(self, "光影")
        await page.locator("#closePool").click()
        await page.locator(f'[data-section="{section}"] [data-mode="fixed"]').click()
        field = page.locator(f'[data-fixed="{section}"]')
        await field.fill("deep colors")
        await field.blur()
        for profile, source, tags in [("moss_image", "anima_tags", True), ("moss_image", "krea_cards", False),
                                      ("krea2", "", False), ("anima", "", True)]:
            if await page.evaluate("currentProfile()") != profile:
                await self.switch_profile(profile)
            if source:
                await page.locator("#mossPromptSource").select_option(source)
            settings = await page.evaluate("readSettings()")
            self.assertEqual(tags, await page.locator("#manageCustomPools").is_visible())
            self.assertEqual(tags, "custom_pools" in settings)
            if tags:
                self.assertEqual(settings["fixed_" + section], "deep colors")
            else:
                self.assertNotIn("fixed_" + section, settings)
                self.assertNotIn(section, settings.get("pools", {}))
