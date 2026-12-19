"""Durable batch admission, independent of whether the HTTP response arrives."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from generation_client import approved_fixture_models
from history_peer import verified_peer

from anima_webui.comfy import ComfyError
from anima_webui.entry_identity import revision
from anima_webui.server import HISTORY_KEY, MANAGER_KEY, create_app
from test_prompt_image_cache_api import source_image
from test_server import FakeComfy, _write_fake_tools


class GatedComfy(FakeComfy):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def wait_for_history(self, prompt_id, **kwargs):
        self.entered.set()
        await self.release.wait()
        return await super().wait_for_history(prompt_id, **kwargs)


class BatchFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tools = _write_fake_tools(self.root)
        self.data = self.root / "data"
        self.addAsyncCleanup(self.close)
        await self.start()

    async def start(self):
        self.comfy = GatedComfy()
        app = create_app(data_dir=self.data, comfy=self.comfy, anima_tools_dir=self.tools)
        self.manager = app[MANAGER_KEY]
        self.history = app[HISTORY_KEY]
        await approved_fixture_models(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def close(self):
        if self.client is not None:
            self.comfy.release.set()
            await self.client.close()
            self.client = None

    async def submit(self, name, status=201, **overrides):
        response = await self.client.post("/api/batches", json={"count": 1, "request_id": name, **overrides})
        item = await response.json()
        self.assertEqual(response.status, status, item)
        return item

    def records(self):
        with closing(sqlite3.connect(self.history.path, timeout=0.2)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("""SELECT b.id,b.status,r.* FROM batch_requests r
                JOIN batches b ON b.id=r.batch_id ORDER BY r.admission_order""")]


class BatchAdmissionTests(BatchFixture):
    async def test_duplicate_double_click_and_retry_after_completion(self):
        a, b = await asyncio.gather(self.submit("first"), self.submit("first"))
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(a["request_id"], "first")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        self.assertEqual(len(self.manager.queue), 0)
        self.assertEqual(len(self.records()), 1)
        self.comfy.release.set()
        await self.manager.wait()
        self.comfy.status = AsyncMock(side_effect=ComfyError("offline"))
        recovered = await self.submit("first")
        self.assertEqual((recovered["id"], recovered["status"]), (a["id"], "completed"))
        await self.submit("first", 409, count=2)
        self.comfy.status.assert_not_awaited()
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_waiting_snapshot_is_committed_before_reply_and_restart_cannot_dispatch_it(self):
        first = await self.submit("running")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        second = await self.submit("waiting", count=3, seeds={"sample_seed": 95, "prompt_seed": 87})
        self.assertEqual(second["status"], "queued")
        rows = self.records()
        self.assertEqual([(r["id"], r["status"]) for r in rows],
                         [(first["id"], "running"), (second["id"], "queued")])
        self.assertEqual(rows[1]["environment_id"], self.comfy.environment_id)
        self.assertEqual(rows[1]["queue_id"], second["queue_id"])
        frozen = json.loads(rows[1]["input_json"])
        self.assertEqual(frozen["seeds"], {"sample_seed": 95, "prompt_seed": 87})
        self.assertEqual(frozen["settings"]["count"], 3)
        self.assertTrue(frozen["settings"]["model_profile"])
        self.assertEqual(len(self.comfy.submissions), 1)
        await self.manager.shutdown()
        await self.close()
        await self.start()
        now = await (await self.client.get("/api/batches/current")).json()
        self.assertFalse(now["queue"])
        waiting = next(row for row in now["recovery"] if row["id"] == second["id"])
        self.assertFalse(waiting["can_resume"])
        self.assertEqual(waiting["status"], "paused")
        self.assertEqual((await self.submit("waiting", count=3,
                                           seeds={"sample_seed": 95, "prompt_seed": 87}))["id"], second["id"])
        self.assertFalse(self.manager.active())
        self.assertFalse(self.comfy.submissions)

    async def test_full_queue_still_returns_original_receipt_without_revalidating(self):
        await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        waiting = [await self.submit(f"queued-{i}") for i in range(20)]
        await self.submit("new", 409)
        self.comfy.status = AsyncMock(side_effect=ComfyError("changed"))
        again = await self.submit("queued-7")
        self.comfy.status.assert_not_awaited()
        self.assertEqual(again["queue_id"], waiting[7]["queue_id"])
        self.assertEqual(again["position"], 8)
        self.assertEqual(len(self.records()), 21)
        self.assertEqual(len(self.manager.queue), 20)
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_failure_to_commit_a_waiting_request_never_creates_an_in_memory_entry(self):
        await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("""CREATE TRIGGER reject_admission BEFORE INSERT ON batch_requests
                          BEGIN SELECT RAISE(ABORT,'cannot reserve batch'); END""")
        await self.submit("not-saved", 503)
        self.assertEqual(len(self.records()), 1)
        self.assertFalse(self.manager.queue)
        with closing(sqlite3.connect(self.history.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM batches").fetchone(), (1,))
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_unknown_environment_and_stale_entry_do_not_write_batches(self):
        await self.submit("stale", 409, input_revision={"entries": {"missing": "a" * 64}})
        self.comfy.environment_id = None
        await self.submit("unverified", 503)
        self.assertFalse(self.manager.queue)
        self.assertFalse(self.comfy.submissions)
        self.assertFalse(self.records())

    async def test_request_shape_and_counts_fail_before_start(self):
        for index, body in enumerate(({"count": 0}, {"count": 1001}, {"count": True},
                                      {"workbench": "single", "count": 2, "single": {"positive_prompt": "cube"}},
                                      {"input_revision": {"entries": []}})):
            with self.subTest(body=body):
                await self.submit(f"bad-{index}", 400, **body)
        for value in (None, "", 2, "a b", "x"*129):
            with self.subTest(request_id=value):
                await self.submit(value, 400)
        self.assertFalse(self.comfy.submissions)
        self.assertFalse(self.records())

    async def test_dispatch_reads_the_committed_inputs_not_mutable_queue_settings(self):
        await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        queued = await self.submit("waiting", count=2, seeds={"sample_seed": 9527})
        self.manager.queue[0]["settings"]["count"] = 3
        self.manager.queue[0]["seeds"]["sample_seed"] = 123
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.history.get_batch(queued["id"]))["completed"], 2)
        rows = (await self.history.list_images())["items"]
        self.assertEqual([row["sample_seed"] for row in rows if row["batch_id"] == queued["id"]], [9527, 9527])
        self.assertEqual(len(self.comfy.submissions), 3)

    async def test_replaced_snapshot_never_reaches_the_generation_environment(self):
        await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        queued = await self.submit("waiting")
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("UPDATE batch_requests SET input_json='{}' WHERE batch_id=?", (queued["id"],))
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.history.get_batch(queued["id"]))["status"], "paused")
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_history_busy_or_replaced_blocks_acceptance_without_replacing_any_data(self):
        await self.history._call(self.history.connection.execute, "PRAGMA busy_timeout=50")
        with closing(sqlite3.connect(self.history.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            await self.submit("busy", 503)
            db.rollback()
        self.assertFalse(self.records())
        marker = self.data / ".history.sqlite3.atelier"
        marker.write_bytes(b"v1:" + b"0" * 32)
        await self.submit("busy", 503)
        self.assertFalse(self.records())
        self.assertFalse(self.comfy.submissions)
        self.assertFalse(self.manager.queue)

    async def test_queued_single_input_survives_restart_and_protects_cache_without_a_live_queue(self):
        async def upload(kind):
            data = FormData()
            data.add_field("image", source_image("blue"), filename="test.png", content_type="image/png")
            response = await self.client.post(f"/api/{kind}-images", data=data)
            self.assertEqual(response.status, 201, await response.text())
            return await response.json()

        original = await upload("input")
        prompt = await upload("prompt")
        self.assertEqual(original["id"], prompt["id"])
        await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        waiting = await self.submit("single", workbench="single", generation_mode="img2img",
                                    single={"positive_prompt": "cube", "input_image_id": original["id"]})
        self.assertEqual(waiting["status"], "queued")
        record = self.records()[1]
        self.assertEqual(json.loads(record["asset_refs_json"]), [["input", original["id"]]])
        await self.manager.shutdown()
        await self.close()
        await self.start()
        cache = self.manager.imported_images.prompt_cache
        cache.clock = lambda: 4_200_000_000.0
        cache.max_bytes = 0
        self.assertFalse(self.manager.queue)
        result = await cache.run()
        self.assertFalse(result["errors"])
        self.assertEqual(result["deleted_files"], 0)
        self.assertEqual((await self.client.get(original["image_url"])).status, 200)
        self.assertEqual((await self.client.get(prompt["image_url"])).status, 200)
        self.assertFalse(self.comfy.submissions)

    async def test_regeneration_retries_find_the_original_even_when_the_source_is_gone(self):
        verified_peer(self.comfy)
        self.comfy.release.set()
        await self.submit("source")
        await self.manager.wait()
        image = (await self.history.list_images())["items"][0]
        url = f"/api/history/{image['id']}/regenerate"
        submitted = {"mode": "replay", "request_id": "replay-one", "artwork": image["artwork_ref"]}
        accepted = await self.client.post(url, json=submitted)
        self.assertEqual(accepted.status, 201, await accepted.text())
        original = await accepted.json()
        await self.manager.wait()
        self.comfy.status = AsyncMock(side_effect=ComfyError("offline"))
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("DELETE FROM images WHERE id=?", (image["id"],))
        again = await self.client.post(url, json=submitted)
        self.assertEqual(again.status, 201, await again.text())
        self.assertEqual((await again.json())["id"], original["id"])
        conflict = await self.client.post(url, json={**submitted, "mode": "prompt_variant", "count": 2})
        self.assertEqual(conflict.status, 409)
        self.comfy.status.assert_not_awaited()
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_missing_receipt_table_does_not_reaccept_an_old_request_or_hide_artwork(self):
        self.comfy.release.set()
        await self.submit("accepted")
        await self.manager.wait()
        await self.close()
        with closing(sqlite3.connect(self.data / "history.sqlite3")) as db, db:
            db.execute("DROP TABLE batch_requests")
        await self.start()
        await self.submit("accepted", 503)
        self.assertFalse(self.comfy.submissions)
        history = await self.client.get("/api/history")
        self.assertEqual(history.status, 200)
        self.assertEqual((await history.json())["total"], 1)

    async def _check_damaged_receipt(self, statements):
        self.comfy.release.set()
        first = await self.submit("accepted-once")
        await self.manager.wait()
        await self.close()
        with closing(sqlite3.connect(self.data / "history.sqlite3")) as db, db:
            for statement in statements:
                db.execute(statement)
        await self.start()
        await self.submit("accepted-once", 503)
        self.assertFalse(self.comfy.submissions)
        with closing(sqlite3.connect(self.data / "history.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT id FROM batches").fetchall(), [(first["id"],)])
        history = await self.client.get("/api/history")
        self.assertEqual(history.status, 200)
        self.assertEqual((await history.json())["total"], 1)

    async def test_lost_receipt_row_does_not_resubmit_the_completed_batch(self):
        await self._check_damaged_receipt(["DELETE FROM batch_requests"])

    async def test_loss_of_all_receipt_tables_is_not_a_legacy_installation(self):
        await self._check_damaged_receipt(["DROP TABLE attempt_outputs", "DROP TABLE batch_attempts",
                                           "DROP TABLE batch_progress", "DROP TABLE batch_requests",
                                           "DROP TABLE batch_protocol"])

    async def test_changed_receipt_id_cannot_be_recalled_under_another_key(self):
        await self._check_damaged_receipt(["UPDATE batch_requests SET request_id='other'"])

    async def test_missing_draw_table_is_not_a_fresh_protocol(self):
        await self._check_damaged_receipt(["DROP TABLE batch_progress"])

    async def test_missing_progress_columns_preserve_readable_artwork(self):
        await self._check_damaged_receipt(["ALTER TABLE batch_progress RENAME COLUMN state_digest TO missing"])

    async def test_waiting_batch_cannot_run_after_its_progress_row_disappears(self):
        await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        waiting = await self.submit("queued")
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("DELETE FROM batch_progress WHERE batch_id=?", (waiting["id"],))
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.history.get_batch(waiting["id"]))["status"], "paused")
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_changed_environment_during_receipt_preserves_unknown_and_pauses_queue(self):
        first = await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        second = await self.submit("waiting")
        self.comfy.environment_id = "another-fixture"
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual((await self.history.get_batch(first["id"]))["status"], "unknown")
        self.assertEqual((await self.history.get_batch(second["id"]))["status"], "paused")
        self.assertEqual((await self.history.list_images())["items"], [])
        current = await (await self.client.get("/api/batches/current")).json()
        self.assertEqual([(entry["id"], entry["status"]) for entry in current["recovery"]],
                         [(first["id"], "unknown"), (second["id"], "paused")])

    async def test_changed_environment_before_queue_head_pauses_without_another_submit(self):
        first = await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        second = await self.submit("waiting")
        # The previous receipt has been recorded, but the next job has not yet been started.
        advance = self.manager._advance_queue

        async def change_owner():
            self.comfy.environment_id = "another-fixture"
            await advance()

        self.manager._advance_queue = change_owner
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.history.get_batch(first["id"]))["status"], "completed")
        self.assertEqual((await self.history.get_batch(second["id"]))["status"], "paused")
        self.assertEqual(len(self.comfy.submissions), 1)
        current = await (await self.client.get("/api/batches/current")).json()
        self.assertEqual([entry["id"] for entry in current["recovery"]], [second["id"]])

    async def test_cancelling_the_http_owner_during_acceptance_keeps_the_committed_batch_schedulable(self):
        entered, finish = asyncio.Event(), asyncio.Event()
        accept = self.manager.requests.accept

        async def delayed(*args, **kwargs):
            result = await accept(*args, **kwargs)
            entered.set()
            await finish.wait()
            return result

        self.manager.requests.accept = delayed
        body = {"count": 1, "request_id": "lost-reply"}
        task = asyncio.create_task(self.manager.start(body))
        await asyncio.wait_for(entered.wait(), 4)
        task.cancel()
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        receipt = await self.manager.start(body)
        self.assertEqual(receipt["id"], self.records()[0]["id"])
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertFalse(self.manager.queue)

    async def test_the_write_transaction_coalesces_even_an_outdated_admission_lookup(self):
        payload = {"count": 1, "request_id": "racing"}
        first = await self.manager.start(payload)
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        # Another handler already inspected the old empty database before commit.
        self.manager.recall = AsyncMock(return_value=None)
        second = await self.manager.start(payload)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["status"], "running")
        self.assertFalse(self.manager.queue)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_revision_must_still_match_after_slow_environment_validation(self):
        catalog = self.manager.catalog
        key, record = next(iter(catalog._by_id.items()))
        expected = revision(record)

        async def changing_environment(_expected):
            catalog._by_id[key] = {**record, "prompt": "edited after checking"}
            return self.comfy.environment_id

        self.comfy.verify_environment = changing_environment
        await self.submit("revision-race", 409, input_revision={"entries": {key: expected}})
        self.assertFalse(self.records())
        self.assertFalse(self.comfy.submissions)

    async def test_newer_receipt_protocol_is_read_only_for_older_schedulers(self):
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("UPDATE batch_protocol SET version=999")
        await self.submit("newer", 503)
        self.assertFalse(self.records())
        self.assertFalse(self.comfy.submissions)

    async def test_queued_cards_keep_their_draw_index_when_read_back_from_json(self):
        inventory = await self.comfy.resource_inventory()
        inventory["models"].append("krea2_turbo_int8_convrot.safetensors")
        self.comfy.resource_inventory = AsyncMock(return_value=inventory)
        await self.submit("active")
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        waiting = await self.submit("cards", model_profile="krea2", krea_cast={
            "enabled": True, "version": 2, "character_mode": "off", "clothing_mode": "off",
            "motif_mode": "fixed", "motif_fixed": "A small blue box.",
        })
        self.comfy.release.set()
        await self.manager.wait()
        batch = await self.history.get_batch(waiting["id"])
        self.assertEqual(batch["status"], "completed", batch.get("error"))
        self.assertEqual(len(self.comfy.submissions), 2)
        self.assertIn("A small blue box.", (await self.history.list_images())["items"][0]["positive_prompt"])
