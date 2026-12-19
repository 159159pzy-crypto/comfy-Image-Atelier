import asyncio
import base64
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, PngImagePlugin

from anima_webui.prompt_assistant import pool_output_template
from anima_webui.prompt_processing import OUTPUT_NODE
from anima_webui.workflow import WorkflowError
from anima_webui.server import HISTORY_KEY, MANAGER_KEY, create_app
from history_peer import verified_peer
from test_single_backend import SingleComfy
from ai_fixture import LocalProvider
from test_server import APP_DIR, _write_fake_tools


def source_image(parameters=None):
    output = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    if parameters is not None:
        info.add_text("parameters", parameters)
    Image.new("RGB", (32, 24), "green").save(output, format="PNG", pnginfo=info)
    return output.getvalue()


class VisionComfy(SingleComfy):
    async def _json(self, method, path, **kwargs):
        if path == "/object_info/WDTimmTagger":
            return {}
        if path == "/object_info/PreviewAny":
            return {"PreviewAny": {}}
        raise AssertionError(path)


class ReverseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.comfy = VisionComfy()
        self.provider = LocalProvider(root / "data")
        await self.provider.start()
        self.app = create_app(app_dir=APP_DIR, data_dir=root / "data", comfy=self.comfy,
                              anima_tools_dir=_write_fake_tools(root))
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.manager = self.app[MANAGER_KEY]

    async def asyncTearDown(self):
        if self.comfy.block:
            self.comfy.block.set()
        if self.provider.block:
            self.provider.block.set()
        await self.client.close()
        await self.provider.close()
        self.temp.cleanup()

    async def upload(self, parameters=None):
        form = FormData()
        form.add_field("image", source_image(parameters), filename="original.png", content_type="image/png")
        response = await self.client.post("/api/prompt-images", data=form)
        self.assertEqual(response.status, 201, await response.text())
        return await response.json()

    def request(self, asset_id, **overrides):
        return {"kind": "reverse", "method": "vision", "model_profile": "anima", "image_id": asset_id,
                "service_id": "service_1", "model_name": "vision/model", "template_id": "vision_custom", **overrides}

    async def create(self, asset, **overrides):
        response = await self.client.post("/api/prompt-jobs", json=self.request(asset["id"], **overrides))
        self.assertEqual(response.status, 201, await response.text())
        return await response.json()

    async def submitted(self):
        for _ in range(200):
            if self.comfy.submissions:
                return
            await asyncio.sleep(.001)
        self.fail("tagger job not submitted")

    async def test_metadata_works_offline_without_options_queue_or_ai(self):
        asset = await self.upload("a green garden\nNegative prompt: blurry\nSteps: 20, Sampler: Euler, CFG scale: 0, Seed: 18446744073709551615, Size: 32x24")
        self.provider.path.unlink()
        with patch.object(self.comfy, "_json", side_effect=AssertionError("metadata must stay local")):
            response = await self.client.post("/api/prompt-jobs", json={
                "kind": "reverse", "model_profile": "krea2", "image_id": asset["id"],
            })
            self.assertEqual(response.status, 201, await response.text())
            job = await response.json()
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["result"]["source"], "metadata")
        self.assertEqual(job["result"]["text"], "a green garden")
        self.assertEqual(job["result"]["negative"], "blurry")
        self.assertIn("18446744073709551615", json.dumps(job["result"]["parameters"]))
        self.assertFalse(self.manager.active())
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual(self.comfy.uploads, [])
        restored = await (await self.client.get(f"/api/prompt-jobs/{job['id']}")).json()
        self.assertEqual(restored["result"], job["result"])
        saved = await (await self.client.get(f"/api/prompt-images/{asset['id']}")).json()
        self.assertEqual(saved["metadata"], asset["metadata"])
        preview = await self.client.get(asset["image_url"])
        self.assertEqual(preview.status, 200)
        with Image.open(io.BytesIO(await preview.read())) as image:
            self.assertNotIn("parameters", image.info)

    async def test_visual_options_are_independent_allowlisted_and_have_defaults(self):
        options = await (await self.client.get("/api/prompt-assistant/options?kind=reverse")).json()
        self.assertTrue(options["available"])
        self.assertTrue(options["methods"]["metadata"]["available"])
        self.assertTrue(options["methods"]["vision"]["available"])
        self.assertFalse(options["methods"]["tagger"]["available"])
        self.assertEqual(options["services"][0]["models"], [{"name": "vision/model", "is_default": False}])
        self.assertEqual(set(options["defaults"]), {"anima", "krea2", "moss_image"})
        self.assertIn("vision_custom", [item["id"] for item in options["templates"]])
        for forbidden in ("secret", "api_key", "base_url", "Describe the picture", "expand_custom"):
            self.assertNotIn(forbidden, json.dumps(options))
        rewrite = await (await self.client.get("/api/prompt-assistant/options")).json()
        self.assertTrue(rewrite["available"])
        self.assertEqual((await self.client.get("/api/prompt-assistant/options?kind=other")).status, 400)

    async def test_moss_layout_job_sees_the_adapted_input_and_returns_editable_boxes(self):
        form = FormData()
        form.add_field("image", source_image(), filename="reference.png", content_type="image/png")
        image = await (await self.client.post("/api/input-images", data=form)).json()
        item = {"label": "text", "text": "开门\n见山", "caption": "Blue ink", "bbox": [0, .25, 1, .5]}
        ai_response = {"caption": "A greeting card", "items": [
            {**item, "bbox": [0, .5, 1, .25]}, {"label": "object", "bbox": [0, 0, 0, 0]}]}
        job_input = {"kind": "reverse", "method": "vision", "model_profile": "moss_image",
                     "output_format": "moss_layout_v1", "input_image_id": image["id"],
                     "width": 64, "height": 96, "resize_mode": "pad",
                     "service_id": "service_1", "model_name": "vision/model"}
        self.provider.result = json.dumps(ai_response, ensure_ascii=False)
        response = await self.client.post("/api/prompt-jobs", json=job_input)
        self.assertEqual(response.status, 201, await response.text())
        job = await response.json()
        await self.manager.ai_queue.wait()
        saved = await self.manager.prompt_jobs.get(job["id"])
        self.assertEqual(saved["status"], "completed", saved["error"])
        self.assertEqual(saved["result"]["layout"], {"items": [item]})
        self.assertEqual(saved["result"]["caption"], ai_response["caption"])
        self.assertEqual(saved["result"]["warnings"], ["原始第 1 个框的坐标顺序已校正。", "原始第 2 个框的宽或高为零，已跳过。"])
        preview = await self.client.get(f"/api/input-images/{image['id']}/prepared?width=64&height=96&resize_mode=pad")
        prepared = await preview.read()
        self.assertEqual(Image.open(io.BytesIO(prepared)).size, (64, 96))
        self.assertEqual(prepared, self.uploaded_image())
        self.assertEqual(self.comfy.uploads, [])

    def uploaded_image(self):
        user = self.provider.requests[-1][1]["messages"][1]
        return base64.b64decode(user["content"][1]["image_url"]["url"].split(",", 1)[1])

    async def test_visual_only_options_never_touch_comfy(self):
        with patch.object(self.comfy, "_json", side_effect=AssertionError("ComfyUI unavailable")):
            options = await (await self.client.get("/api/prompt-assistant/options?kind=reverse&include_tagger=0")).json()
        self.assertTrue(options["available"])
        self.assertNotIn("tagger", options["methods"])
        self.install_fake_tagger()
        tagger = await (await self.client.get("/api/prompt-tagger/options")).json()
        self.assertTrue(tagger["available"])

    async def test_ollama_receives_only_clean_pixels_and_native_seed(self):
        asset = await self.upload("private original prompt\\nSteps: 3, Seed: 0")
        self.provider.service["type"] = "ollama"
        self.provider.save()
        job = await self.create(asset, seed="77")
        await self.manager.ai_queue.wait()
        self.assertEqual((await self.manager.prompt_jobs.get(job["id"]))["status"], "completed")
        path, payload, auth = self.provider.requests[0]
        self.assertEqual(path, "/api/chat")
        self.assertEqual(payload["options"]["seed"], 77)
        self.assertEqual(payload["keep_alive"], 0)
        self.assertNotIn("private original prompt", json.dumps(payload))
        clean = base64.b64decode(payload["messages"][1]["images"][0])
        with Image.open(io.BytesIO(clean)) as decoded:
            self.assertEqual(decoded.info, {})
            self.assertEqual(decoded.size, (32, 24))
        self.assertEqual(self.comfy.uploads, [])

    async def test_both_ollama_jobs_can_finish_during_a_multi_image_batch(self):
        self.provider.service["type"] = "ollama"
        self.provider.save()
        self.provider.block = asyncio.Event()
        self.comfy.block = asyncio.Event()
        asset = await self.upload()
        verified_peer(self.comfy)
        batch = await self.manager.start({"workbench": "random", "count": 2})
        self.assertEqual(batch["total"], 2)
        await self.submitted()
        vision = await self.create(asset)
        rewrite = await self.manager.start_rewrite({
            "kind": "rewrite", "source_text": "garden", "service_id": "service_1",
            "model_name": "test/model", "template_id": "expand_custom",
        })
        await self.provider.submitted(2)
        self.assertCountEqual([p["model"] for _, p, _ in self.provider.requests], ["test/model", "vision/model"])
        self.assertTrue(all(path == "/api/chat" for path, _, _ in self.provider.requests))
        self.provider.block.set()
        await self.manager.ai_queue.wait()
        for job in (vision, rewrite):
            self.assertEqual((await self.manager.prompt_jobs.get(job["id"]))["status"], "completed")
        self.assertEqual(self.manager.snapshot()["id"], batch["id"])
        self.assertTrue(self.manager.active())
        self.assertFalse(self.comfy.uploads)
        self.comfy.block.set()
        self.assertEqual((await self.manager.wait())["completed"], 2)
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_no_metadata_submits_only_to_vision_and_no_generated_artwork(self):
        asset = await self.upload()
        job = await self.create(asset)
        await self.manager.ai_queue.wait()
        saved = await self.manager.prompt_jobs.get(job["id"])
        self.assertEqual(saved["status"], "completed", saved["error"])
        self.assertEqual(saved["result"]["source"], "ai")
        self.assertEqual(saved["result"]["parameters"], {})
        self.assertEqual(saved["result"]["negative"], "")
        self.assertEqual(saved["result"]["text"], "expanded final prompt")
        self.assertEqual(saved["result"]["pool_item"]["title"], "林间少女")
        self.assertEqual(saved["result"]["candidates"][0]["pool_item"], saved["result"]["pool_item"])
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual(self.comfy.uploads, [])
        self.assertEqual(len(self.provider.requests), 1)
        payload = self.provider.requests[0][1]
        self.assertEqual(payload["model"], "vision/model")
        self.assertEqual(payload["messages"][0]["content"], pool_output_template("Describe the picture.", "anima"))
        self.assertEqual(self.uploaded_image(), await (await self.client.get(asset["image_url"])).read())
        self.assertEqual((await self.app[HISTORY_KEY].list_images())["total"], 0)

    async def test_queue_preserves_template_and_local_metadata_bypasses_busy_ai(self):
        asset = await self.upload()
        self.provider.block = asyncio.Event()
        await self.create(asset)
        await self.create(asset, model_profile="moss_image")
        await self.provider.submitted(2)
        second = await self.create(asset, model_profile="krea2")
        self.assertEqual(second["status"], "queued")
        self.provider.config["vision_prompts"]["vision_custom"]["content"] = "Changed template"
        self.provider.save()
        local = await self.create(await self.upload("local prompt\\nSteps: 1, Seed: 0"), method="metadata")
        self.assertEqual(local["status"], "completed")
        self.assertIsNone(self.manager.state)
        self.provider.block.set()
        await self.manager.ai_queue.wait()
        self.assertEqual(self.provider.requests[-1][1]["messages"][0]["content"],
                         pool_output_template("Describe the picture.", "krea2"))

    async def test_direct_jobs_protect_local_cache_without_claiming_comfy_files(self):
        asset = await self.upload()
        cache = self.manager.imported_images.prompt_cache
        self.provider.block = asyncio.Event()
        job = await self.create(asset)
        await self.provider.submitted()
        self.assertIn(asset["id"], await self.manager.history._call(cache._references))
        self.assertEqual(await self.manager.history._call(cache._legacy_candidates), [])
        with patch.object(self.comfy, "status", side_effect=AssertionError("no remote copy")):
            await cache.run()
        self.assertEqual((await self.client.get(asset["image_url"])).status, 200)
        await self.manager.cancel_prompt_preview(job["id"])
        self.assertEqual(await self.manager.history._call(cache._legacy_candidates), [])

    async def test_existing_plain_text_result_still_reads_and_bad_json_fails_once(self):
        asset = await self.upload()
        old = await self.manager.prompt_jobs.create(self.request(asset["id"]), "old-vision-job")
        await self.manager.prompt_jobs.update(old["id"], status="completed", result={"text": "saved text"})
        restored = await (await self.client.get(f"/api/prompt-jobs/{old['id']}")).json()
        self.assertEqual(restored["result"], {"text": "saved text"})
        self.provider.result = "plain output without the required format"
        job = await self.create(asset)
        await self.manager.ai_queue.wait()
        failed = await self.manager.prompt_jobs.get(job["id"])
        self.assertEqual(failed["status"], "error")
        self.assertIn("随机池格式无效", failed["error"])
        self.assertEqual(len(self.provider.requests), 1)

    async def test_missing_configuration_preserves_image_and_builtin_template_works(self):
        asset = await self.upload()
        self.provider.path.unlink()
        response = await self.client.post("/api/prompt-jobs", json=self.request(asset["id"]))
        self.assertEqual(response.status, 400)
        self.assertEqual((await self.client.get(asset["image_url"])).status, 200)
        self.assertEqual(self.provider.requests, [])
        self.provider.config["vision_prompts"].clear()
        self.provider.save()
        job = await self.create(asset, template_id="builtin:reverse:anima")
        await self.manager.ai_queue.wait()
        self.assertEqual((await self.manager.prompt_jobs.get(job["id"]))["status"], "completed")

    async def test_cancel_and_timeout_only_target_owned_visual_job(self):
        asset = await self.upload()
        self.provider.block = asyncio.Event()
        first = await self.create(asset)
        second = await self.create(asset, model_profile="krea2")
        await self.provider.submitted(2)
        await self.client.post(f"/api/prompt-jobs/{first['id']}/cancel")
        self.provider.block.set()
        await self.manager.ai_queue.wait()
        self.assertEqual((await self.manager.prompt_jobs.get(first["id"]))["status"], "cancelled")
        self.assertEqual((await self.manager.prompt_jobs.get(second["id"]))["status"], "completed")
        repeated = await (await self.client.post(f"/api/prompt-jobs/{first['id']}/cancel")).json()
        self.assertEqual(repeated["status"], "cancelled")
        self.assertNotIn("ComfyUI", repeated["error"])
        self.provider.block = asyncio.Event()
        with patch("anima_webui.runner.PROMPT_JOB_TIMEOUT", .2):
            third = await self.create(asset)
            await self.manager.ai_queue.wait()
        self.assertEqual((await self.manager.prompt_jobs.get(third["id"]))["status"], "error")
        self.assertEqual(self.comfy.cancelled, [])

    async def test_cancel_during_image_read_does_not_send_picture(self):
        asset = await self.upload()
        reading = asyncio.Event()

        async def delayed_read(*args):
            reading.set()
            await asyncio.Event().wait()

        with patch.object(self.manager.imported_images, "read_bytes", side_effect=delayed_read):
            job = await self.create(asset)
            await asyncio.wait_for(reading.wait(), 3)
            response = await self.client.post(f"/api/prompt-jobs/{job['id']}/cancel")
            self.assertEqual(response.status, 200)
        self.assertEqual((await self.manager.prompt_jobs.get(job["id"]))["status"], "cancelled")
        self.assertEqual(self.provider.requests, [])
        self.assertEqual(self.comfy.submissions, [])

    async def test_invalid_inputs_never_reach_ai(self):
        asset = await self.upload()
        for overrides in ({"image_id": "../../x"}, {"image_id": "0" * 64}, {"model_profile": "other"},
                          {"service_id": "missing"}, {"template_id": "missing"}, {"source_text": "wrong type"}):
            response = await self.client.post("/api/prompt-jobs", json=self.request(asset["id"], **overrides))
            self.assertIn(response.status, {400, 404}, await response.text())
        self.assertEqual(self.comfy.submissions, [])
        bad = FormData()
        bad.add_field("image", b"broken", filename="bad.png", content_type="image/png")
        self.assertEqual((await self.client.post("/api/prompt-images", data=bad)).status, 400)

    async def test_upload_and_default_method_only_read_metadata_even_without_configuration(self):
        self.provider.path.unlink()
        with patch.object(self.comfy, "_json", side_effect=AssertionError("initial inspection must stay local")):
            for parameters in (None, "Steps: 10, Seed: 42", "\nNegative prompt: blur\nSteps: 20"):
                asset = await self.upload(parameters)
                response = await self.client.post("/api/prompt-jobs", json={"kind": "reverse", "image_id": asset["id"]})
                self.assertEqual(response.status, 201)
                job = await response.json()
                self.assertEqual(job["status"], "completed")
                self.assertEqual(job["result"]["outcome"], "no_metadata")
                self.assertEqual(job["result"]["source"], "none")
                self.assertEqual(job["settings"]["method"], "metadata")
                for _ in range(2):
                    self.assertEqual((await self.client.get(f"/api/prompt-jobs/{job['id']}")).status, 200)
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual(self.comfy.uploads, [])
        self.assertFalse(self.manager.active())

    async def test_explicit_metadata_ignores_unrelated_engine_settings(self):
        asset = await self.upload("original flower\nSteps: 4, Seed: 0")
        with patch.object(self.comfy, "_json", side_effect=AssertionError("metadata must stay local")):
            job = await self.create(asset, method="metadata", seed="not a valid seed", tagger={"model": "missing"})
        self.assertEqual(job["result"]["source"], "metadata")
        self.assertEqual(job["result"]["method"], "metadata")
        self.assertEqual(job["result"]["outcome"], "found")
        self.assertEqual(self.comfy.submissions, [])

    async def test_metadata_image_runs_each_selected_model_and_keeps_original_metadata(self):
        asset = await self.upload("original flower\nNegative prompt: blurry\nSteps: 4, Seed: 0")
        local_config = self.install_fake_tagger()
        original = await self.create(asset, method="metadata")
        for profile in ("anima", "krea2"):
            for method, source in (("vision", "ai"), ("tagger", "tagger")):
                with self.subTest(profile=profile, method=method):
                    before = len(self.comfy.submissions)
                    config = local_config if method == "tagger" else {"seed": "77"}
                    job = await self.create(asset, model_profile=profile, **config)
                    await self.manager.ai_queue.wait()
                    await self.manager.wait()
                    saved = await self.manager.prompt_jobs.get(job["id"])
                    self.assertEqual(saved["status"], "completed", saved["error"])
                    self.assertEqual(saved["settings"]["method"], method)
                    self.assertEqual(saved["result"]["source"], source)
                    self.assertEqual(saved["result"]["method"], method)
                    self.assertNotEqual(saved["result"]["text"], "original flower")
                    self.assertEqual(saved["result"]["negative"], "")
                    self.assertEqual(saved["result"]["parameters"], {})
                    if method == "vision":
                        self.assertEqual(len(self.comfy.submissions), before)
                        self.assertNotIn(b"original flower", self.uploaded_image())
                        self.assertEqual(saved["result"]["recognition"]["seed"], "77")
                    else:
                        self.assertEqual(len(self.comfy.submissions), before + 1)
                        graph = self.comfy.submissions[-1]["prompt"]
                        self.assertEqual({item["class_type"] for item in graph.values()}, {"LoadImage", "WDTimmTagger", "PreviewAny"})
                        self.assertEqual(saved["result"]["recognition"], {"method": "tagger", **local_config["tagger"]})
        with patch.object(self.comfy, "_json", side_effect=AssertionError("metadata must stay local")):
            extracted = await self.create(asset, method="metadata")
        self.assertEqual(extracted["result"], original["result"])
        restored = await (await self.client.get(f"/api/prompt-images/{asset['id']}")).json()
        self.assertEqual(restored["metadata"], asset["metadata"])
        self.assertEqual((await self.app[HISTORY_KEY].list_images())["total"], 0)

    async def test_metadata_image_does_not_bypass_selected_model_validation(self):
        asset = await self.upload("original flower\nSteps: 4, Seed: 0")
        for overrides in ({"seed": "invalid"}, {"service_id": "missing"}, {"model_name": "missing"},
                          {"template_id": "missing"}, {"method": "tagger", "tagger": {"general_threshold": 2}}):
            with self.subTest(overrides=overrides):
                response = await self.client.post("/api/prompt-jobs", json=self.request(asset["id"], **overrides))
                self.assertEqual(response.status, 400, await response.text())
        self.provider.path.unlink()
        response = await self.client.post("/api/prompt-jobs", json=self.request(asset["id"]))
        self.assertEqual(response.status, 400, await response.text())
        with patch.object(self.manager.prompt_tagger, "_nodes", return_value=["available-local"]):
            response = await self.client.post("/api/prompt-jobs", json=self.request(
                asset["id"], method="tagger", tagger={"model": "missing"}))
        self.assertEqual(response.status, 400, await response.text())
        self.assertIn("所选本地打标模型已不可用", (await response.json())["error"])
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual(self.comfy.uploads, [])
        self.assertEqual((await self.client.get(asset["image_url"])).status, 200)

    async def test_fixed_and_random_visual_seeds_are_frozen_strings(self):
        asset = await self.upload()
        for seed in ("0", "18446744073709551615", "random"):
            with patch("anima_webui.prompt_assistant.secrets.randbits", return_value=123456789) as bits:
                job = await self.create(asset, seed=seed)
            if seed == "random":
                bits.assert_called_once_with(31)
            expected = "123456789" if seed == "random" else seed
            self.assertEqual(job["settings"]["seed"], expected)
            await self.manager.ai_queue.wait()
            saved = await self.manager.prompt_jobs.get(job["id"])
            self.assertEqual(saved["status"], "completed")
            self.assertEqual(saved["result"]["recognition"]["seed"], expected)
            self.assertEqual(saved["result"]["parameters"], {})
            self.assertEqual(self.provider.requests[-1][1]["seed"], int(expected))
        for seed in (0, -1, True, None, "-1", "1.5", "18446744073709551616", [], {}):
            response = await self.client.post("/api/prompt-jobs", json=self.request(asset["id"], seed=seed))
            self.assertEqual(response.status, 400, await response.text())

    async def test_each_profile_allows_one_active_recognition_but_metadata_is_immediate(self):
        asset = await self.upload()
        self.provider.block = asyncio.Event()
        await self.create(asset)
        await self.provider.submitted()
        metadata_asset = await self.upload("original flower\nSteps: 4, Seed: 0")
        for image in (asset, metadata_asset):
            for method in ("vision", "tagger"):
                response = await self.client.post("/api/prompt-jobs", json=self.request(image["id"], method=method))
                self.assertEqual(response.status, 409)
        inspected = await self.create(asset, method="metadata")
        self.assertEqual(inspected["status"], "completed")
        self.assertEqual(inspected["result"]["outcome"], "no_metadata")
        extracted = await self.create(metadata_asset, method="metadata")
        self.assertEqual(extracted["status"], "completed")
        self.assertEqual(extracted["result"]["outcome"], "found")
        other = await self.create(asset, model_profile="krea2")
        self.assertEqual(other["status"], "queued")
        self.provider.block.set()
        await self.manager.ai_queue.wait()

    def install_fake_tagger(self):
        class LocalTagger:
            ready = True

            async def prepare(inner, payload):
                return {"kind": "reverse", "method": "tagger", "workbench": "single",
                        "image_id": payload["image_id"], "model_profile": payload.get("model_profile", "anima"),
                        "tagger": copy.deepcopy(payload["tagger"])}

            async def transport(inner, snapshot):
                if not inner.ready:
                    raise WorkflowError("本地模型文件不完整，请在启动器中修复")
                return copy.deepcopy(snapshot)

            async def options(inner):
                return {"available": True, "reason": "", "models": [{"name": "local", "state": "ready", "reason": ""}], "defaults": {}}

        self.manager.prompt_tagger = LocalTagger()
        return {"method": "tagger", "tagger": {"model": "local", "general_threshold": .35,
                                               "character_threshold": .75, "exclude_tags": "watermark, text"}}

    async def test_local_graph_is_independent_of_visual_service_and_exposes_only_recognition_settings(self):
        asset = await self.upload()
        config = self.install_fake_tagger()
        self.provider.path.unlink()
        options = await (await self.client.get("/api/prompt-assistant/options?kind=reverse")).json()
        self.assertFalse(options["methods"]["vision"]["available"])
        self.assertTrue(options["methods"]["tagger"]["available"])
        with patch.object(self.comfy, "_json", side_effect=AssertionError("local execution must not need a provider")):
            job = await self.create(asset, **config)
            await self.manager.wait()
        saved = await self.manager.prompt_jobs.get(job["id"])
        self.assertEqual(saved["status"], "completed", saved["error"])
        result = saved["result"]
        self.assertEqual(result["source"], "tagger")
        self.assertEqual(result["recognition"], {"method": "tagger", **config["tagger"]})
        self.assertEqual(result["parameters"], {})
        self.assertEqual(result["negative"], "")
        graph = self.comfy.submissions[0]["prompt"]
        self.assertEqual({node["class_type"] for node in graph.values()}, {"LoadImage", "WDTimmTagger", "PreviewAny"})
        self.assertEqual(graph[OUTPUT_NODE]["inputs"]["source"], ["studio_prompt_tagger", 0])
        settings = graph["studio_prompt_tagger"]["inputs"]
        self.assertEqual(settings["model_name"], "local")
        self.assertEqual(settings["batch_size"], 1)
        self.assertEqual(settings["dtype"], "auto")
        self.assertFalse(settings["add_rating"])
        self.assertEqual(settings["exclude_tags"], "watermark, text")
        self.assertEqual((await self.app[HISTORY_KEY].list_images())["total"], 0)

    async def test_queued_local_model_is_revalidated_and_frozen(self):
        asset = await self.upload()
        config = self.install_fake_tagger()
        self.comfy.block = asyncio.Event()
        await self.create(asset, **config)
        await self.submitted()
        queued = await self.create(asset, model_profile="krea2", **config)
        config["tagger"]["exclude_tags"] = "changed"
        self.assertEqual(queued["settings"]["tagger"]["exclude_tags"], "watermark, text")
        self.manager.prompt_tagger.ready = False
        self.comfy.block.set()
        await self.manager.wait()
        saved = await self.manager.prompt_jobs.get(queued["id"])
        self.assertEqual(saved["status"], "error")
        self.assertIn("不完整", saved["error"])
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(len(self.comfy.uploads), 1)

    async def test_dispatching_tagger_still_reserves_its_profile_for_vision(self):
        asset = await self.upload()
        config = self.install_fake_tagger()
        self.comfy.block = asyncio.Event()
        await self.create(asset, **config)
        await self.submitted()
        queued = await self.create(asset, model_profile="krea2", **config)
        entered, release = asyncio.Event(), asyncio.Event()
        get = self.manager.prompt_jobs.get

        async def delayed(job_id):
            if job_id == queued["id"]:
                entered.set()
                await release.wait()
            return await get(job_id)

        with patch.object(self.manager.prompt_jobs, "get", delayed):
            self.comfy.block.set()
            try:
                await asyncio.wait_for(entered.wait(), 4)
                request = self.request(asset["id"], model_profile="krea2")
                response = await self.client.post("/api/prompt-jobs", json=request)
                self.assertEqual(response.status, 409)
                self.assertFalse(self.provider.requests)
            finally:
                release.set()
            await self.manager.wait()
        self.assertEqual((await get(queued["id"]))["status"], "completed")

    async def test_local_cancel_timeout_empty_and_multiple_output(self):
        asset = await self.upload()
        config = self.install_fake_tagger()
        self.comfy.block = asyncio.Event()
        job = await self.create(asset, **config)
        await self.submitted()
        await self.client.post(f"/api/prompt-jobs/{job['id']}/cancel")
        self.comfy.block.set()
        await self.manager.wait()
        self.assertEqual((await self.manager.prompt_jobs.get(job["id"]))["status"], "cancelled")
        self.comfy.block = asyncio.Event()
        with patch("anima_webui.runner.PROMPT_JOB_TIMEOUT", .1):
            job = await self.create(asset, **config)
            await self.manager.wait()
        self.assertEqual((await self.manager.prompt_jobs.get(job["id"]))["status"], "error")
        self.comfy.block.set()
        for output in ([], [""], ["one", "two"]):
            entry = {"outputs": {OUTPUT_NODE: {"text": output}}, "status": {"status_str": "success", "completed": True}}
            with patch.object(self.comfy, "wait_for_history", return_value=entry):
                job = await self.create(asset, **config)
                await self.manager.wait()
            self.assertEqual((await self.manager.prompt_jobs.get(job["id"]))["status"], "error")
