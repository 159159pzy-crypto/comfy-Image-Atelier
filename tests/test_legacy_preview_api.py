"""Exercise the display-only compatibility route against an upgraded SQLite library."""
import asyncio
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
from anima_webui.server import HISTORY_KEY, create_app
from tests.legacy_preview_fixtures import cache_legacy_thumbnail
from tests.test_history_migrations import _create_legacy_history
from test_server import APP_DIR, FakeComfy, _write_fake_tools


class LegacyPreviewApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.data = root / "data"
        self.data.mkdir()
        _create_legacy_history(self.data / "history.sqlite3")
        self.comfy = FakeComfy()
        self.comfy.image_bytes = AsyncMock(side_effect=AssertionError("unexpected original read"))
        app = create_app(app_dir=APP_DIR, data_dir=self.data, comfy=self.comfy,
                         anima_tools_dir=_write_fake_tools(root))
        self.client = TestClient(TestServer(app))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()
        self.history = app[HISTORY_KEY]
        response = await self.client.get("/api/history")
        self.row = next(r for r in (await response.json())["items"] if r["batch_id"] == "legacy")
        self.url = f"/api/images/{self.row['id']}/legacy-preview?artwork={self.row['artwork_ref']}"
        with io.BytesIO() as stream, Image.new("RGB", (32, 48), "teal") as image:
            image.save(stream, "WEBP")
            self.webp = stream.getvalue()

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

    async def test_matching_local_output_produces_only_a_bounded_disposable_thumbnail(self):
        await self.check_local_output("124505-s71", {"execution_id": "a" * 32, "execution_nonce": 102074})

    async def test_earlier_pipeline_with_no_execution_id_can_match_saved_text_and_seeds(self):
        await self.check_local_output("image", {})

    async def test_legacy_single_uses_saved_active_pipeline_and_final_trigger_text(self):
        await self.check_local_output("image", {}, single=True)

    async def check_local_output(self, name, context, *, single=False):
        batch = "9f8123456789"
        folder = "AnimaSingle" if single else "AnimaRandom"
        prefix = f"{folder}/2026-12-19/{batch}/{name}"
        graph = {"12": {"class_type": "SaveImage", "inputs": {"filename_prefix": prefix}}}
        seeds = dict(sample_seed=71, prompt_seed=180, sequence=1)
        settings = {"workbench": "random"}
        metadata = dict(**seeds, settings=settings, resolved_prompt_full="navy blue")
        positive = metadata["resolved_prompt_full"]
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
        self.assertEqual((first.status, second.status), (200, 200))
        body = await first.read()
        self.assertEqual(await second.read(), body)
        with Image.open(io.BytesIO(body)) as image:
            self.assertEqual((image.format, image.size), ("WEBP", (512, 384)))
            self.assertNotIn("anima_random_webui", image.info)
        self.assertEqual(path.read_bytes(), original)
        self.comfy.environment = None
        self.assertEqual(await (await self.client.get(url)).read(), body)
        self.assertEqual(len(list((self.data / "history-thumbnails").glob("*.webp"))), 1)
        self.assertEqual((await self.client.get(url.replace("/legacy-preview", ""))).status, 409)
        self.assertEqual((await self.history.get_image(row["id"]))["preview"]["status"], "missing")
        self.comfy.image_bytes.assert_not_awaited()
