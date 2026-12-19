from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from anima_webui.artwork_deletion import ArtworkDeletionService, deletion_image_path
from anima_webui.history import HistoryStore
from anima_webui.artwork_files import delete_open_file, verified_file
from anima_webui.artwork_originals import original_receipt
from anima_webui.image_location import ImageLocationError
from anima_webui.workflow import WorkflowError
from anima_webui.persistence import StorageReadOnlyError
from test_artwork_collections import add_image, legacy_management_tables
from test_storage_transactions import FailingConnection


class ArtworkDeletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        temporary_root = Path(self.temp.name).resolve()
        self.image_roots = {kind: temporary_root / kind for kind in ("output", "input", "temp")}
        self.directory = self.image_roots["output"]
        connect = sqlite3.connect
        with mock.patch("anima_webui.history.sqlite3.connect", side_effect=lambda *a, **kw: connect(*a, factory=FailingConnection, **kw)):
            self.store = HistoryStore(temporary_root / "history.sqlite3")
        await self.store.create_batch("test", 20, {"model_profile": "anima"})
        await self.store._call(legacy_management_tables, self.store.connection)
        self.thumbnails = mock.Mock(discard=mock.AsyncMock())
        self.references = {}
        self.peer = SimpleNamespace(environment_id="test")
        self.service = ArtworkDeletionService(self.store, self.thumbnails, client=self.peer)
        self.patches = [mock.patch("anima_webui.artwork_deletion.image_location.IS_WINDOWS", True),
                        mock.patch("anima_webui.artwork_deletion.image_location.verify_local_comfy"),
                        mock.patch("anima_webui.artwork_deletion.image_location.comfy_image_directory",
                                   side_effect=lambda stats, kind: self.image_roots[kind])]
        for patch in self.patches:
            patch.start()

    async def asyncTearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        await self.store.close()
        self.temp.cleanup()

    async def delete_current(self, *args):
        return await self.service.delete(*args, references=self.references)

    async def delete_many_current(self, *args):
        return await self.service.delete_many(*args, references=self.references)

    async def memberships(self, image_id):
        return await self.store._call(lambda: [row[0] for row in self.store.connection.execute(
            "SELECT folder_id FROM artwork_memberships WHERE image_id=?", (image_id,))])

    async def membership_count(self):
        return await self.store._call(lambda: self.store.connection.execute(
            "SELECT COUNT(*) FROM artwork_memberships").fetchone()[0])

    async def image(self, filename="image.png", create=True, *, subfolder="", file_type="output"):
        directory = self.image_roots[file_type] / subfolder
        directory.mkdir(parents=True, exist_ok=True)
        if create:
            (directory / filename).write_bytes(b"original")
        image = {"filename": filename, "subfolder": subfolder, "type": file_type}
        record = await self.store.add_image(
            batch_id="test", sequence=1, prompt_id="prompt",
            image=image, original=original_receipt(image, self.peer.environment_id, 8, hashlib.sha256(b"original").hexdigest()),
            positive_prompt="hello", negative_prompt="", sample_seed=1, prompt_seed=2,
            settings={"workbench": "random", "model_profile": "anima"},
        )
        image_id = record["id"]
        self.references[image_id] = record["artwork_ref"]
        def favorite():
            with self.store.connection:
                self.store.connection.execute("INSERT INTO artwork_memberships VALUES('default',?)", (image_id,))
        await self.store._call(favorite)
        return image_id

    async def test_history_marker_lost_after_digest_prevents_physical_deletion(self):
        image_id = await self.image()
        path = self.store.path
        marker = path.with_name(f".{path.name}.atelier")
        with mock.patch("anima_webui.artwork_deletion.check_local_owner", side_effect=lambda *_: marker.unlink()):
            result = await self.delete_current(image_id, "file")
        self.assertEqual(result["file_deleted_count"], 0)
        self.assertEqual(result["deleted_count"], 0)
        self.assertEqual((self.directory / "image.png").read_bytes(), b"original")
        self.assertEqual(await self.membership_count(), 1)
        self.assertTrue(self.store.read_only_reason)

    async def test_record_only_preserves_original_and_cascades_legacy_membership(self):
        image_id = await self.image()
        result = await self.delete_current(image_id)
        self.assertEqual(result["deleted_count"], 1)
        self.assertEqual(result["success_count"], 1)
        self.assertEqual(result["failed_count"], 0)
        self.assertEqual(result["file_deleted_count"], 0)
        self.assertEqual(len(result["results"]), 1)
        self.assertTrue((self.directory / "image.png").is_file())
        self.assertEqual(await self.membership_count(), 0)
        repeated = await self.delete_current(image_id)
        self.assertEqual(repeated["results"][0]["code"], "already_missing")
        self.assertEqual((repeated["deleted_count"], repeated["success_count"]), (0, 1))

    async def test_mismatched_reference_rolls_back_even_when_it_changes_under_the_write_lock(self):
        image_id = await self.image()
        stale = "f" * 32 + self.references[image_id][32:]
        for result in (await self.service.delete(image_id),
                       await self.service.delete_many([image_id], "file", references={image_id: stale})):
            self.assertEqual(result["results"][0]["code"], "artwork_changed")
        result = await self.store._call(self.service._delete, image_id, "record", {}, stale)
        self.assertEqual(result["code"], "artwork_changed")
        self.assertFalse(await self.store._call(lambda: self.store.connection.in_transaction))
        self.assertEqual((self.directory / "image.png").read_bytes(), b"original")
        self.assertEqual(await self.membership_count(), 1)

    async def test_environment_and_content_rechecked_before_delete_but_record_can_go_offline(self):
        image_id = await self.image()
        path = self.directory / "image.png"
        path.write_bytes(b"replaced")
        rejected = await self.delete_current(image_id, "file")
        self.assertEqual(rejected["results"][0]["code"], "original_changed")
        self.peer.environment_id = "other"
        rejected = await self.delete_many_current([image_id], "file")
        self.assertEqual(rejected["results"][0]["code"], "original_environment")
        self.assertEqual(await self.membership_count(), 1)
        self.peer.environment_id = None
        self.assertEqual((await self.delete_current(image_id))["deleted_count"], 1)
        self.assertEqual(path.read_bytes(), b"replaced")

    async def test_physical_deletion_rejects_other_filesystem_links(self):
        image_id = await self.image()
        path, alias = self.directory / "image.png", self.directory / "alias.png"
        alias.hardlink_to(path)
        result = await self.delete_current(image_id, "file")
        self.assertEqual(result["results"][0]["code"], "file_shared")
        self.assertEqual(alias.read_bytes(), path.read_bytes())
        self.assertEqual(await self.membership_count(), 1)

    async def test_directory_redirect_cannot_delete_a_different_copy_of_the_same_bytes(self):
        image_id = await self.image()
        other = self.directory / "same.png"
        other.write_bytes(b"original")
        with (mock.patch.object(self.service, "_path", return_value=other),
              mock.patch("anima_webui.artwork_deletion.verified_file") as opened):
            blocked = await self.delete_current(image_id, "file")
        self.assertEqual(blocked["results"][0]["code"], "image_location_changed")
        opened.assert_not_called()
        self.assertEqual(other.read_bytes(), b"original")
        self.assertEqual(await self.membership_count(), 1)

    @unittest.skipUnless(os.name == "nt", "Win32 share mode")
    async def test_verified_handle_denies_concurrent_writes_and_removes_only_the_pinned_file(self):
        image_id = await self.image()
        writes = []
        def attempt_replace(path, stream):
            with self.assertRaises(PermissionError):
                path.write_bytes(b"replaced")
            writes.append(path)
            delete_open_file(path, stream)
        with mock.patch("anima_webui.artwork_deletion.delete_open_file", side_effect=attempt_replace):
            result = await self.delete_current(image_id, "file")
        self.assertEqual(result["file_deleted_count"], 1)
        self.assertEqual(writes, [self.directory / "image.png"])
        self.assertFalse(writes[0].exists())

    async def test_file_delete_removes_only_the_empty_immediate_directory(self):
        image_id = await self.image(subfolder="album/batch")
        result = await self.delete_current(image_id, "file")
        self.assertEqual((result["deleted_count"], result["file_deleted_count"]), (1, 1))
        self.assertNotIn("warning", result["results"][0])
        self.assertFalse((self.directory / "album/batch").exists())
        self.assertTrue((self.directory / "album").is_dir())

    async def test_batch_file_delete_cleans_directory_after_last_original(self):
        ids = [await self.image(name, subfolder="batch") for name in ("a.png", "b.png")]
        result = await self.delete_many_current(ids, "file")
        self.assertEqual((result["deleted_count"], result["file_deleted_count"]), (2, 2))
        self.assertTrue(all("warning" not in item for item in result["results"]))
        self.assertFalse((self.directory / "batch").exists())

    async def test_remaining_file_or_empty_subdirectory_preserves_directory(self):
        for entry in ("file", "directory"):
            with self.subTest(entry=entry):
                image_id = await self.image(subfolder=entry)
                other = self.directory / entry / ".keep"
                if entry == "file":
                    other.write_bytes(b"keep")
                    if os.name == "nt":
                        subprocess.run(["attrib.exe", "+h", str(other)], check=True, capture_output=True)
                        self.assertTrue(other.stat().st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN)
                else:
                    other.mkdir()
                result = await self.delete_current(image_id, "file")
                self.assertTrue(result["results"][0]["record_deleted"])
                self.assertNotIn("warning", result["results"][0])
                self.assertTrue(other.exists())

    async def test_file_delete_keeps_each_comfy_image_root_when_empty(self):
        for file_type in ("output", "input", "temp"):
            with self.subTest(file_type=file_type):
                image_id = await self.image(file_type=file_type)
                result = await self.delete_current(image_id, "file")
                self.assertTrue(result["results"][0]["file_deleted"])
                self.assertNotIn("warning", result["results"][0])
                self.assertEqual(list(self.image_roots[file_type].iterdir()), [])

    async def test_file_delete_keeps_other_configured_root_nested_in_output(self):
        self.image_roots["input"] = self.directory / "custom-input"
        image_id = await self.image(subfolder="custom-input")
        result = await self.delete_current(image_id, "file")
        self.assertTrue(result["results"][0]["file_deleted"])
        self.assertNotIn("warning", result["results"][0])
        self.assertEqual(list(self.image_roots["input"].iterdir()), [])

    async def test_only_successful_file_removal_triggers_directory_cleanup(self):
        missing = await self.image(create=False, subfolder="missing")
        record_only = await self.image(create=False, subfolder="record")
        shared = await self.image(subfolder="shared")
        other = await self.image(subfolder="shared")
        with mock.patch.object(Path, "rmdir", autospec=True) as cleanup:
            missing_result = await self.delete_current(missing, "file")
            record_result = await self.delete_current(record_only, "record")
            shared_result = await self.delete_current(shared, "file")
            cleanup.assert_not_called()
        self.assertTrue(missing_result["results"][0]["file_missing"])
        self.assertTrue(record_result["results"][0]["record_deleted"])
        self.assertEqual(shared_result["results"][0]["shared_ids"], [other])
        self.assertTrue((self.directory / "missing").is_dir())
        self.assertTrue((self.directory / "record").is_dir())
        self.assertTrue((self.directory / "shared/image.png").is_file())

    async def test_batch_keeps_both_cleanup_warnings_and_continues(self):
        image_id = await self.image(subfolder="locked")
        later = await self.image(subfolder="later")
        self.thumbnails.discard.side_effect = [OSError("thumbnail locked"), None]
        original_rmdir = Path.rmdir

        def rmdir(path):
            if path == self.directory / "locked":
                raise PermissionError("directory locked")
            return original_rmdir(path)

        with mock.patch.object(Path, "rmdir", autospec=True, side_effect=rmdir):
            result = await self.delete_many_current([image_id, later], "file")
        self.assertEqual((result["success_count"], result["failed_count"], result["file_deleted_count"]), (2, 0, 2))
        warning = result["results"][0]["warning"]
        self.assertRegex(warning, "目录|文件夹")
        self.assertIn("缩略图", warning)
        self.assertNotIn("warning", result["results"][1])
        self.assertEqual((await self.store.list_images())["total"], 0)
        self.assertEqual(list((self.directory / "locked").iterdir()), [])
        self.assertFalse((self.directory / "later").exists())

    async def test_invalid_id_or_mode_has_no_effect(self):
        image_id = await self.image()
        for invalid in ([image_id], [image_id, 999], [], {}, True, False, None, "1", 1.0, 0, -1, 2**63):
            with self.subTest(image_id=invalid), self.assertRaises(WorkflowError):
                await self.delete_current(invalid)
        for mode in ([], {}, True, "unknown"):
            with self.assertRaises(WorkflowError):
                await self.delete_current(image_id, mode)
        self.assertEqual(await self.memberships(image_id), ["default"])
        self.assertTrue((self.directory / "image.png").exists())
        self.thumbnails.discard.assert_not_awaited()

    async def test_batch_record_delete_deduplicates_in_order_and_accepts_missing_records(self):
        one, two = await self.image("one.png"), await self.image("two.png")
        result = await self.delete_many_current([two, 9999, one, two], "record")
        self.assertEqual([item["id"] for item in result["results"]], [two, 9999, one])
        self.assertEqual([item["code"] for item in result["results"]], ["deleted", "already_missing", "deleted"])
        self.assertEqual((result["deleted_count"], result["success_count"], result["failed_count"], result["file_deleted_count"]),
                         (2, 3, 0, 0))
        self.assertEqual(await self.membership_count(), 0)
        self.assertTrue((self.directory / "one.png").exists())
        self.assertTrue((self.directory / "two.png").exists())
        self.assertEqual([call.args[0] for call in self.thumbnails.discard.await_args_list], [two, 9999, one])

    async def test_batch_validates_every_id_and_mode_before_deleting(self):
        image_id = await self.image()
        for invalid in (None, [], {}, True, "1", [image_id, True], [image_id, "1"],
                        [image_id, 1.0], [image_id, 0], [image_id, -1], [image_id, 2**63]):
            with self.subTest(image_ids=invalid), self.assertRaises(WorkflowError):
                await self.delete_many_current(invalid, "record")
        for mode in (None, [], {}, True, "unknown"):
            with self.subTest(mode=mode), self.assertRaises(WorkflowError):
                await self.delete_many_current([image_id], mode)
        self.assertEqual(await self.memberships(image_id), ["default"])
        self.assertTrue((self.directory / "image.png").exists())
        self.thumbnails.discard.assert_not_awaited()

    async def test_batch_file_failures_preserve_items_and_continue_other_deletions(self):
        one, two = await self.image("denied.png"), await self.image("removed.png")
        missing = await self.image("missing.png", create=False)
        shared_one, shared_two = await self.image("shared.png"), await self.image("shared.png")
        original_unlink = delete_open_file
        def unlink(path, *args, **kwargs):
            if path.name == "denied.png":
                raise PermissionError("locked")
            return original_unlink(path, *args, **kwargs)
        with mock.patch("anima_webui.artwork_deletion.delete_open_file", autospec=True, side_effect=unlink), \
                mock.patch("anima_webui.artwork_deletion.image_location.verify_local_comfy") as verify:
            result = await self.delete_many_current([one, two, missing, shared_one, shared_two], "file")
        verify.assert_called_once()
        self.assertEqual([item["code"] for item in result["results"]],
                         ["image_delete_failed", "deleted", "deleted", "file_shared", "file_shared"])
        self.assertEqual((result["deleted_count"], result["success_count"], result["failed_count"], result["file_deleted_count"]),
                         (2, 2, 3, 1))
        self.assertTrue(result["results"][2]["file_missing"])
        self.assertEqual(await self.membership_count(), 3)
        self.assertTrue((self.directory / "denied.png").exists())
        self.assertTrue((self.directory / "shared.png").exists())
        self.assertFalse((self.directory / "removed.png").exists())
        retry = await self.delete_many_current([one], "file")
        self.assertEqual((retry["deleted_count"], retry["file_deleted_count"]), (1, 1))

    async def test_batch_file_verification_failure_precedes_all_deletions(self):
        one, two = await self.image("one.png"), await self.image("two.png")
        with mock.patch("anima_webui.artwork_deletion.image_location.verify_local_comfy",
                        side_effect=ImageLocationError("remote", code="image_delete_unsupported")) as verify:
            result = await self.delete_many_current([one, two], "file")
        verify.assert_called_once()
        self.assertEqual([item["code"] for item in result["results"]], ["image_delete_unsupported"] * 2)
        self.assertEqual((result["deleted_count"], result["failed_count"]), (0, 2))
        self.assertEqual(await self.membership_count(), 2)
        self.thumbnails.discard.assert_not_awaited()

    async def test_batch_commit_failure_reports_deleted_file_and_keeps_later_success(self):
        one, two = await self.image("one.png"), await self.image("two.png")
        await self.store._call(setattr, self.store.connection, "fail_commit", True)
        result = await self.delete_many_current([one, two], "file")
        failed, succeeded = result["results"]
        self.assertEqual(failed["code"], "database_error")
        self.assertTrue(failed["file_deleted"])
        self.assertFalse(failed["record_deleted"])
        self.assertTrue(succeeded["record_deleted"])
        self.assertEqual((result["deleted_count"], result["failed_count"], result["file_deleted_count"]), (1, 1, 2))
        self.assertEqual(await self.memberships(one), ["default"])
        self.assertEqual(await self.memberships(two), [])
        self.thumbnails.discard.assert_awaited_once_with(two)
        retry = await self.delete_many_current([one], "record")
        self.assertEqual((retry["deleted_count"], retry["failed_count"]), (1, 0))

    async def test_batch_storage_protection_preserves_completed_results(self):
        ids = [await self.image(name) for name in ("one.png", "two.png", "three.png")]
        original = self.service._delete
        def protect_after_first(*args):
            result = original(*args)
            self.store._protect_storage("test protection during batch")
            return result
        with mock.patch.object(self.service, "_delete", side_effect=protect_after_first):
            result = await self.delete_many_current(ids, "record")
        self.assertEqual([item["code"] for item in result["results"]], ["deleted", "storage_read_only", "storage_read_only"])
        self.assertEqual((result["deleted_count"], result["success_count"], result["failed_count"]), (1, 1, 2))
        self.assertEqual((await self.store.list_images())["total"], 2)
        self.assertEqual(await self.membership_count(), 2)
        self.thumbnails.discard.assert_awaited_once_with(ids[0])

    async def test_batch_storage_protection_before_lock_has_no_partial_response(self):
        image_id = await self.image()
        async with self.service._lock:
            operation = asyncio.create_task(self.delete_many_current([image_id], "record"))
            await asyncio.sleep(0)
            self.store._protect_storage("test protection")
        with self.assertRaises(StorageReadOnlyError):
            await operation
        self.assertEqual(await self.memberships(image_id), ["default"])
        self.thumbnails.discard.assert_not_awaited()

    async def test_batch_thumbnail_warning_does_not_prevent_later_deletions(self):
        one, two = await self.image("one.png"), await self.image("two.png")
        self.thumbnails.discard.side_effect = [OSError("locked"), None]
        result = await self.delete_many_current([one, two], "record")
        self.assertEqual((result["deleted_count"], result["failed_count"]), (2, 0))
        self.assertIn("warning", result["results"][0])
        self.assertNotIn("warning", result["results"][1])
        self.assertEqual(await self.membership_count(), 0)

    async def test_batch_unexpected_item_failure_keeps_other_results(self):
        ids = [await self.image(name) for name in ("one.png", "two.png", "three.png")]
        original = self.service._delete
        def fail_second(image_id, *args):
            if image_id == ids[1]:
                raise sqlite3.OperationalError("unavailable")
            return original(image_id, *args)
        with mock.patch.object(self.service, "_delete", side_effect=fail_second), \
                self.assertLogs("anima_webui.artwork_deletion", level="ERROR"):
            result = await self.delete_many_current(ids, "record")
        self.assertEqual([item["code"] for item in result["results"]], ["deleted", "deletion_error", "deleted"])
        self.assertEqual((result["deleted_count"], result["failed_count"]), (2, 1))
        self.assertEqual(await self.membership_count(), 1)

    async def test_batch_repeated_cancellation_finishes_all_items_and_thumbnail_cleanup(self):
        ids = [await self.image(name) for name in ("one.png", "two.png")]
        entered, release = threading.Event(), threading.Event()
        original = self.service._delete
        def paused(*args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("release")
            return original(*args)
        with mock.patch.object(self.service, "_delete", side_effect=paused):
            task = asyncio.create_task(self.delete_many_current(ids, "file"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual((await self.store.list_images())["total"], 0)
        self.assertEqual(await self.membership_count(), 0)
        self.assertEqual([call.args[0] for call in self.thumbnails.discard.await_args_list], ids)
        self.assertFalse((self.directory / "one.png").exists())
        self.assertFalse((self.directory / "two.png").exists())

    async def test_shared_file_is_kept_until_other_record_is_removed(self):
        one, two = await self.image(), await self.image()
        rejected = await self.delete_current(one, "file")
        self.assertEqual(rejected["results"][0]["code"], "file_shared")
        self.assertEqual(rejected["results"][0]["shared_ids"], [two])
        self.assertEqual(rejected["failed_count"], 1)
        self.assertTrue((self.directory / "image.png").exists())
        await self.delete_current(two, "record")
        deleted = await self.delete_current(one, "file")
        self.assertEqual(deleted["deleted_count"], 1)
        self.assertEqual(deleted["file_deleted_count"], 1)
        self.assertFalse((self.directory / "image.png").exists())
        self.assertEqual(await self.membership_count(), 0)
        self.assertNotIn("file_key", deleted["results"][0])

    async def test_alias_of_shared_original_is_detected(self):
        one, two = await self.image("one.png"), await self.image("alias.png")
        with mock.patch.object(self.service, "_path", return_value=self.directory / "one.png"):
            result = await self.delete_current(one, "file")
        self.assertEqual(result["results"][0]["code"], "file_shared")
        self.assertEqual(result["results"][0]["shared_ids"], [two])
        self.assertTrue((self.directory / "one.png").exists())
        self.assertTrue((self.directory / "alias.png").exists())
        self.assertEqual((await self.store.list_images())["total"], 2)

    async def test_legacy_alias_with_an_ambiguous_spelling_blocks_physical_deletion(self):
        image_id = await self.image("shared.png")
        alias = await add_image(self.store, "./shared.png")
        result = await self.delete_current(image_id, "file")
        self.assertEqual(result["results"][0]["code"], "file_references_unavailable")
        self.assertEqual((self.directory / "shared.png").read_bytes(), b"original")
        self.assertEqual((await self.store.list_images())["total"], 2)
        self.assertEqual((await self.store.get_image_file(alias["id"]))["filename"], "./shared.png")

    async def test_pinning_a_large_original_does_not_block_history_and_new_references_are_rechecked(self):
        image_id = await self.image("shared.png")
        entered, release = threading.Event(), threading.Event()
        def slow_check(*args, **kwargs):
            entered.set()
            if not release.wait(8):
                raise TimeoutError("release")
            return verified_file(*args, **kwargs)
        with mock.patch("anima_webui.artwork_deletion.verified_file", side_effect=slow_check):
            deleting = asyncio.create_task(self.delete_current(image_id, "file"))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 4))
                self.assertFalse(await asyncio.wait_for(self.store._call(
                    lambda: self.store.connection.in_transaction), 2))
                await asyncio.wait_for(self.image("shared.png", create=False), 3)
            finally:
                release.set()
                result = await deleting
        self.assertEqual(result["results"][0]["code"], "file_references_changed")
        self.assertEqual((self.directory / "shared.png").read_bytes(), b"original")
        self.assertEqual((await self.store.list_images())["total"], 2)

    async def test_read_only_legacy_original_preserves_record_and_favorites(self):
        image_id = await self.image(create=False)
        old = self.directory.parent / "old.png"
        old.write_bytes(b"legacy")
        with mock.patch("anima_webui.image_location.verified_legacy_output", return_value=old):
            result = await self.delete_current(image_id, "file")
        self.assertEqual(result["results"][0]["code"], "legacy_output_read_only")
        self.assertEqual((result["deleted_count"], result["file_deleted_count"]), (0, 0))
        self.assertEqual((await self.store.get_image(image_id))["id"], image_id)
        self.assertEqual(await self.membership_count(), 1)
        self.thumbnails.discard.assert_not_awaited()
        self.assertEqual((await self.delete_current(image_id, "record"))["deleted_count"], 1)
        self.assertEqual(old.read_bytes(), b"legacy")

    async def test_missing_file_completes_but_unavailable_root_preserves_record(self):
        image_id = await self.image(create=False)
        result = await self.delete_current(image_id, "file")
        self.assertTrue(result["results"][0]["file_missing"])
        self.assertTrue(result["results"][0]["record_deleted"])
        self.assertEqual(result["file_deleted_count"], 0)
        other = await self.image()
        with mock.patch("anima_webui.artwork_deletion.image_location.comfy_image_directory", return_value=self.directory / "unavailable"):
            result = await self.delete_current(other, "file")
        self.assertEqual(result["results"][0]["code"], "image_directory_unavailable")
        self.assertEqual(await self.memberships(other), ["default"])

    async def test_filesystem_failure_keeps_record_for_retry(self):
        one, two = await self.image("denied.png"), await self.image("untouched.png")
        with mock.patch("anima_webui.artwork_deletion.delete_open_file", side_effect=PermissionError("locked")):
            result = await self.delete_current(one, "file")
        self.assertEqual((result["deleted_count"], result["failed_count"]), (0, 1))
        self.assertEqual(result["results"][0]["code"], "image_delete_failed")
        self.assertEqual(await self.memberships(one), ["default"])
        self.assertTrue((self.directory / "denied.png").exists())
        self.assertTrue((self.directory / "untouched.png").exists())
        retry = await self.delete_current(one, "file")
        self.assertTrue(retry["results"][0]["record_deleted"])
        self.assertEqual((await self.store.get_image(two))["id"], two)

    async def test_commit_failure_reports_unlinked_file_and_record_retry_succeeds(self):
        one = await self.image("first.png", subfolder="first")
        two = await self.image("untouched.png")
        await self.store._call(setattr, self.store.connection, "fail_commit", True)
        result = await self.delete_current(one, "file")
        failed = result["results"][0]
        self.assertEqual(failed["code"], "database_error")
        self.assertTrue(failed["file_deleted"])
        self.assertFalse(failed["record_deleted"])
        self.assertEqual(list((self.directory / "first").iterdir()), [])
        self.assertEqual(result["file_deleted_count"], 1)
        self.assertEqual(await self.memberships(one), ["default"])
        self.assertEqual((await self.store.get_image(two))["id"], two)
        self.assertTrue((self.directory / "untouched.png").exists())
        retry = await self.delete_current(one, "record")
        self.assertTrue(retry["results"][0]["record_deleted"])
        self.assertFalse(retry["results"][0]["file_deleted"])

    async def test_file_retry_after_failed_commit_accepts_missing_original(self):
        image_id = await self.image()
        await self.store._call(setattr, self.store.connection, "fail_commit", True)
        await self.delete_current(image_id, "file")
        retry = await self.delete_current(image_id, "file")
        self.assertTrue(retry["results"][0]["record_deleted"])
        self.assertTrue(retry["results"][0]["file_missing"])

    async def test_record_commit_failure_rolls_back_only_requested_record(self):
        one, two = await self.image("one.png"), await self.image("two.png")
        await self.store._call(setattr, self.store.connection, "fail_commit", True)
        result = await self.delete_current(one)
        self.assertEqual(result["failed_count"], 1)
        self.assertEqual((await self.store.list_images())["total"], 2)
        self.assertEqual(await self.membership_count(), 2)
        self.assertTrue((self.directory / "one.png").exists())
        self.assertEqual((await self.store.get_image(two))["id"], two)

    async def test_record_changed_before_transaction_keeps_both_files(self):
        image_id = await self.image("before.png")
        (self.directory / "after.png").write_bytes(b"other original")
        original_path = self.service._path
        calls = 0
        def change_record(record, stats):
            nonlocal calls
            calls += 1
            path = original_path(record, stats)
            if calls == 1:
                with self.store.connection:
                    self.store.connection.execute("UPDATE images SET filename='after.png' WHERE id=?", (image_id,))
            return path
        with mock.patch.object(self.service, "_path", side_effect=change_record):
            result = await self.delete_current(image_id, "file")
        self.assertEqual(result["results"][0]["code"], "record_changed")
        self.assertEqual((await self.store.get_image(image_id))["filename"], "after.png")
        self.assertTrue((self.directory / "before.png").exists())
        self.assertTrue((self.directory / "after.png").exists())

    async def test_final_path_change_rolls_back_record_without_unlinking(self):
        image_id = await self.image("before.png")
        (self.directory / "after.png").write_bytes(b"other original")
        before, after = self.directory / "before.png", self.directory / "after.png"
        with mock.patch.object(self.service, "_path", side_effect=[before, before, after]):
            result = await self.delete_current(image_id, "file")
        self.assertEqual(result["results"][0]["code"], "image_location_changed")
        self.assertEqual(await self.memberships(image_id), ["default"])
        self.assertTrue(before.exists())
        self.assertTrue(after.exists())

    async def test_read_only_rechecked_after_waiting_for_delete_lock(self):
        image_id = await self.image()
        async with self.service._lock:
            operation = asyncio.create_task(self.delete_current(image_id))
            await asyncio.sleep(0)
            self.store._protect_storage("test protection")
        with self.assertRaises(StorageReadOnlyError):
            await operation
        self.assertTrue((self.directory / "image.png").exists())
        self.assertEqual(await self.memberships(image_id), ["default"])
        self.thumbnails.discard.assert_not_awaited()

    async def test_remote_verification_failure_and_unsafe_record_never_delete(self):
        image_id = await self.image()
        with mock.patch("anima_webui.artwork_deletion.image_location.verify_local_comfy", side_effect=ImageLocationError("remote")):
            result = await self.delete_current(image_id, "file")
        self.assertEqual(result["failed_count"], 1)
        unsafe = (await add_image(self.store, "../outside.png"))["id"]
        self.references[unsafe] = (await self.store.get_image_file(unsafe))["artwork_ref"]
        result = await self.delete_current(unsafe, "file")
        self.assertEqual(result["results"][0]["code"], "invalid_image_location")
        self.assertTrue((self.directory / "image.png").is_file())

    async def test_repeated_cancellation_finishes_database_and_thumbnail_cleanup(self):
        image_id = await self.image()
        entered, release = threading.Event(), threading.Event()
        original = self.service._delete
        def paused(*args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("release")
            return original(*args)
        with mock.patch.object(self.service, "_delete", side_effect=paused):
            task = asyncio.create_task(self.delete_current(image_id))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual((await self.store.list_images())["total"], 0)
        self.thumbnails.discard.assert_awaited_once_with(image_id)


class DeletionPathTests(unittest.TestCase):
    def test_path_escape_missing_root_and_non_file_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "directory.png").mkdir()
            for directory, record in ((root, {"filename": "../outside.png"}), (root / "missing", {"filename": "one.png"}), (root, {"filename": "directory.png"})):
                with self.assertRaises(ImageLocationError):
                    deletion_image_path(directory, record)
            outside = root.parent / "outside.png"
            original = Path.resolve
            with mock.patch.object(Path, "resolve", autospec=True, side_effect=lambda path, **kwargs: outside if path.name == "escaped.png" else original(path, **kwargs)):
                with self.assertRaises(ImageLocationError) as caught:
                    deletion_image_path(root, {"filename": "escaped.png"})
            self.assertEqual(caught.exception.code, "invalid_image_location")
