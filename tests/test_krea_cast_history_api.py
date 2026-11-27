"""The saved Krea recipe is the authority for partial redraw and replay."""
import unittest
from unittest.mock import patch

from test_server import FAKE_TOOLS_DATASETS
import test_single_backend as fixtures
from anima_webui.server import HISTORY_KEY


class KreaCastHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.SingleBackendTests()
        with patch.dict(FAKE_TOOLS_DATASETS, {
            "character_data.js": [{"name": name, "gender": "1girl"} for name in ("June", "Iris", "River", "Anne")],
            "clothing_data.js": [{"id": name, "name": name, "tags": name}
                                 for name in ("blue coat", "red jacket", "gold dress", "green vest")],
        }):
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

    async def test_redraw_after_deleted_motif_keeps_other_slots_and_replay(self):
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
        self.assertTrue(options["modes"]["content_redraw"]["available"])
        self.assertFalse(options["sections"]["cast.motif"]["canRedraw"])
        self.assertTrue(options["sections"]["cast.outfit.2"]["canRedraw"])
        unavailable = await self.client.post(base + "/regenerate", json={"mode": "content_redraw", "count": 1,
                                                                       "sections": ["cast.motif"]})
        self.assertEqual(unavailable.status, 400)
        replaced = await self.generated(base + "/regenerate", {"mode": "content_redraw", "count": 1,
                                                               "sections": ["cast.outfit.2"]})
        next_recipe = replaced["resolved_selection"]["krea_cast"][0]
        self.assertEqual(next_recipe["motif"], recipe["motif"])
        self.assertEqual(next_recipe["actors"][:2], recipe["actors"][:2])
        self.assertEqual(next_recipe["actors"][2]["character"], recipe["actors"][2]["character"])
        self.assertNotEqual(next_recipe["actors"][2]["outfit"]["id"], recipe["actors"][2]["outfit"]["id"])
        self.assertNotEqual(replaced["sample_seed"], source["sample_seed"])
        replay = await self.generated(base + "/regenerate", {"mode": "replay"})
        for key in ("positive_prompt", "negative_prompt", "sample_seed", "prompt_seed", "resolved_selection"):
            self.assertEqual(replay[key], source[key], key)

    async def test_preflight_does_not_submit_empty_library_or_insufficient_people(self):
        empty = await self.client.post("/api/batches", json=self.settings)
        self.assertEqual(empty.status, 400, await empty.text())
        await self.client.post("/api/krea-motifs/items", json={"title": "Rain", "text": "In the rain."})
        self.settings["krea_cast"]["people_count"] = 6
        too_few = await self.client.post("/api/batches", json=self.settings)
        self.assertEqual(too_few.status, 400, await too_few.text())
        self.assertIn("4", (await too_few.json())["error"])
        self.assertEqual(self.fixture.comfy.submissions, [])

    async def test_batch_motif_redraw_only_advances_the_target_bag(self):
        for word in ("Lake", "Forest", "Sky", "Market"):
            created = await self.client.post("/api/krea-motifs/items", json={"title": word, "text": f"{{{{cast}}}} Near the {word}."})
            self.assertEqual(created.status, 201, await created.text())
        source = await self.generated("/api/batches", self.settings)
        original = source["resolved_selection"]["krea_cast"][0]
        draws = self.fixture.manager.draw_store
        before = draws.snapshot()
        response = await self.client.post(f"/api/history/{source['id']}/regenerate",
                                          json={"mode": "content_redraw", "count": 3, "sections": ["cast.motif"]})
        self.assertEqual(response.status, 201, await response.text())
        batch_id = (await response.json())["id"]
        result = await self.fixture.manager.wait()
        self.assertEqual(result["status"], "completed", result)
        recipes = [row["resolved_selection"]["krea_cast"][0] for row in (await self.history.list_images())["items"]
                   if row["batch_id"] == batch_id]
        ids = {recipe["motif"]["id"] for recipe in recipes}
        self.assertEqual(len(ids), 3)
        self.assertNotIn(original["motif"]["id"], ids)
        self.assertTrue(all(recipe["actors"] == original["actors"] for recipe in recipes))
        after = draws.snapshot()
        self.assertEqual(before, {key: after[key] for key in before})
        self.assertEqual({key.split("|")[0] for key in after.keys() - before.keys()}, {"krea_cast.motif.cast.motif"})
