"""Personal filing, safe updates and per-view selection through Chromium."""
import importlib
import json
import os
from pathlib import Path
import sys
import unittest

from anima_webui.server import KREA_MOTIFS_KEY

sys.path.insert(0, str(Path(__file__).resolve().parent))
_fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chromium integration")
class MotifBrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = _fixture.WorkbenchRaceTests.asyncSetUp
    asyncTearDown = _fixture.WorkbenchRaceTests.asyncTearDown
    switch_profile = _fixture.WorkbenchRaceTests.switch_profile

    async def open_library(self):
        self.store = self.app[KREA_MOTIFS_KEY]
        self.group = await self.store.save_group({"name": "Coast"})
        self.first = await self.store.save_item({"title": "Study", "text": "  Clouds\r\n  by sea  ",
                                                 "composition_text": "  {{cast}}\r\n at sea  ", "weight": 8,
                                                 "group_ids": [self.group["id"]], "favorite": True})
        self.second = await self.store.save_item({"title": "Study", "text": "Sunset", "author": "Original"})
        await self.switch_profile("krea2")
        await self.page.locator("#openKreaMotifs").click()
        await self.expect(self.page.locator("#kreaMotifList article")).to_have_count(2)

    @_fixture.empty_motif_fixture
    async def test_selective_import_default_preserves_local_stale_confirmation_requires_review(self):
        await self.open_library()
        page = self.page
        await page.locator("#kreaMotifImport").click()
        modes = await page.locator("#kreaMotifImportMode option").evaluate_all("options => options.map(opt => opt.value)")
        self.assertEqual(modes, ["append", "update"])
        await page.locator("#kreaMotifImportMode").select_option("update")
        content = page.locator("#kreaMotifImportText")
        body = json.dumps([{"id": self.first["id"], "title": "New title", "weight": 1},
                           {"id": self.second["id"], "author": ""}, {"title": "Added", "text": "Blue sky"}])
        await content.fill(body)
        check = page.locator("#kreaMotifValidate")
        commit = page.locator("#kreaMotifCommit")
        preview = page.locator("#kreaMotifImportPreview")
        await check.click()
        await self.expect(preview).to_contain_text("New title")
        await self.expect(preview).to_contain_text("清空")
        await self.expect(preview).to_contain_text("Blue sky")
        choices = preview.locator("input[type=checkbox]")
        await self.expect(choices).to_have_count(2)
        await self.expect(preview.locator("input:checked")).to_have_count(0)
        await preview.get_by_role("button", name="全选新版").click()
        await self.expect(preview.locator("input:checked")).to_have_count(2)
        await choices.last.uncheck()
        await content.fill(body + " ")
        await self.expect(commit).to_be_disabled()
        await self.expect(choices).to_have_count(0)
        await check.click()
        await choices.first.check()
        await self.store.save_item({"weight": 7}, self.first["id"])
        async with page.expect_response(lambda r: r.url.endswith("/api/krea-motifs/import") and r.status == 409):
            await commit.click()
        await self.expect(page.locator("#kreaMotifImportStatus")).to_contain_text("重新预览")
        await self.expect(commit).to_be_disabled()
        self.assertEqual(self.store.list()["count"], 2)
        await check.click()
        await self.expect(preview.locator("input:checked")).to_have_count(0)
        await choices.first.check()
        await commit.click()
        await self.expect(page.locator("#kreaMotifImportDialog")).to_be_hidden()
        await self.expect(page.locator("#kreaMotifList article")).to_have_count(3)
        updated = self.store.get(self.first["id"])
        self.assertEqual(updated, {**self.first, "title": "New title", "weight": 7,
                                   "entry_revision": updated["entry_revision"]})
        self.assertEqual(self.store.get(self.second["id"]), self.second)

    @_fixture.empty_motif_fixture
    async def test_personal_folder_filters_and_unstar_do_not_write_into_the_selection(self):
        await self.open_library()
        page = self.page
        first = self.first["id"]
        await page.locator("#kreaMotifNone").click()
        await page.locator("#motif-select-" + first).check()
        selected = await page.evaluate("draft.krea_cast.motif_pool")
        self.assertEqual(selected["ids"], [first])
        await self.expect(page.locator("#kreaMotifFolders")).to_be_visible()
        for name in ("Coast", "Summer"):
            await page.locator("#kreaMotifFolders").click()
            await self.expect(page.locator("#kreaMotifGroupHeading")).to_contain_text("个人收藏夹")
            await page.locator("#kreaMotifGroupName").fill(name)
            async with page.expect_response(lambda r: r.url.endswith("/api/krea-motifs") and r.request.method == "GET"):
                await page.locator("#kreaMotifGroupForm button[type=submit]").click()
        await page.locator("#motif-edit-" + first).click()
        await self.expect(page.locator("#kreaMotifIdentity")).to_have_value(first)
        checks = page.locator("#kreaMotifFolderChecks input")
        await self.expect(checks).to_have_count(2)
        await checks.first.check()
        await checks.last.check()
        async with page.expect_response(lambda r: r.url.endswith("/api/krea-motifs") and r.request.method == "GET"):
            await page.locator("#kreaMotifSave").click()
        saved = self.store.get(first)
        self.assertEqual(saved["text"], self.first["text"])
        self.assertEqual(saved["composition_text"], self.first["composition_text"])
        self.assertEqual(saved["group_ids"], [self.group["id"]])
        self.assertEqual(saved["folder_ids"], [f["id"] for f in self.store.folders()])
        await page.locator("#kreaMotifFolderFilter").select_option(saved["folder_ids"][0])
        await self.expect(page.locator("#kreaMotifList article")).to_have_count(1)
        await page.locator("#kreaMotifFavOnly").check()
        await page.locator("#motif-favorite-" + first).click()
        await self.expect(page.locator("#kreaMotifList article")).to_have_count(0)
        await page.locator("#kreaMotifFolderFilter").select_option("")
        await page.locator("#kreaMotifFavOnly").uncheck()
        await self.expect(page.locator("#motif-select-" + first)).to_be_checked()
        self.assertEqual(await page.evaluate("draft.krea_cast.motif_pool"), selected)
        self.assertEqual(self.store.get(first)["folder_ids"], [])
        self.assertEqual(self.store.get(first)["group_ids"], [self.group["id"]])
