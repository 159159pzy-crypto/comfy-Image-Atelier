"""An older browser arriving after activation must not edit either generation."""
from __future__ import annotations

from contextlib import closing
import importlib
import os
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")
editors = importlib.import_module("test_single_drafts_browser")

from anima_webui import data_pair, preview_files, single_drafts  # noqa: E402
from test_pair_references import _preview  # noqa: E402
from test_single_drafts import draft  # noqa: E402
from tests.test_data_pair import _files, _switch  # noqa: E402


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class PairBrowserTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixture.WorkbenchRaceTests.asyncTearDown
    other = editors.SingleDraftBrowserTests.other
    path = editors.SingleDraftBrowserTests.path

    async def asyncSetUp(self):
        open_service = fixture.create_app
        self.prompt = "  blue lake\n  zero seed  "

        def activate(**options):
            root = options["data_dir"]
            self.preview = _preview(root)
            with closing(sqlite3.connect(root / data_pair.CREATIVE)) as db, db:
                single_drafts._initialize(db)
                single_drafts._save_head(db, "anima", {
                    "revision": 1, "operation": "existing:1", "draft": draft(self.prompt), "clocks": {}})
            self.before = _files(root)
            self.active = _switch(root)
            return open_service(**options)

        with patch.object(fixture, "create_app", side_effect=activate):
            await fixture.WorkbenchRaceTests.asyncSetUp(self)

    async def test_an_old_browser_is_recoverable_only_in_the_new_pair_after_rollback_and_return(self):
        root = self.root / "data"
        older = await self.other(script="""(() => {
          localStorage.setItem("anima-studio:workbenches:v1", JSON.stringify({
            version: 1, mode: "single", profile: "anima", savedAt: "2025-07-22",
            drafts: {single:{anima:{settings:{pipeline_version: 5, workbench:"single", model_profile:"anima",
              single:{positive_prompt:"  old browser  "}}}}}
          }));
        })()""")
        await self.expect(older.locator("#single_positive_prompt")).to_have_value(self.prompt)
        await older.locator("#reviewSingleDraft").click()
        await self.expect(older.locator("#singleDraftDialog")).to_contain_text("old browser")
        state = await (await older.request.get(self.origin + self.path)).json()
        self.assertEqual(state["draft"], draft(self.prompt))
        self.assertEqual(len(state["candidates"]), 1)
        self.assertEqual(state["candidates"][0]["draft"]["settings"]["single"]["positive_prompt"], "  old browser  ")
        await older.close()
        await self.page.goto("about:blank")
        await self.server.close()
        self.assertEqual(_switch(root, "legacy"), root)
        self.assertEqual(_files(root), self.before)
        self.assertEqual(_switch(root), self.active)
        self.assertEqual(preview_files.read(self.active / "artwork-previews", self.preview),
                         preview_files.read(root / "artwork-previews", self.preview))
        with closing(sqlite3.connect(self.active / data_pair.CREATIVE)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM single_drafts WHERE profile='anima'").fetchone()
            self.assertEqual(single_drafts._decode(row)["draft"], draft(self.prompt))
            self.assertEqual(db.execute("SELECT count(*) FROM single_draft_branches WHERE profile='anima'").fetchone()[0], 1)
