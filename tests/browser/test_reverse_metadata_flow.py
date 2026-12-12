"""Real-browser prompt desk with temporary images, a loopback AI stub and fake ComfyUI."""
from __future__ import annotations

import asyncio
import base64
import importlib
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")
from test_prompt_image_metadata import graph, image_bytes  # noqa: E402
from test_prompt_tagger import TaggerComfy, write_model  # noqa: E402
from test_single_backend import SingleComfy  # noqa: E402
from anima_webui.comfy import ComfyError  # noqa: E402
from anima_webui.prompt_processing import OUTPUT_NODE  # noqa: E402
from anima_webui.server import MANAGER_KEY  # noqa: E402

ARTIFACTS = fixture.APP_DIR / "output" / "playwright" / "reverse-metadata"
METADATA_TEXT = "a green garden"
VISION_TEXT = "expanded final prompt"
REWRITE_TEXT = "a quiet garden under a blue sky"
TAGGER_TEXT = "garden, green, outdoors"


class ReverseBrowserComfy(SingleComfy):
    def __init__(self, root, offline):
        super().__init__()
        write_model(root / "models" / "wd_taggers")
        self.tagger_discovery = TaggerComfy(root)
        if offline:
            self.status = self.resource_inventory = self.lora_inventory = self.favorites = self.offline
            self.tagger_discovery.fail = True

    async def offline(self, *args, **kwargs):
        raise ComfyError("ComfyUI 离线")

    async def object_info(self):
        return {}

    async def _json(self, method, path, **kwargs):
        return await self.tagger_discovery._json(method, path, **kwargs)

    async def wait_for_history(self, prompt_id, should_abort=None, missing_timeout=30):
        result = await super().wait_for_history(prompt_id, should_abort, missing_timeout)
        graph = self.submissions[int(prompt_id) - 1]["prompt"]
        if any(node["class_type"] == "WDTimmTagger" for node in graph.values()):
            result["outputs"][OUTPUT_NODE]["text"] = [TAGGER_TEXT]
        return result


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "opt in to Chromium acceptance")
class PromptBrowserFixture(unittest.IsolatedAsyncioTestCase):
    offline = False

    async def provider_complete(self, request):
        body = await request.json()
        self.provider_requests.append(body)
        self.provider_called.set()
        await self.provider_release.wait()
        if '"bbox"' in body["messages"][0]["content"]:
            result = {"caption": "A leaf on paper", "items": [
                {"label": "object", "caption": "a leaf", "bbox": [0, .2, .5, .9]}]}
        else:
            result = self.provider_results[body["model"]]
        return web.json_response({"choices": [{"message": {"content": json.dumps(result)}}]})

    def write_ai_config(self, *, enabled=True):
        path = self.root / "data" / "ai" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        service = {
            "id": "local", "name": "Local test", "type": "openai_compatible",
            "base_url": str(self.provider.make_url("/v1")), "api_key_dpapi": "", "enable_advanced_params": False,
            "llm_models": [{"name": "other"}, {"name": "writer", "is_default": True}],
            "vlm_models": [{"name": "other"}, {"name": "vision", "is_default": True}],
        }
        path.write_text(json.dumps({"version": 1, "services": [service] if enabled else [],
                                    "expand_prompts": {}, "vision_prompts": {}}), encoding="utf-8")

    async def asyncSetUp(self):
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        self.provider_requests = []
        self.provider_results = {
            "vision": {"title": "庭院", "subtitle": "蓝天与花园", "prompt": VISION_TEXT},
            "writer": {"title": "庭院", "subtitle": "蓝天与花园", "prompt": REWRITE_TEXT},
        }
        self.provider_called, self.provider_release = asyncio.Event(), asyncio.Event()
        self.provider_release.set()
        provider = web.Application(client_max_size=20 * 1024 ** 2)
        provider.router.add_post("/v1/chat/completions", self.provider_complete)
        self.provider = TestServer(provider)
        await self.provider.start_server()
        self.addAsyncCleanup(self.provider.close)

        def make_comfy():
            self.write_ai_config()
            return ReverseBrowserComfy(self.root, self.offline)

        with patch.object(fixture, "BrowserComfy", make_comfy):
            await fixture.WorkbenchRaceTests.asyncSetUp(self)
        self.job_requests = []

        def capture(request):
            if request.method == "POST" and request.url == self.origin + "/api/prompt-jobs":
                self.job_requests.append(request.post_data_json)

        self.page.on("request", capture)
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.locator("#single_positive_prompt").fill("keep my generation prompt")
        await self.page.locator("#singleNegative").fill("keep my negative prompt")
        self.generation_settings = await self.page.evaluate("readSettings()")
        await self.page.locator("#singleCategory_prompt").click()
        await self.page.locator("#promptDeskReverse").click()

    async def asyncTearDown(self):
        self.provider_release.set()
        if self.comfy.block:
            self.comfy.block.set()
        for gate in getattr(self, "gates", []):
            gate.release.set()
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        if hasattr(self, "page") and not self.page.is_closed():
            await self.page.screenshot(path=str(ARTIFACTS / (self._testMethodName + ".png")))
        if hasattr(self, "context"):
            await self.context.tracing.stop(path=str(ARTIFACTS / (self._testMethodName + ".zip")))
        self.assertEqual(self.requests.count(("POST", "/api/batches")), getattr(self, "expected_batches", 0))
        for submission in self.comfy.submissions:
            classes = {node["class_type"] for node in submission["prompt"].values()}
            if "SaveImage" not in classes:
                self.assertEqual(classes, {"LoadImage", "WDTimmTagger", "PreviewAny"})
        self.assertEqual(getattr(self, "page_errors", []), [])

    async def upload_metadata(self):
        start = len(self.job_requests)
        await self.page.locator("#reverseInputUpload").set_input_files({
            "name": "with-metadata.png", "mimeType": "image/png",
            "buffer": image_bytes({"parameters": METADATA_TEXT + "\nNegative prompt: blurry\nSteps: 20, Seed: 123, Size: 32x24"}),
        })
        await self.expect(self.page.locator("#reverseResult")).to_have_value(METADATA_TEXT)
        await self.expect(self.page.locator("#reverseNegative")).to_have_value("blurry")
        await self.expect(self.page.locator("#reverseSource")).to_contain_text("元数据提取")
        self.assertEqual([job["method"] for job in self.job_requests[start:] if job["kind"] == "reverse"], ["metadata"])
        self.assertEqual(self.comfy.submissions, [])

    async def start_rewrite(self):
        page = self.page
        await page.locator("#promptDeskRewrite").click()
        await self.expect(page.locator("#rewriteModel")).to_have_value("writer")
        await page.locator("#rewriteTemplate").select_option(index=1)
        await page.locator("#rewriteSource").fill("garden")
        await page.locator("#rewriteStart").click()
        await asyncio.wait_for(self.provider_called.wait(), 5)


