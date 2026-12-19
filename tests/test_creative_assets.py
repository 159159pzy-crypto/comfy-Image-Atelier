"""End-to-end checks for imports independent of history and the generation environment."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from aiohttp import FormData
from aiohttp.test_utils import TestServer
from generation_client import ConfirmingClient

from anima_webui.asset_files import move_exclusive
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
        self.client = ConfirmingClient(TestServer(self.app))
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

    async def test_creative_change_between_scan_and_removal_prevents_deletion(self):
        await self.start()
        item = await self.upload(kind="prompt")
        path = self.directory / "prompt-images" / (item["id"] + ".png")
        cache = self.images.prompt_cache
        original = cache._delete
        for case in ("busy", "new_reference"):
            with self.subTest(case=case), closing(sqlite3.connect(
                    self.images.creative.path, check_same_thread=False, timeout=0.1)) as db:
                def interleave(*args):
                    if case == "busy":
                        db.execute("BEGIN EXCLUSIVE")
                    else:
                        with db:
                            replace_asset_references(db, "draft", "two", [("prompt", item["id"])])
                    return original(*args)

                with patch.object(cache, "_delete", side_effect=interleave) as attempt:
                    result = await self.expire_cache()
                db.rollback()
                attempt.assert_called_once()
                self.assertTrue(path.exists(), result)
                self.assertEqual(result["deleted_files"], 0)
                self.assertEqual((await self.client.get(item["image_url"])).status, 200)
        with closing(sqlite3.connect(self.images.creative.path)) as db:
            self.assertEqual(db.execute("SELECT owner_id FROM asset_references").fetchall(), [("two",)])

    async def test_replaced_cache_file_with_restored_timestamp_is_preserved(self):
        await self.start()
        item = await self.upload(kind="prompt")
        other = await self.upload("navy", kind="prompt")
        image = self.directory / "prompt-images" / (item["id"] + ".png")
        replacement = image.with_name(other["id"] + ".png").read_bytes()
        self.assertNotEqual(image.read_bytes(), replacement)
        self.assertEqual(image.stat().st_size, len(replacement))
        cache = self.images.prompt_cache
        original = cache._verify_removal

        def interleave(row, *args):
            stamps = original(row, *args)
            if row["asset_id"] == item["id"]:
                old = image.stat()
                image.write_bytes(replacement)
                os.utime(image, ns=(old.st_atime_ns, old.st_mtime_ns))
            return stamps

        with patch.object(cache, "_verify_removal", side_effect=interleave):
            result = await self.expire_cache()
        self.assertTrue(result["errors"])
        self.assertEqual(image.read_bytes(), replacement)
        self.assertTrue(image.with_suffix(".json").exists())

    async def test_unknown_persisted_prompt_queue_kind_blocks_cleanup(self):
        await self.start()
        item = await self.upload(kind="prompt")
        jobs = PromptJobStore(self.history)
        await jobs.create({"kind": "reverse_next", "image_id": item["id"]}, "next")
        self.assertEqual((await self.expire_cache())["deleted_files"], 0)
        self.assertEqual((await self.client.get(item["image_url"])).status, 200)

    async def test_unavailable_creative_library_does_not_prove_reverse_image_identity(self):
        await self.start()
        item = await self.upload(kind="prompt")
        other = await self.upload("navy", kind="prompt")
        path = self.directory / "prompt-images" / (item["id"] + ".png")
        replacement = path.with_name(other["id"] + ".png").read_bytes()
        self.assertEqual(len(replacement), path.stat().st_size)
        await self.stop()
        path.write_bytes(replacement)
        (self.directory / "creative.sqlite3").write_bytes(b"damaged")
        await self.start()
        self.assertFalse(self.images.creative.available)
        self.assertEqual((await self.client.get("/api/history")).status, 200)
        for url in (item["image_url"], "/api/prompt-images/" + item["id"]):
            self.assertEqual((await self.client.get(url)).status, 503)
        self.assertEqual((await self.expire_cache())["deleted_files"], 0)
        self.assertEqual(path.read_bytes(), replacement)

    async def test_import_replaced_before_registration_is_not_acknowledged(self):
        await self.start()
        other = await self.upload("navy")
        path = self.directory / "input-images" / (other["id"] + ".png")
        original = self.images.creative.write

        async def interleave(operation):
            candidate, = [p for p in path.parent.glob("*.png") if p != path]
            self.assertEqual(candidate.stat().st_size, path.stat().st_size)
            candidate.write_bytes(path.read_bytes())
            return await original(operation)

        with patch.object(self.images.creative, "write", side_effect=interleave):
            await self.upload(status=400)
        with closing(sqlite3.connect(self.images.creative.path)) as db:
            self.assertEqual(db.execute("SELECT asset_id FROM assets").fetchall(), [(other["id"],)])
        self.assertEqual(len(list(path.parent.glob("*.png"))), 2)

    async def test_running_library_rechecks_sql_version_and_identity_before_writing(self):
        for statement in ("PRAGMA user_version=90", "UPDATE library SET database_id='another'"):
            with self.subTest(statement=statement):
                self.directory = self.root / statement.split()[0]
                await self.start()
                with closing(sqlite3.connect(self.images.creative.path)) as db, db:
                    db.execute(statement)
                try:
                    await self.upload(status=503)
                    self.assertEqual((await self.client.get("/api/history")).status, 200)
                finally:
                    await self.stop()
                with closing(sqlite3.connect(self.directory / "creative.sqlite3")) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM assets").fetchone()[0], 0)

    async def test_pair_upgrade_protects_missing_photo_after_repair(self):
        await self.start()
        item = await self.upload(kind="prompt")
        path = self.directory / "prompt-images" / (item["id"] + ".png")
        before = path.read_bytes()
        await self.stop()
        path.unlink()
        with directory_writer(self.directory), paired_directory(self.directory) as pair:
            repaired = pair.storage / "prompt-images" / path.name
            repaired.write_bytes(before)
        await self.start()
        self.assertEqual((await self.client.get(item["image_url"])).status, 200)
        self.assertEqual((await self.expire_cache())["deleted_files"], 0)
        self.assertEqual(repaired.read_bytes(), before)
        with closing(sqlite3.connect(self.images.creative.path)) as db:
            self.assertEqual(db.execute("SELECT owner_kind,asset_id FROM asset_references").fetchall(),
                             [("rollback", item["id"])])

    async def test_metadata_replaced_during_read_does_not_reach_the_editor(self):
        await self.start()
        item = await self.upload(kind="prompt")
        store = self.images.stores["prompt"]
        path = store.path / (item["id"] + ".json")
        original = store.get

        def interleave(*args, **kwargs):
            record = json.loads(path.read_bytes())
            record["metadata"]["text"] = "replacement"
            path.write_text(json.dumps(record), encoding="utf-8")
            return original(*args, **kwargs)

        with patch.object(store, "get", side_effect=interleave):
            response = await self.client.get("/api/prompt-images/" + item["id"])
        self.assertEqual(response.status, 400, await response.text())

    async def test_history_marker_changed_while_open_protects_reverse_cache(self):
        await self.start()
        item = await self.upload(kind="prompt")
        marker = self.history.path.with_name(".history.sqlite3.atelier")
        original = marker.read_bytes()
        marker.write_bytes(original[:-32] + b"a" * 32)
        self.assertEqual((await self.expire_cache())["deleted_files"], 0)
        self.assertTrue((self.directory / "prompt-images" / (item["id"] + ".png")).exists())
        await self.upload("navy")

    async def test_failed_final_transaction_restores_both_files_and_reopens(self):
        await self.start()
        item = await self.upload(kind="prompt")
        directory = self.directory / "prompt-images"
        before = {p.name: p.read_bytes() for p in directory.iterdir()}
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("""CREATE TRIGGER reject_delete BEFORE DELETE ON prompt_image_cache_files
                          BEGIN SELECT RAISE(ABORT, 'cache deletion rejected'); END""")
        result = await self.expire_cache()
        self.assertIn("cache deletion rejected", str(result["errors"]))
        self.assertEqual(result["deleted_files"], 0)
        self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, before)
        await self.stop()
        await self.start()
        self.assertEqual((await self.client.get(item["image_url"])).status, 200)

    async def test_partial_removal_keeps_registration_for_the_remaining_sidecar(self):
        await self.start()
        item = await self.upload(kind="prompt")
        directory = self.directory / "prompt-images"
        metadata = directory / (item["id"] + ".json")
        original = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.parent.name.startswith(".removing-") and path.name == metadata.name:
                raise PermissionError("metadata in use")
            return original(path, *args, **kwargs)

        with patch.object(Path, "unlink", autospec=True, side_effect=unlink):
            result = await self.expire_cache()
        self.assertIn("metadata in use", str(result["errors"]))
        self.assertEqual(result["deleted_files"], 1)
        self.assertEqual(result["freed_bytes"], item["size"])
        self.assertEqual(result["total_bytes"], metadata.stat().st_size)
        self.assertEqual(result["pending_files"], 1)
        with closing(sqlite3.connect(self.images.creative.path)) as db:
            self.assertEqual(db.execute("SELECT asset_id FROM assets").fetchall(), [(item["id"],)])
        self.assertEqual((await self.expire_cache())["deleted_files"], 1)
        self.assertEqual(list(directory.iterdir()), [])

    async def test_replacement_at_the_original_path_never_gets_overwritten_by_rollback(self):
        await self.start()
        item = await self.upload(kind="prompt")
        directory = self.directory / "prompt-images"
        image = directory / (item["id"] + ".png")
        original = image.read_bytes()
        cache = self.images.prompt_cache
        finalize = cache._delete

        def interleave(*args):
            self.assertFalse(image.exists())
            image.write_bytes(source_image("red"))
            return finalize(*args)

        with patch.object(cache, "_delete", side_effect=interleave):
            result = await self.expire_cache()
        self.assertEqual(result["deleted_files"], 0)
        self.assertEqual(image.read_bytes(), source_image("red"))
        recovered, = directory.glob(".removing-*/" + image.name)
        self.assertEqual(recovered.read_bytes(), original)
        self.assertIn(recovered.parent.name, str(result["errors"]))
        self.assertTrue(image.with_suffix(".json").exists())

    async def test_reference_committed_while_staged_content_is_verified_restores_the_original(self):
        await self.start()
        item = await self.upload(kind="prompt")
        cache = self.images.prompt_cache
        original = cache._digest
        restored = self.directory / "prompt-images" / (item["id"] + ".png")

        def digest(path):
            if path.parent.name.startswith(".removing-") and path.suffix == ".png":
                with closing(sqlite3.connect(self.history.path, timeout=0.1)) as db, db:
                    db.execute("INSERT INTO prompt_image_cache_leases VALUES(?,?,?,?)",
                               ("client_003", 1, json.dumps([item["id"]]), 4_300_000_000.0))
            return original(path)

        with patch.object(cache, "_digest", side_effect=digest):
            result = await self.expire_cache()
        self.assertFalse(result["errors"])
        self.assertEqual(result["deleted_files"], 0)
        self.assertEqual((await self.client.get(item["image_url"])).status, 200)
        self.assertTrue(restored.is_file())

    @unittest.skipIf(os.name == "nt", "POSIX link and unlink fallback")
    async def test_interrupted_move_leaves_only_the_original_file(self):
        source = self.root / "original.png"
        target = self.root / "moved.png"
        source.write_bytes(source_image("blue"))
        original = os.unlink

        def refuse(path, **kwargs):
            if path == source:
                raise PermissionError("source in use")
            return original(path, **kwargs)

        with patch.object(os, "unlink", side_effect=refuse):
            with self.assertRaisesRegex(PermissionError, "source in use"):
                move_exclusive(source, target)
        self.assertEqual(source.stat().st_nlink, 1)
        self.assertEqual(source.read_bytes(), source_image("blue"))
        self.assertFalse(target.exists())

    async def test_restart_diagnoses_interrupted_removal_without_adopting_staged_files(self):
        await self.start()
        first = await self.upload(kind="prompt")
        second = await self.upload("green", kind="prompt")
        await self.stop()
        folder = self.directory / "prompt-images"
        staged = folder / ".removing-interrupted"
        staged.mkdir()
        for suffix in (".png", ".json"):
            path = folder / (first["id"] + suffix)
            path.rename(staged / path.name)
        before = {p.name: p.read_bytes() for p in staged.iterdir()}
        await self.start()
        self.assertTrue(any(staged.name in m for m in self.images.creative.load_warnings))
        self.assertEqual((await self.client.get(first["image_url"])).status, 404)
        self.assertEqual((await self.expire_cache())["deleted_files"], 0)
        self.assertEqual((await self.client.get(second["image_url"])).status, 200)
        self.assertEqual({p.name: p.read_bytes() for p in staged.iterdir()}, before)
