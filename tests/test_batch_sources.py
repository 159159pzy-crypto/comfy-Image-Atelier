"""Admissions cross-check the editor's explicit selections and their durable sources."""
import asyncio
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import AsyncMock, patch

import test_single_backend as single
from anima_webui.batch_requests import BatchConflict
from test_batch_admission import BatchFixture
from test_batch_recovery import RecoveryFixture
from test_moss_workbench_integration import moss_inventory
from test_server import _write_fake_tools


class MotifRevisionTests(BatchFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        inventory = await self.comfy.resource_inventory()
        inventory["models"].append("krea2_turbo_int8_convrot.safetensors")
        self.comfy.resource_inventory = AsyncMock(return_value=inventory)
        created = await self.client.post("/api/krea-motifs/items", json={"title": "Scene", "text": "Original courtyard."})
        self.assertEqual(created.status, 201, await created.text())
        self.item = await created.json()
        self.settings = {"model_profile": "krea2", "krea_cast": {
            "enabled": True, "version": 2, "character_mode": "off", "clothing_mode": "off",
            "motif_mode": "pool", "motif_pool": {"mode": "include", "ids": [self.item["id"]]}},
            "input_revision": {"motifs": {self.item["id"]: self.item["entry_revision"]}}}

    async def change(self):
        response = await self.client.patch("/api/krea-motifs/items/" + self.item["id"], json={
            "text": "Changed courtyard.", "entry_revision": self.item["entry_revision"]})
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def test_retries_recall_admission_before_updated_motif_but_new_requests_recheck_it(self):
        first = await self.submit("original", **self.settings)
        await asyncio.wait_for(self.comfy.entered.wait(), 4)
        current = await self.change()
        retried = await self.submit("original", **self.settings)
        self.assertEqual(first["id"], retried["id"])
        stale = await self.submit("stale", 409, **self.settings)
        self.assertIn("母题", stale["error"])
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(json.loads(self.records()[0]["input_json"])["input_revision"]["motifs"],
                         self.settings["input_revision"]["motifs"])
        self.settings["input_revision"]["motifs"][self.item["id"]] = current["entry_revision"]
        await self.submit("fresh", **self.settings)
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual([item["prompt"]["1010:995"]["inputs"]["text"] for item in self.comfy.submissions],
                         ["Original courtyard.", "Changed courtyard."])

    async def test_motif_change_during_slow_validation_cannot_mix_revisions(self):
        async def changing(_expected):
            await self.change()
            return self.comfy.environment_id

        self.comfy.verify_environment = AsyncMock(side_effect=changing)
        stale = await self.submit("edited-during-preflight", 409, **self.settings)
        self.assertIn("母题", stale["error"])
        self.comfy.verify_environment.assert_awaited_once()
        self.assertFalse(self.records())
        self.assertFalse(self.comfy.submissions)


class SourceFixture(RecoveryFixture):
    async def start(self):
        await super().start()
        self.comfy.preview_items = [{
            "filename": "hero.safetensors", "display_name": "Hero", "base_model": "Anima",
            "file_path": str(self.root / "fixture" / "hero.safetensors"), "sha256": "a" * 64,
            "trigger_words": ["OriginalHero"], "trigger_metadata_available": True,
        }]
        self.comfy.lora_filenames = AsyncMock(return_value=["hero.safetensors"])

    async def api(self, method, path, body=None, status=200):
        response = await self.client.request(method, path, json=body)
        self.assertEqual(response.status, status, (await response.text())[:280])
        return await response.json()


class EditorSourceTests(SourceFixture):
    def assert_hero_strength(self, payload, strength):
        applied = [item for node in payload["prompt"].values() if node["class_type"] == "Lora Loader (LoraManager)"
                   for item in node["inputs"]["loras"]["__value__"] if item["active"]]
        self.assertEqual({(row["name"], row["strength"]) for row in applied}, {("hero.safetensors", strength)})

    async def test_queued_fifth_and_resumed_images_use_same_personal_entry_counts_rules_and_binding(self):
        person = (await self.api("GET", "/api/pools/character"))["items"][0]
        key = person["id"]
        await self.api("PUT", "/api/favorites/character/item", {"id": key, "groupIds": ["default"]})
        person = (await self.api("GET", "/api/pools/character"))["items"][0]
        garment = await self.api("POST", "/api/custom-prompts",
                                 {"section": "clothing", "title": "Wardrobe", "prompt": "blue coat"}, 201)
        lora = (await self.api("GET", "/api/lora-library?limit=10"))["items"][0]
        binding = "/api/character-lora-bindings/" + key
        await self.api("PUT", binding, {"loras": [{"id": lora["id"], "strength": 0.65}]})
        rule = await self.api("POST", "/api/prompt-rules", {"from": "scene", "to": "morning", "scopes": ["positive"]}, 201)
        settings = {"random_character": True, "random_clothing": True, "extra_prompt": "scene",
                    "female_count": 0, "male_count": 0, "seeds": {"sample_seed": 47, "prompt_seed": 12},
                    "pools": {item["section"]: {"mode": "include", "ids": [item["id"]]} for item in (person, garment)}}
        expected = {"entries": {item["id"]: item["entry_revision"] for item in (person, garment)}}
        gate, original = asyncio.Event(), self.comfy.wait_for_history

        async def hold_fifth(*args, **kwargs):
            if len(self.sent) == 6:
                self.release.clear()
                gate.set()
            return await original(*args, **kwargs)

        self.comfy.wait_for_history = hold_fifth
        self.missing = {7}
        self.release.clear()
        try:
            await self.submit("blocker")
            await asyncio.wait_for(self.delay.wait(), 8)
            waiting = await self.submit("portraits", count=8, input_revision=expected, **settings)
            self.assertEqual(waiting["status"], "queued")
            await self.api("PUT", "/api/favorites/character/item", {"id": key, "favorite": False})
            garment = await self.api("PUT", "/api/custom-prompts/" + garment["id"],
                                     {"entry_revision": garment["entry_revision"], "title": garment["title"],
                                      "section": "clothing", "prompt": "green coat"})
            await self.api("PUT", "/api/loras/triggers", {"filename": "hero.safetensors", "triggerWords": ["QueuedHero"]})
            await self.api("PUT", binding, {"loras": [{"id": lora["id"], "strength": 0.4}]})
            await self.api("PUT", "/api/prompt-rules/" + rule["id"], {"to": "evening"})
            self.release.set()
            await asyncio.wait_for(gate.wait(), 15)
            await self.api("PUT", "/api/custom-prompts/" + garment["id"],
                           {"entry_revision": garment["entry_revision"], "title": garment["title"],
                            "section": "clothing", "prompt": "gold coat"})
            await self.api("PUT", "/api/loras/triggers", {"filename": "hero.safetensors", "triggerWords": ["LatestHero"]})
            await self.api("PUT", binding, {"loras": [{"id": lora["id"], "strength": 0.2}]})
        finally:
            self.release.set()
        status = await self.manager.wait()
        self.assertEqual((status["status"], status["completed"]), ("unknown", 5), status)
        await self.close()
        self.tools = _write_fake_tools(self.root / "other-plugin")
        await self.start()
        self.assertEqual(len(self.sent), 7)
        known = next(row for row in (await self.api("GET", "/api/pools/character"))["items"] if row["id"] == key)
        self.assertTrue(known["retained"])
        item = await self.recovery(waiting["id"])
        self.assertEqual((item["completed"], item["unknown_count"], item["next_sequence"]), (5, 1, 7))
        await self.post(waiting["id"], "resume", 201, revision=item["revision"])
        await self.manager.wait()
        self.assertEqual(len(self.sent), 9)
        self.remote["remote-7"] = self.result("remote-7")
        await self.post(waiting["id"], "check")
        records = [row for row in (await self.history.list_images())["items"] if row["batch_id"] == waiting["id"]]
        self.assertEqual(sorted(row["sequence"] for row in records), list(range(1, 9)))
        for row in records:
            payload = self.sent[row["sequence"]]
            text = payload["prompt"]["1010:995"]["inputs"]["text"]
            self.assertEqual(row["positive_prompt"], text)
            for word in ("blue coat", "morning", "OriginalHero"):
                self.assertIn(word, text)
            self.assertEqual(row["resolved_selection"]["anima_people"][0]["count"], 1)
            self.assertEqual(row["lora_runtime"]["applied"][0]["strength"], 0.65)
            self.assert_hero_strength(payload, 0.65)
            self.assertEqual(row["prompt_assembly"], payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]["prompt_assembly"])
        await self.submit("outdated", 409, input_revision=expected, **settings)
        await self.submit("next", **settings)
        self.assertEqual((await self.manager.wait())["status"], "completed")
        current = (await self.history.list_images())["items"][0]
        for word in ("gold coat", "evening", "LatestHero"):
            self.assertIn(word, current["positive_prompt"])
        self.assertEqual(current["lora_runtime"]["applied"][0]["strength"], 0.2)
        self.assert_hero_strength(self.sent[-1], 0.2)
        count = len(self.sent)
        inventory = await self.comfy.resource_inventory()
        self.comfy.resource_inventory = AsyncMock(return_value={**inventory, "models": []})
        unavailable = await self.submit("missing-loader", 400, **settings)
        self.assertIn("缺少可用于当前模块的模型", unavailable["error"])
        self.assertIn(current["settings"]["model_name"], unavailable["error"])
        self.assertEqual(count, len(self.sent))