class ReverseMetadataBrowserTests(PromptBrowserFixture):

    async def test_native_encoder_png_imports_raw_positive_and_empty_negative(self):
        words = "  North gate.  \nA blue gate opens.  "
        native = {"model_profile": "moss_image", "settings": {"model_profile": "moss_image"},
                  "resolved_prompt_full": "draft version", "frozen_negative_prompt": "stale",
                  "prompt_assembly": {"version": 1, "encoder_inputs": [
                      {"pipeline": "primary", "slot": slot, "node": f"moss:primary:{slot}", "text": value}
                      for slot, value in (("positive", words), ("negative", ""))]}}
        await self.page.locator("#reverseInputUpload").set_input_files({
            "name": "gate.png", "mimeType": "image/png", "buffer": image_bytes({"anima_random_webui": native}),
        })
        await self.expect(self.page.locator("#reverseResult")).to_have_value(words)
        await self.page.locator("#reverseReplace").click()
        await self.page.locator("#reverseNegativeReplace").click()
        await self.expect(self.page.locator("#single_positive_prompt")).to_have_value(words)
        await self.expect(self.page.locator("#singleNegative")).to_have_value("")
        await self.page.locator("#reverseNegativeUndo").click()
        await self.expect(self.page.locator("#singleNegative")).to_have_value("keep my negative prompt")

    async def test_selecting_metadata_branch_displays_only_its_lora_rows(self):
        data = {}
        for suffix, name in (("A", "ink-A"), ("B", "paper-B")):
            data.update(graph(positive=f"garden {suffix}", suffix=suffix))
            identity = "power" + suffix
            data[identity] = {"class_type": "Power Lora Loader (rgthree)", "inputs": {
                "model": ["model" + suffix, 0], "clip": ["model" + suffix, 1],
                "lora_1": {"on": True, "lora": name, "strength": 0.75, "strengthTwo": 0},
                "lora_2": {"on": False, "lora": name + "-off", "strength": -1}}}
            data["sampler" + suffix]["inputs"]["model"] = [identity, 0]
            data["single:positive" + suffix]["inputs"]["clip"] = [identity, 1]
        await self.page.locator("#reverseInputUpload").set_input_files({
            "name": "two-branches.png", "mimeType": "image/png", "buffer": image_bytes({"prompt": data})})
        selector = self.page.locator("#reverseCandidate")
        await self.expect(selector).to_be_visible()
        rows = self.page.locator("#reverseParameters li")
        await self.expect(rows).to_have_count(0)
        for index, name in ((1, "ink-A"), (2, "paper-B")):
            await selector.select_option(index=index)
            if index == 1:
                await self.page.locator("#reverseDetails > summary").click()
            await self.expect(rows).to_have_text([f"{name} · 已应用 · Model 0.75 · CLIP 0",
                                                  f"{name}-off · 已禁用 · Model -1 · CLIP -1"])
        self.assertEqual(await self.page.evaluate("readSettings()"), self.generation_settings)
        self.assertEqual(self.comfy.submissions, [])

    async def test_appending_hybrid_results_keeps_each_prose_paragraph(self):
        await self.upload_metadata()
        body = self.page.locator("#single_positive_prompt")
        await body.fill("clouds\n\n3 birds pass overhead.")
        await self.page.locator("#reverseResult").fill("PAPER_WINGS\n\nA blue kite floats, then turns.")
        await self.page.locator("#reverseAppend").click()
        await self.expect(body).to_have_value("clouds, PAPER_WINGS\n\n3 birds pass overhead.\n\nA blue kite floats, then turns.")
        await self.page.locator("#promptDeskRewrite").click()
        await self.page.locator("#rewriteResult").fill('BLUE_SKY\n\n"North!"')
        await self.page.locator("#rewriteAppend").click()
        await self.expect(body).to_have_value('clouds, PAPER_WINGS, BLUE_SKY\n\n3 birds pass overhead.\n\nA blue kite floats, then turns.\n\n"North!"')
        await self.page.locator("#rewriteUndo").click()
        await self.expect(body).to_have_value("clouds, PAPER_WINGS\n\n3 birds pass overhead.\n\nA blue kite floats, then turns.")

    async def recognize(self, method, text, source):
        await self.page.locator(f"#reverseMethod-{method}").click()
        if method == "tagger":
            await self.page.locator("#reverseTaggerModel").select_option("custom-model")
        await self.expect(self.page.locator("#reverseStart")).to_be_enabled()
        async with self.page.expect_response(lambda response: response.request.method == "POST"
                                             and response.url == self.origin + "/api/prompt-jobs") as response:
            await self.page.locator("#reverseStart").click()
        created = await (await response.value).json()
        await self.expect(self.page.locator("#reverseResult")).to_have_value(text)
        await self.expect(self.page.locator(f"#reverseMethod-{method}")).to_have_attribute("aria-selected", "true")
        await self.expect(self.page.locator("#reverseSource")).to_have_text(
            "视觉 AI 反推" if method == "vision" else "本地标签")
        await self.expect(self.page.locator("#reverseNegative")).to_have_value("")
        saved = await self.app[MANAGER_KEY].prompt_jobs.get(created["id"])
        self.assertEqual(saved["result"]["source"], source)
        self.assertEqual(saved["result"]["parameters"], {})
        self.assertEqual(await self.page.evaluate("readSettings()"), self.generation_settings)
        await self.page.locator("#promptReversePanel").screenshot(path=str(ARTIFACTS / f"{method}-result.png"))

    async def test_metadata_image_runs_both_models_and_restores_independent_results(self):
        await self.upload_metadata()
        await self.recognize("vision", VISION_TEXT, "ai")
        await self.recognize("tagger", TAGGER_TEXT, "tagger")
        self.assertEqual([job["method"] for job in self.job_requests], ["metadata", "vision", "tagger"])
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(len(self.comfy.uploads), 1)
        self.assertEqual([body["model"] for body in self.provider_requests], ["vision"])
        self.assertEqual(len({job["image_id"] for job in self.job_requests}), 1)

        for reload in (False, True):
            if reload:
                await self.page.reload()
                await self.page.wait_for_function("initialized && singleWorkbenchState.ready")
                await self.page.locator("#singleWorkbenchTab").click()
                await self.page.locator("#singleCategory_prompt").click()
                await self.page.locator("#promptDeskReverse").click()
                await self.expect(self.page.locator("#reverseInputPreview")).to_be_visible()
            for method, text, negative in (("metadata", METADATA_TEXT, "blurry"),
                                           ("vision", VISION_TEXT, ""), ("tagger", TAGGER_TEXT, "")):
                await self.page.locator(f"#reverseMethod-{method}").click()
                await self.expect(self.page.locator("#reverseResult")).to_have_value(text)
                await self.expect(self.page.locator("#reverseNegative")).to_have_value(negative)
                await self.expect(self.page.locator("#reverseReplace")).to_be_enabled()
            self.assertEqual(len(self.job_requests), 3, "switching or restoring must not submit recognition")
            self.assertEqual(len(self.provider_requests), 1)
            self.assertEqual(await self.page.evaluate("readSettings()"), self.generation_settings)

    async def test_metadata_does_not_bypass_unavailable_models(self):
        await self.upload_metadata()
        self.write_ai_config(enabled=False)
        self.comfy.tagger_discovery.missing = True
        async with self.page.expect_response(lambda response: "/api/prompt-assistant/options?kind=reverse" in response.url):
            await self.page.locator("#reverseRefresh").click()
        for method in ("vision", "tagger"):
            await self.page.locator(f"#reverseMethod-{method}").click()
            await self.expect(self.page.locator("#reverseStart")).to_be_disabled()
        await self.page.locator("#reverseMethod-metadata").click()
        await self.expect(self.page.locator("#reverseStart")).to_be_enabled()
        await self.expect(self.page.locator("#reverseResult")).to_have_value(METADATA_TEXT)
        self.assertEqual([job["method"] for job in self.job_requests], ["metadata"])
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual(await self.page.evaluate("readSettings()"), self.generation_settings)

    async def test_cancelling_a_direct_request_leaves_the_active_generation_alone(self):
        page = self.page
        await fixture.WorkbenchRaceTests.resource_fixture(self, [])
        await page.evaluate("""() => {
            const settings = readSettings();
            for (const stage of Object.values(settings.upscalers)) stage.enabled = false;
            applySettings({...settings, base_mode:'normal', sampler_name:'euler', scheduler:'karras'});
        }""")
        self.comfy.block = asyncio.Event()
        self.expected_batches = 1
        async with page.expect_response(lambda res: res.url.endswith("/api/batches")) as started:
            await page.locator("#startButton").click()
        response = await started.value
        self.assertEqual(response.status, 201, await response.text())
        manager = self.app[MANAGER_KEY]
        batch_id = (await response.json())["id"]
        self.provider_release.clear()
        await self.start_rewrite()
        await page.locator("#rewriteCancel").click()
        await self.expect(page.locator("#rewriteCancel")).to_be_hidden()
        await self.expect(page.locator("#rewriteStatus")).to_contain_text("服务商可能仍在处理")
        await self.expect(page.locator("#rewriteStatus")).not_to_contain_text("ComfyUI")
        await self.expect(page.locator("#rewriteResult")).to_have_value("")
        self.assertEqual(manager.state["id"], batch_id)
        self.assertTrue(manager.active())
        self.assertEqual(self.comfy.cancelled, [])
        self.provider_release.set()
        self.comfy.block.set()
        self.assertEqual((await manager.wait())["status"], "completed")
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(len(self.provider_requests), 1)


