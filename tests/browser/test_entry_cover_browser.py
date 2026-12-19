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

    async def test_custom_editor_previews_locally_and_cancel_restores_the_original(self):
        p = self.page
        await p.locator('[data-manage="background"]').click()
        await self.expect(p.locator("#poolGrid article")).to_have_count(1)
        await self.expect(p.locator(".pool-entry-cover")).to_have_count(0)
        await p.locator("#addCustom").click()
        await p.locator("#customTitle").fill("A garden")
        await p.locator("#customPrompt").fill("a garden")
        editor = p.locator("#customDialog")
        image = editor.locator(".entry-image img")
        chooser = editor.locator("input[type=file]")
        await chooser.set_input_files(upload("garden.png"))
        await self.expect(image).to_have_attribute("src", re.compile("^blob:"))
        self.assertFalse(any(method == "POST" and path == "/api/custom-prompts" for method, path in self.requests))
        await p.locator("#saveCustomEntry").click()
        await self.expect(editor).to_be_hidden()
        card = p.locator("#poolGrid article").filter(has_text="A garden")
        thumbnail = card.locator("img")
        await self.expect(thumbnail).to_have_attribute("src", re.compile("^/api/entry-covers/"))
        original = await thumbnail.get_attribute("src")
        await card.locator("label").click()
        await self.expect(card.locator("input")).not_to_be_checked()
        await card.locator(".item-edit").click()
        await self.expect(image).to_have_attribute("src", original)
        await chooser.set_input_files(upload("changed.png", "blue"))
        await self.expect(image).to_have_attribute("src", re.compile("^blob:"))
        await p.locator("#cancelCustom").click()
        await self.expect(editor).to_be_hidden()
        await card.locator(".item-edit").click()
        await self.expect(image).to_have_attribute("src", original)
        await chooser.set_input_files(upload("changed.png", "blue"))
        await p.locator("#saveCustomEntry").click()
        await self.expect(editor).to_be_hidden()
        await self.expect(thumbnail).not_to_have_attribute("src", original)
        await self.expect(card.locator("input")).not_to_be_checked()
        await p.locator("#closePool").click()
        await p.locator('[data-manage="clothing"]').click()
        await p.locator("#poolGrid .item-edit").first.click()
        await self.expect(editor.locator(".entry-image")).to_be_hidden()

    async def prepare(self, files):
        dialog = self.page.locator("#importDialog")
        await self.expect(dialog).to_be_visible()
        await dialog.get_by_role("button", name="批量配图").click()
        await self.expect(dialog.locator("#importBundleName")).to_be_hidden()
        await dialog.locator("input[multiple]").set_input_files(files)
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
        await self.expect(p.locator("#poolEntryCovers")).to_have_count(0)
        await p.locator("#addCustom").click()
        await p.locator("#customTitle").fill("房间")
        await p.locator("#customPrompt").fill("reading room")
        await p.locator("#saveCustomEntry").click()
        card = p.locator('#poolGrid article[data-item-id^="custom:"]')
        await self.expect(card).to_have_count(1)
        await p.locator("#importCustom").click()
        dialog = await self.prepare(upload("房间.png"))
        await dialog.locator("#cancelImport").click()
        self.assertFalse(any(path.endswith("/apply") for _, path in self.requests))
        await self.expect(card.locator("img")).to_have_count(0)
        await p.locator("#importCustom").click()
        await self.apply(await self.prepare(upload("房间.png")))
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
        await p.locator("#importCustom").click()
        dialog = await self.prepare([upload("房间.png", "blue"), upload("001.png"), upload("missing.png")])
        await self.expect(dialog.locator(".cover-import ol")).to_contain_text("替换个人封面")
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
    async def test_motif_cover_is_saved_only_with_the_editor_and_shares_its_import_surface(self):
        await self.open_library()
        p = self.page
        await p.locator("#motif-edit-" + self.first["id"]).click()
        await p.locator("#kreaMotifText").fill("unsubmitted line")
        chooser = p.locator("#kreaMotifEditor input[type=file]")
        await self.expect(chooser).to_have_count(1)
        await chooser.set_input_files(upload("private.png"))
        thumbnail = p.locator("#kreaMotifEditor .entry-image img")
        await self.expect(thumbnail).to_have_attribute("src", re.compile("^blob:"))
        await self.expect(p.locator("#kreaMotifText")).to_have_value("unsubmitted line")
        self.assertEqual(self.store.get(self.first["id"])["text"], self.first["text"])
        self.assertEqual(self.store.get(self.first["id"])["entry_revision"], self.first["entry_revision"])
        self.assertFalse(self.store.get(self.second["id"]).get("cover_url"))
        await p.locator('[data-motif-close="kreaMotifEditor"]').first.click()
        await self.expect(p.locator("#kreaMotifList .motif-cover")).to_have_count(0)
        await p.locator("#motif-edit-" + self.first["id"]).click()
        await self.expect(thumbnail).to_be_hidden()
        await chooser.set_input_files(upload("private.png"))
        await p.locator("#kreaMotifSave").click()
        await self.expect(p.locator("#kreaMotifList .motif-cover")).to_have_count(1)
        await p.locator("#kreaMotifImport").click()
        dialog = p.locator("#kreaMotifImportDialog")
        await self.expect(dialog).to_be_visible()
        await dialog.get_by_role("button", name="批量配图").click()
        async with p.expect_response(lambda r: r.url.endswith("/api/entry-covers/motif/preview")) as preview:
            await dialog.locator("input[multiple]").set_input_files(upload("Study.png", "blue"))
        self.assertEqual((await preview.value).status, 200)
        await self.expect(dialog.locator("ol")).to_contain_text("名称或别名对应多个词条")
        await self.expect(dialog.locator("[data-apply]")).to_be_disabled()
