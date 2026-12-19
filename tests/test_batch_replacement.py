"""A supplement reuses the original slot's selections and file evidence."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

from anima_webui.comfy import ComfyExecutionError
from anima_webui.server import LORA_LIBRARY_KEY, RESOURCE_USAGE_KEY
from generation_client import approved_fixture_models
from test_batch_recovery import RecoveryFixture
from test_batch_sources import SourceFixture
from test_moss_workbench_integration import moss_inventory


class ReplacementCardTests(RecoveryFixture):
    async def verify_card(self, profile):
        inventory = await self.comfy.resource_inventory()
        if profile == "moss_image":
            inventory.update(moss_inventory())
            inventory.setdefault("node_inputs", {})["SpectrumMOSSImageAdaptive"] = {
                "model": ["MODEL"], "warn_unverified_sampler": ["BOOLEAN", {"default": True}],
                "forecast_gain": ["FLOAT", {"default": 0.9, "min": 0.0, "max": 1.0}],
            }
            model = inventory["models"][0]
            await approved_fixture_models(self.client.server.app, fingerprints={model: "v1:" + model})
        else:
            inventory["models"].append("krea2_turbo_int8_convrot.safetensors")
        self.comfy.resource_inventory = AsyncMock(return_value=inventory)
        ids = []
        for place in ("Museum", "Garden"):
            response = await self.client.post("/api/krea-motifs/items", json={"title": place, "text": place + "."})
            self.assertEqual(response.status, 201, await response.text())
            ids.append((await response.json())["id"])
        self.missing = {1}
        cast = {"enabled": True, "version": 2, "character_mode": "off", "clothing_mode": "off",
                "motif_mode": "pool", "motif_pool": {"mode": "include", "ids": ids}}
        sampling = {"spectrum_enabled": True} if profile == "moss_image" else {}
        batch = await self.submit("cards", count=2, model_profile=profile, krea_cast=cast, prompt_source="krea_cards",
                                  seeds={"sample_seed": 0, "prompt_seed": 123}, **sampling)
        state = await self.manager.wait()
        self.assertEqual(state["status"], "unknown", state["error"])
        item = await self.recovery(batch["id"])
        if sampling:
            inventory["node_inputs"]["SpectrumMOSSImageAdaptive"]["forecast_gain"][1]["default"] = 0.5
        await self.post(batch["id"], "replace", 201, revision=item["revision"],
                        attempt_id=item["attempts"][0]["attempt_id"])
        state = await self.manager.wait()
        self.assertEqual(self.positions(), [1, 1], state["error"])
        works = (await self.history.list_images())["items"]
        self.assertEqual(len(works), 1, state["error"])
        first, second = [s["extra_data"]["extra_pnginfo"]["anima_random_webui"] for s in self.sent]
        original = first["resolved_selection"]["krea_cast"][0]["final_prompt"]
        encoder = "moss:primary:positive" if profile == "moss_image" else "1010:995"
        actual = self.sent[1]["prompt"][encoder]["inputs"]["text"]
        self.assertEqual(original, actual)
        if sampling:
            for sent in self.sent:
                self.assertEqual(sent["prompt"]["moss:spectrum"]["inputs"]["forecast_gain"], 0.9)
        self.assertEqual(second["resolved_selection"]["krea_cast"][0]["final_prompt"], actual)
        self.assertEqual(works[0]["resolved_selection"], first["resolved_selection"])
        self.assertEqual(works[0]["positive_prompt"], original)
        self.assertEqual(works[0]["prompt_assembly"], first["prompt_assembly"])
        self.assertEqual((await self.manager.requests.progress(batch["id"]))[0], 1)

        pending = await self.recovery(batch["id"])
        await self.post(batch["id"], "resume", 201, revision=pending["revision"])
        state = await self.manager.wait()
        self.assertEqual(self.positions(), [1, 1, 2], state["error"])
        final = self.sent[2]["prompt"][encoder]["inputs"]["text"]
        self.assertNotEqual(final, original)
        self.remote["remote-1"] = self.result("remote-1")
        await self.post(batch["id"], "check")
        settled = await self.history.get_batch(batch["id"])
        self.assertEqual((settled["completed"], settled["output_count"], settled["unknown_count"]), (2, 3, 0))
        recovered = [row for row in (await self.history.list_images())["items"] if row["sequence"] == 1]
        self.assertEqual(len(recovered), 2)
        self.assertTrue(all(row["resolved_selection"] == first["resolved_selection"] for row in recovered))

    async def test_krea_card_replacement_keeps_the_attempt_recipe_and_cursor(self):
        await self.verify_card("krea2")

    async def test_moss_card_replacement_keeps_the_attempt_recipe_and_sampling(self):
        await self.verify_card("moss_image")


class ReplacementBindingTests(SourceFixture):
    async def bind_unknown(self, *, inspected=True):
        self.file = {"name": "hero.safetensors", "fingerprint": "v2:" + "7" * 64, "status": "recognized"}

        async def inspect(**kwargs):
            return {"version": 1, "supported": True, "items": [], "lora_files": [deepcopy(self.file)]}

        if inspected:
            self.comfy.resource_inspection = inspect
        person = (await self.api("GET", "/api/pools/character"))["items"][0]
        lora = (await self.api("GET", "/api/lora-library?limit=10"))["items"][0]
        self.binding = "/api/character-lora-bindings/" + person["id"]
        self.lora = lora["id"]
        await self.api("PUT", self.binding, {"loras": [{"id": self.lora, "strength": 0.65}]})
        self.missing = {1}
        batch = await self.submit("character", count=2, random_character=True, random_pose=True,
                                  female_count=0, male_count=0, extra_prompt="stone",
                                  pools={"character": {"mode": "include", "ids": [person["id"]]}, "pose": {"mode": "all"}})
        state = await self.manager.wait()
        self.assertEqual(state["status"], "unknown", state["error"])
        self.item = await self.recovery(batch["id"])
        metadata = self.sent[0]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
        files = [i for i in metadata["resource_resolution"]["resources"] if i["kind"] == "loras"]
        if inspected:
            self.assertEqual([i["fingerprint"] for i in files], [self.file["fingerprint"]])
        self.assertIn("OriginalHero", metadata["positive_prompt"])
        return metadata

    async def replace_first(self):
        await self.post(self.item["id"], "replace", 201, revision=self.item["revision"],
                        attempt_id=self.item["attempts"][0]["attempt_id"])
        return await self.manager.wait()

    async def test_same_name_file_change_must_not_be_sent_as_identical(self):
        await self.bind_unknown()
        self.file["fingerprint"] = "v2:" + "8" * 64
        state = await self.replace_first()
        self.assertEqual(self.positions(), [1], state["error"])
        self.assertIn("hero.safetensors", state["error"])
        self.assertEqual(state["status"], "unknown")
        self.assertIn("未派发", state["error"])
        pending = await self.recovery(self.item["id"])
        self.assertTrue(pending["can_resume"])
        self.assertEqual(pending["next_sequence"], 2)
        self.assertTrue(pending["attempts"][0]["can_replace"])
        self.assertEqual(pending["attempts"], self.item["attempts"])

        self.file["fingerprint"] = "v2:" + "7" * 64
        await self.post(self.item["id"], "replace", 409, revision=self.item["revision"],
                        attempt_id=self.item["attempts"][0]["attempt_id"])
        self.assertEqual(self.positions(), [1])
        self.item = pending
        await self.replace_first()
        self.assertEqual(self.positions(), [1, 1])
        pending = await self.recovery(self.item["id"])
        await self.post(self.item["id"], "resume", 201, revision=pending["revision"])
        await self.manager.wait()
        self.assertEqual(self.positions(), [1, 1, 2])

    async def test_stop_during_failed_recheck_prevents_further_manual_grants(self):
        await self.bind_unknown()
        self.file["fingerprint"] = "v2:" + "8" * 64
        entered, release = asyncio.Event(), asyncio.Event()
        inspect = self.comfy.resource_inspection

        async def gated(**kwargs):
            entered.set()
            await release.wait()
            return await inspect(**kwargs)

        self.comfy.resource_inspection = gated
        try:
            await self.post(self.item["id"], "replace", 201, revision=self.item["revision"],
                            attempt_id=self.item["attempts"][0]["attempt_id"])
            await asyncio.wait_for(entered.wait(), 5)
            await self.post(self.item["id"], "stop")
        finally:
            release.set()
        self.assertEqual((await self.manager.wait())["status"], "stopped")
        pending = await self.recovery(self.item["id"])
        self.assertFalse(pending["can_resume"])
        self.assertFalse(pending["attempts"][0]["can_replace"])
        self.assertEqual(self.positions(), [1])

    async def test_confirmed_execution_failure_after_a_new_grant_is_terminal(self):
        await self.bind_unknown()
        self.comfy.wait_for_history = AsyncMock(side_effect=ComfyExecutionError("replacement failed"))
        state = await self.replace_first()
        self.assertEqual(state["status"], "error")
        pending = await self.recovery(self.item["id"])
        self.assertFalse(pending["can_resume"])
        self.assertFalse(pending["attempts"][0]["can_replace"])
        self.assertEqual(self.positions(), [1, 1])

    async def test_marking_the_replacement_manually_cannot_verify_the_previous_file(self):
        await self.bind_unknown()
        self.file["fingerprint"] = "v2:" + "8" * 64
        self.comfy.preview_items[0]["fingerprint"] = self.file["fingerprint"]
        app = self.client.server.app
        index = await app[LORA_LIBRARY_KEY].classifications(refresh=True)
        adapter = next(row for row in index["items"] if row["name"] == self.file["name"])
        self.assertEqual(adapter["fingerprint"], self.file["fingerprint"])
        await app[RESOURCE_USAGE_KEY].set_usage("loras", adapter["name"], ["anima.lora"], adapter["fingerprint"],
                                                item=adapter, usage_token=adapter["usage_token"])
        rows = await app[LORA_LIBRARY_KEY].classifications(refresh=True)
        self.assertEqual(rows["items"][0]["classification_source"], "manual")
        state = await self.replace_first()
        self.assertEqual(self.positions(), [1], state["error"])
        self.assertIn("hero.safetensors", state["error"])

    async def test_missing_binding_does_not_adopt_another_current_file(self):
        await self.bind_unknown()
        self.file["name"] = "other.safetensors"
        self.comfy.preview_items = []
        self.comfy.lora_filenames = AsyncMock(return_value=[self.file["name"]])
        state = await self.replace_first()
        self.assertEqual(self.positions(), [1], state["error"])
        self.assertIn("hero.safetensors", state["error"])

    async def test_editing_current_trigger_and_strength_must_not_change_replacement(self):
        metadata = await self.bind_unknown(inspected=False)
        await self.api("PUT", "/api/loras/triggers", {"filename": "hero.safetensors", "triggerWords": ["NewHero"]})
        await self.api("PUT", self.binding, {"loras": [{"id": self.lora, "strength": 0.2}]})
        state = await self.replace_first()
        self.assertEqual(self.positions(), [1, 1], state["error"])
        secondary = self.sent[1]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
        for key in ("resolved_selection", "prompt_assembly", "positive_prompt", "negative_prompt", "lora_runtime"):
            self.assertEqual(secondary[key], metadata[key], key)
        self.assertEqual(self.sent[1]["prompt"]["1010:995"]["inputs"]["text"], metadata["positive_prompt"])

    async def test_unchanged_inspected_file_can_repeat_the_same_draw(self):
        metadata = await self.bind_unknown()
        state = await self.replace_first()
        self.assertEqual(self.positions(), [1, 1], state["error"])
        image, = (await self.history.list_images())["items"]
        self.assertEqual(image["positive_prompt"], metadata["positive_prompt"])
        self.assertEqual(image["lora_runtime"], metadata["lora_runtime"])