class OfflinePromptBrowserTests(PromptBrowserFixture):
    offline = True

    async def test_general_english_templates_reach_provider_for_each_profile(self):
        page = self.page
        self.provider_results = {
            "writer": {"title": "Morning garden", "subtitle": "Dew on the leaves",
                       "prompt": "Sunlight falls across the garden path. Dew glistens on the leaves."},
            "vision": {"title": "Courtyard", "subtitle": "A wall of leaves",
                       "prompt": "Pale green leaves fill the courtyard, covering the far wall."},
        }
        for profile in ("anima", "krea2", "moss_image"):
            if profile != "anima":
                await page.locator("#singleCategory_common").click()
                await fixture.WorkbenchRaceTests.switch_profile(self, profile)
                await page.locator("#singleCategory_prompt").click()
            for kind, label, model in (("rewrite", "通用 · 英文扩写", "writer"), ("reverse", "通用 · 英文反推", "vision")):
                with self.subTest(profile=profile, kind=kind):
                    await page.locator(f"#promptDesk{kind.title()}").click()
                    if kind == "reverse":
                        await self.upload_metadata()
                        await page.locator("#reverseMethod-vision").click()
                    else:
                        await page.locator("#rewriteSource").fill("清晨的花园")
                    await self.expect(page.locator(f"#{kind}Model")).to_have_value(model)
                    template = page.locator(f"#{kind}Template")
                    default = f"builtin:reverse:{profile}" if kind == "reverse" else ""
                    await self.expect(template).to_have_value(default)
                    template_id = f"builtin:{kind}:general-en"
                    await template.select_option(label=label)
                    await self.expect(template).to_have_value(template_id)
                    await page.locator(f"#{kind}Start").click()
                    text = self.provider_results[model]["prompt"]
                    await self.expect(page.locator(f"#{kind}Result")).to_have_value(text)
                    job = self.job_requests[-1]
                    self.assertEqual((job["model_profile"], job["template_id"]), (profile, template_id))
                    request = self.provider_requests[-1]
                    self.assertEqual(request["model"], model)
                    system = request["messages"][0]
                    self.assertEqual(system["role"], "system")
                    contract = system["content"].split("Application output contract")[-1]
                    self.assertIn("title is a concise English name", contract)
                    self.assertIn("subtitle is an English supplementary description", contract)
                    self.assertIn("one coherent paragraph of natural English prose", contract)
                    self.assertNotRegex(contract, r"Chinese|English (?:Anima |image-generation )?tags")
                    await page.locator(f"#{kind}Replace").click()
                    await self.expect(page.locator("#single_positive_prompt")).to_have_value(text)
                    self.assertEqual(await page.evaluate("promptAssistantDraft().bodyPoolItem"), self.provider_results[model])
        self.assertEqual(len(self.provider_requests), 6)
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual(self.comfy.uploads, [])

    async def test_rewrite_and_vision_work_without_comfy_or_tagger_discovery(self):
        page = self.page
        await self.expect(page.locator("#connection")).to_contain_text("ComfyUI 离线")
        await self.expect(page.locator("#startButton")).to_be_disabled()
        await self.start_rewrite()
        await self.expect(page.locator("#rewriteResult")).to_have_value(REWRITE_TEXT)
        self.assertEqual(self.provider_requests[0]["messages"][1]["content"], "garden")
        self.assertEqual(await page.evaluate("readSettings()"), self.generation_settings)
        await page.locator("#rewriteReplace").click()
        await self.expect(page.locator("#single_positive_prompt")).to_have_value(REWRITE_TEXT)
        await page.locator("#rewriteUndo").click()
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("keep my generation prompt")
        await page.locator("#promptDeskReverse").click()
        await self.upload_metadata()
        gate = fixture.WorkbenchRaceTests.hold(self, "GET", "/api/prompt-tagger/options")
        await page.locator("#reverseRefresh").click()
        await asyncio.wait_for(gate.entered.wait(), 5)
        await page.locator("#reverseMethod-vision").click()
        await self.expect(page.locator("#reverseModel")).to_have_value("vision")
        await page.locator("#reverseStart").click()
        await self.expect(page.locator("#reverseResult")).to_have_value(VISION_TEXT)
        self.assertFalse(gate.release.is_set())
        gate.release.set()
        await page.locator("#reverseMethod-tagger").click()
        await self.expect(page.locator("#reverseStart")).to_be_disabled()
        await page.locator("#reverseMethod-vision").click()
        await self.expect(page.locator("#reverseResult")).to_have_value(VISION_TEXT)
        self.assertEqual([body["model"] for body in self.provider_requests], ["writer", "vision"])
        url = self.provider_requests[1]["messages"][1]["content"][1]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertNotIn(METADATA_TEXT.encode(), base64.b64decode(url.split(",", 1)[1]))
        self.assertEqual(self.comfy.uploads, [])
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual(await page.evaluate("readSettings()"), self.generation_settings)

    async def open_moss_layout(self):
        page = self.page
        await page.locator("#singleCategory_common").click()
        await fixture.WorkbenchRaceTests.switch_profile(self, "moss_image")
        await page.locator("#singleInputUpload").set_input_files({
            "name": "leaf.png", "mimeType": "image/png", "buffer": image_bytes()})
        await page.locator("#mossLayoutPanel summary").click()
        await self.expect(page.locator("#mossVisionModel")).to_have_value("vision")

    async def test_moss_refresh_resumes_one_layout_job_without_replacing_edits(self):
        page = self.page
        await self.open_moss_layout()
        await page.locator("#single_positive_prompt").fill("My original caption")
        await page.locator("#mossAdd").click()
        await page.locator("#mossCaption").fill("My original region")
        self.provider_release.clear()
        await page.locator("#mossVisionStart").click()
        await asyncio.wait_for(self.provider_called.wait(), 5)
        await page.wait_for_function("mossEditor.job?.id")
        job_id = await page.evaluate("mossEditor.job.id")
        for _ in range(2):
            async with page.expect_request(
                    lambda req: req.method == "GET" and req.url == self.origin + "/api/prompt-jobs/" + job_id):
                await page.reload()
            await page.wait_for_function("initialized && singleWorkbenchState.ready")
            self.assertEqual(await page.evaluate("mossEditor.job?.id"), job_id)
        await page.locator("#singleCategory_common").click()
        await page.locator("#mossLayoutPanel summary").click()
        await self.expect(page.locator("#mossVisionCancel")).to_be_enabled()
        await self.expect(page.locator("#mossVisionStart")).to_be_disabled()
        self.provider_release.set()
        await self.expect(page.locator("#mossCandidateText")).to_contain_text("A leaf on paper")
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("My original caption")
        await self.expect(page.locator("#mossCaption")).to_have_value("My original region")
        await page.locator("#mossApplyCandidate").click()
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("A leaf on paper")
        await self.expect(page.locator("#mossCaption")).to_have_value("a leaf")
        await page.locator("#mossCaption").fill("Edited leaf")
        self.assertEqual((await page.evaluate("readSettings()"))["moss_layout"]["items"][0]["caption"], "Edited leaf")
        self.assertEqual(len(self.job_requests), 1)
        self.assertEqual(len(self.provider_requests), 1)
        self.assertEqual(self.comfy.submissions, [])

    async def test_moss_layout_uses_the_prepared_canvas_without_comfy(self):
        page = self.page
        await self.open_moss_layout()
        self.write_ai_config(enabled=False)
        await page.locator("#mossVisionRefresh").click()
        await self.expect(page.locator("#mossVisionStart")).to_be_disabled()
        await self.expect(page.locator("#mossVisionModel option:checked")).to_contain_text("当前不可用")
        self.write_ai_config()
        await page.locator("#mossVisionRefresh").click()
        await self.expect(page.locator("#mossVisionStart")).to_be_enabled()
        await page.locator("#mossVisionStart").click()
        await self.expect(page.locator("#mossCandidateText")).to_contain_text("A leaf on paper")
        self.assertEqual(self.job_requests[0]["output_format"], "moss_layout_v1")
        self.assertEqual([body["model"] for body in self.provider_requests], ["vision"])
        url = self.provider_requests[0]["messages"][1]["content"][1]["image_url"]["url"]
        with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
            self.assertEqual(image.size, (self.job_requests[0]["width"], self.job_requests[0]["height"]))
        self.assertEqual((await page.evaluate("readSettings()"))["moss_layout"]["items"], [])
        await page.locator("#mossApplyCandidate").click()
        await self.expect(page.locator("#single_positive_prompt")).to_have_value("A leaf on paper")
        self.assertEqual(self.comfy.uploads, [])
        self.assertEqual(self.comfy.submissions, [])