class StoredSourceTests(SourceFixture):

    async def large_pool(self):
        rows = [{"section": "clothing", "title": f"Workshop {n}", "prompt": f"blue coat {n}",
                 "trigger": [f"Coat_{n}"], "natural_text": f"Coat {n}. " + "蓝色衣料的缝线。" * 240}
                for n in range(56)]
        path = "/api/custom-prompts/import"
        response = await self.client.post(path + "/preview", json={"format": "json", "section": "clothing",
                                          "bundleName": "Wardrobe", "content": json.dumps({"items": rows}, ensure_ascii=False)})
        self.assertEqual(response.status, 200, (await response.text())[:240])
        preview = await response.json()
        response = await self.client.post(path, json={"section": "clothing", "rows": preview["rows"], "bundleName": "Wardrobe"})
        self.assertEqual(response.status, 200, (await response.text())[:240])
        self.assertEqual((await response.json())["imported"], len(rows))
        items = (await (await self.client.get("/api/custom-prompts?section=clothing")).json())["items"]
        ids = [item["id"] for item in items]
        self.assertEqual(len(ids), len(rows))
        return {"random_clothing": True, "pools": {"clothing": {"mode": "include", "ids": ids}},
                "seeds": {"sample_seed": 7, "prompt_seed": 3}}

    def body(self, batch_id):
        with closing(sqlite3.connect(self.history.path)) as db:
            row = db.execute("SELECT body FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()
        return row[0] if row else None

    async def test_completed_large_draw_releases_only_candidates_preserving_source_digest_and_receipt(self):
        settings = await self.large_pool()
        self.release.clear()
        try:
            first = await self.submit("large", **settings)
            await asyncio.wait_for(self.delay.wait(), 8)
            initial = self.records()[0]
            self.assertFalse("蓝色衣料" in initial["input_json"])
            self.assertIn("蓝色衣料", self.body(first["id"]))
            frozen = await self.manager.requests.resume_input(first["id"])
            self.assertEqual(len(frozen["candidates"]["clothing"]), len(settings["pools"]["clothing"]["ids"]))
        finally:
            self.release.set()
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertIsNone(self.body(first["id"]))
        self.assertEqual(self.records()[0]["input_digest"], initial["input_digest"])
        with self.assertRaisesRegex(BatchConflict, "已释放"):
            await self.manager.requests.resume_input(first["id"])
        await self.close()
        await self.start()
        repeated = await self.submit("large", **settings)
        self.assertEqual((repeated["id"], repeated["status"]), (first["id"], "completed"))
        self.assertEqual(len(self.sent), 1)
        image = (await self.history.list_images())["items"][0]
        self.assertEqual(image["settings"]["pools"]["clothing"]["ids"], settings["pools"]["clothing"]["ids"])
        self.assertIn(image["resolved_selection"]["clothing"][0]["prompt"], image["positive_prompt"])

    async def test_detached_source_damage_blocks_dispatch_without_consulting_the_live_pool(self):
        settings = await self.large_pool()
        self.release.clear()
        try:
            await self.submit("gate")
            await asyncio.wait_for(self.delay.wait(), 8)
            receipt = await self.submit("detached", **settings)
            self.assertEqual(receipt["status"], "queued")
            with closing(sqlite3.connect(self.history.path)) as db, db:
                db.execute("UPDATE batch_sources SET body='[]' WHERE batch_id=?", (receipt["id"],))
        finally:
            self.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.sent), 1)
        with self.assertRaisesRegex(BatchConflict, "候选"):
            await self.manager.requests.resume_input(receipt["id"])
        self.assertEqual((await self.manager.requests.progress(receipt["id"]))[0], 0)
        for restart in (False, True):
            if restart:
                await self.close()
                await self.start()
            current = await self.recovery(receipt["id"])
            self.assertFalse(current["can_resume"], current["restriction"])
            self.assertIn("候选", current["restriction"])
            self.assertEqual(len(self.sent), 1)

    async def test_pending_replacement_keeps_candidates_until_every_attempt_is_resolved(self):
        self.missing = {1}
        settings = await self.large_pool()
        receipt = await self.submit("missing", **settings)
        key = receipt["id"]
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        before = self.body(key)
        self.assertTrue(before)
        await self.close()
        await self.start()
        current = await self.recovery(key)
        self.assertEqual(len(self.sent), 1)
        await self.post(key, "replace", 201, revision=current["revision"], attempt_id=current["attempts"][0]["attempt_id"])
        await self.manager.wait()
        pending = await self.recovery(key)
        self.assertEqual((pending["completed"], pending["unknown_count"]), (1, 1))
        self.assertEqual(before, self.body(key))
        self.remote["remote-1"] = self.result("remote-1")
        await self.post(key, "check")
        self.assertIsNone(self.body(key))
        status = await self.post(key, "check")
        self.assertNotIn(key, [entry["id"] for entry in status["recovery"]])
        repeated = await self.history.get_batch(key)
        self.assertEqual((repeated["completed"], repeated["output_count"]), (1, 2))
        self.assertEqual(len(self.sent), 2)

    async def test_missing_body_on_restart_only_allows_receipt_verification(self):
        self.missing = {1}
        receipt = await self.submit("lost", count=3, **await self.large_pool())
        key = receipt["id"]
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        await self.close()
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("DELETE FROM batch_sources WHERE batch_id=?", (key,))
        await self.start()
        current = await self.recovery(key)
        self.assertFalse(current["can_resume"])
        self.assertFalse(current["attempts"][0]["can_replace"])
        self.assertIn("候选", current["restriction"])
        await self.post(key, "resume", 409, revision=current["revision"])
        self.remote["remote-1"] = self.result("remote-1")
        await self.post(key, "check")
        self.assertEqual((await self.history.get_batch(key))["completed"], 1)
        self.assertEqual(len(self.sent), 1)

    async def test_source_write_failure_rolls_back_acceptance_and_cancellation_retains_the_proof(self):
        settings = await self.large_pool()
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("""CREATE TRIGGER reject_copy BEFORE INSERT ON batch_sources
                          BEGIN SELECT RAISE(ABORT, 'simulated storage failure'); END""")
        await self.submit("without-space", 503, **settings)
        self.assertEqual(self.records(), [])
        self.assertFalse(self.sent)
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("DROP TRIGGER reject_copy")
        self.release.clear()
        try:
            gate = await self.submit("gate")
            await asyncio.wait_for(self.delay.wait(), 8)
            waiting = await self.submit("without-space", **settings)
            self.assertTrue(self.body(waiting["id"]))
            await self.manager.request_stop(gate["id"], clear_queue=True)
        finally:
            self.release.set()
        await self.manager.wait()
        self.assertEqual((await self.history.get_batch(waiting["id"]))["status"], "cancelled")
        self.assertTrue(self.body(waiting["id"]))
        self.assertEqual(len(self.sent), 1)


