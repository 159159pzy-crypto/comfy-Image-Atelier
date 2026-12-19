"""Recover a stopped workbench without reading a newer draft into the old queue."""
from __future__ import annotations

import asyncio
import io
import json
import shutil
from unittest.mock import AsyncMock

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from anima_webui import data_pair
from anima_webui.server import HISTORY_KEY, MANAGER_KEY, create_app
from generation_client import approved_fixture_models
from test_batch_admission import BatchFixture, GatedComfy
from test_prompt_image_cache_api import source_image
from test_single_drafts import draft
from tests.test_data_pair import _files, _switch


class TestPairQueue(BatchFixture):
    location = "/api/drafts/single/anima"

    async def start(self, *, select=True):
        self.data.mkdir(exist_ok=True)
        if select:
            self.active = _switch(self.data)
        self.comfy = GatedComfy()
        self.comfy.environment_id = "isolated-peer"
        self.comfy.upload_image = AsyncMock(return_value="verified-test-input.png")
        app = create_app(data_dir=self.data, comfy=self.comfy, anima_tools_dir=self.tools,
                         witness_root=self.root / "continuity")
        self.manager = app[MANAGER_KEY]
        self.history = app[HISTORY_KEY]
        if select:
            await approved_fixture_models(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def upload(self, color, *, kind="input"):
        data = FormData()
        data.add_field("image", source_image(color), filename="square.png", content_type="image/png")
        response = await self.client.post(f"/api/{kind}-images", data=data)
        self.assertEqual(response.status, 201, await response.text())
        return await response.json()

    async def edit(self, sequence, before, after):
        head = await (await self.client.get(self.location)).json()
        response = await self.client.post(self.location, json={
            "database_id": head["database_id"], "window": "session", "sequence": sequence,
            "operation": f"session:{sequence}", "base": head["revision"], "action": "edit",
            "before": before, "draft": after})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())["draft"], after)

    async def test_queued_reference_survives_draft_replacement_restart_cleanup_and_manual_resume(self):
        blue = await self.upload("blue")
        cache_copy = await self.upload("blue", kind="prompt")
        self.assertEqual(cache_copy["id"], blue["id"])
        red = await self.upload("red")
        first = draft("  blue square  ", image=blue["id"])
        second = draft("red square", image=red["id"])
        await self.edit(1, draft(), first)
        await self.submit("occupy")
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        queued = await self.submit("waiting", workbench="single", generation_mode="img2img",
                                   single=first["settings"]["single"])
        self.assertEqual(queued["status"], "queued")
        await self.edit(2, first, second)
        await self.manager.shutdown()
        active = self.active
        await self.close()
        await self.start()
        self.assertEqual(self.active, active)
        self.assertEqual((await (await self.client.get(self.location)).json())["draft"], second)
        current = await (await self.client.get("/api/batches/current")).json()
        old = next(item for item in current["recovery"] if item["id"] == queued["id"])
        self.assertTrue(old["can_resume"], old)
        self.assertFalse(self.manager.queue)
        cache = self.manager.imported_images.prompt_cache
        cache.clock = lambda: 4_200_000_000.0
        cache.max_bytes = 0
        result = await cache.run()
        self.assertFalse(result["errors"])
        self.assertEqual(result["deleted_files"], 0)
        for item in (blue, red, cache_copy):
            self.assertEqual((await self.client.get(item["image_url"])).status, 200)
        self.assertFalse(self.comfy.submissions)
        self.comfy.upload_image.assert_not_called()
        self.comfy.release.set()
        response = await self.client.post(f"/api/batches/{queued['id']}/resume", json={"revision": old["revision"]})
        self.assertEqual(response.status, 201, await response.text())
        finished = await self.manager.wait()
        self.assertEqual(finished["status"], "completed", finished.get("error"))
        self.assertEqual(len(self.comfy.submissions), 1)
        self.comfy.upload_image.assert_awaited_once()
        with Image.open(io.BytesIO(self.comfy.upload_image.await_args.args[0])) as image:
            self.assertEqual(image.convert("RGB").getpixel((image.width // 2, image.height // 2)), (0, 0, 255))
        generated, = (await self.history.list_images())["items"]
        self.assertEqual(generated["settings"]["single"]["input_image_id"], blue["id"])
        self.assertEqual((await (await self.client.get(self.location)).json())["draft"], second)


    async def reopen_damaged_pair(self, *, history, replacement=False):
        cached = await self.upload("green", kind="prompt")
        await self.close()
        names = ((data_pair.HISTORY, data_pair.MARKER) if history else
                 (data_pair.CREATIVE, data_pair.CREATIVE_MARKER))
        bad = [self.active / name for name in names]
        if replacement:
            alternate = self.root / "alternate"
            alternate.mkdir()
            other = _switch(alternate)
            for item in bad:
                shutil.copyfile(other / item.name, item)
        else:
            for item in bad:
                item.unlink()
        before = [item.read_bytes() if item.exists() else None for item in bad]
        pointer = self.active.parent.parent / "pair.json"
        record = pointer.read_bytes()
        # A selection, recovery or explicit integrity check must never
        # certify the damaged pair, even when the other side remains usable.
        with self.assertRaises(data_pair.PairError):
            _switch(self.data)
        await self.start(select=False)
        status = (await (await self.client.get("/api/config")).json())["storage_status"]
        self.assertEqual(status["history"]["available"], not history)
        self.assertEqual(status["creative"]["available"], history)
        health = await (await self.client.get("/api/launcher-health")).json()
        pair = json.loads(record)
        self.assertEqual(health["library_id"], None if history else pair["library_id"])
        self.assertEqual(health["creative_id"], pair["creative_id"] if history else None)
        self.assertEqual(health["capabilities"]["creative_read"], history)
        self.assertEqual(health["capabilities"]["local_read"], not history)
        if history:
            self.assertFalse(health["capabilities"]["generate"])
        cache = self.manager.imported_images.prompt_cache
        cache.clock = lambda: 4_200_000_000.0
        cache.max_bytes = 0
        self.assertEqual((await cache.run())["deleted_files"], 0)
        self.assertTrue((self.active / "prompt-images" / (cached["id"] + ".png")).is_file())
        if history:
            current = draft("still editable")
            await self.edit(1, draft(), current)
            self.assertEqual((await (await self.client.get(self.location)).json())["draft"], current)
            await self.submit("blocked", status=503)
        else:
            self.assertEqual((await self.client.get("/api/history")).status, 200)
            self.assertEqual((await self.client.get(self.location)).status, 503)
        self.assertFalse(self.comfy.submissions)
        await self.close()
        self.assertEqual(pointer.read_bytes(), record)
        self.assertEqual([item.read_bytes() if item.exists() else None for item in bad], before)

    async def test_missing_history_and_its_marker_leave_creative_edits_available(self):
        await self.reopen_damaged_pair(history=True)

    async def test_replacement_history_with_its_own_marker_cannot_supply_this_workbench(self):
        await self.reopen_damaged_pair(history=True, replacement=True)

    async def test_lost_creative_database_and_marker_do_not_hide_the_history(self):
        await self.reopen_damaged_pair(history=False)

    async def test_losing_both_library_identities_cannot_seed_a_new_workspace(self):
        await self.close()
        missing = [self.active / name for name in (
            data_pair.HISTORY, data_pair.MARKER, data_pair.CREATIVE, data_pair.CREATIVE_MARKER)]
        for path in missing:
            path.unlink()
        with self.assertRaisesRegex(data_pair.PairError, "两库"):
            await self.start(select=False)
        self.assertFalse(any(path.exists() for path in missing))

    async def test_a_wrong_activation_record_never_permits_degraded_access(self):
        await self.close()
        (self.active.parent / "activated").write_bytes(b'{"slot":"elsewhere"}')
        with self.assertRaisesRegex(data_pair.PairError, "启用记录"):
            await self.start(select=False)

    async def test_first_conversion_of_real_waiting_jobs_preserves_the_source_and_denies_old_grants(self):
        await self.close()
        self.data = self.root / "unpaired"
        await self.start(select=False)
        await approved_fixture_models(self.client.server.app)
        blue = await self.upload("blue")
        await self.upload("blue", kind="prompt")
        await self.submit("running")
        await asyncio.wait_for(self.comfy.entered.wait(), 8)
        queued = await self.submit("waiting", workbench="single", generation_mode="img2img",
                                   single=draft("lake", image=blue["id"])["settings"]["single"])
        self.assertEqual(queued["status"], "queued")
        await self.manager.shutdown()
        await self.close()
        old = _files(self.data)
        legacy = self.data.resolve()
        await self.start()
        self.assertNotEqual(self.active, legacy)
        current = await (await self.client.get("/api/batches/current")).json()
        item = next(row for row in current["recovery"] if row["id"] == queued["id"])
        self.assertFalse(item["can_resume"])
        self.assertIn("连续", item["restriction"])
        response = await self.client.post(f"/api/batches/{queued['id']}/resume", json={"revision": item["revision"]})
        self.assertEqual(response.status, 409, await response.text())
        self.assertFalse(self.comfy.submissions)
        self.comfy.upload_image.assert_not_called()
        self.assertEqual((await self.client.get(blue["image_url"])).status, 200)
        await self.close()
        self.assertEqual(_switch(self.data, "legacy"), legacy)
        self.assertEqual(_files(self.data), old)
