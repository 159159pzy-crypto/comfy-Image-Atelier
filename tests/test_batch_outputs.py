"""One receipt can contain several images, but completes only one draw."""
from __future__ import annotations

import asyncio
import copy
from contextlib import closing
import json
import sqlite3

from anima_webui.batch_requests import BatchConflict
from anima_webui.server import ARTWORK_PREVIEWS_KEY
from test_batch_admission import BatchFixture


class BatchOutputTests(BatchFixture):
    async def start_output(self):
        async def wait(prompt_id, **_):
            self.comfy.entered.set()
            await self.comfy.release.wait()
            return copy.deepcopy(self.entry)

        self.comfy.wait_for_history = wait
        batch = await self.submit("multi", seeds={"sample_seed": 0, "prompt_seed": 19})
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        item = self.manager.snapshot()
        self.attempt_id = item["attempt_id"]
        self.prompt_id = item["prompt_id"]
        self.entry = {"prompt": [1, self.prompt_id, {}, self.comfy.submissions[-1].get("extra_data", {})],
                      "outputs": {
                          "save-A": {"images": [{"type": "temp", "filename": "preview.png"},
                                                {"type": "output", "filename": "a.png"},
                                                {"filename": "b.png"}]},
                          "save-B": {"images": [{"filename": "c.png", "type": "output"}]},
                      }}
        return batch["id"]

    def rows(self, table):
        with closing(sqlite3.connect(self.history.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(f"SELECT * FROM {table}")]

    async def fail_in_commit(self, at):
        batch_id = await self.start_output()
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute(f"CREATE TRIGGER fail_output {at} BEGIN SELECT RAISE(ABORT,'out of space'); END")
        self.comfy.release.set()
        result = await self.manager.wait()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(self.rows("images"), [])
        for table in ("history_search_documents", "artwork_previews", "attempt_outputs"):
            self.assertEqual(self.rows(table), [])
        self.assertEqual((await self.history.get_batch(batch_id))["completed"], 0)
        self.assertEqual(self.rows("batch_attempts")[0]["status"], "unknown")
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("DROP TRIGGER fail_output")
        await self.manager.outputs.receive(self.attempt_id, self.prompt_id, self.entry)
        self.assertEqual((await self.history.get_batch(batch_id))["completed"], 1)
        self.assertEqual([row["filename"] for row in self.rows("images")], ["a.png", "b.png", "c.png"])
        for row in self.rows("images"):
            self.assertEqual(json.loads(row["original_json"])["status"], "unverified")
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_interrupted_on_second_image_rolls_back_all_images_and_indexes(self):
        await self.fail_in_commit("BEFORE INSERT ON images WHEN NEW.filename='b.png'")

    async def test_interrupted_before_progress_commit_cannot_publish_a_complete_group(self):
        await self.fail_in_commit("BEFORE UPDATE ON batches WHEN NEW.completed > OLD.completed")

    async def test_completed_group_survives_replay_and_record_deletion(self):
        # Observe the atomic commit before a background decoder can settle a slot.
        # Reopening below starts a fresh consumer on these exact obligations.
        await self.client.server.app[ARTWORK_PREVIEWS_KEY].close()
        batch_id = await self.start_output()
        self.comfy.release.set()
        result = await self.manager.wait()
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["completed"], result["output_count"], result["unknown_count"]), (1, 3, 0))
        self.assertEqual([r["status"] for r in self.rows("artwork_previews")], ["pending"] * 3)
        self.assertEqual(len(self.rows("history_search_documents")), 3)
        rows = self.rows("attempt_outputs")
        self.assertEqual([(row["node_id"], row["position"]) for row in rows],
                         [("save-A", 1), ("save-A", 2), ("save-B", 0)])
        for row in rows:
            record = await self.history.get_image(row["image_id"])
            self.assertEqual(record["work_id"], row["work_id"])
            self.assertEqual(record["output"], {"attempt_id": self.attempt_id, "node_id": row["node_id"],
                                                 "position": row["position"]})
            self.assertEqual((record["sample_seed"], record["prompt_seed"], record["sequence"]), (0, 19, 1))
            self.assertEqual(record["original"]["status"], "verified")
        await self.close()
        await self.start()
        replay = self.manager.outputs.receive
        await asyncio.gather(*(replay(self.attempt_id, self.prompt_id, self.entry) for _ in range(2)))
        self.assertEqual(len(self.rows("images")), 3)
        self.assertTrue(await self.history.delete_image(rows[0]["image_id"]))
        await replay(self.attempt_id, self.prompt_id, self.entry)
        self.assertEqual(len(self.rows("images")), 2)
        self.assertIsNone(self.rows("attempt_outputs")[0]["image_id"])
        self.assertEqual(len(self.rows("artwork_previews")), 2)
        self.assertEqual(len(self.rows("history_search_documents")), 2)
        self.assertEqual((await self.history.get_batch(batch_id))["completed"], 1)
        self.assertFalse(self.comfy.submissions)
        self.entry["outputs"]["save-B"]["images"][0]["filename"] = "other.png"
        with self.assertRaises(BatchConflict):
            await replay(self.attempt_id, self.prompt_id, self.entry)
        self.assertEqual(len(self.rows("images")), 2)

    async def test_incomplete_official_output_cannot_silently_publish_a_partial_receipt(self):
        await self.start_output()
        self.entry["outputs"]["save-B"]["images"][0].pop("filename")
        self.comfy.release.set()
        result = await self.manager.wait()
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(self.rows("images"))
        self.assertEqual(self.rows("batch_attempts")[0]["status"], "unknown")

    async def test_restart_immediately_after_final_transaction_recognizes_completion(self):
        batch_id = await self.start_output()
        self.comfy.release.set()
        await self.manager.wait()
        await self.close()
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("UPDATE batches SET status='running' WHERE id=?", (batch_id,))
        await self.start()
        batch = await self.history.get_batch(batch_id)
        self.assertEqual((batch["status"], batch["completed"], batch["output_count"]), ("completed", 1, 3))
        self.assertFalse(self.manager.recovery)
        self.assertFalse(self.comfy.submissions)

    async def test_png_dispatch_evidence_matches_history_and_omits_private_client_fields(self):
        self.comfy.client_secret = "fixture-hidden-auth-token"
        self.comfy.base_url = "http://private.invalid/fixture-hidden-location"
        batch_id = await self.start_output()
        self.comfy.release.set()
        result = await self.manager.wait()
        self.assertEqual(result["status"], "completed")
        png = self.comfy.submissions[0]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
        self.assertEqual((png["attempt_id"], png["batch_id"], png["sequence"]), (self.attempt_id, batch_id, 1))
        for record in (await self.history.list_images())["items"]:
            for key in ("sample_seed", "prompt_seed", "positive_prompt", "negative_prompt",
                        "resolved_selection", "prompt_assembly", "bound_resources"):
                self.assertEqual(png[key], record[key], key)
        evidence = json.dumps([png, self.rows("batch_requests"), self.rows("batch_attempts"), self.rows("images")])
        self.assertNotIn("fixture-hidden-", evidence)

    async def test_conflicting_embedded_attempt_id_prevents_archival(self):
        await self.start_output()
        metadata = self.entry["prompt"][3]["extra_pnginfo"]["anima_random_webui"]
        metadata["attempt_id"] = "foreign"
        self.comfy.release.set()
        result = await self.manager.wait()
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(self.rows("images"))

    async def test_status_uses_actual_graph_when_sampler_and_decoder_share_a_repair_stage(self):
        await self.start_output()
        self.manager._track_output_stages({
            "a": {"class_type": "SamplerCustomAdvanced", "_meta": {"pipeline_stage": "base"}},
            "b": {"class_type": "VAEDecodeTiled", "_meta": {"pipeline_stage": "base"}},
        })
        for node, phase in (("a", "sampling"), ("b", "decoding")):
            self.manager._consume_progress({"kind": "event", "payload": {"type": "executing",
                                            "data": {"prompt_id": self.prompt_id, "node": node}}})
            self.assertEqual(self.manager.snapshot()["generation_phase"], phase)
            self.assertEqual(self.manager.snapshot()["progress_stage"], "base")
        self.comfy.release.set()
        final = await self.manager.wait()
        self.assertEqual(final["generation_phase"], "completed")
        records = (await self.history.list_images())["items"]
        self.assertEqual({row["output"]["attempt_id"] for row in records}, {self.attempt_id})
