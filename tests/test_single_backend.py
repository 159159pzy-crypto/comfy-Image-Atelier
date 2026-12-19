import asyncio
import copy
import io
import tempfile
import unittest
import struct
import zlib
from collections import Counter
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import FormData, web
from aiohttp.test_utils import TestServer
from generation_client import ConfirmingClient, approved_fixture_models
from PIL import Image

from history_peer import verified_peer
from anima_webui.comfy import ComfyAborted, ComfyClient, ComfyError
from anima_webui.history import HistoryStore
from anima_webui.input_images import InputImageStore, MAX_IMAGE_BYTES
from anima_webui.prompt_jobs import PromptJobStore
from anima_webui.prompt_processing import OUTPUT_NODE, extract_prompt_result, prompt_fingerprint
from anima_webui.server import HISTORY_KEY, MANAGER_KEY, create_app
from anima_webui.workflow import WorkflowError, validate_settings
from test_server import APP_DIR, FakeComfy, _write_fake_tools


def png(width=120, height=80):
    stream = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(stream, format="PNG")
    return stream.getvalue()


class SingleComfy(FakeComfy):
    def __init__(self):
        super().__init__()
        self.uploads = []
        self.cancelled = []
        self.block = None
        self.prompt_failure = False
        self.save_counts = Counter()

    async def resource_inventory(self):
        inventory = await super().resource_inventory()
        # These fixtures also replay historical face pipelines. Their installed
        # plugin capabilities must not disappear when fresh defaults change.
        inventory["samplers"].append("res_2m_ode")
        inventory["schedulers"].append("beta57")
        return inventory

    async def object_info(self):
        return {"PreviewAny": {}}

    async def lora_filenames(self):
        return [item["filename"] for item in self.preview_items]

    async def submit(self, payload):
        self.submissions.append(copy.deepcopy(payload))
        return str(len(self.submissions))

    async def wait_for_history(self, prompt_id, should_abort=None, missing_timeout=30):
        payload = self.submissions[int(prompt_id) - 1]
        if self.block:
            while not self.block.is_set():
                if should_abort and should_abort():
                    raise ComfyAborted("cancelled")
                await asyncio.sleep(0.001)
        if should_abort and should_abort():
            raise ComfyAborted("cancelled")
        if OUTPUT_NODE in payload["prompt"]:
            return {"outputs": {OUTPUT_NODE: {"text": ["expanded final prompt"]}},
                    "status": {"status_str": "error" if self.prompt_failure else "success", "completed": not self.prompt_failure}}
        [(node_id, save)] = [
            (key, node) for key, node in payload["prompt"].items() if node["class_type"] == "SaveImage"
        ]
        prefix = save["inputs"]["filename_prefix"]
        folder, name = prefix.rsplit("/", 1)
        self.save_counts[prefix] += 1
        history = await super().wait_for_history(prompt_id, should_abort, missing_timeout)
        history["outputs"] = {node_id: {"images": [{
            "filename": f"{name}_{self.save_counts[prefix]:05d}_.png", "subfolder": folder, "type": "output",
        }]}}
        return history

    async def upload_image(self, content, filename):
        self.uploads.append((content, filename))
        return "AnimaStudio/" + filename

    async def cancel_prompt(self, prompt_id):
        self.cancelled.append(prompt_id)

    async def image_bytes(self, image, *, max_bytes=None):
        return png(), "image/png"


