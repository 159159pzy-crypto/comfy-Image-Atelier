import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from generation_client import ConfirmingClient
from history_peer import archived_image, verified_peer

from anima_webui.prompt_assistant import pool_output_template
from anima_webui.prompt_processing import OUTPUT_NODE
from anima_webui.runner import BatchConflict
from anima_webui.server import HISTORY_KEY, MANAGER_KEY, create_app
from anima_webui.workflow import validate_settings
from ai_fixture import LocalProvider
from test_server import APP_DIR, _write_fake_tools
from test_single_backend import SingleComfy


class PromptAssistantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.comfy = SingleComfy()
        self.provider = LocalProvider(root / "data")
        await self.provider.start()
        self.app = create_app(app_dir=APP_DIR, data_dir=root / "data", comfy=self.comfy,
                              anima_tools_dir=_write_fake_tools(root))
        self.client = ConfirmingClient(TestServer(self.app))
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

    def request(self, **overrides):
        return {"kind": "rewrite", "model_profile": "krea2", "source_text": "Original input, NASA.\nKeep paragraphs.",
                "service_id": "service_1", "model_name": "test/model", "template_id": "expand_custom", **overrides}

    async def create(self, **overrides):
        response = await self.client.post("/api/prompt-jobs", json=self.request(**overrides))
        self.assertEqual(response.status, 201, await response.text())
        return await response.json()

    async def saved(self, job):
        await self.manager.ai_queue.wait()
        return await self.manager.prompt_jobs.get(job["id"])

    async def test_options_read_fresh_launcher_config_without_secrets(self):
        self.provider.service["api_key_dpapi"] = "encrypted-secret"
        self.provider.save()
        response = await self.client.get("/api/prompt-assistant/options")
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertTrue(data["available"])
        self.assertTrue(data["template_only"])
        self.assertEqual(data["services"][0]["models"], [{"name": "test/model", "is_default": True}])
        self.assertEqual(data["templates"][-1], {"id": "expand_custom", "name": "My template", "category": "Personal"})
        for profile in ("anima", "krea2"):
            self.assertEqual({item["id"] for item in data["templates"] if item.get("profile") == profile}, {
                f"builtin:rewrite:{profile}:{purpose}"
                for purpose in ("cinematic", "fashion-poster", "editorial-illustration", "environment")
            })
        for private in ("secret", "api_key", "base_url", "vision_custom", "system instructions"):
            self.assertNotIn(private, json.dumps(data))
        self.provider.service["name"] = "Renamed"
        self.provider.save()
        refreshed = await (await self.client.get("/api/prompt-assistant/options")).json()
        self.assertEqual(refreshed["services"][0]["name"], "Renamed")
        self.assertEqual(self.provider.requests, [])

    async def test_rewrite_contract_keeps_ui_text_and_frozen_user_content(self):
        self.provider.service["api_key_dpapi"] = "encrypted-secret"
        self.provider.save()
        with patch("anima_webui.ai_provider._decrypt_key", return_value="test-secret"):
            saved = await self.saved(await self.create())
        self.assertEqual(saved["kind"], "rewrite")
        self.assertEqual(saved["status"], "completed", saved["error"])
        self.assertEqual(saved["result"], {"text": "expanded final prompt", "pool_item": {
            "title": "林间少女", "subtitle": "午后的柔和光线", "prompt": "expanded final prompt"}})
        self.assertEqual(saved["settings"]["pool_output_version"], 1)
        self.assertEqual(saved["settings"]["executor"], "direct")
        self.assertEqual(len(self.provider.requests), 1)
        path, payload, auth = self.provider.requests[0]
        self.assertEqual(auth, "Bearer test-secret")
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(payload, {"model": "test/model", "temperature": .55, "top_p": .85,
                                   "max_tokens": 1400, "stream": False, "messages": [
            {"role": "system", "content": pool_output_template("Only the user's system instructions.", "krea2")},
            {"role": "user", "content": self.request()["source_text"]}]})
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual((await self.app[HISTORY_KEY].list_images())["total"], 0)
        self.assertEqual(self.app[HISTORY_KEY].connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 0)
        for private in ("secret", "api_key", self.provider.service["base_url"]):
            self.assertNotIn(private, json.dumps(saved))
        self.assertIsNone(self.manager.snapshot())

    async def test_ollama_native_text_and_advanced_toggle(self):
        self.provider.service["type"] = "ollama"
        self.provider.save()
        self.assertEqual((await self.saved(await self.create()))["status"], "completed")
        path, payload, auth = self.provider.requests[0]
        self.assertEqual(path, "/api/chat")
        self.assertIsNone(auth)
        self.assertEqual(payload["options"], {"temperature": .55, "top_p": .85, "num_predict": 1400})
        self.assertEqual(payload["keep_alive"], 0)
        self.assertFalse(payload["stream"])
        self.provider.service["enable_advanced_params"] = False
        self.provider.save()
        await self.saved(await self.create())
        self.assertEqual(self.provider.requests[-1][1]["options"], {})

    async def test_builtin_uses_profile_specific_contract_without_plugin_templates(self):
        self.provider.config["expand_prompts"].clear()
        self.provider.save()
        template_id = "builtin:rewrite:anima:cinematic"
        response = await self.client.post("/api/prompt-jobs", json=self.request(template_id=template_id))
        self.assertEqual(response.status, 400)
        self.assertIn("另一模型档案", (await response.json())["error"])
        saved = await self.saved(await self.create(model_profile="anima", template_id=template_id))
        self.assertEqual(saved["status"], "completed")
        self.assertIn("short English sentences for visual relationships", self.provider.requests[0][1]["messages"][0]["content"])

    async def test_general_english_templates_are_shared_and_keep_lettering_verbatim(self):
        assistant = self.manager.prompt_assistant
        for kind, name in (("rewrite", "扩写"), ("reverse", "反推")):
            template_id = f"builtin:{kind}:general-en"
            options = await assistant.options(kind)
            choices = [t for t in options["templates"] if t["id"] == template_id]
            self.assertEqual(choices, [{"id": template_id, "name": f"通用 · 英文{name}", "category": f"内置{name}"}])
            for profile in ("anima", "krea2", "moss_image"):
                with self.subTest(kind=kind, profile=profile):
                    payload = self.request(template_id=template_id, model_profile=profile)
                    if kind == "reverse":
                        payload.pop("source_text")
                        payload.update(kind=kind, method="vision", image_id="a" * 64, model_name="vision/model")
                        self.assertEqual(options["defaults"][profile], f"builtin:reverse:{profile}")
                    settings, _ = await assistant.prepare(payload)
                    system = settings["template_content"]
                    self.assertIn("五段式" if kind == "rewrite" else "不猜补", system)
                    self.assertIn("one coherent paragraph of natural English prose", system)
                    self.assertIn("English name", system)
                    self.assertIn("English supplementary description", system)
                    self.assertIn("verbatim in its original language", system)
                    self.assertNotIn("Chinese", system)
                    self.assertNotIn("comma-separated", system)
        result = {"title": "New arrivals", "subtitle": "A paper sign in green ink",
                  "prompt": "The shop window displays a printed sign reading 「秋季上新\nOpen 10:00」."}
        self.provider.result = json.dumps(result, ensure_ascii=False)
        saved = await self.saved(await self.create(template_id="builtin:rewrite:general-en",
                                                 source_text="商店橱窗的招牌写着「秋季上新\nOpen 10:00」"))
        self.assertEqual(saved["result"], {"text": result["prompt"], "pool_item": result})

    async def fill_slots(self):
        self.provider.block = asyncio.Event()
        first, second = await self.create(), await self.create()
        await self.provider.submitted(2)
        return first, second

    async def test_two_running_twenty_waiting_and_isolated_cancellation(self):
        first, second = await self.fill_slots()
        queued = [await self.create(source_text=f"item {n}") for n in range(20)]
        rejected = await self.client.post("/api/prompt-jobs", json=self.request())
        self.assertEqual(rejected.status, 409)
        self.assertEqual(len(self.provider.requests), 2)
        current = await (await self.client.get("/api/batches/current")).json()
        self.assertTrue(current["ai_busy"])
        self.assertEqual(current["queue"], [])
        self.assertIsNone(current["batch"])
        self.assertEqual(self.manager.queue, [])
        self.assertFalse(self.manager.active())
        with self.assertRaises(BatchConflict):
            await self.manager.begin_idle_shutdown()
        for item in [queued[1], first, first]:
            response = await self.client.post(f"/api/prompt-jobs/{item['id']}/cancel")
            cancelled = await response.json()
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertIn("未发送" if item == queued[1] else "仍在处理", cancelled["error"])
        await self.provider.submitted(3)
        self.assertEqual(self.provider.requests[2][1]["messages"][1]["content"], "item 0")
        self.provider.config["expand_prompts"]["expand_custom"]["content"] = "Changed"
        self.provider.save()
        self.provider.block.set()
        self.assertEqual((await self.saved(second))["status"], "completed")
        self.assertEqual(len(self.provider.requests), 21)
        self.assertNotIn("Changed", self.provider.requests[-1][1]["messages"][0]["content"])
        self.assertEqual(self.comfy.cancelled, [])
        self.assertFalse((await (await self.client.get("/api/batches/current")).json())["ai_busy"])
        await self.manager.begin_idle_shutdown()

    async def test_deleted_or_changed_configuration_never_redirects_queued_requests(self):
        for mutation, hint in (("removed", "所选服务"), ("template", "模板已删除"), ("changed", "已更改")):
            self.provider.requests.clear()
            await self.fill_slots()
            job = await self.create()
            data = json.loads(self.provider.path.read_text(encoding="utf8"))
            if mutation == "removed":
                data["services"] = []
            elif mutation == "template":
                data["expand_prompts"].clear()
            else:
                data["services"][0]["base_url"] += "replacement"
            self.provider.path.write_text(json.dumps(data), encoding="utf8")
            self.provider.block.set()
            saved = await self.saved(job)
            self.assertEqual(saved["status"], "error")
            self.assertIn(hint, saved["error"])
            self.assertEqual(len(self.provider.requests), 2)
            self.provider.save()

    async def test_ai_and_generation_overlap_and_stop_independently(self):
        self.comfy.block = asyncio.Event()
        self.provider.block = asyncio.Event()
        response = await self.client.post("/api/batches", json={
            "workbench": "single", "count": 1, "single": {"positive_prompt": "test"}})
        self.assertEqual(response.status, 201, await response.text())
        batch = await response.json()
        async with asyncio.timeout(3):
            while not self.comfy.submissions:
                await asyncio.sleep(.005)
        first = await self.create()
        await self.provider.submitted()
        self.assertEqual(self.manager.snapshot()["id"], batch["id"])
        self.assertEqual((await self.manager.cancel_prompt_preview(first["id"]))["status"], "cancelled")
        self.assertTrue(self.manager.active())
        self.assertEqual(self.comfy.cancelled, [])
        second = await self.create()
        await self.provider.submitted(2)
        await self.manager.request_stop(batch["id"])
        self.comfy.block.set()
        await self.manager.wait()
        self.assertEqual((await self.manager.prompt_jobs.get(second["id"]))["status"], "running")
        self.provider.block.set()
        self.assertEqual((await self.saved(second))["status"], "completed")

    async def test_ai_does_not_wait_for_generation_preflight_or_cleanup(self):
        self.manager.state = {"memory_release": "pending"}
        async with self.manager._start_lock:
            job = await asyncio.wait_for(self.create(), 2)
            self.assertEqual((await asyncio.wait_for(self.saved(job), 2))["status"], "completed")

    async def test_queue_time_not_charged_and_timeout_never_interrupts_comfy(self):
        await self.fill_slots()
        # Wait longer than this job's entire execution budget, leaving enough
        # time for the loopback HTTP round trip even on a busy Windows runner.
        with patch("anima_webui.runner.PROMPT_JOB_TIMEOUT", 1.5):
            third = await self.create()
        await asyncio.sleep(1.6)
        self.assertEqual((await self.manager.prompt_jobs.get(third["id"]))["status"], "queued")
        self.provider.block.set()
        self.assertEqual((await self.saved(third))["status"], "completed")
        self.provider.block = asyncio.Event()
        with patch("anima_webui.runner.PROMPT_JOB_TIMEOUT", .1):
            saved = await self.saved(await self.create())
        self.assertEqual(saved["status"], "error")
        self.assertIn("超过", saved["error"])
        self.assertEqual(self.comfy.cancelled, [])

    async def test_shutdown_drains_running_and_queued_without_resubmission(self):
        jobs = [*await self.fill_slots(), await self.create()]
        await self.manager.shutdown()
        self.assertFalse(self.manager.ai_queue.busy())
        for job in jobs:
            self.assertEqual((await self.saved(job))["status"], "cancelled")
        self.assertEqual(len(self.provider.requests), 2)

    async def test_late_cancel_cannot_replace_terminal_write(self):
        entered, release = asyncio.Event(), asyncio.Event()
        update = self.manager.prompt_jobs.update

        async def delayed(job_id, **kwargs):
            if kwargs.get("status") == "completed":
                entered.set()
                await release.wait()
            return await update(job_id, **kwargs)

        with patch.object(self.manager.prompt_jobs, "update", delayed):
            job = await self.create()
            await asyncio.wait_for(entered.wait(), 3)
            cancel = asyncio.create_task(self.manager.cancel_prompt_preview(job["id"]))
            await asyncio.sleep(.02)
            release.set()
            self.assertEqual((await cancel)["status"], "completed")

    async def test_failed_result_write_still_leaves_a_terminal_job(self):
        update = self.manager.prompt_jobs.update

        async def fail_result(job_id, **kwargs):
            if kwargs.get("status") == "completed":
                raise ValueError("synthetic-secret")
            return await update(job_id, **kwargs)

        with patch.object(self.manager.prompt_jobs, "update", fail_result):
            saved = await self.saved(await self.create())
        self.assertEqual(saved["status"], "error")
        self.assertIn("无法保存", saved["error"])
        self.assertNotIn("secret", json.dumps(saved))
        self.assertEqual(len(self.provider.requests), 1)
        self.assertFalse(self.manager.ai_queue.busy())

    async def test_checks_decoded_fields_before_storing_provider_results(self):
        for field in (r"\ud800", r"synthetic\u002dsecret"):
            self.provider.result = r'{"prompt":"a tree","title":"' + field + r'","subtitle":"a view"}'
            with patch("anima_webui.ai_provider._decrypt_key", return_value="synthetic-secret"):
                saved = await self.saved(await self.create())
            self.assertEqual(saved["status"], "error")
            self.assertFalse(saved["result"])
            self.assertNotIn("secret", json.dumps(saved))
        self.provider.result = json.dumps({"prompt": "lake", "title": "nature", "subtitle": "mountain"})
        with patch("anima_webui.ai_provider._decrypt_key", return_value="a"):
            self.assertEqual((await self.saved(await self.create()))["status"], "completed")

    async def test_absent_invalid_config_and_unreadable_key_never_call_provider(self):
        self.provider.path.unlink()
        options = await (await self.client.get("/api/prompt-assistant/options")).json()
        self.assertFalse(options["available"])
        self.assertTrue(options["templates"])
        self.assertFalse(self.provider.path.exists())
        for value in ("not-json", '{"version":1,"services":[{}]}', '{"version":2,"services":[]}'):
            self.provider.path.write_text(value, encoding="utf8")
            response = await self.client.post("/api/prompt-jobs", json=self.request())
            self.assertEqual(response.status, 400)
            self.assertEqual(self.provider.path.read_text(encoding="utf8"), value)
        self.provider.service["api_key_dpapi"] = "bad-secret"
        self.provider.save()
        saved = await self.saved(await self.create())
        self.assertEqual(saved["status"], "error")
        self.assertNotIn("secret", json.dumps(saved))
        self.assertIn("解密", saved["error"])
        self.assertEqual(self.provider.requests, [])

    async def test_http_errors_empty_or_malformed_output_no_retries_or_secrets(self):
        for status, text, hint in [(401, "", "密钥"), (404, "", "模型"), (429, "", "额度"),
                                   (500, "", "显存"), (307, "", "307"), (200, "  ", "非空文本"),
                                   (200, "not structured", "随机池格式无效"), (200, "synthetic-secret", "格式异常")]:
            self.provider.status, self.provider.result = status, text
            count = len(self.provider.requests)
            with patch("anima_webui.ai_provider._decrypt_key", return_value="synthetic-secret"):
                saved = await self.saved(await self.create())
            self.assertEqual(saved["status"], "error")
            self.assertIn(hint, saved["error"])
            self.assertFalse(saved["result"])
            self.assertNotIn("secret", json.dumps(saved))
            self.assertEqual(len(self.provider.requests), count + 1)
        self.assertEqual(self.comfy.submissions, [])

    async def test_prompt_cancel_without_targeted_support_never_globally_interrupts(self):
        calls = []

        async def interrupt():
            calls.append("global")

        self.manager.state = {"kind": "prompt_preview", "prompt_id": "owned-job"}
        with patch.object(self.comfy, "cancel_prompt", None), \
                patch.object(self.comfy, "interrupt", interrupt, create=True):
            await self.manager._interrupt_current()
        self.assertEqual(calls, [])

    async def test_invalid_selection_and_unknown_parameters_never_submit(self):
        for overrides in ({"source_text": ""}, {"model_profile": "other"}, {"service_id": "missing"},
                          {"model_name": "missing"}, {"template_id": "missing"}, {"language": "en"}):
            response = await self.client.post("/api/prompt-jobs", json=self.request(**overrides))
            self.assertEqual(response.status, 400, await response.text())
        self.assertEqual(self.comfy.submissions, [])

    async def test_regular_generation_never_runs_legacy_ai_or_reuses_old_result(self):
        settings = validate_settings({"workbench": "single", "count": 1, "single": {
            "positive_prompt": "authored prompt", "prompt_job_id": "missing-old-job",
            "processed_prompt_override": "old AI result",
            "prompt_processing": {"expand": {"enabled": True, "llm_service": "removed/model"}},
        }})
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertNotIn(OUTPUT_NODE, self.comfy.submissions[0]["prompt"])
        image = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertEqual(image["single_runtime"]["positive"], "authored prompt")
        self.assertEqual(image["single_runtime"]["prompt_job_id"], "")

    async def test_frozen_legacy_ai_result_survives_replay_without_processing(self):
        settings = validate_settings({"workbench": "single", "count": 1, "single": {
            "positive_prompt": "original pre-AI source", "prompt_job_id": "deleted-job",
            "prompt_processing": {"expand": {"enabled": True, "llm_service": "deleted/model"}},
        }})
        frozen = {"positive": "frozen AI output",
                  "effective_positive": {"primary": "frozen AI output", "secondary": "frozen AI output"},
                  "negative": "frozen negative", "prompt_job_id": "deleted-job"}
        verified_peer(self.comfy)
        source = await archived_image(
            self.app, image={"filename": "original.png"}, prompt_id="original", sample_seed=0, prompt_seed=42,
            settings=settings, positive_prompt=frozen["positive"], negative_prompt=frozen["negative"],
            single_runtime=frozen,
        )
        response = await self.client.post(f"/api/history/{source['id']}/regenerate", json={"mode": "replay"})
        self.assertEqual(response.status, 201, await response.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertFalse(self.provider.requests)
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertNotIn(OUTPUT_NODE, self.comfy.submissions[0]["prompt"])
        image = (await self.app[HISTORY_KEY].list_images())["items"][0]
        self.assertNotEqual(image["id"], source["id"])
        self.assertEqual((image["sample_seed"], image["prompt_seed"]), (0, 42))
        self.assertEqual(image["single_runtime"], frozen)
        self.assertEqual(await self.app[HISTORY_KEY].get_image(source["id"]), source)

    async def test_prompt_rule_api_keeps_profiles_isolated(self):
        response = await self.client.post("/api/prompt-rules", json={
            "model_profile": "krea2", "from": "NASA, Studio_Name", "to": "New prose.",
        })
        self.assertEqual(response.status, 201, await response.text())
        rule_id = (await response.json())["id"]
        listing = await (await self.client.get("/api/prompt-rules?model_profile=krea2")).json()
        self.assertIn(rule_id, [item["id"] for item in listing["items"]])
        listing = await (await self.client.get("/api/prompt-rules")).json()
        self.assertNotIn(rule_id, [item["id"] for item in listing["items"]])
        for profile, expected in (("krea2", "New prose."), ("anima", "nasa, studio name")):
            response = await self.client.post("/api/prompts/normalize", json={
                "model_profile": profile, "fields": {"extra_prompt": "NASA, Studio_Name"},
            })
            self.assertEqual((await response.json())["fields"]["extra_prompt"], expected)
        self.assertEqual((await self.client.delete(f"/api/prompt-rules/{rule_id}")).status, 404)
        response = await self.client.put(f"/api/prompt-rules/{rule_id}", json={
            "model_profile": "krea2", "to": "Updated prose.",
        })
        self.assertEqual(response.status, 200, await response.text())
        response = await self.client.delete(f"/api/prompt-rules/{rule_id}?model_profile=krea2")
        self.assertEqual(response.status, 200, await response.text())

    def layout_request(self, **overrides):
        return {"kind": "rewrite", "model_profile": "moss_image", "source_text": "  海报\nOPEN  ",
                "service_id": "service_1", "model_name": "test/model", "output_format": "moss_layout_v1",
                "width": 640, "height": 480, **overrides}

    async def layout_task(self):
        response = await self.client.post("/api/prompt-jobs", json=self.layout_request())
        self.assertEqual(response.status, 201, await response.text())
        return await response.json()

    async def test_layout_expansion_only_sends_current_caption_and_canvas_to_text_service(self):
        item = {"label": "text", "text": " OPEN\n  北 ", "caption": "  brushed ink  ", "bbox": [0, .2, .6, .9]}
        candidate = {"caption": "  Greeting\ncard  ", "items": [item]}
        self.provider.result = json.dumps(candidate, ensure_ascii=False)
        job = await self.saved(await self.layout_task())
        self.assertEqual(job["status"], "completed", job["error"])
        self.assertEqual(job["result"]["caption"], candidate["caption"])
        self.assertEqual(job["result"]["layout"], {"items": candidate["items"]})
        self.assertEqual(job["result"]["format"], "moss_layout_v1")
        self.assertEqual(job["result"]["method"], "text")
        self.assertNotIn("input_image_id", job["settings"])
        self.assertEqual(len(self.provider.requests), 1)
        _, body, _ = self.provider.requests[0]
        self.assertEqual(body["model"], "test/model")
        system, user = body["messages"]
        self.assertEqual(user, {"role": "user", "content": self.layout_request()["source_text"]})
        for part in ("640", "480", "bbox", "verbatim", '"label":"text"', '"text":', "Only if lettering is requested"):
            self.assertIn(part, system["content"])
        self.assertEqual(self.comfy.submissions, [])

    async def test_text_layout_rejects_empty_or_mixed_sources_before_queueing(self):
        for patch_ in [{"source_text": " \n\t"}, {"input_image_id": "0" * 64}, {"image_id": "0" * 64},
                       {"width": 63}, {"method": "vision"}, {"model_profile": "anima"}, {"model_name": "vision/model"}]:
            with self.subTest(invalid=patch_):
                response = await self.client.post("/api/prompt-jobs", json=self.layout_request(**patch_))
                self.assertEqual(response.status, 400, await response.text())
        self.assertEqual(self.provider.requests, [])

    async def test_text_layout_errors_and_cancellation_leave_no_candidate_or_generation(self):
        item = {"label": "object", "caption": "Blue ink", "bbox": [0, .1, .3, .9]}
        self.provider.result = json.dumps({"caption": "test", "items": [item, {**item, "bbox": [0, 1, .3, .9]}]})
        invalid = await self.saved(await self.layout_task())
        self.assertEqual(invalid["status"], "error")
        self.assertIsNone(invalid["result"])
        self.provider.block = asyncio.Event()
        with patch("anima_webui.runner.PROMPT_JOB_TIMEOUT", .15):
            timed_out = await self.saved(await self.layout_task())
        self.assertEqual(timed_out["status"], "error")
        self.assertIn("超过", timed_out["error"])
        self.assertIsNone(timed_out["result"])
        expected_count = len(self.provider.requests) + 1
        pending = await self.layout_task()
        await self.provider.submitted(expected_count)
        cancelled = await (await self.client.post(f"/api/prompt-jobs/{pending['id']}/cancel")).json()
        self.assertEqual(cancelled["status"], "cancelled")
        self.provider.block.set()
        self.assertIsNone((await self.saved(pending))["result"])
        self.assertEqual(self.comfy.submissions, [])
        self.assertEqual(self.comfy.cancelled, [])
