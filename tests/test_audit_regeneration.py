"""History regeneration contracts across migration and dispatch boundaries."""
import copy
import asyncio
import unittest

import pytest

from history_peer import archived_image, verified_peer
import test_single_backend as fixtures
from anima_webui.server import HISTORY_KEY
from anima_webui.workflow import WorkflowTemplates, migrate_settings, validate_settings


class RegenerationAuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.SingleBackendTests()
        await self.fixture.asyncSetUp()
        verified_peer(self.fixture.comfy)
        self.client = self.fixture.client
        self.manager = self.fixture.manager
        self.history = self.fixture.app[HISTORY_KEY]

    async def asyncTearDown(self):
        if self.fixture.comfy.block:
            self.fixture.comfy.block.set()
        await self.fixture.asyncTearDown()

    async def original(self):
        response = await self.client.post('/api/batches', json=self.fixture.settings())
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        return (await self.history.list_images())['items'][0]

    async def test_single_history_variant_honors_count_and_saves_each_result(self):
        original = await self.original()
        before = len(self.fixture.comfy.submissions)
        response = await self.client.post(f"/api/history/{original['id']}/regenerate",
                                          json={'mode': 'prompt_variant', 'count': 4})
        self.assertEqual(response.status, 201, await response.text())
        batch = await response.json()
        self.assertEqual(batch['total'], 4)
        await self.manager.wait()
        self.assertEqual(len(self.fixture.comfy.submissions) - before, 4)
        saved = await self.history.get_batch(batch['id'])
        self.assertEqual((saved['total'], saved['completed']), (4, 4))
        results = [item for item in (await self.history.list_images())['items'] if item['batch_id'] == batch['id']]
        self.assertEqual(len(results), 4)
        self.assertTrue(all(item['settings']['count'] == 4 for item in results))
        for payload in self.fixture.comfy.submissions[before:]:
            self.assertEqual(payload['extra_data']['extra_pnginfo']['anima_random_webui']['settings']['count'], 4)

    async def test_direct_single_still_generates_one(self):
        settings = self.fixture.settings()
        settings['count'] = 4
        response = await self.client.post('/api/batches', json=settings)
        self.assertEqual(response.status, 400, await response.text())
        self.assertIn('1 张', (await response.json())['error'])
        self.assertFalse(self.fixture.comfy.submissions)
        settings['count'] = 1
        response = await self.client.post('/api/batches', json=settings)
        self.assertEqual(response.status, 201, await response.text())
        self.assertEqual((await response.json())['total'], 1)
        await self.manager.wait()
        self.assertEqual(len(self.fixture.comfy.submissions), 1)
        self.assertEqual(len((await self.history.list_images())['items']), 1)

    @pytest.mark.builtin_pools
    async def test_packaged_pose_survives_content_redraw(self):
        catalog = self.manager.catalog
        first_pose = catalog.get("pose:atelier-pose-L1-001")
        second_pose = catalog.get("pose:atelier-pose-L1-002")
        self.assertIsNotNone(first_pose)
        self.assertIsNotNone(second_pose)
        settings = validate_settings({
            "workbench": "random", "count": 1, "random_pose": True, "random_pose_count": 1,
            "pools": {"pose": {"mode": "include", "ids": [first_pose["id"], second_pose["id"]]}},
            "loras": [], "quality_prompt": "", "manual_artist": "",
        })
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        image = (await self.history.list_images())["items"][0]
        original_id = image["resolved_selection"]["pose"][0]["id"]
        expected_other = second_pose["id"] if original_id == first_pose["id"] else first_pose["id"]
        response = await self.client.post(
            f"/api/history/{image['id']}/regenerate",
            json={"mode": "content_redraw", "count": 1, "sections": ["pose"]},
        )
        self.assertEqual(response.status, 201, await response.text())
        batch_id = (await response.json())["id"]
        self.assertEqual((await self.manager.wait())["status"], "completed")
        results = [row for row in (await self.history.list_images())["items"] if row["batch_id"] == batch_id]
        self.assertEqual(len(results), 1)
        new_pose = results[0]["resolved_selection"]["pose"][0]
        self.assertEqual(new_pose["id"], expected_other)
        self.assertIn(new_pose["prompt"], results[0]["positive_prompt"])

    async def test_anima_fixed_seed_reproduces_separate_pose_and_expression_bags(self):
        body = {"count": 3, "seeds": {"sample_seed": 11, "prompt_seed": 0}, "random_pose": True,
                "random_expression": True, "pools": {"pose": {"mode": "all", "draw": {"mode": "uniform"}},
                                                    "expression": {"mode": "all"}}}
        batches = []
        for _ in range(2):
            response = await self.client.post("/api/batches", json=body)
            self.assertEqual(response.status, 201, await response.text())
            batch_id = (await response.json())["id"]
            result = await self.manager.wait()
            self.assertEqual(result["status"], "completed", result)
            images = sorted((image for image in (await self.history.list_images())["items"] if image["batch_id"] == batch_id),
                            key=lambda image: image["sequence"])
            self.assertEqual([item["prompt_seed"] for item in images], [0] * 3)
            batches.append([image["resolved_selection"] for image in images])
        self.assertEqual(batches[0], batches[1])
        self.assertEqual(len({item["pose"][0]["id"] for item in batches[0][:2]}), 2)
        self.assertEqual(len({item["expression"][0]["id"] for item in batches[0]}), 3)
        self.assertEqual({key.split("|")[0] for key in self.manager.draw_store.snapshot()}, {"pose", "expression"})

    async def test_order_only_redraw_preserves_fixed_dimensions_and_rejects_no_alternative(self):
        self.manager.catalog.set_custom_items([{"section": "clothing", "id": "custom:dress", "title": "Dress", "prompt": "blue dress"}])
        settings = {"count": 1, "random_clothing": True, "random_clothing_count": 2, "random_background": True,
                    "pools": {"clothing": {"mode": "all"}, "background": {"mode": "all"}}}
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        original = (await self.history.list_images())["items"][0]
        selected = original["resolved_selection"]
        reversed_ids = [item["id"] for item in reversed(selected["clothing"])]
        base = f"/api/history/{original['id']}"
        options = await (await self.client.get(base + "/regeneration-options")).json()
        self.assertTrue(options["modes"]["content_redraw"]["available"])
        self.assertTrue(options["sections"]["clothing"]["hasAlternative"])
        self.assertFalse(options["sections"]["background"]["hasAlternative"])
        self.assertFalse(options["sections"]["background"]["canRedraw"])
        for attempt in range(2):
            response = await self.client.post(base + "/regenerate", json={
                "mode": "content_redraw", "request_id": f"swap-{attempt}", "count": 3, "sections": ["clothing"]})
            self.assertEqual(response.status, 201, await response.text())
            batch_id = (await response.json())["id"]
            self.assertEqual((await self.manager.wait())["status"], "completed")
            results = [row["resolved_selection"] for row in (await self.history.list_images())["items"] if row["batch_id"] == batch_id]
            self.assertEqual(len(results), 3)
            for result in results:
                self.assertEqual([entry["id"] for entry in result["clothing"]], reversed_ids)
                self.assertEqual(result["background"], selected["background"])
            recent, = self.manager.draw_store.snapshot().values()
            self.assertEqual(recent[-1], reversed_ids[-1])
        before = self.manager.draw_store.snapshot()
        for sections in (["background"], ["clothing", "background"]):
            response = await self.client.post(base + "/regenerate", json={"mode": "content_redraw", "count": 1, "sections": sections})
            self.assertEqual(response.status, 400)
            self.assertIn("无可用替代组合", (await response.json())["error"])
            self.assertEqual(self.manager.draw_store.snapshot(), before)

    async def test_singleton_redraw_unavailable_and_creates_no_batch(self):
        response = await self.client.post("/api/batches", json={"count": 1, "random_background": True,
                                                                "pools": {"background": {"mode": "all"}}})
        self.assertEqual(response.status, 201, await response.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        original = (await self.history.list_images())["items"][0]
        base = f"/api/history/{original['id']}"
        options = await (await self.client.get(base + "/regeneration-options")).json()
        self.assertFalse(options["modes"]["content_redraw"]["available"])
        self.assertFalse(options["sections"]["background"]["hasAlternative"])
        response = await self.client.post(base + "/regenerate", json={"mode": "content_redraw", "count": 1, "sections": ["background"]})
        self.assertEqual(response.status, 400)
        self.assertEqual(len(self.fixture.comfy.submissions), 1)
        self.assertEqual(self.manager.draw_store.snapshot(), {})

    async def test_queued_single_variant_preserves_count_and_rejects_over_limit(self):
        original = await self.original()
        self.fixture.comfy.block = asyncio.Event()
        await self.manager.start(self.fixture.settings())
        response = await self.client.post(f"/api/history/{original['id']}/regenerate",
                                          json={'mode': 'prompt_variant', 'count': 4})
        queued = await response.json()
        self.assertEqual((queued['status'], queued['count']), ('queued', 4))
        response = await self.client.post(f"/api/history/{original['id']}/regenerate",
                                          json={'mode': 'prompt_variant', 'count': 101})
        self.assertEqual(response.status, 400)
        self.fixture.comfy.block.set()
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()['completed'], 4)
        original = (await self.history.list_images())['items'][0]
        response = await self.client.post(f"/api/history/{original['id']}/regenerate", json={'mode': 'replay'})
        self.assertEqual((await response.json())['total'], 1)
        await self.manager.wait()

    async def test_deleted_krea_selection_only_blocks_current_sampling(self):
        original_inventory = self.fixture.comfy.resource_inventory

        async def inventory():
            result = await original_inventory()
            result['models'].append('krea2_turbo_int8_convrot.safetensors')
            return result

        self.fixture.comfy.resource_inventory = inventory
        settings = validate_settings({'model_profile': 'krea2', 'count': 1})
        settings['krea_prompt_pool'] = {'enabled': True, 'ids': ['prompt_deleted']}
        image = await archived_image(self.client.server.app, prompt_id='old',
            image={'filename': 'old.png', 'type': 'output'}, positive_prompt='A saved complete scene.',
            negative_prompt='', sample_seed=1, prompt_seed=2, settings=settings)
        options = await (await self.client.get(f"/api/history/{image['id']}/regeneration-options")).json()
        self.assertFalse(options['modes']['settings_reroll']['available'])
        for mode in ('replay', 'prompt_variant'):
            self.assertTrue(options['modes'][mode]['available'])
            response = await self.client.post(f"/api/history/{image['id']}/regenerate",
                                              json={'mode': mode, **({'count': 1} if mode != 'replay' else {})})
            self.assertEqual(response.status, 201, await response.text())
            await self.manager.wait()
        response = await self.client.post(f"/api/history/{image['id']}/regenerate", json={'mode': 'settings_reroll'})
        self.assertEqual(response.status, 400)
        async def missing_model():
            result = await original_inventory()
            result['models'] = []
            return result

        self.fixture.comfy.resource_inventory = missing_model
        options = await (await self.client.get(f"/api/history/{image['id']}/regeneration-options")).json()
        self.assertFalse(options['modes']['replay']['available'])
        response = await self.client.post(f"/api/history/{image['id']}/regenerate", json={'mode': 'replay'})
        self.assertEqual(response.status, 400)


def test_explicit_single_count_survives_repeated_migration_and_rendering():
    settings = {'workbench': 'single', 'count': 4}
    for _ in range(3):
        settings = validate_settings(migrate_settings(settings))
    assert settings['count'] == 4
    payload = WorkflowTemplates.load(fixtures.APP_DIR / 'templates').submission(
        copy.deepcopy(settings), 1, 2, 'test', 'client', 1)
    assert payload['extra_data']['extra_pnginfo']['anima_random_webui']['settings']['count'] == 4
    assert validate_settings({'workbench': 'single'})['count'] == 1
    assert validate_settings({'count': 1000})['count'] == 1000