class InputImageTests(unittest.TestCase):
    def test_owned_image_metadata_resize_and_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            store = InputImageStore(directory)
            asset = store.add(png(), filename="../../picture.png")
            self.assertEqual(asset["filename"], "picture.png")
            self.assertEqual(store.get(asset["id"])["width"], 120)
            for mode in ("crop", "stretch", "pad"):
                with Image.open(io.BytesIO(store.prepare(asset["id"], 64, 64, mode))) as result:
                    self.assertEqual(result.size, (64, 64))
                    if mode == "pad":
                        self.assertEqual(result.getpixel((0, 0)), (255, 255, 255))
            with self.assertRaises(KeyError):
                store.get("../escape")
            for body in (b"not an image", b"a" * (MAX_IMAGE_BYTES + 1)):
                with self.assertRaises(WorkflowError):
                    store.add(body)

    def test_pixel_limit_and_exif_orientation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = InputImageStore(directory)
            small = png(1, 1)
            ihdr = struct.pack(">II", 10001, 4000) + small[24:29]
            oversized = small[:16] + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr)) + small[33:]
            with self.assertRaisesRegex(WorkflowError, "4000"):
                store.add(oversized)
            stream = io.BytesIO()
            exif = Image.Exif()
            exif[274] = 6
            Image.new("RGB", (120, 80), "red").save(stream, format="JPEG", exif=exif)
            asset = store.add(stream.getvalue())
            self.assertEqual((asset["width"], asset["height"]), (80, 120))

    def test_processing_requires_success_and_exact_text_output(self):
        good = {"outputs": {OUTPUT_NODE: {"text": ["hello"]}}, "status": {"status_str": "success", "completed": True}}
        self.assertEqual(extract_prompt_result(good), "hello")
        for value in ({}, {**good, "status": {"completed": False}}, {**good, "outputs": {OUTPUT_NODE: {"text": [""]}}}):
            with self.assertRaises(WorkflowError):
                extract_prompt_result(value)


class SingleBackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.comfy = SingleComfy()
        self.app = create_app(app_dir=APP_DIR, data_dir=self.root / "data", comfy=self.comfy,
                              anima_tools_dir=_write_fake_tools(self.root))
        self.client = ConfirmingClient(TestServer(self.app))
        await self.client.start_server()
        await approved_fixture_models(self.app)
        self.manager = self.app[MANAGER_KEY]

    async def asyncTearDown(self):
        await self.client.close()
        self.temporary.cleanup()

    def settings(self, processing=False):
        return validate_settings({"workbench": "single", "count": 1, "single": {
            "positive_prompt": "authored prompt", "prompt_processing": {
                "expand": {"enabled": processing, "llm_service": "test/model"},
            },
        }})

    async def preview(self, settings, *, force=False):
        response = await self.client.post("/api/prompt-jobs", json={"settings": settings, "force": force})
        self.assertEqual(response.status, 201, await response.text())
        job = await response.json()
        await self.manager.wait()
        return await self.manager.prompt_jobs.get(job["id"])

    async def test_config_bootstraps_both_model_profiles_without_live_inventory(self):
        payload = await (await self.client.get("/api/config")).json()
        krea = payload["model_profiles"]["krea2"]
        self.assertEqual(krea["clip_name"], "qwen3vl_4b_fp8_scaled.safetensors")
        self.assertEqual(krea["clip_type"], "krea2")
        self.assertIsNone(krea["available"]["clip"])
        self.assertEqual(payload["model_profiles"]["anima"]["clip_type"], "stable_diffusion")

    async def test_legacy_preview_is_readable_but_generation_uses_authored_body(self):
        settings = self.settings(True)
        job = await self.manager.prompt_jobs.create(settings, prompt_fingerprint(settings))
        await self.manager.prompt_jobs.update(job["id"], status="completed", result={"text": "expanded final prompt"})
        job = await (await self.client.get(f"/api/prompt-jobs/{job['id']}")).json()
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["input_fingerprint"], prompt_fingerprint(settings))
        self.assertEqual(job["result"]["text"], "expanded final prompt")
        self.assertEqual((await self.app[HISTORY_KEY].list_images())["total"], 0)
        self.assertEqual(self.app[HISTORY_KEY].connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 0)
        settings["single"]["prompt_job_id"] = job["id"]
        settings["single"]["processed_prompt_override"] = "edited final"
        self.comfy.preview_items = [{"filename": "primary.safetensors", "trigger_words": ["my trigger"]}]
        settings["loras"] = [{"filename": "primary.safetensors", "enabled": True, "strength": 1.0}]
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 1)
        saved = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertEqual(saved["single_runtime"]["positive"], "authored prompt")
        self.assertIn("my trigger", saved["single_runtime"]["effective_positive"]["primary"])
        self.assertEqual(saved["workbench"], "single")
        settings["single"]["positive_prompt"] = "edited final"
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 2)
        saved = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertEqual(saved["single_runtime"]["positive"], "edited final")

    async def test_legacy_ai_is_ignored_in_img2img_and_frozen_replay(self):
        verified_peer(self.comfy)
        form = FormData()
        form.add_field("image", png(), filename="test.png", content_type="image/png")
        response = await self.client.post("/api/input-images", data=form)
        self.assertEqual(response.status, 201, await response.text())
        asset = await response.json()
        self.assertEqual((await self.client.get(asset["image_url"])).status, 200)
        settings = self.settings(True)
        settings["generation_mode"] = "img2img"
        settings["single"]["input_image_id"] = asset["id"]
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed", self.manager.snapshot())
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(len(self.comfy.uploads), 1)
        self.assertNotIn(OUTPUT_NODE, self.comfy.submissions[0]["prompt"])
        saved = (await self.app[HISTORY_KEY].list_images())["items"][0]
        response = await self.client.post(f"/api/history/{saved['id']}/regenerate", json={"mode": "replay"})
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 2)
        self.assertEqual(len(self.comfy.uploads), 2)
        last = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertEqual(last["sample_seed"], saved["sample_seed"])
        self.assertEqual(last["single_runtime"]["effective_positive"], saved["single_runtime"]["effective_positive"])
        for payload, image in zip(self.comfy.submissions, (saved, last)):
            [save] = [node for node in payload["prompt"].values() if node["class_type"] == "SaveImage"]
            prefix = save["inputs"]["filename_prefix"]
            self.assertRegex(prefix, rf"^Comfy Image Atelier/Single/\d{{4}}-\d{{2}}-\d{{2}}/\d{{6}}-s{image['sample_seed']}$")
            folder, name = prefix.rsplit("/", 1)
            self.assertEqual(image["subfolder"], folder)
            self.assertEqual(image["filename"].rsplit("_", 2)[0], name)

    async def test_v2_single_repeated_seed_gets_distinct_save_prefix_in_submission_day(self):
        verified_peer(self.comfy)
        settings = {**self.settings(), "pipeline_version": 2}
        records = []
        with patch("anima_webui.runner.datetime") as clock:
            for action, day, sample_seed in (("generate", 11, 123), ("replay", 11, 123),
                                            ("generate", 11, 654), ("generate", 12, 123)):
                clock.now.return_value = datetime(2026, 12, day, 23, 59, 59)
                if action == "replay":
                    response = await self.client.post(f"/api/history/{records[0]['id']}/regenerate", json={"mode": "replay"})
                else:
                    response = await self.client.post("/api/batches", json={
                        **settings, "seeds": {"sample_seed": sample_seed, "prompt_seed": 1},
                    })
                self.assertEqual(response.status, 201, await response.text())
                batch = await self.manager.wait()
                self.assertEqual(batch["status"], "completed", batch)
                records.append((await self.app[HISTORY_KEY].list_images())["items"][0])
        folder = "Comfy Image Atelier/Single/2026-12-"
        self.assertEqual([row["subfolder"] for row in records], [folder + day for day in ("11", "11", "11", "12")])
        self.assertEqual([row["sample_seed"] for row in records], [123, 123, 654, 123])
        self.assertEqual([records[i]["filename"] for i in (0, 2, 3)], [
            "235959-s123_00001_.png", "235959-s654_00001_.png", "235959-s123_00001_.png",
        ])
        self.assertEqual(records[1]["filename"], "000000-s123_00001_.png")
        self.assertNotEqual(records[1]["batch_id"], records[0]["batch_id"])

    async def test_single_variants_crossing_midnight_use_each_images_date(self):
        verified_peer(self.comfy)
        response = await self.client.post("/api/batches", json=self.settings())
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        original = (await self.app[HISTORY_KEY].list_images())["items"][0]
        with patch("anima_webui.runner.datetime") as clock:
            clock.now.side_effect = [datetime(2026, 12, 11, 23, 59, 59), datetime(2026, 12, 12, 0, 0, 2)]
            response = await self.client.post(f"/api/history/{original['id']}/regenerate", json={
                "mode": "prompt_variant", "count": 2,
            })
            self.assertEqual(response.status, 201, await response.text())
            batch = await self.manager.wait()
        self.assertEqual(batch["status"], "completed", batch)
        records = (await self.app[HISTORY_KEY].list_images())["items"][:2]
        self.assertEqual({row["batch_id"] for row in records}, {batch["id"]})
        self.assertEqual([row["subfolder"] for row in reversed(records)], [
            "Comfy Image Atelier/Single/2026-12-11", "Comfy Image Atelier/Single/2026-12-12",
        ])

    async def test_anima_hybrid_keeps_the_prose_boundary_through_normalization_and_generation(self):
        prose = 'Near the window, Original_Tag is printed on her badge. She holds her head high under warm light.'
        response = await self.client.post("/api/prompt-rules", json={
            "from": "original_tag", "to": "Green_Coat", "scopes": ["positive"],
        })
        self.assertEqual(response.status, 201, await response.text())
        response = await self.client.post("/api/prompts/normalize", json={
            "fields": {"single_positive_prompt": f"BLUE_HAIR\r\n\r\nOriginal_Tag, Blue_Hair, My_Trigger\r\n\r\n{prose}"},
            "managedTriggers": ["My_Trigger"],
        })
        self.assertEqual(response.status, 200, await response.text())
        body = (await response.json())["fields"]["single_positive_prompt"]
        self.assertEqual(body, f"blue hair, green coat, My_Trigger\n\n{prose}")

        self.comfy.preview_items = [{"filename": "primary.safetensors", "trigger_words": ["My_Trigger", "fine texture"]}]
        settings = self.settings()
        settings["loras"] = [{"filename": "primary.safetensors", "enabled": True, "strength": 1.0}]
        settings["single"].update(prefix="cinematic still", positive_prompt=body, suffix="sunbeam")
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        expected = f"cinematic still, blue hair, green coat, My_Trigger, sunbeam, fine texture\n\n{prose}"
        self.assertEqual(self.comfy.submissions[0]["prompt"]["single:primary:positive"]["inputs"]["text"], expected)
        saved = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertEqual(saved["single_runtime"]["effective_positive"]["primary"], expected)

    async def local_tagger(self):
        image_id = (await self.manager.imported_images.add("prompt", png()))["id"]
        settings = {"kind": "reverse", "method": "tagger", "image_id": image_id, "model_profile": "anima",
                    "tagger": {"model": "test", "general_threshold": .35, "character_threshold": .75, "exclude_tags": ""}}
        self.manager.prompt_tagger.prepare = AsyncMock(return_value=settings)
        self.manager.prompt_tagger.transport = AsyncMock(return_value=settings)
        return settings

    async def test_cancel_processing_never_submits_image_and_other_queue_entry_survives(self):
        self.comfy.block = asyncio.Event()
        response = await self.client.post("/api/prompt-jobs", json=await self.local_tagger())
        self.assertEqual(response.status, 201, await response.text())
        for _ in range(100):
            if self.comfy.submissions:
                break
            await asyncio.sleep(0.001)
        current_id = self.manager.snapshot()["id"]
        response = await self.client.post("/api/prompt-jobs", json={"settings": self.settings(False)})
        queued_job = await response.json()
        await self.manager.request_stop(current_id, clear_queue=False)
        self.comfy.block.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertIn("1", self.comfy.cancelled)
        self.assertEqual((await self.manager.prompt_jobs.get(queued_job["id"]))["status"], "completed")
        self.assertEqual((await self.app[HISTORY_KEY].list_images())["total"], 0)

    async def test_history_filters_and_adoption_keeps_source_asset(self):
        response = await self.client.post("/api/batches", json=self.settings())
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        history = await (await self.client.get("/api/history?workbench=single")).json()
        self.assertEqual(history["total"], 1)
        self.assertEqual((await (await self.client.get("/api/history?workbench=random")).json())["total"], 0)
        image_id = history["items"][0]["id"]
        ref = history["items"][0]["artwork_ref"]
        response = await self.client.post("/api/input-images/from-history", json={"image_id": image_id, "artwork": ref})
        self.assertEqual(response.status, 201, await response.text())
        asset = await response.json()
        self.assertEqual((await self.client.delete(f"/api/history/{image_id}?artwork={ref}")).status, 200)
        self.assertEqual((await self.client.get(asset["image_url"])).status, 200)

    async def test_fingerprint_ignores_image_seed_negative_and_triggers(self):
        settings = self.settings(True)
        before = prompt_fingerprint(settings)
        settings["negative_prompt"] = "different"
        settings["lora_managed_triggers"] = ["new trigger"]
        settings["width"] = 1024
        self.assertEqual(prompt_fingerprint(settings), before)
        settings["single"]["prefix"] = "changed"
        self.assertNotEqual(prompt_fingerprint(settings), before)

    async def test_processing_failure_does_not_fall_back_or_generate(self):
        self.comfy.prompt_failure = True
        response = await self.client.post("/api/prompt-jobs", json=await self.local_tagger())
        self.assertEqual(response.status, 201)
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "error")
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual((await self.app[HISTORY_KEY].list_images())["total"], 0)
        job = await self.manager.prompt_jobs.get(self.manager.snapshot()["prompt_job_id"])
        self.assertEqual(job["status"], "error")

    async def test_dual_history_uses_second_pipeline_and_keeps_both_snapshots(self):
        settings = self.settings()
        settings["base_mode"] = "dual_sampler"
        settings["single"]["dual"]["second_pipeline"] = "secondary"
        self.comfy.preview_items = [{"filename": "secondary.safetensors", "trigger_words": ["second-stack"]}]
        settings["single"]["loras_secondary"] = [{"filename": "secondary.safetensors", "enabled": True, "strength": 1.0}]
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        saved = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertEqual(saved["positive_prompt"], "authored prompt, second-stack")
        self.assertEqual(saved["single_runtime"]["effective_positive"]["primary"], "authored prompt")

    async def test_history_editor_keeps_trigger_overrides_only_on_the_original_lora_stack(self):
        self.comfy.preview_items = [
            {"filename": name + ".safetensors", "trigger_words": [word]}
            for name, word in (("ink", "current ink"), ("chalk", "current chalk"), ("pastel", "new pastel"))
        ]
        settings = self.settings()
        settings["base_mode"] = "dual_sampler"
        single = settings["single"]
        single["dual"].update(first_pipeline="primary", second_pipeline="secondary")
        settings["loras"] = [{"filename": "ink.safetensors", "enabled": True, "strength": 1.0}]
        single["loras_secondary"] = [{"filename": "chalk.safetensors", "enabled": True, "strength": 1.0}]
        single["restored_lora_triggers"] = {
            "primary": {"files": ["ink.safetensors"], "words": ["archived ink"]},
            "secondary": {"files": ["chalk.safetensors"], "words": ["archived chalk"]},
        }
        async def generate(expected):
            response = await self.client.post("/api/batches", json=settings)
            self.assertEqual(response.status, 201, await response.text())
            await self.manager.wait()
            saved = (await self.app[HISTORY_KEY].list_images())["items"][0]
            graph = self.comfy.submissions[-1]["prompt"]
            for stack, text in expected.items():
                self.assertEqual(saved["single_runtime"]["effective_positive"][stack], text)
                self.assertEqual(graph[f"single:{stack}:positive"]["inputs"]["text"], text)
            return saved

        original = await generate({"primary": "authored prompt, archived ink", "secondary": "authored prompt, archived chalk"})
        self.assertEqual(original["settings"]["single"]["restored_lora_triggers"], single["restored_lora_triggers"])
        settings["loras"][0]["filename"] = "pastel.safetensors"
        updated = await generate({"primary": "authored prompt, new pastel", "secondary": "authored prompt, archived chalk"})
        self.assertEqual(set(updated["settings"]["single"]["restored_lora_triggers"]), {"secondary"})
        single["restored_lora_triggers"]["secondary"]["words"] = []
        await generate({"primary": "authored prompt, new pastel", "secondary": "authored prompt"})

    async def test_invalid_nested_settings_fail_before_resource_or_job_work(self):
        malformed = [
            {"single": "bad"}, {"single": None}, {"single": []},
            {"loras": None}, {"loras": {}}, {"loras": "bad"},
            {"single": {"loras_secondary": None}},
            {"single": {"prompt_processing": "bad"}},
        ]
        for overrides in malformed:
            settings = {"workbench": "single", **overrides}
            for endpoint, payload in (("/api/batches", settings), ("/api/prompt-jobs", {"settings": settings})):
                with self.subTest(endpoint=endpoint, settings=settings):
                    response = await self.client.post(endpoint, json=payload)
                    self.assertEqual(response.status, 400, await response.text())
                    self.assertTrue((await response.json())["error"])
        self.assertEqual(self.comfy.classification_calls, [])
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual(self.app[HISTORY_KEY].connection.execute("SELECT COUNT(*) FROM prompt_jobs").fetchone()[0], 0)

    async def test_disabling_or_removing_last_loras_clears_both_managed_stacks(self):
        verified_peer(self.comfy)
        self.comfy.preview_items = [
            {"filename": "primary.safetensors", "trigger_words": ["primary-trigger"]},
            {"filename": "secondary.safetensors", "trigger_words": ["secondary-trigger"]},
        ]
        settings = self.settings()
        # Both stacks participate; dormant stacks retain their saved triggers.
        settings["upscalers"]["face_refine"]["enabled"] = True
        settings["loras"] = [{"filename": "primary.safetensors", "enabled": True, "strength": 1.0}]
        settings["single"]["loras_secondary"] = [{"filename": "secondary.safetensors", "enabled": True, "strength": 1.0}]
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        original = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertEqual(original["settings"]["lora_managed_triggers"], ["primary-trigger"])
        self.assertEqual(original["settings"]["single"]["secondary_managed_triggers"], ["secondary-trigger"])
        for remove in (False, True):
            restored = copy.deepcopy(original["settings"])
            if remove:
                restored["loras"] = []
                restored["single"]["loras_secondary"] = []
            else:
                restored["loras"][0]["enabled"] = False
                restored["single"]["loras_secondary"][0]["enabled"] = False
            preview = await self.preview(restored)
            self.assertEqual(preview["result"]["primary"], "authored prompt")
            self.assertEqual(preview["result"]["secondary"], "authored prompt")
            restored["single"]["prompt_job_id"] = preview["id"]
            response = await self.client.post("/api/batches", json=restored)
            self.assertEqual(response.status, 201, await response.text())
            await self.manager.wait()
            saved = (await self.app[HISTORY_KEY].list_images())["items"][0]
            self.assertEqual(saved["settings"]["lora_managed_triggers"], [])
            self.assertEqual(saved["settings"]["single"]["secondary_managed_triggers"], [])
            self.assertEqual(set(saved["single_runtime"]["effective_positive"].values()), {"authored prompt"})
        response = await self.client.post(f"/api/history/{original['id']}/regenerate", json={"mode": "replay"})
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        replay = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertEqual(replay["single_runtime"]["effective_positive"], original["single_runtime"]["effective_positive"])

    async def test_stop_holds_dispatch_lock_until_current_prompt_is_cancelled(self):
        self.comfy.block = asyncio.Event()
        await self.manager.start(self.settings())
        for _ in range(100):
            if self.comfy.submissions:
                break
            await asyncio.sleep(0.001)
        current_id = self.manager.snapshot()["id"]
        queued = await self.manager.start_prompt_preview(self.settings())
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.manager.requests.remove

        async def delayed_stop(ids, **kwargs):
            if kwargs.get("stop_id") == current_id:
                entered.set()
                await release.wait()
            return await original(ids, **kwargs)

        self.manager.requests.remove = delayed_stop
        stopping = asyncio.create_task(self.manager.request_stop(current_id, clear_queue=False))
        await asyncio.wait_for(entered.wait(), 4)
        self.comfy.block.set()
        await asyncio.sleep(0.01)
        self.assertEqual(self.manager.snapshot()["id"], current_id)
        self.assertEqual(len(self.manager.queue), 1)
        release.set()
        await stopping
        await self.manager.wait()
        self.assertTrue(all(value == "1" for value in self.comfy.cancelled))
        self.assertEqual((await self.manager.prompt_jobs.get(queued["id"]))["status"], "completed")

    async def test_preview_cancel_storage_failure_keeps_queued_preview(self):
        self.comfy.block = asyncio.Event()
        await self.manager.start(self.settings())
        try:
            queued = await self.manager.start_prompt_preview(self.settings())
            original = self.manager.prompt_jobs.update

            async def reject(job_id, **kwargs):
                if job_id == queued["id"] and kwargs.get("status") == "cancelled":
                    raise OSError("storage error")
                return await original(job_id, **kwargs)

            self.manager.prompt_jobs.update = reject
            with self.assertRaises(OSError):
                await self.manager.cancel_prompt_preview(queued["id"])
            self.assertEqual([entry["job_id"] for entry in self.manager.queue], [queued["id"]])
        finally:
            self.comfy.block.set()
        await self.manager.wait()
        self.assertEqual((await self.manager.prompt_jobs.get(queued["id"]))["status"], "completed")

    async def test_preview_cancel_during_dequeue_is_not_lost(self):
        self.comfy.block = asyncio.Event()
        await self.manager.start(self.settings())
        for _ in range(100):
            if self.comfy.submissions:
                break
            await asyncio.sleep(0.001)
        queued = await self.manager.start_reverse(await self.local_tagger())
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.manager.prompt_jobs.get
        first = True

        async def delayed_get(job_id):
            nonlocal first
            if job_id == queued["id"] and first:
                first = False
                entered.set()
                await release.wait()
            return await original(job_id)

        self.manager.prompt_jobs.get = delayed_get
        self.comfy.block.set()
        await entered.wait()
        self.comfy.block = asyncio.Event()
        cancelling = asyncio.create_task(self.manager.cancel_prompt_preview(queued["id"]))
        await asyncio.sleep(0)
        self.assertFalse(cancelling.done())
        release.set()
        await cancelling
        await self.manager.wait()
        self.assertEqual((await original(queued["id"]))["status"], "cancelled")


class PromptPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_preserves_completed_results_and_interrupts_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            history = HistoryStore(path)
            store = PromptJobStore(history)
            done = await store.create({"executor": "direct", "kind": "rewrite"}, "done")
            pending = await store.create({"executor": "direct", "kind": "rewrite"}, "pending")
            running = await store.create({"executor": "direct", "kind": "reverse", "method": "vision"}, "running")
            await store.update(running["id"], status="running")
            await store.update(done["id"], status="completed", result={"text": "kept"})
            await history.close()
            history = HistoryStore(path)
            store = PromptJobStore(history)
            self.assertEqual((await store.get(done["id"]))["result"], {"text": "kept"})
            self.assertEqual((await store.get(pending["id"]))["status"], "interrupted")
            self.assertEqual((await store.get(running["id"]))["status"], "interrupted")
            await history.close()


class SingleComfyClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_multipart_upload_and_targeted_cancel(self):
        uploads = []
        cancellations = []
        app = web.Application()

        async def upload(request):
            parts = {}
            async for part in await request.multipart():
                parts[part.name] = await part.read()
            uploads.append(parts)
            return web.json_response({"name": "owned.png", "subfolder": "AnimaStudio"})

        async def cancel(request):
            cancellations.append(request.match_info["prompt_id"])
            return web.json_response({"cancelled": True})

        app.router.add_post("/upload/image", upload)
        app.router.add_post("/api/jobs/{prompt_id}/cancel", cancel)
        server = TestServer(app)
        await server.start_server()
        client = ComfyClient(f"http://127.0.0.1:{server.port}")
        try:
            self.assertEqual(await client.upload_image(png(), "owned.png"), "AnimaStudio/owned.png")
            self.assertEqual(uploads[0]["type"], b"input")
            self.assertEqual(uploads[0]["image"], png())
            await client.cancel_prompt("owned-job")
            self.assertEqual(cancellations, ["owned-job"])
        finally:
            await client.close()
            await server.close()

    async def test_legacy_cancel_deletes_own_pending_job_without_interrupting_other_job(self):
        calls = []
        app = web.Application()
        queue = {"queue_running": [[0, "other-job"]], "queue_pending": [[1, "owned-job"]]}

        async def record(request):
            payload = await request.json()
            calls.append((request.path, payload))
            if request.path == "/queue":
                queue["queue_pending"] = [
                    entry for entry in queue["queue_pending"] if entry[1] not in payload["delete"]
                ]
            else:
                # ComfyUI v0.3.0 ignores the body of /interrupt completely.
                queue["queue_running"] = []
            return web.Response()

        async def get_queue(request):
            return web.json_response(queue)

        app.router.add_get("/queue", get_queue)
        app.router.add_post("/queue", record)
        app.router.add_post("/interrupt", record)
        server = TestServer(app)
        await server.start_server()
        client = ComfyClient(f"http://127.0.0.1:{server.port}")
        try:
            await client.cancel_prompt("owned-job")
            self.assertEqual(calls, [("/queue", {"delete": ["owned-job"]})])
            self.assertEqual(queue["queue_running"], [[0, "other-job"]])
            self.assertEqual(queue["queue_pending"], [])
            # Even when our job was already running, do not risk a global
            # interrupt after a race with completion or another client's job.
            queue["queue_running"] = [[0, "owned-job"]]
            with self.assertRaisesRegex(ComfyError, "远端正在执行的任务可能继续"):
                await client.cancel_prompt("owned-job")
            self.assertTrue(all(path == "/queue" for path, _ in calls))
        finally:
            await client.close()
            await server.close()
