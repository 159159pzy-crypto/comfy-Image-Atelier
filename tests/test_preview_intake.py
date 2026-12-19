"""An accepted output can supply one preview without granting any original access."""
from __future__ import annotations

import asyncio
from contextlib import closing
import copy
import hashlib
import io
import sqlite3
import threading
from unittest.mock import AsyncMock, patch

from PIL import Image

from anima_webui import preview_files
from anima_webui.artwork_originals import read_original
from anima_webui.artwork_previews import PreviewSources
from anima_webui.comfy import ComfyError
from anima_webui.image_location import ImageLocationError
from anima_webui.server import ARTWORK_PREVIEWS_KEY
from test_artwork_previews import picture
from test_batch_admission import BatchFixture


class PreviewIntakeTests(BatchFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.previews = self.client.server.app[ARTWORK_PREVIEWS_KEY]
        self.body = picture(color="red")
        self.files = {}
        self.streams = []

        async def stream(image, *, max_bytes, timeout):
            name = image["filename"]
            self.streams.append(name)
            body = self.files.get(name, self.body)
            yield body[:20]
            yield body[20:]

        self.comfy.stream_image = stream
        self.comfy.image_bytes = AsyncMock(return_value=(self.body, "image/png"))

    async def begin(self, *names):
        async def wait(prompt_id, **_):
            self.comfy.entered.set()
            await self.comfy.release.wait()
            return copy.deepcopy(self.entry)

        self.comfy.wait_for_history = wait
        await self.submit("group")
        await asyncio.wait_for(self.comfy.entered.wait(), 5)
        item = self.manager.snapshot()
        self.attempt = item["attempt_id"]
        self.prompt = item["prompt_id"]
        self.entry = {"prompt": [1, self.prompt, {}, self.comfy.submissions[-1].get("extra_data", {})],
                      "outputs": {"save": {"images": [{"filename": name} for name in names]}}}

    async def finish(self):
        self.comfy.release.set()
        self.assertEqual((await self.manager.wait())["status"], "completed")
        await asyncio.wait_for(self.previews.idle(), 5)
        return (await self.history.list_images())["items"]

    async def test_first_preview_uses_the_verified_stream_not_a_same_name_replacement(self):
        self.comfy.image_bytes.return_value = (picture(color="blue"), "image/png")
        await self.submit("single")
        row, = await self.finish()
        self.assertEqual(self.streams, ["test.png"])
        self.comfy.image_bytes.assert_not_awaited()
        self.assertEqual(row["original"]["sha256"], hashlib.sha256(self.body).hexdigest())
        self.assertEqual(row["preview"]["status"], "ready")
        with Image.open(io.BytesIO(await self.previews.read(row["id"], row["artwork_ref"]))) as image:
            self.assertGreater(image.getpixel((0, 0))[0], 240)
        with self.assertRaises(ImageLocationError) as changed:
            await read_original(self.comfy, row)
        self.assertEqual(changed.exception.code, "original_changed")

    async def test_client_without_stream_reads_once_and_a_retry_must_check_the_original_again(self):
        self.comfy.stream_image = None
        with patch("anima_webui.preview_files.publish", side_effect=OSError("disk full")):
            await self.submit("retry")
            row, = await self.finish()
        self.assertEqual(row["preview"]["code"], "disk")
        self.comfy.image_bytes.assert_awaited_once()
        self.comfy.image_bytes.return_value = (picture(color="blue"), "image/png")
        await self.previews.retry(row["id"], row["artwork_ref"])
        await self.previews.idle()
        self.assertEqual((await self.history.get_image(row["id"]))["preview"]["code"], "changed")
        self.assertEqual(self.comfy.image_bytes.await_count, 2)

    async def test_many_outputs_are_all_hashed_but_only_eight_are_retained(self):
        names = [f"lake-{i}.png" for i in range(10)]
        await self.begin(*names)
        rows = await self.finish()
        self.assertEqual(self.streams, names)
        self.assertEqual([call.args[0]["filename"] for call in self.comfy.image_bytes.await_args_list], names[8:])
        self.assertEqual(len({r["artwork_ref"] for r in rows}), 10)
        self.assertTrue(all(r["preview"]["status"] == "ready" for r in rows))

    async def test_stream_overflow_drops_whole_buffer_and_keeps_hashing_after_the_limit(self):
        self.files["large.png"] = picture((200, 200), color="green")
        self.comfy.image_bytes.side_effect = lambda row, **_: (self.files.get(row["filename"], self.body), "image/png")
        size = len(self.body)
        self.assertGreater(len(self.files["large.png"]), size)
        with patch.object(PreviewSources, "MAX_IMAGE", size), patch.object(PreviewSources, "MAX_TOTAL", size * 2):
            await self.begin("large.png", "a.png", "b.png", "overflow.png")
            rows = await self.finish()
        self.assertEqual([call.args[0]["filename"] for call in self.comfy.image_bytes.await_args_list],
                         ["large.png", "overflow.png"])
        for row in rows:
            expected = self.files.get(row["filename"], self.body)
            self.assertEqual(row["original"]["sha256"], hashlib.sha256(expected).hexdigest())
            self.assertEqual(row["preview"]["status"], "ready")

    async def test_incomplete_capture_cannot_borrow_a_later_file_or_keep_a_slot(self):
        async def stream(image, **_):
            yield self.body
            if image["filename"] == "lost.png":
                raise ComfyError("disconnected")

        self.comfy.stream_image = stream
        with patch.object(PreviewSources, "MAX_COUNT", 1):
            await self.begin("lost.png", "ok.png")
            rows = {row["filename"]: row for row in await self.finish()}
        self.assertEqual(rows["lost.png"]["preview"]["code"], "unverified")
        self.assertEqual(rows["ok.png"]["preview"]["status"], "ready")
        self.comfy.image_bytes.assert_not_awaited()

    async def test_rollback_and_delayed_receipt_never_reuse_verified_bytes(self):
        await self.begin("a.png", "b.png")
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON images WHEN NEW.filename='b.png'
                          BEGIN SELECT RAISE(ABORT,'disk full'); END""")
        self.comfy.release.set()
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        self.assertEqual((await self.history.list_images())["items"], [])
        self.assertFalse(self.history.preview_sources.slots)
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("DROP TRIGGER fail_second")
        await self.manager.outputs.receive(self.attempt, self.prompt, self.entry)
        await self.previews.idle()
        self.assertEqual([row["preview"]["code"] for row in (await self.history.list_images())["items"]],
                         ["unverified", "unverified"])
        self.comfy.image_bytes.assert_not_awaited()

    async def test_cancelled_receiver_never_publishes_even_if_the_worker_commits(self):
        await self.begin("cancelled.png")
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def hold():
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError

        def install_gate():
            db = self.history.connection
            db.create_function("hold", 0, hold)
            db.execute("""CREATE TEMP TRIGGER delay_progress BEFORE UPDATE ON batches
                          WHEN NEW.completed > OLD.completed BEGIN SELECT hold(); END""")

        await self.history._call(install_gate)
        receiving = asyncio.create_task(self.manager.outputs.receive(
            self.attempt, self.prompt, self.entry, current_client=self.comfy))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            receiving.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await receiving
            self.assertFalse(self.history.preview_sources.slots)
        finally:
            release.set()
        row, = await self.finish()  # The runner delivers the same receipt again.
        self.assertEqual(row["preview"]["status"], "ready")
        self.assertEqual(self.streams, ["cancelled.png"])
        self.comfy.image_bytes.assert_awaited_once()

    async def test_early_fetch_for_another_work_keeps_unclaimed_streams(self):
        self.files["large.png"] = picture((200, 200), color="green")
        self.assertGreater(len(self.files["large.png"]), len(self.body))
        call = self.manager.requests._call
        started, resume = asyncio.Event(), asyncio.Event()
        fetched = []

        async def late_return(function, *args, **kwargs):
            result = await call(function, *args, **kwargs)
            if function == self.manager.outputs._commit:
                await asyncio.wait_for(started.wait(), 5)
            return result

        async def fetch(row, **kwargs):
            fetched.append(row["filename"])
            if row["filename"] == "large.png":
                started.set()
                await resume.wait()
                return self.files["large.png"], "image/png"
            return picture(color="blue"), "image/png"

        self.comfy.image_bytes.side_effect = fetch
        with patch.object(PreviewSources, "MAX_IMAGE", len(self.body)), patch.object(
                self.manager.requests, "_call", late_return):
            await self.begin("large.png", "retained.png")
            self.comfy.release.set()
            try:
                self.assertEqual((await asyncio.wait_for(self.manager.wait(), 5))["status"], "completed")
                self.assertEqual(fetched, ["large.png"])
            finally:
                resume.set()
            await asyncio.wait_for(self.previews.idle(), 5)
        self.assertEqual(fetched, ["large.png"])
        rows = {r["filename"]: r for r in (await self.history.list_images())["items"]}
        retained = rows["retained.png"]
        self.assertEqual(retained["preview"]["status"], "ready")
        with Image.open(io.BytesIO(await self.previews.read(retained["id"], retained["artwork_ref"]))) as image:
            self.assertGreater(image.getpixel((0, 0))[0], 240)
        self.assertFalse(self.previews._sources.slots)

    async def test_early_preview_does_not_wait_or_leave_a_late_copy(self):
        await self.begin("early.png")
        call = self.manager.requests._call
        fetched = asyncio.Event()

        async def fetch(*args, **kwargs):
            fetched.set()
            return self.body, "image/png"

        async def late_return(function, *args, **kwargs):
            result = await call(function, *args, **kwargs)
            if function == self.manager.outputs._commit:
                await asyncio.wait_for(fetched.wait(), 5)
                await asyncio.wait_for(self.previews.idle(), 5)
            return result

        self.comfy.image_bytes.side_effect = fetch
        with patch.object(self.manager.requests, "_call", late_return):
            row, = await self.finish()
        self.assertEqual(row["preview"]["status"], "ready")
        self.comfy.image_bytes.assert_awaited_once()
        self.assertFalse(self.history.preview_sources.slots)

    async def test_work_id_changed_before_preview_does_not_adopt_or_retain_the_old_capture(self):
        await self.previews.idle()
        with patch.object(self.history, "notify_previews", None):
            await self.submit("different-work")
            row, = await self.finish()
        self.assertEqual(row["preview"]["code"], "pending")
        self.assertTrue(self.history.preview_sources.slots)
        with closing(sqlite3.connect(self.history.path)) as db, db:
            db.execute("UPDATE images SET work_id=? WHERE id=?", ("b" * 32, row["id"]))
        changed = await self.history.get_image(row["id"])
        self.assertNotEqual(row["artwork_ref"], changed["artwork_ref"])
        await self.previews.retry(changed["id"], changed["artwork_ref"])
        await asyncio.wait_for(self.previews.idle(), 5)
        self.comfy.image_bytes.assert_awaited_once()
        self.assertFalse(self.history.preview_sources.slots)

    async def test_timeout_does_not_delay_or_discard_the_receipt(self):
        with patch.object(PreviewSources, "LIFETIME", 0):
            await self.submit("expired")
            row, = await self.finish()
        self.assertEqual(row["preview"]["status"], "ready")
        self.assertEqual(row["original"]["status"], "verified")
        self.comfy.image_bytes.assert_awaited_once()
        self.assertFalse(self.history.preview_sources.slots)

    async def test_close_drops_unclaimed_bytes_and_restart_requires_the_saved_environment(self):
        await self.previews.idle()
        sources = self.history.preview_sources
        with patch.object(self.history, "notify_previews", None):
            await self.submit("close")
            row, = await self.finish()
        self.assertTrue(sources.slots)
        await self.close()
        self.assertFalse(sources.slots)
        await self.start()
        self.assertNotEqual(row["original"]["environment_id"], self.comfy.environment_id)
        await asyncio.wait_for(self.client.server.app[ARTWORK_PREVIEWS_KEY].idle(), 5)
        refreshed = await self.history.get_image(row["id"])
        self.assertEqual(refreshed["preview"]["code"], "environment")

    async def test_failed_final_environment_check_does_not_publish_captured_bytes(self):
        await self.begin("switched.png")
        self.comfy.verify_environment = AsyncMock(side_effect=[self.comfy.environment_id, "other"])
        row, = await self.finish()
        self.assertEqual(row["original"]["code"], "environment")
        self.assertEqual(row["preview"]["code"], "unverified")
        self.assertFalse(self.history.preview_sources.slots)
        self.comfy.image_bytes.assert_not_awaited()

    async def test_encoding_holds_its_budget_without_blocking_another_same_name_output(self):
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        encode = preview_files.encode

        def blocked(*args):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(8):
                raise TimeoutError
            return encode(*args)

        with patch.object(PreviewSources, "MAX_COUNT", 1), patch.object(preview_files, "encode", blocked):
            try:
                first = await self.submit("red")
                self.comfy.release.set()
                await asyncio.wait_for(entered.wait(), 5)
                self.assertEqual((await self.manager.wait())["status"], "completed")
                self.body = picture(color="blue")
                self.comfy.image_bytes.return_value = (self.body, "image/png")
                second = await self.submit("blue")
                result = await asyncio.wait_for(self.manager.wait(), 5)
                self.assertEqual(result["status"], "completed")
            finally:
                release.set()
        await asyncio.wait_for(self.previews.idle(), 5)
        self.assertEqual(self.streams, ["test.png", "test.png"])
        self.comfy.image_bytes.assert_awaited_once()
        self.assertEqual(self.comfy.image_bytes.await_args.args[0]["batch_id"], second["id"])
        rows = (await self.history.list_images())["items"]
        self.assertEqual(len({r["artwork_ref"] for r in rows}), 2)
        for row in rows:
            with Image.open(io.BytesIO(await self.previews.read(row["id"], row["artwork_ref"]))) as image:
                self.assertGreater(image.getpixel((0, 0))[0 if row["batch_id"] == first["id"] else 2], 240)
