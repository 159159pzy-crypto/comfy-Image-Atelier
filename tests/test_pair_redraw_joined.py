"""Carry a verified work through upgrade after retiring its large candidate snapshot."""
from contextlib import closing
import json
import sqlite3
import shutil

from anima_webui.data_pair import PairError

from test_history_protection import HistoryFixture, VAE
from tests.test_data_pair import _files, _switch


class PairRedrawIntegrationTests(HistoryFixture):
    async def test_unchanged_numeric_links_cannot_hide_another_output_or_attempt(self):
        await self.original()
        await self.previews.idle()
        await self.close()
        for name, update in {
            "work": "UPDATE attempt_outputs SET work_id=lower(hex(randomblob(16)))",
            "prompt": "UPDATE images SET prompt_id='different'",
            "sequence": "UPDATE images SET sequence=2",
            "sample": "UPDATE images SET sample_seed=1",
            "prompt-seed": "UPDATE images SET prompt_seed=1",
            "tombstone": "UPDATE attempt_outputs SET image_id=NULL",
            "attempt": "UPDATE batch_attempts SET status='failed'",
        }.items():
            with self.subTest(defect=name):
                data = shutil.copytree(self.data, self.root / name)
                with closing(sqlite3.connect(data / "history.sqlite3")) as db, db:
                    self.assertGreater(db.execute(update).rowcount, 0)
                    self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
                before = _files(data)
                with self.assertRaisesRegex(PairError, "输出"):
                    _switch(data)
                self.assertEqual(before, _files(data))
                self.assertFalse((data / ".atelier-pairs/pair.json").exists())

    async def test_converted_work_keeps_model_proof_after_large_candidate_retirement(self):
        # Exercise the actual storage threshold and completion path without
        # depending on the machine's catalog or changing the inline size.
        self.manager.catalog.set_custom_items([
            {"id": f"custom:grid{n}", "section": "pose", "title": f"grid{n}",
             "prompt": "blue square " * 50 + str(n)} for n in range(600)
        ])
        await self.submit("source", random_pose=True, pools={"pose": {"mode": "all"}},
                          extra_prompt="white outline", negative_prompt="purple")
        batch = await self.manager.wait()
        self.assertEqual(batch["status"], "completed", batch.get("error"))
        await self.previews.idle()
        self.item, self.other = (await self.history.list_images())["items"]
        self.base = f"/api/history/{self.item['id']}"
        self.ref = self.item["artwork_ref"]
        self.assertEqual(self.item["model_load"]["status"], "verified")
        await self.close()
        with closing(sqlite3.connect(self.data / "history.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT input_version FROM batch_requests").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT count(*) FROM batch_sources").fetchone(), (0,))

        before = _files(self.data)
        legacy = self.data.resolve()
        current = _switch(self.data)
        manifest = json.loads((current.parent / "verification.json").read_bytes())
        self.assertEqual(manifest["references"]["released_sources"], 1)
        await self.start()
        self.assertEqual(self.history.path.parent, current)
        reopened = await self.history.get_image(self.item["id"])
        self.assertEqual(reopened["artwork_ref"], self.ref)
        self.assertEqual(reopened["model_load"], self.item["model_load"])
        self.assertFalse(self.comfy.submissions)

        for mode, payload in (("replay", {}), ("content_redraw", {"sections": ["pose"], "count": 1})):
            action = await self.action(mode, **payload)
            self.assertEqual(action.status, 201, await action.text())
            batch = await self.manager.wait()
            self.assertEqual(batch["status"], "completed", batch.get("error"))
            item = (await self.history.list_images())["items"][0]
            self.assertIn("white outline", item["positive_prompt"])
            self.assertEqual(item["negative_prompt"], "purple")
            self.assertEqual(item["model_load"]["status"], "verified")
            self.assertEqual(item["model_load"]["sha256"], self.item["model_load"]["sha256"])
            if mode == "replay":
                self.assertEqual(item["positive_prompt"], self.item["positive_prompt"])

        self.comfy.vae = (VAE, "v2:" + "5" * 64)
        options = await self.options()
        challenge = options["settings_reroll"]["confirmation"]["token"]
        denied = await self.action("settings_reroll", count=1)
        self.assertEqual(denied.status, 400, await denied.text())
        self.assertEqual(len(self.comfy.submissions), 2)
        action = await self.action("settings_reroll", count=1, resource_confirmation=challenge)
        self.assertEqual(action.status, 201, await action.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertEqual(len(self.comfy.submissions), 3)
        await self.previews.idle()
        self.assertEqual(await self.history.get_image(self.item["id"]), reopened)
        await self.close()
        self.assertEqual(_switch(self.data, "legacy"), legacy)
        self.assertEqual(_files(self.data), before)
        self.assertEqual(_switch(self.data), current)
