"""End-to-end checks for imports independent of history and the generation environment."""
from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from anima_webui.creative import replace_asset_references
from anima_webui.data_pair import paired_directory
from anima_webui.input_images import InputImageStore
from anima_webui.prompt_jobs import PromptJobStore
from anima_webui.server import HISTORY_KEY, IMPORTED_IMAGES_KEY, MANAGER_KEY, create_app
from anima_webui.workbench_directory import directory_writer
from test_prompt_image_cache_api import source_image
from test_server import FakeComfy, _write_fake_tools


class CreativeAssetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / "data"
        self.tools = _write_fake_tools(self.root)
        self.client = None
        self.addAsyncCleanup(self.stop)

    async def start(self):
        self.app = create_app(data_dir=self.directory, comfy=FakeComfy(), anima_tools_dir=self.tools)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.images = self.app[IMPORTED_IMAGES_KEY]
        self.history = self.app[HISTORY_KEY]

    async def stop(self):
        if self.client is not None:
            await self.client.close()
            self.client = None

    async def upload(self, color="blue", status=201, *, kind="input"):
        form = FormData()
        form.add_field("image", source_image(color), filename="same.png", content_type="image/png")
        response = await self.client.post(f"/api/{kind}-images", data=form)
        payload = await response.json()
        self.assertEqual(response.status, status, payload)
        return payload

    async def test_references_survive_a_protected_history_and_do_not_alias_by_filename(self):
        await self.start()
        self.history._protect_storage("isolated history fault")
        first = await self.upload()
        second = await self.upload("red")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual((await self.upload())["id"], first["id"])
        self.assertEqual((await self.client.post("/api/batches", json={"count": 1})).status, 503)
        await self.stop()
        with closing(sqlite3.connect(self.directory / "creative.sqlite3")) as db:
            assets = db.execute("SELECT asset_id, sha256 FROM assets WHERE kind='input'").fetchall()
            self.assertCountEqual(assets, [(a["id"], a["id"]) for a in (first, second)])
        await self.start()
        for item in (first, second):
            response = await self.client.get(item["image_url"])
            self.assertEqual(response.status, 200)
            self.assertEqual(hashlib.sha256(await response.read()).hexdigest(), item["id"])

    async def test_corrupt_creative_store_never_replaced_or_confused_with_history(self):
        await self.start()
        asset = await self.upload()
        await self.stop()
        path = self.directory / "creative.sqlite3"
        path.write_bytes(b"valuable damaged file")
        await self.start()
        status = (await (await self.client.get("/api/config")).json())["storage_status"]
        self.assertFalse(status["creative"]["available"])
        self.assertTrue(status["history"]["available"])
        self.assertEqual((await self.upload("green", 503))["store"], "creative")
        self.assertEqual((await self.client.get("/api/history")).status, 200)
        self.assertEqual((await self.client.get(asset["image_url"])).status, 200)
        self.assertEqual(path.read_bytes(), b"valuable damaged file")

    async def test_locked_creative_store_does_not_publish_an_unregistered_image(self):
        await self.start()
        first = await self.upload()
        with closing(sqlite3.connect(self.directory / "creative.sqlite3")) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual((await self.upload("red", 503))["store"], "creative")
            self.assertEqual((await self.client.get(first["image_url"])).status, 200)
            self.assertEqual((await self.client.get("/api/history")).status, 200)
            db.rollback()
        self.assertEqual(len(list((self.directory / "input-images").glob("*.png"))), 1)
        await self.upload("red")

    async def test_missing_or_mismatched_creative_marker_never_silently_reinitializes(self):
        await self.start()
        first = await self.upload()
        await self.stop()
        marker = self.directory / ".creative.sqlite3.atelier"
        original = marker.read_bytes()
        data = self.directory / "creative.sqlite3"
        original_data = data.read_bytes()
        for value in (None, original[:-32] + b"0" * 32, b"future"):
            with self.subTest(value=value):
                if value is None:
                    marker.unlink()
                else:
                    marker.write_bytes(value)
                await self.start()
                self.assertEqual((await self.upload("red", 503))["store"], "creative")
                self.assertEqual((await self.client.get(first["image_url"])).status, 200)
                await self.stop()
                self.assertEqual(data.read_bytes(), original_data)
                self.assertEqual(marker.read_bytes() if marker.exists() else None, value)
        marker.write_bytes(original)
        data.unlink()
        await self.start()
        await self.upload("red", 503)
        self.assertFalse(data.exists())

    async def test_marker_removed_while_open_prevents_acknowledging_new_writes(self):
        await self.start()
        await self.upload()
        marker = self.directory / ".creative.sqlite3.atelier"
        marker.unlink()
        await self.upload("red", 503)
        self.assertFalse(marker.exists())
        self.assertEqual(len(list((self.directory / "input-images").glob("*.png"))), 1)

    async def test_changed_pixels_at_the_same_path_are_not_used(self):
        await self.start()
        first = await self.upload()
        path = self.directory / "input-images" / (first["id"] + ".png")
        data = bytearray(path.read_bytes())
        data[-5] ^= 1
        path.write_bytes(data)
        for suffix in ("", "/image", "/prepared?width=512&height=512"):
            response = await self.client.get(f"/api/input-images/{first['id']}{suffix}")
            self.assertEqual(response.status, 400)
            self.assertIn("校验", (await response.json())["error"])
        self.assertEqual(path.read_bytes(), data)
        settings = {"workbench": "single", "generation_mode": "img2img",
                    "single": {"positive_prompt": "sunlit teapot", "input_image_id": first["id"]}}
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 400, await response.text())
        self.assertIn("校验", (await response.json())["error"])
        manager = self.app[MANAGER_KEY]
        self.assertFalse(manager.queue)
        self.assertFalse(manager.comfy.submissions)

    async def test_changed_between_check_and_decoding_never_reaches_prepared_pixels(self):
        await self.start()
        first = await self.upload()
        other = await self.upload("navy")
        self.assertEqual(first["size"], other["size"])
        path = self.directory / "input-images" / (first["id"] + ".png")
        replacement = path.with_name(other["id"] + ".png")
        prepare = InputImageStore.prepare

        def swap(store, *args):
            path.write_bytes(replacement.read_bytes())
            return prepare(store, *args)

        with patch.object(InputImageStore, "prepare", swap):
            response = await self.client.get(f"/api/input-images/{first['id']}/prepared?width=512&height=512")
        self.assertEqual(response.status, 400)

    async def test_failed_metadata_write_preserves_the_previous_asset(self):
        await self.start()
        first = await self.upload()
        original = InputImageStore._write

        def fail(path, data):
            if path.suffix == ".json":
                raise OSError("test disk full")
            original(path, data)

        with patch.object(InputImageStore, "_write", side_effect=fail):
            await self.upload("red", 503)
        self.assertEqual(len(list((self.directory / "input-images").glob("*.png"))), 1)
        self.assertEqual((await self.client.get(first["image_url"])).status, 200)

    async def test_legacy_input_is_imported_on_a_private_copy_and_can_be_reopened(self):
        await self.start()
        asset = self.images.stores["input"].add(source_image(), filename="legacy.png")
        await self.stop()
        old = self.directory / "input-images" / (asset["id"] + ".png")
        before = old.read_bytes()
        with directory_writer(self.directory), paired_directory(self.directory) as pair:
            self.assertNotEqual(self.directory, pair.storage)
            self.assertTrue((pair.storage / "creative.sqlite3").is_file())
        for _ in range(2):
            await self.start()
            self.assertEqual(await (await self.client.get(asset["image_url"])).read(), before)
            await self.stop()
        with closing(sqlite3.connect(pair.storage / "creative.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assets WHERE asset_id=?", (asset["id"],)).fetchone(), (1,))
        self.assertEqual(old.read_bytes(), before)

    async def expire_cache(self):
        cache = self.images.prompt_cache
        cache.clock = lambda: 4_200_000_000.0
        cache.max_bytes = 0
        return await cache.run()

    async def test_all_draft_and_candidate_references_must_be_released_before_cleanup(self):
        await self.start()
        item = await self.upload(kind="prompt")
        identity = item["id"]
        owners = ("draft", "recovery")
        for owner in owners:
            await self.images.creative.write(lambda db: replace_asset_references(
                db, owner, "one", [("prompt", identity)]))
        await self.stop()
        await self.start()
        for owner in owners:
            self.assertEqual((await self.expire_cache())["deleted_files"], 0)
            await self.images.creative.write(lambda db: replace_asset_references(db, owner, "one", []))
        self.assertEqual((await self.expire_cache())["deleted_files"], 2)
        self.assertEqual((await self.client.get(item["image_url"])).status, 404)
        self.assertEqual((await self.upload(kind="prompt"))["id"], identity)

    async def test_untrusted_or_busy_creative_store_disables_cleanup(self):
        await self.start()
        item = await self.upload(kind="prompt")
        with closing(sqlite3.connect(self.directory / "creative.sqlite3")) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual((await self.expire_cache())["deleted_files"], 0)
            db.rollback()
        self.images.creative._protect_storage("unavailable")
        self.assertEqual((await self.expire_cache())["deleted_files"], 0)
        self.assertEqual((await self.client.get(item["image_url"])).status, 200)

    async def test_unknown_persisted_prompt_queue_state_blocks_cleanup(self):
        await self.start()
        item = await self.upload(kind="prompt")
        jobs = PromptJobStore(self.history)
        job = await jobs.create({"kind": "reverse", "image_id": item["id"]}, "fingerprint")
        await jobs.update(job["id"], status="waiting_new_protocol")
        self.assertEqual((await self.expire_cache())["deleted_files"], 0)
        self.assertEqual((await self.client.get(item["image_url"])).status, 200)

    async def test_pair_upgrade_preserves_old_files_and_allows_new_cache_entries(self):
        await self.start()
        old = await self.upload(kind="prompt")
        owner = self.images.prompt_cache.owner
        await self.stop()
        with directory_writer(self.directory), paired_directory(self.directory) as pair:
            pass
        await self.start()
        self.assertFalse(self.images.prompt_cache._suspended)
        self.assertTrue(self.images.prompt_cache.owner)
        self.assertNotEqual(owner, self.images.prompt_cache.owner)
        new = await self.upload("green", kind="prompt")
        self.assertEqual((await self.expire_cache())["deleted_files"], 2)
        self.assertEqual((await self.client.get(new["image_url"])).status, 404)
        self.assertEqual((await self.client.get(old["image_url"])).status, 200)
        for root in (pair.storage, self.directory, pair.storage.parent / "source"):
            self.assertTrue((root / "prompt-images" / (old["id"] + ".png")).is_file())