class CardSourceTests(unittest.IsolatedAsyncioTestCase):
    api = SourceFixture.api
    submit = BatchFixture.submit

    async def verify_profile(self, profile):
        fixture = single.SingleBackendTests()
        await fixture.asyncSetUp()
        self.addAsyncCleanup(fixture.asyncTearDown)
        self.client = fixture.client
        inventory = await fixture.comfy.resource_inventory()
        if profile == "moss_image":
            inventory.update(moss_inventory())
        else:
            inventory["models"].append("krea2_turbo_int8_convrot.safetensors")
        fixture.comfy.resource_inventory = AsyncMock(return_value=inventory)
        clothes = {"section": "clothing", "title": "Uniform", "prompt": "grey boots",
                   "trigger": ["Shoe_Code"], "natural_text": "white shoes"}
        garment = await self.api("POST", "/api/custom-prompts", clothes, 201)
        motif = await self.api("POST", "/api/krea-motifs/items", {
            "title": "Exhibition", "text": "A museum.", "composition_text": "At a museum. {{cast}}"}, 201)
        await self.api("POST", "/api/prompt-rules", {"model_profile": profile, "from": "Shoe_Code",
                                                      "to": "Original_Shoe", "scopes": ["positive"]}, 201)
        cast = {"enabled": True, "version": 2, "character_mode": "fixed",
                "character_fixed": "Ari, red coat, blue trousers, black boots",
                "clothing_mode": "pool", "clothing_pool": {"mode": "include", "ids": [garment["id"]]},
                "motif_mode": "pool", "motif_pool": {"mode": "include", "ids": [motif["id"]]}}
        settings = {"model_profile": profile, "prompt_source": "krea_cards", "krea_cast": cast}
        seen = {"entries": {garment["id"]: garment["entry_revision"]}, "motifs": {motif["id"]: motif["entry_revision"]}}
        modes = ("partial", "replace", "overlay")
        fixture.comfy.block = asyncio.Event()
        try:
            # Exercise detached card restoration independently of the default pool's size.
            with patch("anima_webui.batch_inputs.INLINE_SOURCES", 1):
                for mode in modes:
                    cast["wardrobe_mode"] = mode
                    job = await self.submit(mode, input_revision=seen, **settings)
                    if mode != "partial":
                        self.assertEqual(job["status"], "queued")
            await self.api("PATCH", "/api/krea-motifs/items/" + motif["id"], {
                "entry_revision": motif["entry_revision"], "composition_text": "At a garden. {{cast}}"})
            changed = await self.api("PUT", "/api/custom-prompts/" + garment["id"], {
                **clothes, "entry_revision": garment["entry_revision"], "natural_text": ""})
            response = await self.client.delete("/api/custom-prompts/" + garment["id"],
                                                headers={"If-Match": changed["entry_revision"]})
            self.assertEqual(response.status, 200, await response.text())
            current = await self.api("POST", "/api/custom-prompts", {
                **clothes, "natural_text": "green shoes", "trigger": ["New_Shoe"]}, 201)
            self.assertNotEqual(current["id"], garment["id"])
            await self.submit("stale", 409, input_revision=seen, **settings)
            cast["clothing_pool"]["ids"] = [current["id"]]
            await self.submit("fresh", **settings)
        finally:
            fixture.comfy.block.set()
        state = await fixture.manager.wait()
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(len(fixture.comfy.submissions), 4)
        history = list(reversed((await fixture.manager.history.list_images())["items"]))
        self.assertEqual(len(history), 4)
        encoder = "moss:primary:positive" if profile == "moss_image" else "1010:995"
        for index, record in enumerate(history):
            graph = fixture.comfy.submissions[index]["prompt"]
            text = graph[encoder]["inputs"]["text"]
            self.assertEqual(text, record["positive_prompt"])
            recipe = record["resolved_selection"]["krea_cast"][0]
            self.assertEqual(recipe["final_prompt"], text)
            self.assertEqual(recipe["actors"][0]["outfit"]["id"], garment["id"] if index < 3 else current["id"])
            if index == 3:
                for term in ("At a garden.", "green shoes", "New_Shoe"):
                    self.assertIn(term, text)
                self.assertNotIn("Original_Shoe", text)
                continue
            self.assertEqual(recipe["wardrobe_mode"], modes[index])
            self.assertEqual("black boots" in text, modes[index] == "overlay")
            self.assertEqual("red coat" in text, modes[index] != "replace")
            for term in ("white shoes", "Original_Shoe", "At a museum."):
                self.assertIn(term, text)
            self.assertNotIn("green shoes", text)
            self.assertNotIn("New_Shoe", text)
            self.assertEqual(record["prompt_assembly"]["trigger_sources"][0]["raw"], "Shoe_Code")

    async def test_krea_queued_modes_ignore_live_adaptation_motif_and_deletion(self):
        await self.verify_profile("krea2")

    async def test_moss_queued_modes_ignore_live_adaptation_motif_and_deletion(self):
        await self.verify_profile("moss_image")
