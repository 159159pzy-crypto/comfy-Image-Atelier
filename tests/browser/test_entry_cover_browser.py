"""Use actual multipart File objects and both workbenches with an isolated library."""
import importlib
import os
from pathlib import Path
import re
import sys
import unittest

from test_entry_covers import photo

sys.path.insert(0, str(Path(__file__).resolve().parent))
_pools = importlib.import_module("test_single_pool_catalog")
_motifs = importlib.import_module("test_motif_browser")
_fixture = importlib.import_module("test_workbench_races")


def upload(name, color="red"):
    return {"name": name, "mimeType": "image/png", "buffer": photo(color)}


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class CoverBrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile
    open_single = _pools.SinglePoolCatalogTests.open_single
    choose = _pools.SinglePoolCatalogTests.choose
    open_library = _motifs.MotifBrowserTests.open_library

    async def prepare(self, files):
        dialog = self.page.locator("#entryCoverDialog")
        await self.expect(dialog).to_be_visible()
        await dialog.locator("input").set_input_files(files)
        await self.expect(dialog.locator("[data-apply]")).to_be_enabled(timeout=15000)
        return dialog

    async def apply(self, dialog):
        async with self.page.expect_response(lambda r: r.url.endswith("/apply") and "/entry-covers/" in r.url) as done:
            await dialog.locator("[data-apply]").click()
        self.assertEqual((await done.value).status, 200)
        await self.expect(dialog).to_be_hidden()

    async def test_cancel_preview_batch_replace_across_windows_and_workbenches_keeps_drafts(self):
        p = self.page
        await p.locator('[data-manage="background"]').click()
        card = p.locator("#poolGrid article").first
        await self.expect(card).to_have_attribute("data-item-id", "background:room")
        await card.locator(".pool-entry-cover").click()
        dialog = await self.prepare(upload("first.png"))
        await dialog.locator("[data-close]").click()
        self.assertFalse(any(path.endswith("/apply") for _, path in self.requests))
        await self.expect(card.locator("img")).to_have_count(0)
        await card.locator(".pool-entry-cover").click()
        await self.apply(await self.prepare(upload("first.png")))
        image = card.locator(".pool-thumb img")
        await self.expect(image).to_have_attribute("src", re.compile("^/api/entry-covers/[0-9a-f]{64}.webp$"))
        previous = await image.get_attribute("src")
        peer = await self.context.new_page()
        peer.on("pageerror", lambda error: self.page_errors.append(str(error)))
        await peer.goto(self.origin)
        await peer.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await peer.locator('[data-manage="background"]').click()
        peer_image = peer.locator("#poolGrid .pool-thumb img").first
        await self.expect(peer_image).to_have_attribute("src", previous)
        await p.locator("#closePool").click()
        prompt = await self.open_single("handwritten")
        await self.choose("background")
        await self.expect(image).to_have_attribute("src", previous)
        await p.locator("#poolEntryCovers").click()
        dialog = await self.prepare([upload("房间.png", "blue"), upload("001.png"), upload("missing.png")])
        await self.expect(dialog.locator("ol")).to_contain_text("替换个人封面")
        await self.expect(dialog.locator("[role=status]")).to_contain_text("跳过 2")
        await self.expect(peer_image).to_have_attribute("src", previous)
        await self.apply(dialog)
        await self.expect(image).not_to_have_attribute("src", previous)
        await self.expect(image).to_have_attribute("src", re.compile("^/api/entry-covers/"))
        url = await image.get_attribute("src")
        await self.expect(peer_image).to_have_attribute("src", url, timeout=12000)
        await self.expect(prompt).to_have_value("handwritten")
        await p.wait_for_function("document.querySelector('#poolGrid img')?.naturalWidth === 768")
        self.assertEqual(await p.locator("#poolGrid input:checked").count(), 0)
        await peer.close()

    @_fixture.empty_motif_fixture
    async def test_motif_cover_changes_never_replace_an_unsaved_editor(self):
        await self.open_library()
        p = self.page
        await p.locator("#motif-edit-" + self.first["id"]).click()
        await p.locator("#kreaMotifText").fill("unsubmitted line")
        await p.locator("#motifEntryCover").click()
        await self.apply(await self.prepare(upload("private.png")))
        thumbnail = p.locator("#kreaMotifEditorCover img")
        await self.expect(thumbnail).to_have_attribute("src", re.compile("^/api/entry-covers/"))
        await self.expect(p.locator("#kreaMotifText")).to_have_value("unsubmitted line")
        self.assertEqual(self.store.get(self.first["id"])["text"], self.first["text"])
        self.assertEqual(self.store.get(self.first["id"])["entry_revision"], self.first["entry_revision"])
        self.assertFalse(self.store.get(self.second["id"]).get("cover_url"))
        await p.locator('[data-motif-close="kreaMotifEditor"]').first.click()
        await self.expect(p.locator("#kreaMotifList .motif-cover")).to_have_count(1)
        await p.locator("#motifEntryCovers").click()
        dialog = p.locator("#entryCoverDialog")
        await self.expect(dialog).to_be_visible()
        async with p.expect_response(lambda r: r.url.endswith("/api/entry-covers/motif/preview")) as preview:
            await dialog.locator("input[multiple]").set_input_files(upload("Study.png", "blue"))
        self.assertEqual((await preview.value).status, 200)
        await self.expect(dialog.locator("ol")).to_contain_text("名称或别名对应多个词条")
        await self.expect(dialog.locator("[data-apply]")).to_be_disabled()
