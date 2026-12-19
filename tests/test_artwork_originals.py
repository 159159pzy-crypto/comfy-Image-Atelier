"""An output receipt is independent of a file that happens to have the same name."""
import hashlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from anima_webui.artwork_originals import capture_original, read_original, require_reference
from anima_webui.comfy import ComfyError
from anima_webui.history import HistoryStore
from anima_webui.image_location import ImageLocationError


class ArtworkOriginalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "history.sqlite3"
        self.store = HistoryStore(self.path)
        await self.store.create_batch("batch", 3, {"model_profile": "anima"})
        self.peer = SimpleNamespace(environment_id="A", image_bytes=AsyncMock(return_value=(b"original", "image/png")))
        self.image = {"filename": "file.png", "subfolder": "gallery", "type": "output"}

    async def asyncTearDown(self):
        await self.store.close()

    async def add(self, original=None, *, store=None):
        return await (store or self.store).add_image(
            batch_id="batch", sequence=1, prompt_id="p", image=self.image, original=original,
            positive_prompt="first", negative_prompt="", sample_seed=7, prompt_seed=9,
            settings={"model_profile": "anima"})

    async def test_same_path_and_length_are_not_a_receipt_or_a_lease_on_later_bytes(self):
        receipt = await capture_original(self.peer, self.image, "A")
        record = await self.add(receipt)
        self.assertEqual(record["original"]["sha256"], hashlib.sha256(b"original").hexdigest())
        self.assertEqual((await read_original(self.peer, record))[0], b"original")
        self.peer.image_bytes.return_value = (b"replaced", "image/png")
        with self.assertRaises(ImageLocationError) as changed:
            await read_original(self.peer, record)
        self.assertEqual(changed.exception.code, "original_changed")
        self.peer.image_bytes.reset_mock()
        self.peer.environment_id = "B"
        with self.assertRaises(ImageLocationError) as foreign:
            await read_original(self.peer, record)
        self.assertEqual(foreign.exception.code, "original_environment")
        self.peer.image_bytes.assert_not_awaited()
        self.peer.environment_id = "A"
        self.peer.image_bytes.return_value = (b"original", "image/png")
        self.assertEqual((await read_original(self.peer, record))[0], b"original")

    async def test_live_stream_is_bounded_and_the_same_environment_must_answer_after_transfer(self):
        async def stream(image, *, max_bytes, timeout):
            self.assertEqual(image, self.image)
            self.assertGreater(max_bytes, 0)
            self.assertGreater(timeout, 0)
            yield b"orig"
            yield b"inal"

        self.peer.stream_image = stream
        self.peer.verify_environment = AsyncMock(side_effect=["A", "A", "A", "B"])
        valid = await capture_original(self.peer, self.image, "A")
        self.assertEqual(valid["sha256"], hashlib.sha256(b"original").hexdigest())
        interrupted = await capture_original(self.peer, self.image, "A")
        self.assertEqual((interrupted["status"], interrupted["code"]), ("unverified", "environment"))
        self.assertEqual(self.peer.verify_environment.await_count, 4)
        self.peer.image_bytes.assert_not_awaited()

    async def test_unknown_and_interrupted_capture_stay_unverified_after_reopen(self):
        async def swapped(*args, **kwargs):
            self.peer.environment_id = "B"
            return b"original", "image/png"

        self.peer.image_bytes.side_effect = swapped
        interrupted = await capture_original(self.peer, self.image, "A")
        self.peer.environment_id = "A"
        self.peer.image_bytes.side_effect = ComfyError("read failed")
        unavailable = await capture_original(self.peer, self.image, "A")
        self.peer.image_bytes.reset_mock(side_effect=True)
        refs = [(await self.add(proof))["artwork_ref"] for proof in (None, interrupted, unavailable)]
        await self.store.close()
        reopened = self.store = HistoryStore(self.path)
        for image_id, reference in enumerate(refs, 1):
            record = await reopened.get_image_file(image_id)
            self.assertEqual(record["original"]["status"], "unverified")
            self.assertEqual(record["artwork_ref"], reference)
            self.assertEqual(record["original"]["environment_id"], None if image_id == 1 else "A")
            with self.assertRaises(ImageLocationError):
                await read_original(self.peer, record)
        self.peer.image_bytes.assert_not_awaited()

    async def test_references_bind_library_work_and_content_across_index_rebuild(self):
        receipt = await capture_original(self.peer, self.image, "A")
        first = await self.add(receipt)
        other = HistoryStore(self.path.parent / "other.sqlite3")
        self.addAsyncCleanup(other.close)
        await other.create_batch("batch", 3, {"model_profile": "anima"})
        same_number = await self.add(receipt, store=other)
        self.assertEqual(first["id"], same_number["id"])
        self.assertNotEqual(first["library_id"], same_number["library_id"])
        for component in ("library_id", "work_id", "content_version"):
            bad = first["artwork_ref"].replace(first[component], "f" * len(first[component]))
            with self.assertRaises(ImageLocationError):
                require_reference(first, bad)
        with self.assertRaises(ImageLocationError):
            require_reference(same_number, first["artwork_ref"])
        second = await self.add(receipt)
        self.assertNotEqual(first["work_id"], second["work_id"])
        self.assertEqual((await self.store.list_images(q="first"))["total"], 2)
        await self.store.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE images SET filename='other.png' WHERE id=?", (second["id"],))
            db.execute("UPDATE history_search_documents SET index_version=0")
        reopened = self.store = HistoryStore(self.path)
        self.assertEqual((await reopened.list_images(q="first"))["total"], 2)
        self.assertEqual((await reopened.get_image_file(first["id"]))["artwork_ref"], first["artwork_ref"])
        edited = await reopened.get_image_file(second["id"])
        self.assertEqual(edited["original"]["status"], "unverified")
        with self.assertRaises(ImageLocationError):
            require_reference(edited, second["artwork_ref"])
        with closing(sqlite3.connect(self.path)) as db:
            raw = db.execute("SELECT original_json FROM images WHERE id=?", (second["id"],)).fetchone()[0]
            self.assertEqual(json.loads(raw), receipt)

    async def test_migration_keeps_old_values_and_does_not_mint_evidence_from_local_files(self):
        original = await self.add()
        await self.store.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP INDEX idx_images_work_id")
            db.execute("ALTER TABLE images DROP COLUMN work_id")
            db.execute("ALTER TABLE images DROP COLUMN original_json")
            before = db.execute("SELECT * FROM images").fetchone()
        self.store = HistoryStore(self.path)
        record = await self.store.get_image(1)
        self.assertEqual(record["original"]["status"], "unverified")
        self.assertNotEqual(record["work_id"], original["work_id"])
        self.assertEqual(record["library_id"], original["library_id"])
        backup, = self.path.parent.glob("history.sqlite3.pre-artwork-originals-v1*.bak")
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT * FROM images").fetchone(), before)
        await self.store.close()
        self.store = HistoryStore(self.path)
        self.assertEqual((await self.store.get_image_file(1))["artwork_ref"], record["artwork_ref"])
        self.assertEqual(list(self.path.parent.glob("history.sqlite3.pre-artwork-originals-v1*.bak")), [backup])
        self.peer.image_bytes.assert_not_awaited()
