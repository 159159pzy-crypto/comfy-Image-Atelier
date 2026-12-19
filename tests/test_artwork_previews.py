"""Persistent preview acceptance uses real SQLite transactions and local files."""
from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from anima_webui.artwork_originals import original_receipt
from anima_webui.comfy import ComfyError
from anima_webui.history import HistoryStore
from anima_webui.image_location import ImageLocationError
from anima_webui.persistence import StorageReadOnlyError


def picture(size=(80, 120), color="green"):
    with io.BytesIO() as output, Image.new("RGBA", size, color) as image:
        image.save(output, "PNG")
        return output.getvalue()


class ArtworkPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "artwork-previews"
        self.db = self.directory.parent / "history.sqlite3"
        self.history = HistoryStore(self.db)
        self.body = picture()
        self.peer = SimpleNamespace(environment_id="A", image_bytes=AsyncMock(return_value=(self.body, "image/png")))
        self.service = None
        self.sequence = 0
        await self.history.create_batch("preview", 100, {"model_profile": "anima"})

    async def asyncTearDown(self):
        if self.service:
            await self.service.close()
        await self.history.close()

    async def add(self, *, trusted=True, body=None, upscale=False):
        self.sequence += 1
        image = {"filename": f"lake-{self.sequence}.png", "type": "output"}
        payload = self.body if body is None else body
        proof = original_receipt(image, "A", len(payload), hashlib.sha256(payload).hexdigest()) if trusted else None
        return await self.history.add_image(
            batch_id="preview", sequence=self.sequence, prompt_id=f"p{self.sequence}", image=image, original=proof,
            positive_prompt="lake", negative_prompt="", sample_seed=7, prompt_seed=9,
            settings={"model_profile": "anima", "workbench": "single" if upscale else "random", "upscale": upscale},
        )

    async def start(self):
        from anima_webui.artwork_previews import ArtworkPreviews
        self.service = ArtworkPreviews(self.directory, self.history, self.peer)
        await self.service.start()

    async def idle(self):
        await asyncio.wait_for(self.service.idle(), 12)

    async def status(self, row):
        return (await self.history.get_image(row["id"]))["preview"]

    async def reopen(self):
        if self.service:
            await self.service.close()
        await self.history.close()
        self.history = HistoryStore(self.db)
        await self.start()
        await self.idle()

    async def test_unvisited_output_has_a_durable_obligation_before_any_consumer_starts(self):
        row = await self.add()
        self.assertEqual((await self.status(row))["status"], "pending")
        self.assertFalse(self.directory.exists())
        self.peer.image_bytes.assert_not_awaited()

    async def test_unvisited_and_upscaled_outputs_survive_restart_without_the_generator(self):
        first = await self.add()
        await self.start()
        enlarged = picture((2064, 1536))
        self.peer.image_bytes.side_effect = lambda row, **_: (
            self.body if row["id"] == first["id"] else enlarged, "image/png"
        )
        second = await self.add(body=enlarged, upscale=True)
        await self.idle()
        records = (await self.history.list_images())["items"]
        self.assertEqual([item["preview"]["status"] for item in records], ["ready", "ready"])
        self.assertTrue(all(not item["folder_ids"] for item in records))
        self.assertEqual(len(list(self.directory.glob("*.webp"))), 2)
        self.peer.environment_id = None
        self.peer.image_bytes.reset_mock()
        await self.reopen()
        for item in (first, second):
            data = await self.service.read(item["id"], item["artwork_ref"])
            with Image.open(io.BytesIO(data)) as decoded:
                decoded.load()
                self.assertEqual(decoded.format, "WEBP")
                self.assertLessEqual(max(decoded.size), 1280)
        self.peer.image_bytes.assert_not_awaited()

    async def test_old_rows_without_a_queue_entry_are_backfilled_only_from_saved_evidence(self):
        trusted = await self.add()
        unknown = await self.add(trusted=False)
        await self.history.close()
        with sqlite3.connect(self.db) as db:
            db.execute("DELETE FROM artwork_previews")
        db.close()
        self.history = HistoryStore(self.db)
        await self.start()
        await self.idle()
        self.assertEqual((await self.status(trusted))["status"], "ready")
        self.assertEqual((await self.status(unknown))["status"], "missing")
        self.assertFalse((await self.status(unknown))["retryable"])
        with self.assertRaises(ImageLocationError):
            await self.service.retry(unknown["id"], unknown["artwork_ref"])
        self.assertEqual(self.peer.image_bytes.await_count, 1)

    async def test_disk_full_leaves_a_retryable_record_and_no_unchecked_file(self):
        row = await self.add()
        with patch("anima_webui.preview_files.move_exclusive", side_effect=OSError(errno.ENOSPC, "full")):
            await self.start()
            await self.idle()
        preview = await self.status(row)
        self.assertEqual((preview["status"], preview["code"], preview["retryable"]), ("missing", "disk", True))
        self.assertIn("空间", preview["reason"])
        self.assertEqual(list(self.directory.iterdir()), [])
        self.peer.environment_id = "B"
        await self.service.retry(row["id"], row["artwork_ref"])
        await self.idle()
        self.assertEqual((await self.status(row))["code"], "environment")
        self.assertEqual(self.peer.image_bytes.await_count, 1)
        self.peer.environment_id = "A"
        self.peer.image_bytes.return_value = (picture(color="blue"), "image/png")
        await self.service.retry(row["id"], row["artwork_ref"])
        await self.idle()
        self.assertEqual((await self.status(row))["code"], "changed")
        self.assertEqual(list(self.directory.iterdir()), [])
        self.peer.image_bytes.return_value = (self.body, "image/png")
        await self.service.retry(row["id"], row["artwork_ref"])
        await self.idle()
        self.assertEqual((await self.status(row))["status"], "ready")

    async def test_invalid_missing_and_oversized_sources_do_not_block_following_rows(self):
        bad = await self.add(body=b"broken")
        missing = await self.add()
        large = picture(size=(205, 200))
        oversized = await self.add(body=large)
        valid = await self.add()
        self.peer.image_bytes.side_effect = [(b"broken", "image/png"), ComfyError("404"),
                                             (large, "image/png"), (self.body, "image/png")]
        with patch("anima_webui.preview_files.MAX_SOURCE_PIXELS", 10_000):
            await self.start()
            await self.idle()
        for row, code in ((bad, "invalid"), (missing, "missing"), (oversized, "oversize")):
            preview = await self.status(row)
            self.assertEqual((preview["status"], preview["code"]), ("missing", code))
            self.assertTrue(preview["reason"])
        self.assertEqual((await self.status(valid))["status"], "ready")
        self.assertEqual(len(list(self.directory.iterdir())), 1)

    async def test_key_errors_in_the_source_or_decoder_are_not_treated_as_deleted_rows(self):
        from anima_webui.preview_files import encode_webp
        missing, malformed, valid = await self.add(), await self.add(), await self.add()
        source = self.body, "image/png"
        self.peer.image_bytes.side_effect = [KeyError("unknown file"), source, source, source, source]
        decoded = encode_webp(self.body, edge=1280, quality=86)
        with patch("anima_webui.preview_files.encode_webp",
                   side_effect=[KeyError("invalid color mode"), decoded, decoded, decoded]):
            await self.start()
            await self.idle()
        self.assertEqual(self.peer.image_bytes.await_count, 3)
        self.assertEqual((await self.status(missing))["code"], "missing")
        self.assertEqual((await self.status(malformed))["code"], "invalid")
        self.assertEqual((await self.status(valid))["status"], "ready")

    async def test_published_but_uncommitted_file_can_be_adopted_offline_after_restart(self):
        row = await self.add()
        await self.history._call(self.history.connection.execute, """
            CREATE TRIGGER interrupt_ready BEFORE UPDATE ON artwork_previews WHEN NEW.status='ready'
            BEGIN SELECT RAISE(ABORT, 'interrupt'); END""")
        with self.assertLogs("anima_webui.artwork_previews", level="WARNING"):
            await self.start()
            await self.idle()
        self.assertEqual((await self.status(row))["code"], "publishing")
        path, = self.directory.glob("*.webp")
        body = path.read_bytes()
        await self.history._call(self.history.connection.execute, "DROP TRIGGER interrupt_ready")
        self.peer.environment_id = None
        self.peer.image_bytes.reset_mock()
        await self.reopen()
        self.assertEqual((await self.status(row))["status"], "ready")
        self.assertEqual(await self.service.read(row["id"], row["artwork_ref"]), body)
        self.peer.image_bytes.assert_not_awaited()

    async def test_damaged_local_version_is_never_used_or_overwritten_by_retry(self):
        row = await self.add()
        await self.start()
        await self.idle()
        path, = self.directory.glob("*.webp")
        saved = path.read_bytes()
        path.write_bytes(saved[:-1] + bytes([saved[-1] ^ 1]))
        with self.assertRaises(ImageLocationError):
            await self.service.read(row["id"], row["artwork_ref"])
        self.assertEqual((await self.status(row))["code"], "damaged")
        self.assertEqual(self.peer.image_bytes.await_count, 1)
        await self.service.retry(row["id"], row["artwork_ref"])
        await self.idle()
        self.assertEqual(await self.service.read(row["id"], row["artwork_ref"]), saved)
        self.assertNotEqual(path.read_bytes(), saved)

    async def test_a_library_or_content_mismatch_is_rejected_before_any_local_file_read(self):
        row = await self.add()
        await self.start()
        await self.idle()
        ref = row["artwork_ref"]
        with patch("anima_webui.preview_files.read") as read:
            for other in (None, "", "e" * 32 + ref[32:], ref[:33] + "e" * 32 + ref[65:], ref[:66] + "f" * 64):
                with self.assertRaises(ImageLocationError):
                    await self.service.read(row["id"], other)
                with self.assertRaises(ImageLocationError):
                    await self.service.retry(row["id"], other)
            read.assert_not_called()

    async def test_backlog_is_in_sqlite_and_a_slow_source_does_not_occupy_the_history_worker(self):
        first = await self.add()
        proceeding, held = asyncio.Event(), asyncio.Event()

        async def wait_for_source(*_, **kwargs):
            held.set()
            await proceeding.wait()
            return self.body, "image/png"

        self.peer.image_bytes.side_effect = wait_for_source
        await self.start()
        await asyncio.wait_for(held.wait(), 5)
        following = [await self.add() for _ in range(8)]
        self.assertEqual(self.peer.image_bytes.await_count, 1)
        self.assertEqual(len((await self.history.list_images())["items"]), 9)
        await self.history.delete_image(first["id"])
        proceeding.set()
        await self.idle()
        self.assertEqual(len(list(self.directory.glob("*.webp"))), 8)
        for row in following:
            self.assertEqual((await self.status(row))["status"], "ready")

    async def test_shutdown_during_transfer_preserves_the_durable_obligation(self):
        row = await self.add()
        entered = asyncio.Event()

        async def wait_for_source(*_, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.peer.image_bytes.side_effect = wait_for_source
        await self.start()
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.wait_for(self.service.close(), 3)
        self.assertEqual((await self.status(row))["status"], "pending")
        self.peer.image_bytes.side_effect = None
        await self.reopen()
        self.assertEqual((await self.status(row))["status"], "ready")

    async def test_read_only_history_allows_verified_previews_until_the_marker_is_lost(self):
        row = await self.add()
        await self.start()
        await self.idle()
        ref = row["artwork_ref"]
        file, = self.directory.glob("*.webp")
        expected = file.read_bytes()
        self.history._protect_storage("test write failure")
        self.assertEqual(await self.service.read(row["id"], ref), expected)
        with self.assertRaises(StorageReadOnlyError):
            await self.service.retry(row["id"], ref)
        file.unlink()
        with self.assertRaises(ImageLocationError):
            await self.service.read(row["id"], ref)
        file.write_bytes(expected)
        self.db.with_name(f".{self.db.name}.atelier").unlink()
        with self.assertRaises(StorageReadOnlyError), patch("anima_webui.preview_files.read") as load:
            await self.service.read(row["id"], ref)
        load.assert_not_called()

    async def test_replaced_record_during_local_file_read_is_rejected_before_delivery(self):
        row = await self.add()
        await self.start()
        await self.idle()
        started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        from anima_webui.preview_files import read

        def delay(*args):
            value = read(*args)
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(release.wait(10))
            return value

        with patch("anima_webui.preview_files.read", delay):
            task = asyncio.create_task(self.service.read(row["id"], row["artwork_ref"]))
            try:
                await asyncio.wait_for(started.wait(), 5)
                await self.history.delete_image(row["id"])
            finally:
                release.set()
            with self.assertRaises(KeyError):
                await task

    async def test_malformed_legacy_work_id_cannot_trigger_a_fetch_or_starve_the_next_obligation(self):
        invalid = await self.add()
        valid = await self.add()

        def damage():
            with self.history.connection as db:
                db.execute("UPDATE images SET work_id='bad' WHERE id=?", (invalid["id"],))

        await self.history._call(damage)
        await self.start()
        await self.idle()
        self.assertEqual((await self.status(invalid))["code"], "identity")
        self.assertEqual((await self.status(valid))["status"], "ready")
        self.assertEqual(self.peer.image_bytes.await_count, 1)

    async def test_redirected_preview_folder_is_never_a_publication_target(self):
        row = await self.add()
        other = self.directory.parent / "not-owned"
        other.mkdir()
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(self.directory), str(other)],
                           check=True, capture_output=True)
        else:
            self.directory.symlink_to(other, target_is_directory=True)
        await self.start()
        await self.idle()
        self.assertEqual((await self.status(row))["code"], "disk")
        self.assertEqual(list(other.iterdir()), [])
