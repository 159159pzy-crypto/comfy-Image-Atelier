"""Krea history freezes prompts for replay and only rerolls complete configurations."""
import asyncio
import unittest
from unittest.mock import patch

from test_server import FAKE_TOOLS_DATASETS
from test_moss_workbench_integration import moss_inventory
import test_single_backend as fixtures
from anima_webui.server import HISTORY_KEY


class KreaCastHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.SingleBackendTests()
        with patch.dict(FAKE_TOOLS_DATASETS, {
            "character_data.js": [{"name": name, "gender": "1girl"} for name in ("June", "Iris", "River", "Anne")],
            "clothing_data.js": [{"id": name, "name": name, "tags": name}
                                 for name in ("blue coat", "red jacket", "gold dress", "green vest")],
        }), patch("anima_webui.krea_motifs._read_defaults", return_value={}):
            await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        self.client = self.fixture.client
        self.history = self.fixture.app[HISTORY_KEY]
        inventory = await self.fixture.comfy.resource_inventory()
        inventory["models"].append("krea2_turbo_int8_convrot.safetensors")

        async def with_krea():
            return inventory

        self.fixture.comfy.resource_inventory = with_krea
        self.settings = {"model_profile": "krea2", "count": 1, "krea_cast": {"enabled": True, "people_count": 3}}

    async def generated(self, path, body):
        response = await self.client.post(path, json=body)
        self.assertEqual(response.status, 201, await response.text())
        result = await self.fixture.manager.wait()
        self.assertEqual(result["status"], "completed", result)
        return (await self.history.list_images())["items"][0]

    async def test_natural_sources_apply_exact_rules_once_through_encoders_and_rerolls(self):
        async def create(path, body):
            response = await self.client.post(path, json=body)
            self.assertEqual(response.status, 201, await response.text())
            return (await response.json())["id"]

        initial = "Courtyard. {{cast}}"
        middle = "Atrium. {{cast}}"
        ids = {
            "character": await create("/api/custom-prompts", {"section": "character", "title": "Mira", "prompt": "Mira"}),
            "clothing": await create("/api/custom-prompts", {"section": "clothing", "title": "Coat", "prompt": "blue coat"}),
            "motif": await create("/api/krea-motifs/items", {"title": "Scene", "text": initial}),
        }
        moss_resources = {**await self.fixture.comfy.resource_inventory(), **moss_inventory()}

        async def installed_moss():
            return moss_resources

        for profile in ("krea2", "moss_image"):
            if profile == "moss_image":
                self.fixture.comfy.resource_inventory = installed_moss
            for a, b, c, scope in (
                ("Mira", "Noa", "Theo", "positive"), ("blue coat", "gold vest", "red jacket", "positive"),
                (initial, middle, "Hall. {{cast}}", "positive"), ("Oak.", "Elm.", "Willow.", "positive"),
                ("Blur.", "Noise.", "Grain.", "negative"),
            ):
                for source, target in ((a, b), (b, c)):
                    await create("/api/prompt-rules", {"model_profile": profile, "from": source, "to": target, "scopes": [scope]})
            for mode in ("fixed", "pool"):
                with self.subTest(profile=profile, mode=mode):
                    settings = {"model_profile": profile, "count": 1, "extra_prompt": "Oak.", "negative_prompt": "Blur."}
                    cast = {"version": 2, "enabled": True}
                    for key, val in (("character", "Mira"), ("clothing", "blue coat"), ("motif", initial)):
                        cast[key + "_mode"] = mode
                        cast[key + "_fixed"] = val
                        cast[key + "_pool"] = {"mode": "include", "ids": [ids[key]]}
                    settings["krea_cast"] = cast
                    if profile == "moss_image":
                        settings["prompt_source"] = "krea_cards"
                    first = await self.generated("/api/batches", settings)
                    record = first
                    for action in (None, "replay", "settings_reroll"):
                        if action:
                            body = {"mode": action, **({"count": 1} if action == "settings_reroll" else {})}
                            record = await self.generated(f"/api/history/{record['id']}/regenerate", body)
                        graph = self.fixture.comfy.submissions[-1]["prompt"]
                        positive = graph["moss:primary:positive" if profile == "moss_image" else "1010:995"]["inputs"]["text"]
                        self.assertEqual(positive, record["positive_prompt"])
                        self.assertEqual(record["negative_prompt"], "Noise.")
                        self.assertEqual(positive, first["positive_prompt"])
                        self.assertTrue(positive.endswith("\nElm."), positive)
                        self.assertEqual(record["prompt_assembly"]["authored_fields"]["extra_prompt"], "Oak.")
                        self.assertEqual(record["settings"]["extra_prompt"], "Oak.")
                        png = self.fixture.comfy.submissions[-1]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
                        self.assertEqual(png["settings"]["negative_prompt"], "Blur.")
                        self.assertEqual(png["prompt_assembly"], record["prompt_assembly"])
                        for expected in ("Atrium.", "Noa", "gold vest"):
                            self.assertIn(expected, positive)
                        entry = record["resolved_selection"]["krea_cast"][0]
                        self.assertEqual(entry["motif"]["text"], initial)
                        self.assertEqual(entry["actors"][0]["character"]["source_text"], "Mira")
                        self.assertEqual(entry["actors"][0]["outfit"]["source_text"], "blue coat")

    async def test_character_clothing_manual_and_lora_sources_point_into_the_actual_encoder_text(self):
        async def create(path, body):
            response = await self.client.post(path, json=body)
            self.assertEqual(response.status, 201, await response.text())
            return (await response.json())["id"]

        person = await create("/api/custom-prompts", {
            "section": "character", "title": "Ari", "trigger": ["Ari_Id"],
            "tags": ["silver hair"], "prompt": "Ari_Id, silver hair",
            "natural_text": "Ari_Id studies a map.    \nTwo birds cross the sky."})
        clothes = await create("/api/custom-prompts", {
            "section": "clothing", "title": "coat", "trigger": ["Blue_Coat"],
            "prompt": "blue coat", "natural_text": "a navy jacket and white shoes"})
        protected = "Blue_Coat"
        handwritten = "🎨 卡片上手写 Blue_Coat。"
        extra = handwritten + "\n" + protected
        inventory = {**await self.fixture.comfy.resource_inventory(), **moss_inventory()}

        async def installed_moss():
            return inventory

        for profile in ("krea2", "moss_image"):
            if profile == "moss_image":
                self.fixture.comfy.resource_inventory = installed_moss
            rules = {}
            for scope, target in (("positive", "Entry_Only"), ("lora", "Managed_Only")):
                rules[target] = await create("/api/prompt-rules", {"from": protected, "to": target,
                                                                     "model_profile": profile, "scopes": [scope]})
            settings = {
                "model_profile": profile, "prompt_source": "krea_cards", "count": 1,
                "extra_prompt": extra, "lora_managed_triggers": [protected],
                "krea_cast": {"enabled": True, "version": 2, "wardrobe_mode": "partial",
                              "character_pool": {"mode": "include", "ids": [person]},
                              "clothing_pool": {"mode": "include", "ids": [clothes]},
                              "motif_mode": "fixed", "motif_composition_fixed":
                                  "A quiet garden.    \n\n{{character}}   \n{{outfit:upper}}"},
            }
            first = await self.generated("/api/batches", settings)
            for action in (None, "settings_reroll", "replay", "prompt_variant"):
                with self.subTest(profile=profile, action=action):
                    if action == "replay":
                        for target, rule_id in rules.items():
                            response = await self.client.put("/api/prompt-rules/" + rule_id, json={
                                "model_profile": profile, "to": "Changed_" + target})
                            self.assertEqual(response.status, 200, await response.text())
                    record = first
                    if action:
                        record = await self.generated(f"/api/history/{first['id']}/regenerate",
                                                      {"mode": action, **({"count": 1} if action != "replay" else {})})
                    submission = self.fixture.comfy.submissions[-1]
                    encoder = "moss:primary:positive" if profile == "moss_image" else "1010:995"
                    text = submission["prompt"][encoder]["inputs"]["text"]
                    self.assertEqual(text, first["positive_prompt"])
                    self.assertEqual(text, record["positive_prompt"])
                    self.assertEqual(record["settings"]["extra_prompt"], extra)
                    self.assertEqual(record["prompt_assembly"]["authored_fields"]["lora_managed_triggers"], [protected])
                    self.assertEqual(text.count("Entry_Only"), 1)
                    self.assertEqual(text.count("Managed_Only"), 1)
                    self.assertIn(handwritten, text)
                    self.assertNotIn("white shoes", text)
                    recipe = record["resolved_selection"]["krea_cast"][0]
                    self.assertEqual(recipe["final_prompt"], text)
                    sources = recipe["trigger_sources"]
                    self.assertEqual(record["prompt_assembly"]["trigger_sources"], sources)
                    self.assertEqual({item["source"] for item in sources}, {"character", "clothing", "manual", "lora"})
                    for item in sources:
                        self.assertEqual(text[item["start"]:item["end"]], item["text"], item)
            current = await self.generated(f"/api/history/{first['id']}/regenerate", {"mode": "settings_reroll", "count": 1})
            submission = self.fixture.comfy.submissions[-1]
            self.assertEqual(current["positive_prompt"], submission["prompt"][encoder]["inputs"]["text"])
            self.assertIn("Changed_Entry_Only", current["positive_prompt"])
            self.assertIn("Changed_Managed_Only", current["positive_prompt"])
            self.assertIn(handwritten, current["positive_prompt"])
            for row in current["prompt_assembly"]["trigger_sources"]:
                self.assertEqual(current["positive_prompt"][row["start"]:row["end"]], row["text"])

    async def test_frozen_modes_survive_deleted_motif_and_partial_redraw_is_rejected(self):
        created = await self.client.post("/api/krea-motifs/items", json={"title": "车站构图", "text": "At a station. {{cast}}"})
        self.assertEqual(created.status, 201, await created.text())
        motif_id = (await created.json())["id"]
        source = await self.generated("/api/batches", self.settings)
        recipe = source["resolved_selection"]["krea_cast"][0]
        self.assertEqual(len(recipe["actors"]), 3)
        self.assertEqual(recipe["motif"]["id"], motif_id)
        self.assertTrue((await self.history.list_images(q="车站构图"))["items"])
        base = f"/api/history/{source['id']}"
        response = await self.client.delete(f"/api/krea-motifs/items/{motif_id}")
        self.assertEqual(response.status, 200)
        options = await (await self.client.get(base + "/regeneration-options")).json()
        self.assertFalse(options["modes"]["settings_reroll"]["available"], options)
        self.assertEqual(set(options["modes"]), {"replay", "prompt_variant", "settings_reroll"})
        self.assertEqual(options["sections"], {})
        for target in ("cast.character.0", "cast.outfit.2", "cast.motif", "pose"):
            unavailable = await self.client.post(base + "/regenerate",
                                                 json={"mode": "content_redraw", "count": 1, "sections": [target]})
            self.assertEqual(unavailable.status, 400)
            self.assertIn("整组", (await unavailable.json())["error"])
        self.assertEqual(len(self.fixture.comfy.submissions), 1)
        replay = await self.generated(base + "/regenerate", {"mode": "replay"})
        for key in ("positive_prompt", "negative_prompt", "sample_seed", "prompt_seed", "resolved_selection"):
            self.assertEqual(replay[key], source[key], key)
        variant = await self.generated(base + "/regenerate", {"mode": "prompt_variant", "count": 1})
        for key in ("positive_prompt", "negative_prompt", "prompt_seed", "resolved_selection"):
            self.assertEqual(variant[key], source[key], key)
        self.assertNotEqual(variant["sample_seed"], source["sample_seed"])

    async def test_preflight_does_not_submit_empty_library_or_insufficient_people(self):
        empty = await self.client.post("/api/batches", json=self.settings)
        self.assertEqual(empty.status, 400, await empty.text())
        await self.client.post("/api/krea-motifs/items", json={"title": "Rain", "text": "In the rain."})
        self.settings["krea_cast"]["people_count"] = 6
        too_few = await self.client.post("/api/batches", json=self.settings)
        self.assertEqual(too_few.status, 400, await too_few.text())
        self.assertIn("4", (await too_few.json())["error"])
        self.assertEqual(self.fixture.comfy.submissions, [])

    async def test_fixed_only_reroll_uses_draft_text_without_a_pool(self):
        settings = {**self.settings, "krea_cast": {"enabled": True, "version": 2, "character_mode": "off",
                    "clothing_mode": "pool", "motif_mode": "fixed", "motif_fixed": "At the lake.\n\nEvening light."}}
        source = await self.generated("/api/batches", settings)
        base = f"/api/history/{source['id']}"
        options = await (await self.client.get(base + "/regeneration-options")).json()
        self.assertEqual(set(options["modes"]), {"replay", "prompt_variant", "settings_reroll"})
        self.assertTrue(all(option["available"] for option in options["modes"].values()), options)
        rerolled = await self.generated(base + "/regenerate", {"mode": "settings_reroll", "count": 1})
        self.assertEqual(rerolled["positive_prompt"], source["positive_prompt"])
        self.assertEqual(rerolled["resolved_selection"]["krea_cast"][0]["actors"], [])
        self.assertNotEqual(rerolled["sample_seed"], source["sample_seed"])
        self.assertEqual(self.fixture.manager.draw_store.snapshot(), {})

    async def test_classic_random_record_only_offers_three_modes(self):
        source = await self.generated("/api/batches", {"model_profile": "krea2", "count": 1, "extra_prompt": "A lake."})
        base = f"/api/history/{source['id']}"
        options = await (await self.client.get(base + "/regeneration-options")).json()
        self.assertEqual(options["sections"], {})
        self.assertEqual(set(options["modes"]), {"replay", "prompt_variant", "settings_reroll"})
        unavailable = await self.client.post(base + "/regenerate", json={"mode": "content_redraw", "sections": ["character"]})
        self.assertEqual(unavailable.status, 400)
        self.assertEqual(len(self.fixture.comfy.submissions), 1)

    async def test_retired_text_pool_blocks_only_live_draws_including_replayed_history(self):
        settings = {"model_profile": "krea2", "workbench": "random", "extra_prompt": "Authored.",
                    "krea_prompt_pool": {"enabled": True, "ids": ["retired"], "excluded_ids": []}}
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 400)
        self.assertIn("已停用", (await response.json())["error"])
        await self.history.create_batch("old-prose", 1, settings)
        original = await self.history.add_image(
            batch_id="old-prose", sequence=1, prompt_id="old-prose", image={"filename": "legacy.png"},
            settings=settings, positive_prompt="Frozen text.\nAuthored.", negative_prompt="",
            sample_seed=75, prompt_seed=17, resolved_selection={"krea_prompt_pool": [{"id": "retired", "text": "Frozen text."}]})
        base = f"/api/history/{original['id']}"
        for mode in ("replay", "prompt_variant"):
            options = (await (await self.client.get(base + "/regeneration-options")).json())["modes"]
            self.assertTrue(options[mode]["available"], options[mode])
            self.assertFalse(options["settings_reroll"]["available"])
            self.assertIn("已停用", " ".join(options["settings_reroll"]["reasons"]))
            blocked = await self.client.post(base + "/regenerate", json={"mode": "settings_reroll", "count": 1})
            self.assertEqual(blocked.status, 400)
            record = await self.generated(base + "/regenerate", {"mode": mode, **({"count": 1} if mode == "prompt_variant" else {})})
            self.assertEqual(record["positive_prompt"], original["positive_prompt"])
            self.assertEqual(record["negative_prompt"], "")
            self.assertEqual(record["prompt_seed"], 17)
            if mode == "replay":
                self.assertEqual(record["sample_seed"], 75)
            else:
                self.assertNotEqual(record["sample_seed"], 75)
            self.assertNotIn("krea_prompt_pool", record["settings"])
            base = f"/api/history/{record['id']}"

    async def test_sparse_retired_history_keeps_reroll_reason_after_replay(self):
        settings = {"model_profile": "krea2", "krea_prompt_pool": {"enabled": True}}
        await self.history.create_batch("sparse-prose", 1, settings)
        original = await self.history.add_image(
            batch_id="sparse-prose", sequence=1, prompt_id="old", image={"filename": "old.png"},
            settings=settings, positive_prompt="Saved prose.", negative_prompt="", sample_seed=1, prompt_seed=2)
        replay = await self.generated(f"/api/history/{original['id']}/regenerate", {"mode": "replay"})
        self.assertEqual(replay["positive_prompt"], "Saved prose.")
        self.assertEqual(replay["resolved_selection"]["krea_prompt_pool"], [])
        options = await (await self.client.get(f"/api/history/{replay['id']}/regeneration-options")).json()
        self.assertTrue(options["modes"]["replay"]["available"])
        self.assertIn("已停用", " ".join(options["modes"]["settings_reroll"]["reasons"]))

    async def test_retired_pool_routes_and_disabled_settings(self):
        for method, path in (("GET", "/api/prompt-pools"), ("POST", "/api/prompt-pools/items"),
                             ("POST", "/api/prompt-pools/query"), ("GET", "/api/favorites/prompt?model_profile=krea2")):
            response = await self.client.request(method, path)
            self.assertEqual(response.status, 404, path)
        config = await (await self.client.get("/api/config")).json()
        self.assertNotIn("prompt_pools", config["storage_status"])
        self.assertNotIn("krea_prompt_pool", config["defaults"])
        record = await self.generated("/api/batches", {"model_profile": "krea2", "extra_prompt": "Manual prose.",
                                                      "count": 1, "krea_prompt_pool": {"enabled": False, "ids": ["old"]}})
        self.assertEqual(record["positive_prompt"], "Manual prose.")
        self.assertNotIn("krea_prompt_pool", record["settings"])

    async def test_frozen_krea_keeps_a_saved_empty_negative_prompt(self):
        settings = {"model_profile": "krea2", "workbench": "random", "negative_prompt": "authored draft negative"}
        await self.history.create_batch("krea-empty-negative", 1, settings)
        source = await self.history.add_image(batch_id="krea-empty-negative", sequence=1, prompt_id="old",
                                              image={"filename": "old.png"}, positive_prompt="A lakeside path.",
                                              negative_prompt="", sample_seed=75, prompt_seed=17, settings=settings)
        for body in ({"mode": "replay"}, {"mode": "prompt_variant", "count": 1}):
            replay = await self.generated(f"/api/history/{source['id']}/regenerate", body)
            self.assertEqual(replay["negative_prompt"], "")
            encoders = [node["inputs"].get("text") for node in self.fixture.comfy.submissions[-1]["prompt"].values()
                        if node["class_type"] == "CLIPTextEncode"]
            self.assertIn("A lakeside path.", encoders)
            self.assertNotIn(settings["negative_prompt"], encoders)

    async def test_queued_frozen_sources_and_reroll_keep_their_own_motif_versions(self):
        manager = self.fixture.manager
        response = await self.client.post("/api/krea-motifs/items", json={"title": "Lake", "text": "Morning at the lake.",
                                                                         "composition_text": "{{cast}} Morning at the lake."})
        motif_id = (await response.json())["id"]
        first = await self.generated("/api/batches", self.settings)
        response = await self.client.patch(f"/api/krea-motifs/items/{motif_id}",
                                           json={"composition_text": "{{cast}} Twilight at the lake."})
        self.assertEqual(response.status, 200, await response.text())
        second = await self.generated("/api/batches", self.settings)
        self.fixture.comfy.block = asyncio.Event()
        try:
            reroll = await self.client.post(f"/api/history/{first['id']}/regenerate",
                                            json={"mode": "settings_reroll", "count": 1})
            self.assertEqual(reroll.status, 201, await reroll.text())
            reroll_id = (await reroll.json())["id"]
            deleted = await self.client.delete(f"/api/krea-motifs/items/{motif_id}")
            self.assertEqual(deleted.status, 200)
            with (patch.object(manager.krea_motifs, "resolve_records", side_effect=AssertionError("live motif")),
                  patch.object(manager.catalog, "selected_records", side_effect=AssertionError("live catalogue"))):
                responses = await asyncio.gather(
                    self.client.post(f"/api/history/{first['id']}/regenerate", json={"mode": "replay"}),
                    self.client.post(f"/api/history/{second['id']}/regenerate", json={"mode": "prompt_variant", "count": 1}),
                )
                for response in responses:
                    self.assertEqual(response.status, 201, await response.text())
                    self.assertEqual((await response.json())["status"], "queued")
                self.fixture.comfy.block.set()
                self.assertEqual((await manager.wait())["status"], "completed")
        finally:
            self.fixture.comfy.block.set()
        records = (await self.history.list_images())["items"]
        self.assertEqual(len(records), 5)
        rerolled = next(row for row in records if row["batch_id"] == reroll_id)
        self.assertIn("Twilight at the lake.", rerolled["positive_prompt"])
        frozen = [row for row in records if row["id"] not in {first["id"], second["id"], rerolled["id"]}]
        for source in (first, second):
            matches = [row for row in frozen if row["positive_prompt"] == source["positive_prompt"]]
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]["resolved_selection"], source["resolved_selection"])
            self.assertEqual(matches[0]["prompt_seed"], source["prompt_seed"])
            self.assertEqual(matches[0]["sample_seed"] == source["sample_seed"], source == first)
