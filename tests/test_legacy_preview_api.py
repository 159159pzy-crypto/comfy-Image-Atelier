"""Exercise legacy artwork access against an upgraded SQLite library."""
import asyncio
import hashlib
import zipfile
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, PngImagePlugin

from anima_webui.generation_environment import GenerationEnvironment, Listener
from anima_webui.server import ARTWORK_EXPORTS_KEY, ARTWORK_PREVIEWS_KEY, HISTORY_KEY, create_app
from tests.legacy_preview_fixtures import cache_legacy_thumbnail
from tests.test_history_migrations import _create_legacy_history
from tests.test_data_pair import _select
from test_server import APP_DIR, FakeComfy, _write_fake_tools


class LegacyPreviewApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.data = root / "data"
        self.data.mkdir()
        _create_legacy_history(self.data / "history.sqlite3")
        self.tools = _write_fake_tools(root)
        if self._testMethodName == "test_pair_rollback_reopen_keeps_match_and_previews":
            await asyncio.to_thread(_select, self.data)
        self.comfy = FakeComfy()
        await self.open_app()

    async def open_app(self):
        self.comfy.image_bytes = AsyncMock(side_effect=AssertionError("unexpected original read"))
        app = create_app(app_dir=APP_DIR, data_dir=self.data, comfy=self.comfy,
                         anima_tools_dir=self.tools)
        self.client = TestClient(TestServer(app))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()
        self.history = app[HISTORY_KEY]
        self.previews = app[ARTWORK_PREVIEWS_KEY]
        self.exports = app[ARTWORK_EXPORTS_KEY]
        response = await self.client.get("/api/history")
        self.row = next(r for r in (await response.json())["items"] if r["batch_id"] == "legacy")
        self.url = f"/api/images/{self.row['id']}/legacy-preview?artwork={self.row['artwork_ref']}"
        with io.BytesIO() as stream, Image.new("RGB", (32, 48), "teal") as image:
            image.save(stream, "WEBP")
            self.webp = stream.getvalue()

    async def local_artwork(self, *, single=False, external=False):
        batch = "old-batch-1234567890"
        folder = "AnimaSingle" if single else "AnimaRandom"
        await self.history.create_batch(batch, 1, {})
        row = await self.history.add_image(
            batch_id=batch, sequence=1, prompt_id="local",
            image={"subfolder": f"{folder}/2026-12-19/{batch}", "filename": "旧图.png"},
            sample_seed=0, prompt_seed=0, positive_prompt="", negative_prompt="",
            settings={"workbench": "single" if single else "random"},
        )
        install = self.data.parent.resolve() / "test-install"
        path = install / "output" / row["subfolder"] / row["filename"]
        path.parent.mkdir(parents=True)
        for name in ("main.py", "folder_paths.py"):
            (install / name).touch()
        with Image.new("RGB", (1024, 768), "navy") as picture:
            picture.save(path)
        argv = [str(install / "main.py"), "--port", "8188"]
        if external:
            key = hashlib.sha256(f"{str(install).upper()}\n8188".encode()).hexdigest()[:20]
            sandbox = install / "workbench-runtime" / "launch-only" / key
            (sandbox / "output").mkdir(parents=True)
            argv.extend(["--disable-all-custom-nodes", "--output-directory", str(sandbox / "output"),
                         "--input-directory", str(sandbox / "input"), "--temp-directory", str(sandbox / "temp")])
        self.stats = {"system": {"os": sys.platform, "argv": argv}}
        self.comfy.local_only_reason = None
        self.comfy.environment = GenerationEnvironment(self.comfy.base_url)
        self.comfy.status = AsyncMock(return_value=self.stats)
        self.enterContext(patch("anima_webui.generation_environment._listener",
                                return_value=Listener(7, 8, "python", ("python", *argv))))
        self.comfy.environment_id = self.comfy.environment.confirm(self.stats)
        return row, path, f"/api/images/{row['id']}?artwork={row['artwork_ref']}"

    async def test_first_full_read_remembers_unique_early_png_without_metadata(self):
        row, path, url = await self.local_artwork()
        original = path.read_bytes()
        first, second = await asyncio.gather(self.client.get(url), self.client.get(url))
        self.assertEqual((first.status, second.status), (200, 200))
        self.assertEqual(await first.read(), original)
        self.assertEqual(await second.read(), original)
        after = await self.history.get_image(row["id"])
        self.assertTrue(after["legacy_access"])
        for key in ("artwork_ref", "original", "settings", "work_id"):
            self.assertEqual(after[key], row[key])
        with Image.new("RGB", (1024, 768), "blue") as changed:
            changed.save(path)
        self.assertEqual((await self.client.get(url)).status, 409)
        path.write_bytes(original)
        self.assertEqual(await (await self.client.get(url)).read(), original)
        self.comfy.image_bytes.assert_not_awaited()

    async def test_first_match_shares_bytes_with_retained_preview_and_rechecks_the_environment(self):
        row, path, url = await self.local_artwork()
        original = path.read_bytes()
        from anima_webui import legacy_preview_source
        with patch.object(legacy_preview_source, "_read", wraps=legacy_preview_source._read) as reads:
            response = await self.client.get(url.replace("?", "/thumbnail?"))
            self.assertEqual(response.status, 200, await response.read())
            await self.previews.idle()
            self.assertEqual(reads.call_count, 1)
        self.assertEqual((await self.history.get_image(row["id"]))["preview"]["status"], "ready")
        previous = self.comfy.environment
        install = self.data.parent.resolve() / "second-install"
        copy = install / "output" / row["subfolder"] / row["filename"]
        copy.parent.mkdir(parents=True)
        copy.write_bytes(original)
        for entry in ("main.py", "folder_paths.py"):
            (install / entry).touch()
        argv = [str(install / "main.py"), "--port", "8188"]
        with patch("anima_webui.generation_environment._listener",
                   return_value=Listener(9, 10, "python", ("python", *argv))):
            self.comfy.environment = GenerationEnvironment(self.comfy.base_url)
            self.comfy.environment_id = self.comfy.environment.confirm({"system": {"os": sys.platform, "argv": argv}})
            self.assertEqual((await self.client.get(url)).status, 409)
        self.comfy.environment = previous
        self.comfy.environment_id = previous.identity
        self.assertEqual(await (await self.client.get(url)).read(), original)

    async def test_uncached_single_persists_preview_independently_of_original(self):
        row, path, url = await self.local_artwork(single=True)
        thumb = url.replace("?", "/legacy-preview?")
        response = await self.client.get(thumb)
        self.assertEqual(response.status, 200)
        with Image.open(io.BytesIO(await response.read())) as image:
            self.assertEqual(image.size, (512, 384))
        await self.previews.idle()
        path.unlink()
        self.comfy.environment = None
        after = await self.history.get_image(row["id"])
        self.assertEqual(after["preview"]["status"], "ready")
        self.assertEqual(after["preview"]["source_width"], 1024)
        with Image.open(io.BytesIO(await (await self.client.get(url.replace("?", "/preview?"))).read())) as image:
            self.assertEqual(image.size, (1024, 768))
        self.assertEqual((await self.client.get(url)).status, 409)

    async def test_export_and_input_resolve_original_without_opening_detail(self):
        row, path, url = await self.local_artwork(single=True)
        png = PngImagePlugin.PngInfo()
        png.add_text("comment", "remove-on-clean")
        with Image.new("RGB", (1024, 768), "navy") as image:
            image.save(path, pnginfo=png)
        original = path.read_bytes()
        for kind, mode in (("single", "original"), ("single", "clean"), ("batch", "original")):
            items = [row] if kind == "single" else [self.row, row]
            result = await self.client.post("/api/exports", json={
                "kind": kind, "mode": mode, "image_ids": [i["id"] for i in items],
                "artworks": {str(i["id"]): i["artwork_ref"] for i in items},
            })
            self.assertEqual(result.status, 202, await result.text())
            job = self.exports.jobs[(await result.json())["id"]]
            await asyncio.wait_for(job.worker, 6)
            state = job.snapshot()
            self.assertEqual(state["succeeded"], 1, state)
            body = await (await self.client.get(state["download_url"])).read()
            if kind == "batch":
                self.assertEqual(state["failed"], 1)
                with zipfile.ZipFile(io.BytesIO(body)) as archive:
                    self.assertEqual(archive.read(row["filename"]), original)
            elif mode == "clean":
                self.assertNotIn(b"remove-on-clean", body)
                with Image.open(io.BytesIO(body)) as image:
                    self.assertEqual(image.size, (1024, 768))
            else:
                self.assertEqual(body, original)
        result = await self.client.post("/api/input-images/from-history",
                                        json={"image_id": row["id"], "artwork": row["artwork_ref"]})
        self.assertEqual(result.status, 201, await result.text())
        item = await result.json()
        with Image.open(io.BytesIO(await (await self.client.get(f"/api/input-images/{item['id']}/image")).read())) as image:
            self.assertEqual(image.size, (1024, 768))
        self.assertEqual(path.read_bytes(), original)

    @unittest.skipUnless(sys.platform == "win32", "local Windows file actions")
    async def test_reveal_and_delete_only_verified_external_output_without_removing_folder(self):
        row, path, url = await self.local_artwork(external=True)
        ref = row["artwork_ref"]
        headers = {"Origin": str(self.client.make_url("/")).rstrip("/")}
        delete = f"/api/history/{row['id']}?mode=file&artwork={ref}"
        self.enterContext(patch("anima_webui.image_location.verify_local_comfy"))
        with patch("anima_webui.image_location._select_file") as select:
            response = await self.client.post(f"/api/history/{row['id']}/reveal?artwork={ref}", json={}, headers=headers)
            self.assertEqual(response.status, 200, await response.text())
            select.assert_called_once_with(path)
        await self.previews.idle()
        original = path.read_bytes()
        with Image.new("RGB", (16, 16), "red") as other:
            other.save(path)
        self.assertEqual((await self.client.delete(delete, headers=headers)).status, 409)
        self.assertTrue(path.exists())
        path.write_bytes(original)
        duplicate = self.comfy.environment.roots[-1] / row["subfolder"] / row["filename"]
        duplicate.parent.mkdir(parents=True)
        duplicate.write_bytes(original)
        self.assertEqual((await self.client.delete(delete, headers=headers)).status, 409)
        self.assertTrue(path.exists())
        duplicate.unlink()
        self.assertEqual((await self.history.get_image(row["id"]))["artwork_ref"], ref)
        response = await self.client.delete(delete, headers=headers)
        self.assertEqual(response.status, 200, await response.text())
        self.assertFalse(path.exists())
        self.assertTrue(path.parent.is_dir())
        with self.assertRaises(KeyError):
            await self.history.get_image(row["id"])

    @unittest.skipUnless(sys.platform == "win32", "local Windows file actions")
    async def test_batch_delete_first_access_preserves_failed_row_and_shared_outputs(self):
        row, path, url = await self.local_artwork(single=True)
        self.enterContext(patch("anima_webui.image_location.verify_local_comfy"))
        headers = {"Origin": str(self.client.make_url("/")).rstrip("/")}
        other = await self.history.add_image(
            batch_id=row["batch_id"], sequence=2, prompt_id="alias",
            image={"subfolder": row["subfolder"], "filename": row["filename"]},
            sample_seed=0, prompt_seed=0, positive_prompt="", negative_prompt="", settings={},
        )
        request = {"mode": "file", "image_ids": [row["id"], self.row["id"]],
                   "artworks": {str(r["id"]): r["artwork_ref"] for r in (row, self.row)}}
        response = await self.client.post("/api/history/delete", json=request, headers=headers)
        result = await response.json()
        self.assertEqual(result["results"][0]["code"], "file_shared", result)
        self.assertTrue(path.exists())
        response = await self.client.delete(f"/api/history/{other['id']}?mode=record&artwork={other['artwork_ref']}")
        self.assertEqual(response.status, 200)
        response = await self.client.post("/api/history/delete", json=request, headers=headers)
        result = await response.json()
        self.assertEqual((result["file_deleted_count"], result["failed_count"]), (1, 1), result)
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())
        self.assertEqual((await self.history.get_image(self.row["id"]))["artwork_ref"], self.row["artwork_ref"])

    async def test_partial_batch_export_retries_only_restored_original(self):
        first, path, url = await self.local_artwork()
        second = await self.history.add_image(
            batch_id=first["batch_id"], sequence=2, prompt_id="second",
            image={"subfolder": first["subfolder"], "filename": "second.png"},
            sample_seed=3, prompt_seed=4, positive_prompt="", negative_prompt="", settings={},
        )
        original = path.read_bytes()
        path.with_name(second["filename"]).write_bytes(original)
        self.assertEqual((await self.client.get(url)).status, 200)
        with Image.new("RGB", (32, 48), "teal") as picture:
            picture.save(path)
        job = await self.exports.create("batch", "original", [first["id"], second["id"]],
                                        artworks={str(r["id"]): r["artwork_ref"] for r in (first, second)})
        await asyncio.wait_for(job.worker, 10)
        self.assertEqual(job.succeeded, 1)
        self.assertTrue(job.failures[0]["retryable"])
        path.write_bytes(original)
        retry = await self.exports.retry(job.id)
        await asyncio.wait_for(retry.worker, 10)
        self.assertEqual(retry.ids, (first["id"],))
        self.assertEqual(retry.succeeded, 1)
        with zipfile.ZipFile(retry.artifact) as archive:
            self.assertEqual(archive.read(path.name), original)

    @unittest.skipUnless(sys.platform == "win32", "local Windows file actions")
    async def test_external_mixed_batch_exports_then_deletes_only_requested_files(self):
        first, path, url = await self.local_artwork(external=True)
        second = await self.history.add_image(
            batch_id=first["batch_id"], sequence=2, prompt_id="second",
            image={"subfolder": first["subfolder"].replace("AnimaRandom", "AnimaSingle"),
                   "filename": "image_00023_.png"},
            sample_seed=5, prompt_seed=0, positive_prompt="prompt", negative_prompt="",
            settings={"workbench": "single"},
        )
        other = self.comfy.environment.roots[0] / "output" / second["subfolder"] / second["filename"]
        other.parent.mkdir(parents=True)
        with Image.new("RGB", (720, 480), "navy") as picture:
            picture.save(other)
        untouched = path.with_name("not-selected.png")
        untouched.write_bytes(path.read_bytes())
        original = {p.name: p.read_bytes() for p in (path, other)}
        rows = [first, second]
        selection = {"image_ids": [r["id"] for r in rows], "artworks": {str(r["id"]): r["artwork_ref"] for r in rows}}
        self.enterContext(patch("anima_webui.image_location.verify_local_comfy"))
        headers = {"Origin": str(self.client.make_url("/")).rstrip("/")}
        with patch("anima_webui.image_location._select_file") as select:
            result = await self.client.post(f"/api/history/{second['id']}/reveal?artwork={second['artwork_ref']}",
                                            json={}, headers=headers)
            self.assertEqual(result.status, 200)
            select.assert_called_once_with(other)
        before_export, release = asyncio.Event(), asyncio.Event()
        fetch = self.exports._fetch

        async def held(*args):
            before_export.set()
            await release.wait()
            return await fetch(*args)

        with patch.object(self.exports, "_fetch", side_effect=held):
            result = await self.client.post("/api/exports", json={"kind": "batch", "mode": "original", **selection})
            job = self.exports.jobs[(await result.json())["id"]]
            try:
                await asyncio.wait_for(before_export.wait(), 6)
                response = await self.client.post("/api/history/delete", json={"mode": "file", **selection}, headers=headers)
                self.assertEqual([item["code"] for item in (await response.json())["results"]], ["original_in_use"] * 2)
            finally:
                release.set()
            await asyncio.wait_for(job.worker, 10)
        body = await (await self.client.get(job.snapshot()["download_url"])).read()
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertEqual({name: archive.read(name) for name in archive.namelist()}, original)
        response = await self.client.post("/api/history/delete", json={"mode": "file", **selection}, headers=headers)
        self.assertEqual((await response.json())["file_deleted_count"], 2)
        self.assertFalse(path.exists() or other.exists())
        self.assertTrue(other.parent.is_dir())
        self.assertEqual(untouched.read_bytes(), original[path.name])
        count = await self.history._call(lambda: self.history.connection.execute(
            "SELECT COUNT(*) FROM legacy_originals").fetchone()[0])
        self.assertEqual(count, 0)

    async def test_only_record_deletion_keeps_replaced_file_and_clears_match_and_membership(self):
        row, path, url = await self.local_artwork()
        folder = (await self.history.create_artwork_folder("旧图收藏"))["folder"]["id"]
        await self.history.update_artwork_memberships([row["id"]], [folder])
        self.assertEqual((await self.client.get(url)).status, 200)
        await self.previews.idle()
        path.write_bytes(b"replacement")
        self.assertEqual((await self.client.get(url)).status, 409)
        self.assertEqual((await self.history.get_image(row["id"]))["folder_ids"], [folder])
        stale = url.replace(row["artwork_ref"][:32], "a" * 32)
        self.assertEqual((await self.client.get(stale)).status, 409)
        response = await self.client.delete(f"/api/history/{row['id']}?mode=record&artwork={row['artwork_ref']}")
        self.assertEqual(response.status, 200)
        self.assertEqual(path.read_bytes(), b"replacement")
        for table in ("legacy_originals", "artwork_memberships"):
            count = await self.history._call(lambda: self.history.connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE image_id=?", (row["id"],)).fetchone()[0])
            self.assertEqual(count, 0)

    async def test_pair_rollback_reopen_keeps_match_and_previews(self):
        row, path, url = await self.local_artwork()
        original = path.read_bytes()
        self.assertEqual(await (await self.client.get(url)).read(), original)
        await self.previews.idle()
        await self.client.close()
        self.assertEqual((await asyncio.to_thread(_select, self.data, "legacy"))["active"], "legacy")
        self.assertEqual((await asyncio.to_thread(_select, self.data))["active"], "current")
        await self.open_app()
        after = await self.history.get_image(row["id"])
        self.assertEqual(after["artwork_ref"], row["artwork_ref"])
        self.assertEqual(after["preview"]["status"], "ready")
        with Image.new("RGB", (1024, 768), "red") as other:
            other.save(path)
        self.assertEqual((await self.client.get(url)).status, 409)
        path.write_bytes(original)
        self.assertEqual(await (await self.client.get(url)).read(), original)

    async def test_old_cached_webp_displays_without_fetching_or_authorizing_the_original(self):
        path = cache_legacy_thumbnail(self.data, self.row, self.webp)
        response = await self.client.get(self.url)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "image/webp")
        self.assertEqual(await response.read(), self.webp)
        self.assertEqual(path.read_bytes(), self.webp)
        for suffix in ("", "/thumbnail"):
            denied = await self.client.get(self.url.replace("/legacy-preview", suffix))
            self.assertEqual(denied.status, 409)
            self.assertEqual((await denied.json())["code"], "original_unverified")
        after = await self.history.get_image(self.row["id"])
        for key in ("artwork_ref", "original", "preview"):
            self.assertEqual(after[key], self.row[key])
        self.comfy.image_bytes.assert_not_awaited()

    async def test_only_an_exact_cache_identity_and_current_reference_can_display(self):
        for change in ({"id": 999}, {"batch_id": "other"}, {"prompt_id": "changed"},
                       {"subfolder": "another"}, {"created_at": "later"}):
            cache_legacy_thumbnail(self.data, {**self.row, **change}, self.webp)
        cache_legacy_thumbnail(self.data, self.row, self.webp, "http://127.0.0.1:9000")
        self.assertEqual((await self.client.get(self.url)).status, 404)
        cache_legacy_thumbnail(self.data, self.row, b"broken")
        self.assertEqual((await self.client.get(self.url)).status, 404)
        cache_legacy_thumbnail(self.data, self.row, self.webp)
        base = self.url.split("?")[0]
        ref = self.row["artwork_ref"]
        for url in (base, self.url + "&artwork=" + ref, self.url + "&path=other.png",
                    self.url.replace(ref[:32], "0" * 32), self.url.replace(ref[-64:], "f" * 64)):
            self.assertEqual((await self.client.get(url)).status, 409)
        self.assertEqual((await self.client.get(self.url)).status, 200)
        self.comfy.image_bytes.assert_not_awaited()

    async def test_modern_batch_without_receipt_does_not_use_legacy_access(self):
        row, path, url = await self.local_artwork()

        def mark_modern():
            with self.history.connection as db:
                db.execute("UPDATE batches SET request_key=? WHERE id=?", ("a" * 32, row["batch_id"]))

        await self.history._call(mark_modern)
        self.assertNotIn("legacy_access", await self.history.get_image(row["id"]))
        self.assertEqual((await self.client.get(url)).status, 409)
        self.assertEqual((await self.client.get(url.replace("?", "/legacy-preview?"))).status, 404)
        self.assertTrue(path.is_file())

    async def test_current_capture_failures_cannot_fall_back_to_a_matching_old_cache(self):
        row = await self.history.add_image(
            batch_id="legacy", sequence=2, prompt_id="failed", image={"filename": "failed.png"},
            positive_prompt="", negative_prompt="", sample_seed=5, prompt_seed=6, settings={},
            original={"status": "unverified", "environment_id": "local", "code": "read_failed"},
        )
        cache_legacy_thumbnail(self.data, row, self.webp)
        response = await self.client.get(f"/api/images/{row['id']}/legacy-preview?artwork={row['artwork_ref']}")
        self.assertEqual(response.status, 404)
        self.assertEqual((await response.json())["code"], "preview_unavailable")
        self.comfy.image_bytes.assert_not_awaited()

    async def test_matching_local_output_produces_a_bounded_thumbnail_and_retained_preview(self):
        await self.check_local_output("124505-s71", {"execution_id": "a" * 32, "execution_nonce": 102074})

    async def test_earlier_pipeline_with_no_execution_id_can_match_saved_text_and_seeds(self):
        await self.check_local_output("image", {})

    async def test_old_random_encoder_supplies_final_text_for_preview_and_full_image(self):
        await self.check_local_output("image", {}, prompt_plus=True)

    async def test_legacy_single_uses_saved_active_pipeline_and_final_trigger_text(self):
        await self.check_local_output("image", {}, single=True)

    async def check_local_output(self, name, context, *, single=False, prompt_plus=False):
        batch = "9f8123456789"
        folder = "AnimaSingle" if single else "AnimaRandom"
        prefix = f"{folder}/2026-12-19/{batch}/{name}"
        graph = {"12": {"class_type": "SaveImage", "inputs": {"filename_prefix": prefix}}}
        seeds = dict(sample_seed=71, prompt_seed=180, sequence=1)
        settings = {"workbench": "random"}
        metadata = dict(**seeds, settings=settings, resolved_prompt_full="navy blue")
        positive = metadata["resolved_prompt_full"]
        if prompt_plus:
            settings.clear()  # The early random workbench predates workbench and pipeline IDs.
            positive = "navy blue, "
            graph["42"] = {"class_type": "AnimaPromptPlusClipEncode", "inputs": {"text": positive}}
        if single:
            settings.update(workbench="single", base_mode="dual_sampler",
                            single={"normal_pipeline": "primary", "dual": {"second_pipeline": "secondary"}})
            positive += ", marker"
            metadata["single_runtime"] = {"positive": "navy blue", "effective_positive": {"secondary": positive}}
            graph["single:secondary:positive"] = {"class_type": "CLIPTextEncode", "inputs": {"text": positive}}
        if context:
            metadata["execution_context"] = context
            settings["pipeline_version"] = 3
        await self.history.create_batch(batch, 1, {})
        row = await self.history.add_image(
            batch_id=batch, prompt_id="local", positive_prompt=positive, negative_prompt="", settings=settings,
            single_runtime=metadata.get("single_runtime"),
            image={"subfolder": prefix.rsplit("/", 1)[0], "filename": name + "_00001_.png"},
            execution_context=context, **seeds,
        )
        url = f"/api/images/{row['id']}/legacy-preview?artwork={row['artwork_ref']}"
        install = self.data.parent.resolve() / "test-install"
        path = install / "output" / row["subfolder"] / row["filename"]
        path.parent.mkdir(parents=True)
        for name in ("main.py", "folder_paths.py"):
            (install / name).touch()
        png = PngImagePlugin.PngInfo()
        png.add_text("anima_random_webui", json.dumps(metadata))
        png.add_text("prompt", json.dumps(graph))
        if prompt_plus:
            png.add_text("anima_prompt", json.dumps({"42": {"positive": positive}}))
        with Image.new("RGB", (1024, 768), "navy") as picture:
            picture.save(path, "PNG", pnginfo=png)
        original = path.read_bytes()
        argv = [str(install / "main.py"), "--port", "8188"]
        listener = Listener(7, 8, "python", ("python", *argv))
        self.comfy.local_only_reason = None
        self.comfy.environment = GenerationEnvironment(self.comfy.base_url)
        with patch("anima_webui.generation_environment._listener", return_value=listener):
            self.comfy.environment_id = self.comfy.environment.confirm({"system": {"os": sys.platform, "argv": argv}})
            first, second = await asyncio.gather(self.client.get(url), self.client.get(url))
            full = await self.client.get(url.replace("/legacy-preview", ""))
        self.assertEqual((first.status, second.status), (200, 200))
        self.assertEqual(full.status, 200)
        self.assertEqual(await full.read(), original)
        body = await first.read()
        self.assertEqual(await second.read(), body)
        with Image.open(io.BytesIO(body)) as image:
            self.assertEqual((image.format, image.size), ("WEBP", (512, 384)))
            self.assertNotIn("anima_random_webui", image.info)
        self.assertEqual(path.read_bytes(), original)
        await self.previews.idle()
        self.comfy.environment = None
        self.assertEqual(await (await self.client.get(url)).read(), body)
        self.assertEqual(len(list((self.data / "history-thumbnails").glob("*.webp"))), 1)
        self.assertEqual((await self.client.get(url.replace("/legacy-preview", ""))).status, 409)
        await self.previews.idle()
        self.assertEqual((await self.history.get_image(row["id"]))["preview"]["status"], "ready")
        self.comfy.image_bytes.assert_not_awaited()
