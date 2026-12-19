"""Only retire owned, unused versions after an explicit record deletion."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from anima_webui import preview_files
from anima_webui.artwork_deletion import ArtworkDeletionService
from anima_webui.artwork_originals import original_receipt
from anima_webui.artwork_previews import ArtworkPreviews
from anima_webui.asset_files import AssetRemoval
from anima_webui.creative import CreativeStore, replace_asset_references
from anima_webui.creative_assets import index_existing
from anima_webui.data_pair import paired_directory
from anima_webui.history import HistoryStore
from anima_webui.workbench_directory import directory_writer
from test_artwork_previews import picture


class PreviewRetirementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(directory_writer(self.root))
        self.pair = self.enterContext(paired_directory(self.root))
        self.storage = self.pair.storage
        self.slot = self.storage.parent
        self.directory = self.storage / "artwork-previews"
        self.history = HistoryStore(self.storage / "history.sqlite3")
        self.addAsyncCleanup(self.history.close)
        self.creative = CreativeStore(self.storage, library_id=self.history.library_id)
        self.addAsyncCleanup(self.creative.close)
        payload, image = picture(), {"filename": "lake.png"}
        self.peer = SimpleNamespace(environment_id="A", image_bytes=AsyncMock(return_value=(payload, "image/png")))
        await self.history.create_batch("preview", 1, {"model_profile": "anima"})
        self.row = await self.history.add_image(
            batch_id="preview", sequence=1, prompt_id="p", image=image,
            original=original_receipt(image, "A", len(payload), hashlib.sha256(payload).hexdigest()),
            positive_prompt="lake", negative_prompt="", sample_seed=7, prompt_seed=9, settings={},
        )
        self.reference = self.row["artwork_ref"]
        self.service = self.new_service()
        await self.service.start()
        await self.service.idle()
        self.path, = self.directory.glob("*.webp")
        self.saved = self.path.read_bytes()

    def new_service(self):
        service = ArtworkPreviews(self.directory, self.history, self.peer, creative=self.creative, pair=self.pair)
        self.addAsyncCleanup(service.close)
        return service

    async def test_explicit_deletion_retires_only_its_own_verified_file(self):
        unrelated = self.directory / ("d" * 64 + ".webp")
        unrelated.write_bytes(self.saved)
        self.assertFalse(await self.service.retire(self.reference))
        deletion = ArtworkDeletionService(self.history, previews=self.service)
        result = await deletion.delete(self.row["id"], references={self.row["id"]: self.reference})
        self.assertEqual(result["deleted_count"], 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(unrelated.read_bytes(), self.saved)

    async def test_both_pending_drafts_and_rollback_references_protect_the_file(self):
        await self.history.delete_image(self.row["id"])
        await self.creative.write(lambda db: replace_asset_references(
            db, "draft", "single", [("artwork_preview", self.path.stem)]
        ))
        self.assertFalse(await self.service.retire(self.reference))
        await self.creative.write(lambda db: replace_asset_references(db, "draft", "single", []))
        index_existing(self.storage, self.creative, rollback=True)
        self.assertFalse(await self.service.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), self.saved)

    async def test_keep_files_when_either_database_or_a_possible_rollback_is_unavailable(self):
        await self.history.delete_image(self.row["id"])
        backup = self.storage / "history.sqlite3.pre-rollback.bak"
        backup.write_bytes(b"unknown")
        self.assertFalse(await self.service.retire(self.reference))
        backup.unlink()
        copy = self.slot / "source" / self.directory.name / self.path.name
        copy.parent.mkdir()
        copy.write_bytes(self.saved)
        self.assertFalse(await self.service.retire(self.reference))
        copy.unlink()
        self.creative._protect_storage("cannot inspect references")
        self.assertFalse(await self.service.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), self.saved)

    async def test_missing_marker_or_changed_bytes_cannot_be_retired(self):
        await self.history.delete_image(self.row["id"])
        self.path.write_bytes(b"replaced")
        self.assertFalse(await self.service.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), b"replaced")
        self.path.write_bytes(self.saved)
        (self.storage / ".history.sqlite3.atelier").unlink()
        self.assertFalse(await self.service.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), self.saved)

    async def test_changed_pointer_missing_activation_or_unfinished_recovery_keeps_the_preview(self):
        await self.history.delete_image(self.row["id"])
        managed = self.slot.parent
        pointer = managed / "pair.json"
        original = pointer.read_bytes()
        for damaged in ({**json.loads(original), "active": "legacy"},
                        {**json.loads(original), "slot": "f" * 32},
                        {**json.loads(original), "creative_id": "e" * 32}, {}):
            with self.subTest(damaged=damaged):
                pointer.write_text(json.dumps(damaged))
                self.assertFalse(await self.service.retire(self.reference))
                self.assertEqual(self.path.read_bytes(), self.saved)
        pointer.write_bytes(original)
        pending = managed / "preparing.json"
        pending.write_text(json.dumps({"format": 1, "slot": self.slot.name}))
        self.assertFalse(await self.service.retire(self.reference))
        pending.unlink()
        marker = self.slot / "activated"
        marker.write_text("{}")
        self.assertFalse(await self.service.retire(self.reference))
        marker.unlink()
        self.assertFalse(await self.service.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), self.saved)

    async def test_disappearing_pointer_after_file_verification_rolls_the_file_back(self):
        await self.history.delete_image(self.row["id"])
        verify = AssetRemoval.verify

        def invalidate(removal, digest):
            verify(removal, digest)
            (self.slot.parent / "pair.json").unlink()

        with patch.object(AssetRemoval, "verify", invalidate):
            self.assertFalse(await self.service.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), self.saved)
        self.assertEqual(await self.history._call(lambda: self.history.connection.execute(
            "SELECT count(*) FROM artwork_preview_files WHERE artwork_ref=?", (self.reference,)).fetchone()[0]), 1)

    async def test_lost_creative_marker_protects_an_orphan_from_retirement(self):
        await self.history.delete_image(self.row["id"])
        (self.storage / ".creative.sqlite3.atelier").unlink()
        self.assertFalse(await self.service.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), self.saved)

    async def test_unreadable_or_incomplete_rollback_evidence_cannot_authorize_retirement(self):
        await self.history.delete_image(self.row["id"])
        extra = self.slot.parent / ("a" * 32)
        extra.mkdir()
        self.assertFalse(await self.service.retire(self.reference))
        extra.rmdir()
        source = self.slot / "source"
        source.rmdir()
        self.assertFalse(await self.service.retire(self.reference))
        source.mkdir()
        (self.slot / "verification.json").write_text("{}")
        self.assertFalse(await self.service.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), self.saved)

    async def test_older_sessions_are_retained_if_rollback_ownership_is_not_proven(self):
        await self.service.close()
        other = self.new_service()
        await other.start()
        await self.history.delete_image(self.row["id"])
        self.assertFalse(await other.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), self.saved)

    async def test_new_reference_during_digest_restores_the_verified_file(self):
        await self.history.delete_image(self.row["id"])
        verify = AssetRemoval.verify

        def add_reference(removal, digest):
            verify(removal, digest)
            db = sqlite3.connect(self.creative.path)
            try:
                with db:
                    replace_asset_references(db, "draft", "late", [("artwork_preview", self.path.stem)])
            finally:
                db.close()

        with patch.object(AssetRemoval, "verify", add_reference):
            self.assertFalse(await self.service.retire(self.reference))
        self.assertEqual(self.path.read_bytes(), self.saved)
        self.assertEqual(await self.creative.read(lambda db: db.execute(
            "SELECT count(*) FROM asset_references WHERE owner_id='late'").fetchone()[0]), 1)

    async def test_in_use_preview_is_retained_if_history_disappears_while_serving(self):
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        read = preview_files.read

        def held(*args):
            body = read(*args)
            loop.call_soon_threadsafe(entered.set)
            self.assertTrue(release.wait(10))
            return body

        with patch.object(preview_files, "read", held):
            task = asyncio.create_task(self.service.read(self.row["id"], self.reference))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await self.history.delete_image(self.row["id"])
                self.assertFalse(await self.service.retire(self.reference))
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertFalse(await self.service.retire(self.reference))
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.path.read_bytes(), self.saved)
