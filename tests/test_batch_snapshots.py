"""Changing live input while a real workbench is waiting or drawing cannot alter a submitted batch."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock

from anima_webui.batch_inputs import BatchCatalog
from anima_webui.batch_requests import BatchConflict
from test_batch_admission import BatchFixture


class BatchSnapshotTests(BatchFixture):
    def background(self, color="blue"):
        source = self.manager.catalog._items["background"][0]
        source["prompt"] = f"{color} cube"
        source["tags"] = [source["prompt"]]
        return {"random_background": True, "pools": {
            "background": {"mode": "include", "ids": [source["id"]]}}}

    async def test_queue_and_fifth_draw_stay_on_the_same_admitted_text(self):
        await self.submit("blocker")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        settings = self.background()
        target = await self.submit("frozen", count=7, seeds={"sample_seed": 3, "prompt_seed": 9}, **settings)
        self.background("green")
        original = self.comfy.wait_for_history

        async def mutate_after_fifth(*args, **kwargs):
            if len(self.comfy.submissions) == 6:
                self.background("yellow")
            return await original(*args, **kwargs)

        self.comfy.wait_for_history = mutate_after_fifth
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 8)
        images = (await self.history.list_images())["items"]
        selected = [image["positive_prompt"] for image in images if image["batch_id"] == target["id"]]
        self.assertEqual(len(selected), 7)
        self.assertTrue(all("blue cube" in text and "green cube" not in text and "yellow cube" not in text
                            for text in selected), selected)
        frozen = json.loads(self.records()[1]["input_json"])
        self.assertEqual(list(frozen["candidates"]), ["background"])
        self.assertEqual(frozen["candidates"]["background"][0]["tags"], ["blue cube"])
        await self.submit("next", **settings)
        await self.manager.wait()
        self.assertIn("yellow cube", (await self.history.list_images())["items"][0]["positive_prompt"])

    async def test_directory_change_during_resource_check_is_not_silently_mixed_into_batch(self):
        section = "pool-" + "4" * 32
        catalog = self.manager.catalog
        catalog.set_custom_pools([{"id": section, "name": "光线"}])

        async def renamed(_expected):
            catalog.set_custom_pools([{"id": section, "name": "夜景"}])
            return self.comfy.environment_id

        self.comfy.verify_environment = AsyncMock(side_effect=renamed)
        await self.submit("mixed", 409, custom_pools=catalog.custom_pools, **{f"fixed_{section}": "light"})
        self.assertFalse(self.records())
        self.assertFalse(self.comfy.submissions)

    async def test_removed_custom_pool_stays_in_queue_but_cannot_be_submitted_again(self):
        section = "pool-" + "4" * 32
        catalog = self.manager.catalog
        await self.submit("hold")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        catalog.set_custom_pools([{"id": section, "name": "旧池名"}])
        catalog.set_custom_items([{"section": section, "id": "custom:old", "title": "Old", "prompt": "distant light"}])
        body = {"custom_pools": catalog.custom_pools, f"random_{section}": True, "pools": {section: {"mode": "all"}}}
        target = await self.submit("queued-pool", **body)
        catalog.set_custom_pools([])
        await self.submit("unavailable", 400, **body)
        self.comfy.release.set()
        await self.manager.wait()
        images = [i for i in (await self.history.list_images())["items"] if i["batch_id"] == target["id"]]
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["settings"]["custom_pools"], body["custom_pools"])
        self.assertIn("distant light", images[0]["positive_prompt"])
        self.assertEqual(images[0]["resolved_selection"][section][0]["id"], "custom:old")

    async def test_failed_final_check_discards_trial_and_preserves_recent_state(self):
        started = asyncio.Event()
        release = asyncio.Event()
        resolver = self.manager.resource_resolver

        async def gated(*args, **kwargs):
            checked = await resolver(*args, **kwargs)
            if "submission" in kwargs:
                started.set()
                await release.wait()
                checked["issues"].append({"message": "resource moved"})
            return checked

        self.manager.resource_resolver = gated
        receipt = await self.submit("discard", random_pose=True, pools={"pose": {"mode": "all"}})
        await asyncio.wait_for(started.wait(), 4)
        self.assertFalse(self.comfy.submissions)
        before = self.manager.draw_store.snapshot()
        release.set()
        state = await self.manager.wait()
        self.assertEqual(state["status"], "error")
        self.assertFalse(self.comfy.submissions)
        self.assertEqual(self.manager.draw_store.snapshot(), before)
        count, session = await self.manager.requests.progress(receipt["id"])
        self.assertEqual(count, 0)
        self.assertFalse(session.recent_updates())

    async def test_mixing_old_rules_with_new_catalog_revision_refuses_admission(self):
        async def changed(_expected):
            self.manager.prompt_rules.profiles["anima"]["rules"].append({"id": "new"})
            self.background("green")
            return self.comfy.environment_id

        self.comfy.verify_environment = AsyncMock(side_effect=changed)
        await self.submit("raced", 409, **self.background())
        self.assertFalse(self.records())
        self.assertFalse(self.comfy.submissions)

    async def test_dispatch_boundaries_match_reopening_the_frozen_input_and_progress(self):
        settings = {"random_pose": True, "pools": {"pose": {"mode": "all"}}}
        seeds = {"sample_seed": 42, "prompt_seed": 0}
        first = await self.submit("fixed", count=5, seeds=seeds, **settings)
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        sent, checkpoint = await self.manager.requests.progress(first["id"])
        self.assertEqual(sent, 1)
        self.assertEqual(checkpoint.session_seed, 0)
        self.assertEqual(len(self.comfy.submissions), 1)
        ordinary = await self.submit("normal", count=2, seeds={"sample_seed": 42}, **settings)
        second = await self.submit("same", count=5, seeds=seeds, **settings)
        self.assertEqual(await self.manager.requests.progress(ordinary["id"]), (0, None))
        self.comfy.release.set()
        await self.manager.wait()
        images = list(reversed((await self.history.list_images())["items"]))
        self.assertEqual(len(images), 12)
        self.assertEqual({image["sample_seed"] for image in images}, {42})

        def order(receipt):
            return [image["resolved_selection"]["pose"][0]["id"] for image in images
                    if image["batch_id"] == receipt["id"]]

        self.assertEqual(order(first), order(second))
        self.assertNotEqual(order(first)[-1], order(ordinary)[0])
        self.assertEqual(len(set(order(ordinary))), 2)
        await self.close()
        await self.start()
        # The current catalog and rules must not participate in restoration.
        self.manager.catalog._items["pose"].clear()
        self.manager.catalog._rebuild_index()
        entry = await self.manager.requests.resume_input(first["id"])
        self.assertEqual(entry["seeds"], seeds)
        catalog = BatchCatalog(entry["candidates"])
        restored = []
        for _ in range(4):
            prompt = catalog.resolve_prompt(entry["settings"], 0, draw_session=checkpoint, rules=entry["rules"])
            restored.append(prompt["selected"]["pose"][0]["id"])
        self.assertEqual(restored, order(first)[1:])
        count, end = await self.manager.requests.progress(first["id"])
        self.assertEqual(count, 5)
        self.assertEqual(checkpoint.checkpoint(), end.checkpoint())
        self.assertFalse(self.comfy.submissions)

    async def test_cancelling_during_final_check_discards_the_preview_and_keeps_next_real_draw(self):
        started, release = asyncio.Event(), asyncio.Event()
        resolver = self.manager.resource_resolver

        async def gated(*args, **kwargs):
            checked = await resolver(*args, **kwargs)
            if "submission" in kwargs:
                started.set()
                await release.wait()
            return checked

        self.manager.resource_resolver = gated
        settings = {"random_pose": True, "pools": {"pose": {"mode": "all"}},
                    "seeds": {"sample_seed": 7, "prompt_seed": 12}}
        receipt = await self.submit("cancel-trial", **settings)
        await asyncio.wait_for(started.wait(), 4)
        input_data = await self.manager.requests.resume_input(receipt["id"])
        _, cursor = await self.manager.requests.progress(receipt["id"])
        preview = BatchCatalog(input_data["candidates"]).resolve_prompt(input_data["settings"], 12,
                                                                       draw_session=cursor.fork())
        await self.manager.request_stop(receipt["id"])
        release.set()
        await self.manager.wait()
        self.assertFalse(self.comfy.submissions)
        self.assertEqual(self.manager.draw_store.snapshot(), {})
        position, discarded = await self.manager.requests.progress(receipt["id"])
        self.assertEqual(position, 0)
        self.assertEqual(cursor.checkpoint(), discarded.checkpoint())
        self.comfy.release.set()
        await self.submit("real", **settings)
        await self.manager.wait()
        image = (await self.history.list_images())["items"][0]
        self.assertEqual(image["resolved_selection"]["pose"][0]["id"], preview["selected"]["pose"][0]["id"])

    async def test_failed_progress_commit_has_no_outgoing_submission(self):
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("""CREATE TRIGGER reject_draw BEFORE UPDATE ON batch_progress WHEN NEW.sequence>0
                          BEGIN SELECT RAISE(ABORT,'cannot advance'); END""")
        self.comfy.release.set()
        receipt = await self.submit("abort-draw", random_pose=True, pools={"pose": {"mode": "all"}})
        result = await self.manager.wait()
        self.assertEqual(result["status"], "error")
        self.assertFalse(self.comfy.submissions)
        self.assertFalse(self.manager.draw_store.snapshot())
        sequence, cursor = await self.manager.requests.progress(receipt["id"])
        self.assertEqual(sequence, 0)
        self.assertFalse(cursor.recent_updates())

    async def test_prior_input_version_remains_recallable_but_cannot_be_redrawn(self):
        self.comfy.release.set()
        first = await self.submit("old")
        await self.manager.wait()
        path = self.history.path
        await self.close()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE batches SET status='interrupted' WHERE id=?", (first["id"],))
            db.execute("UPDATE batch_requests SET input_version=1")
            db.execute("DROP TABLE attempt_outputs")
            db.execute("DROP TABLE batch_attempts")
            db.execute("DROP TABLE batch_progress")
            db.execute("UPDATE batch_protocol SET version=1")
        await self.start()
        self.assertEqual((await self.submit("old"))["id"], first["id"])
        self.assertIn("无法可靠续抽", self.manager.recovery[0]["error"])
        for read in (self.manager.requests.progress, self.manager.requests.resume_input):
            with self.assertRaises(BatchConflict):
                await read(first["id"])
        self.assertFalse(self.comfy.submissions)

    async def test_lora_override_changed_during_single_preflight_requires_recheck(self):
        async def changed(_expected):
            self.manager.lora_library.trigger_store.revision += 1
            return self.comfy.environment_id

        self.comfy.verify_environment = changed
        name = "style.safetensors"
        self.comfy.preview_items = [{"filename": name, "trigger_words": ["blue"]}]
        self.comfy.lora_filenames = AsyncMock(return_value=[name])
        await self.submit("single-revision", 409, workbench="single", single={"positive_prompt": "box"},
                          loras=[{"enabled": True, "filename": name, "strength": 0.8}])
        self.assertFalse(self.records())
        self.assertFalse(self.comfy.submissions)
