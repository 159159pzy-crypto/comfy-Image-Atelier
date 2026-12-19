import asyncio
import sys
import unittest
from collections import Counter
from io import BytesIO
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image


APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from anima_webui.comfy import ComfyAborted, ComfyClient, ComfyError, extract_images, extract_positive_prompt, validate_comfy_url  # noqa: E402
from anima_webui.workflow import WorkflowError  # noqa: E402


class ValidateComfyUrlTests(unittest.TestCase):
    def test_accepts_local_http_addresses(self):
        # README 宣称的安全边界:--comfy-url 只接受本机 HTTP 地址。
        self.assertEqual(validate_comfy_url("http://127.0.0.1:8188/"), "http://127.0.0.1:8188")
        self.assertEqual(validate_comfy_url("http://localhost:8188"), "http://localhost:8188")

    def test_rejects_remote_and_unsafe_addresses(self):
        for value in (
            "http://192.168.1.5:8188",
            "http://evil.example:8188",
            "https://127.0.0.1:8188",
            "http://user:pass@127.0.0.1:8188",
            "http://127.0.0.1:8188/?x=1",
            "http://127.0.0.1:8188/#frag",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ComfyError):
                    validate_comfy_url(value)


class NetworkErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_failure_maps_to_comfy_error(self):
        # 真实网络路径:连接被拒绝时应归一化为 ComfyError,而不是裸 aiohttp 异常。
        client = ComfyClient("http://127.0.0.1:9")  # discard 端口,连接必被拒绝
        try:
            with self.assertRaisesRegex(ComfyError, "无法连接"):
                await client.status()
        finally:
            await client.close()


class PlainTextResponseTests(unittest.IsolatedAsyncioTestCase):
    """针对原版 ComfyUI(未装 Anima-Tools 扩展)的真实响应形态。"""

    async def asyncSetUp(self):
        app = web.Application()

        async def object_info(request):
            return web.json_response(
                {"LoraLoader": {"input": {"required": {"lora_name": [["one.safetensors"]]}}}}
            )

        app.router.add_get("/object_info", object_info)
        # 故意不注册 /anima-tools/*:aiohttp 对未知路由返回纯文本 404,与原版 ComfyUI 一致
        self.server = TestServer(app)
        await self.server.start_server()
        self.client = ComfyClient(f"http://127.0.0.1:{self.server.port}")

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()

    async def test_non_json_error_body_maps_to_comfy_error(self):
        # 回归:纯文本 404 曾以 JSONDecodeError 泄漏出 _json,绕过所有
        # except ComfyError 的降级逻辑,还被错误中间件误判成客户端请求 JSON 无效。
        with self.assertRaisesRegex(ComfyError, "404"):
            await self.client._json("GET", "/anima-tools/lora/manifest")

    async def test_lora_inventory_requires_lora_manager(self):
        with self.assertRaisesRegex(ComfyError, "LoRA Manager.*404"):
            await self.client.lora_inventory()


class MemoryCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.queue = {"queue_running": [], "queue_pending": []}
        self.cleanup_status = 200
        self.cleanup_result = {"status": "completed"}
        self.cleanup_requests = []
        self.free_requests = []
        app = web.Application()

        async def queue(request):
            return web.json_response(self.queue)

        async def cleanup(request):
            self.cleanup_requests.append(await request.json())
            if self.cleanup_result is None:
                return web.Response(status=self.cleanup_status)
            return web.json_response(self.cleanup_result, status=self.cleanup_status)

        async def free(request):
            self.free_requests.append(request.path)
            return web.Response(status=500)

        app.router.add_get("/queue", queue)
        app.router.add_post("/anima/memory/cleanup", cleanup)
        app.router.add_post("/free", free)
        self.server = TestServer(app)
        await self.server.start_server()
        self.client = ComfyClient(f"http://127.0.0.1:{self.server.port}")

    async def asyncTearDown(self):
        self.assertEqual(self.free_requests, [], "lightweight cleanup must never fall back to /free")
        await self.client.close()
        await self.server.close()

    async def test_cleanup_requires_completion_and_sends_no_destructive_options(self):
        await self.client.cleanup_memory()
        await self.client.cleanup_memory()
        self.assertEqual(self.cleanup_requests, [{}, {}])

    async def test_busy_and_missing_extensions_skip_without_retry_or_free(self):
        from anima_webui.comfy import ComfyCleanupSkipped

        for status in (404, 405, 409, 501):
            with self.subTest(status=status):
                self.cleanup_status = status
                self.cleanup_result = None  # Standard ComfyUI unknown routes are not JSON.
                before = len(self.cleanup_requests)
                with self.assertRaisesRegex(ComfyCleanupSkipped, "忙碌" if status == 409 else "重启 ComfyUI"):
                    await self.client.cleanup_memory()
                self.assertEqual(len(self.cleanup_requests), before + 1)

    async def test_cleanup_http_failure_is_not_retried(self):
        for status in (400, 500, 503):
            with self.subTest(status=status):
                self.cleanup_status = status
                before = len(self.cleanup_requests)
                with self.assertRaisesRegex(ComfyError, str(status)):
                    await self.client.cleanup_memory()
                self.assertEqual(len(self.cleanup_requests), before + 1)

    async def test_cleanup_never_treats_an_acknowledgement_as_completion(self):
        for result in (None, {}, {"status": "requested"}, {"status": True}, {"status": "skipped"}, []):
            with self.subTest(result=result):
                self.cleanup_result = result
                before = len(self.cleanup_requests)
                with self.assertRaises(ComfyError):
                    await self.client.cleanup_memory()
                self.assertEqual(len(self.cleanup_requests), before + 1)

    async def test_idle_check_requires_both_valid_empty_queues(self):
        self.assertTrue(await self.client.queue_idle())
        for key in ("queue_running", "queue_pending"):
            self.queue = {"queue_running": [], "queue_pending": []}
            self.queue[key] = [[0, "other-client-job"]]
            self.assertFalse(await self.client.queue_idle())
        for invalid in ({}, {"queue_running": [], "queue_pending": None},
                        {"queue_running": [[0]], "queue_pending": []},
                        {"queue_running": [], "queue_pending": ""}):
            self.queue = invalid
            with self.subTest(queue=invalid), self.assertRaises(ComfyError):
                await self.client.queue_idle()


class LoraPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        self.preview_body = self.image_bytes("WEBP")
        self.preview_content_type = "image/webp"

        async def object_info(request):
            return web.json_response(
                {"LoraLoader": {"input": {"required": {"lora_name": [["风格\\one.safetensors"]]}}}}
            )

        async def manager_list(request):
            return web.json_response(
                {
                    "items": [
                        {
                            "file_path": "F:/comfyui/models/loras/风格/one.safetensors",
                            "folder": "风格",
                            "base_model": "Anima",
                            "preview_url": "/api/lm/previews?path=one",
                            "civitai": {"trainedWords": ["@one"]},
                        }
                    ],
                    "total_pages": 1,
                    "page": 1,
                    "page_size": 100,
                    "total": 1,
                }
            )

        async def preview(request):
            headers = {"Cache-Control": "private, max-age=90"}
            if self.preview_content_type is not None:
                headers["Content-Type"] = self.preview_content_type
            return web.Response(body=self.preview_body, headers=headers)

        async def preview_headers(request, response):
            if request.path == "/api/lm/previews" and self.preview_content_type is None:
                response.headers.pop("Content-Type", None)

        app.on_response_prepare.append(preview_headers)

        async def roots(request):
            return web.json_response({"success": True, "roots": ["F:/comfyui/models/loras"]})

        app.router.add_get("/object_info", object_info)
        app.router.add_get("/api/lm/loras/list", manager_list)
        app.router.add_get("/api/lm/loras/roots", roots)
        app.router.add_get("/api/lm/previews", preview)
        self.server = TestServer(app)
        await self.server.start_server()
        self.client = ComfyClient(f"http://127.0.0.1:{self.server.port}")

    @staticmethod
    def image_bytes(image_format):
        output = BytesIO()
        Image.new("RGB", (4, 4), (30, 60, 90)).save(output, format=image_format)
        return output.getvalue()

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()

    async def test_preview_is_loaded_only_for_inventory_filename(self):
        body, content_type, cache_control = await self.client.lora_preview(
            "风格/one.safetensors"
        )
        self.assertEqual(body, self.preview_body)
        self.assertEqual(content_type, "image/webp")
        self.assertEqual(cache_control, "private, max-age=90")

        with self.assertRaises(WorkflowError):
            await self.client.lora_preview("../one.safetensors")
        with self.assertRaises(KeyError):
            await self.client.lora_preview("missing.safetensors")

    async def test_generic_or_missing_content_type_uses_real_raster_format(self):
        for image_format, expected_type in (
            ("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp"),
            ("GIF", "image/gif"), ("AVIF", "image/avif"),
        ):
            self.preview_body = self.image_bytes(image_format)
            for content_type in (None, "", "application/octet-stream", "Application/Octet-Stream; charset=binary"):
                with self.subTest(image_format=image_format, content_type=content_type):
                    self.preview_content_type = content_type
                    body, actual_type, cache_control = await self.client.lora_preview("风格/one.safetensors")
                    self.assertEqual(body, self.preview_body)
                    self.assertEqual(actual_type, expected_type)
                    self.assertEqual(cache_control, "private, max-age=90")

    async def test_generic_content_type_rejects_unknown_active_and_broken_content(self):
        self.preview_content_type = "application/octet-stream"
        for body in (
            b"", b"unknown data", b"<html><script>alert(1)</script></html>",
            b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
            b"RIFF\x08\x00\x00\x00WEBPVP8 ", self.image_bytes("PNG")[:-15],
        ):
            with self.subTest(body=body[:20]):
                self.preview_body = body
                with self.assertRaisesRegex(ComfyError, "LoRA 预览格式不支持"):
                    await self.client.lora_preview_asset("/api/lm/previews?path=one")

    async def test_explicit_supported_types_keep_existing_passthrough_behavior(self):
        self.preview_body = b"existing preview body"
        for content_type in (
            "image/png", "image/jpeg", "image/webp", "image/gif", "image/avif",
            "video/mp4", "video/webm", "image/webp; charset=binary",
        ):
            with self.subTest(content_type=content_type):
                self.preview_content_type = content_type
                body, actual_type, cache_control = await self.client.lora_preview_asset("/api/lm/previews?path=one")
                self.assertEqual((body, actual_type, cache_control),
                                 (self.preview_body, content_type, "private, max-age=90"))

    async def test_explicit_unsupported_type_is_not_overridden_by_image_bytes(self):
        for content_type in ("text/html", "image/svg+xml", "application/json"):
            with self.subTest(content_type=content_type):
                self.preview_content_type = content_type
                with self.assertRaisesRegex(ComfyError, "LoRA 预览格式不支持"):
                    await self.client.lora_preview_asset("/api/lm/previews?path=one")

    async def test_preview_path_and_missing_asset_rules_are_unchanged(self):
        for preview in ("https://example.invalid/preview", "//example.invalid/preview", "relative/preview"):
            with self.subTest(preview=preview), self.assertRaisesRegex(ComfyError, "地址无效"):
                await self.client.lora_preview_asset(preview)
        with self.assertRaises(KeyError):
            await self.client.lora_preview_asset("/missing-preview")


class FakeInventoryClient(ComfyClient):
    def __init__(self):
        super().__init__()

    async def object_info(self):
        return {
            "LoraLoader": {"input": {"required": {"lora_name": [["风格\\one.safetensors"]]}}},
            "UNETLoader": {"input": {"required": {"unet_name": [["model.safetensors"]]}}},
            "UpscaleModelLoader": {
                "input": {"required": {"model_name": ["COMBO", {"options": ["upscale.pth"]}]}}
            },
            "easy hiresFix": {"input": {"required": {"model_name": [["upscale.pth"]]}}},
            "KSampler": {
                "input": {
                    "required": {
                        "sampler_name": [["er_sde", "euler"]],
                        "scheduler": [["simple", "karras"]],
                    }
                }
            },
        }

    async def _json(self, method, path, **kwargs):
        if path.startswith("/object_info/"):
            node_name = path.rsplit("/", 1)[-1]
            return {node_name: (await self.object_info())[node_name]}
        if path == "/api/lm/loras/roots":
            return {"success": True, "roots": ["F:/comfyui/models/loras"]}
        if path.startswith("/api/lm/loras/list?"):
            return {"items": [{"file_path": "F:/comfyui/models/loras/风格/one.safetensors", "base_model": "Anima"}], "total_pages": 1}
        raise ComfyError("unexpected")


class InventoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_workflow_schemas_only_include_requested_nodes_and_reject_unreadable_inputs(self):
        class SchemaPeer(FakeInventoryClient):
            async def object_info(self):
                return {
                    "Sampler": {"input": {"required": {"model": ["MODEL"]}, "optional": {"flag": ["BOOLEAN"]}}},
                    "Other": {"input": {"required": {"image": [["private.png"]]}}},
                    "Broken": {"input": {"required": ["malformed"]}},
                }
        peer = SchemaPeer()
        self.assertEqual(await peer.workflow_schemas({"Sampler", "Absent"}), {
            "Sampler": {"required": {"model": ["MODEL"]}, "optional": {"flag": ["BOOLEAN"]}},
        })
        with self.assertRaisesRegex(ComfyError, "Broken"):
            await peer.workflow_schemas({"Broken"})

    async def test_basic_resources_work_without_optional_upscaler(self):
        class NoUpscaler(FakeInventoryClient):
            async def object_info(self):
                result = await super().object_info()
                result["UpscaleModelLoader"] = {"input": {"required": {"model_name": [[]]}}}
                result["easy hiresFix"] = {"input": {"required": {"model_name": [[]]}}}
                return result

        resources = await NoUpscaler().resource_inventory()
        self.assertEqual(resources["upscale_models"], [])
        self.assertEqual(resources["models"], ["model.safetensors"])

    async def test_lora_inventory_deduplicates_path_separators(self):
        client = FakeInventoryClient()
        inventory = await client.lora_inventory()
        self.assertEqual(inventory["count"], 1)
        self.assertEqual(inventory["items"][0]["filename"], "风格\\one.safetensors")
        self.assertEqual(inventory["items"][0]["normalized_path"], "风格/one.safetensors")
        self.assertEqual(inventory["items"][0]["folder"], "风格")
        self.assertEqual(inventory["items"][0]["metadata_source"], "lora-manager")
        self.assertTrue(inventory["items"][0]["trigger_metadata_available"])
        self.assertEqual(inventory["items"][0]["model_profile"], "anima")

    async def test_lora_manager_metadata_is_paginated_matched_and_normalized(self):
        class ManagerClient(FakeInventoryClient):
            async def _json(self, method, path, **kwargs):
                if path.startswith("/api/lm/loras/list"):
                    page = 2 if "page=2" in path else 1
                    return {
                        "items": [{"file_path": "F:/comfyui/models/loras/stale.safetensors", "base_model": "Anima"}]
                        if page == 2
                        else [
                            {
                                "model_name": "One Model",
                                "base_model": "Anima",
                                "file_path": "F:/comfyui/models/loras/风格/one.safetensors",
                                "folder": "风格",
                                "file_size": 123,
                                "preview_url": "/api/lm/previews?path=one",
                                "preview_nsfw_level": 2,
                                "civitai": {
                                    "trainedWords": [" @One ", "@one", "", None, "second"]
                                },
                            }
                        ],
                        "total_pages": 2,
                    }
                return await super()._json(method, path, **kwargs)

        inventory = await ManagerClient().lora_inventory()
        self.assertEqual(inventory["count"], 1)
        item = inventory["items"][0]
        self.assertEqual(item["display_name"], "One Model")
        self.assertEqual(item["preview"], "/api/lm/previews?path=one")
        self.assertEqual(item["trigger_words"], ["@One", "second"])
        self.assertEqual(item["metadata_source"], "lora-manager")
        self.assertTrue(item["trigger_metadata_available"])
        self.assertEqual(item["size"], 123)

    async def test_resource_inventory_reads_live_choices(self):
        resources = await FakeInventoryClient().resource_inventory()
        self.assertEqual(
            resources,
            {
                "models": ["model.safetensors"],
                "upscale_models": ["upscale.pth"],
                "samplers": ["er_sde", "euler"],
                "schedulers": ["simple", "karras"],
            },
        )


class ManagerClassificationApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = Counter()
        self.requests = []
        self.info = {
            "LoraLoader": {"input": {"required": {"lora_name": [["style\\one.safetensors"]]}}},
            "UNETLoader": {"input": {"required": {"unet_name": [["model.safetensors"]]}}},
        }
        self.items = {
            "loras": [{"file_path": "F:/models/loras/style/one.safetensors", "base_model": "Anima"}],
            "checkpoints": [
                {"file_path": "F:/models/checkpoints/model.safetensors", "base_model": "Anima"},
                {"file_path": "F:/models/diffusion_models/model.safetensors", "base_model": "Krea 2 Turbo"},
            ],
        }
        self.overrides = {}

        async def handler(request):
            self.calls[request.path] += 1
            self.requests.append((request.method, request.path_qs))
            key = request.path + (f"?page={request.query['page']}" if "page" in request.query else "")
            if key in self.overrides:
                value = self.overrides[key]
                if isinstance(value, web.Response):
                    return value
                return web.json_response(value)
            if request.path == "/object_info":
                return web.json_response(self.info)
            if request.path.startswith("/object_info/"):
                node_name = request.path.rsplit("/", 1)[-1]
                return web.json_response({node_name: self.info[node_name]} if node_name in self.info else {})
            if request.path == "/api/lm/loras/roots":
                return web.json_response({"success": True, "roots": ["F:/models/loras"]})
            if request.path == "/api/lm/checkpoints/unet_roots":
                return web.json_response({"success": True, "roots": ["F:/models/diffusion_models", "F:/models/unet"]})
            if request.path in {"/api/lm/loras/list", "/api/lm/checkpoints/list"}:
                values = self.items[request.path.split("/")[-2]]
                return web.json_response({"items": values, "total": len(values), "page": 1, "page_size": 100, "total_pages": 1 if values else 0})
            return web.Response(status=404, text="Not Found")

        app = web.Application()
        app.router.add_get("/{path:.*}", handler)
        self.server = TestServer(app)
        await self.server.start_server()
        self.client = ComfyClient(f"http://127.0.0.1:{self.server.port}")

    async def asyncTearDown(self):
        await self.client.close()
        await self.server.close()

    async def test_both_inventories_use_plugin_and_real_loader_names(self):
        models = await self.client.resource_classifications("models")
        loras = await self.client.lora_inventory()
        self.assertEqual(models["source"], "lora-manager")
        self.assertEqual(models["manager_url"], self.client.base_url + "/checkpoints")
        self.assertEqual(loras["manager_url"], self.client.base_url + "/loras")
        self.assertEqual(models["items"][0]["model_profile"], "krea2")
        self.assertEqual(loras["items"][0]["name"], "style/one.safetensors")
        self.assertEqual(await self.client.lora_filenames(), ["style\\one.safetensors"])
        self.assertEqual(self.calls["/object_info"], 0)
        self.assertEqual(self.calls["/object_info/LoraLoader"], 1)
        self.assertEqual(self.calls["/object_info/UNETLoader"], 1)
        self.assertFalse(any("anima-tools" in path or "scan" in path or "health-check" in path for path in self.calls))

    async def test_explicit_scan_only_calls_local_full_rebuild_and_requires_a_completion_receipt(self):
        for kind, prefix in (("models", "checkpoints"), ("loras", "loras")):
            path = f"/api/lm/{prefix}/scan"
            self.overrides[path] = {"status": "success"}
            await self.client.scan_resources(kind)
            self.assertEqual(self.requests, [("GET", path + "?full_rebuild=true")])
            self.requests.clear()
        for payload, code in (
            ({"success": True}, "scan_failed"), ({"status": "started"}, "scan_failed"),
            ({"status": "success", "error": "disk full"}, "scan_failed"),
            ({"status": "cancelled"}, "scan_cancelled"), (web.Response(status=404), "scan_unavailable"),
            (web.json_response({"status": "success"}, status=302, headers={"Location": "/follow-me"}), "scan_failed"),
        ):
            with self.subTest(payload=payload):
                self.overrides[path] = payload
                with self.assertRaises(ComfyError) as caught:
                    await self.client.scan_resources("loras")
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.requests, [("GET", path + "?full_rebuild=true")] * 6)
        with self.assertRaises(ValueError):
            await self.client.scan_resources("other")

    async def test_post_scan_read_does_not_reuse_a_refresh_already_in_flight(self):
        path = "/api/lm/checkpoints/scan"
        self.overrides[path] = {"status": "success"}
        before, release = asyncio.Event(), asyncio.Event()
        received = asyncio.Event()
        request = self.client._json
        original = self.client._manager_inventory

        async def capture(method, url, **options):
            result = await request(method, url, **options)
            if url.startswith(path):
                received.set()
            return result

        async def slow(prefix):
            rows = await original(prefix)
            if not before.is_set():
                before.set()
                await release.wait()
            return rows

        self.client._manager_inventory = slow
        self.client._json = capture
        earlier = asyncio.create_task(self.client.resource_classifications("models", refresh=True))
        await asyncio.wait_for(before.wait(), 5)
        self.items["checkpoints"][1]["base_model"] = "Anima"

        async def scan_and_read():
            await self.client.scan_resources("models")
            return await self.client.resource_classifications("models", refresh=True)

        current = asyncio.create_task(scan_and_read())
        try:
            await asyncio.wait_for(received.wait(), 5)
        finally:
            release.set()
        self.assertEqual((await earlier)["items"][0]["model_profile"], "krea2")
        self.assertEqual((await current)["items"][0]["model_profile"], "anima")
        self.assertEqual(self.calls["/api/lm/checkpoints/list"], 2)

    async def test_all_pages_are_read_before_matching(self):
        values = [{"file_path": f"F:/models/loras/unused/{i}.safetensors", "base_model": "Pony"} for i in range(100)]
        self.overrides["/api/lm/loras/list?page=1"] = {"items": values, "total": 101, "page": 1, "page_size": 100, "total_pages": 2}
        self.overrides["/api/lm/loras/list?page=2"] = {"items": self.items["loras"], "total": 101, "page": 2, "page_size": 100, "total_pages": 2}
        result = await self.client.lora_inventory()
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["model_profile"], "anima")
        self.assertEqual(self.calls["/api/lm/loras/list"], 2)

    async def test_classification_generation_only_changes_after_successful_refresh(self):
        self.assertEqual(self.client.classification_generation("loras"), 0)
        await self.client.lora_inventory()
        self.assertEqual(self.client.classification_generation("loras"), 1)
        await self.client.lora_inventory()
        self.assertEqual(self.client.classification_generation("loras"), 1)
        await self.client.lora_inventory(refresh=True)
        self.assertEqual(self.client.classification_generation("loras"), 2)
        self.overrides['/api/lm/loras/list?page=1'] = web.Response(status=503)
        with self.assertRaises(ComfyError):
            await self.client.lora_inventory(refresh=True)
        self.assertEqual(self.client.classification_generation("loras"), 2)
        self.assertEqual(self.client.classification_generation("models"), 0)

    async def test_missing_plugin_routes_are_explicit_errors_without_fallback(self):
        for path in ("/api/lm/loras/roots", "/api/lm/loras/list?page=1", "/api/lm/checkpoints/unet_roots"):
            with self.subTest(path=path):
                self.overrides = {path: web.Response(status=404, text="Not Found")}
                with self.assertRaisesRegex(ComfyError, "LoRA Manager.*404"):
                    await self.client.resource_classifications("models" if "checkpoints" in path else "loras", refresh=True)

    async def test_page_failure_rejects_entire_inventory(self):
        self.overrides["/api/lm/loras/list?page=1"] = {"items": self.items["loras"], "total_pages": 2}
        self.overrides["/api/lm/loras/list?page=2"] = web.Response(status=503, text="not ready")
        with self.assertRaisesRegex(ComfyError, "LoRA Manager.*503"):
            await self.client.lora_inventory()
        self.assertNotIn("loras", self.client._classification_cache)

    async def test_malformed_pagination_is_rejected(self):
        good = {"items": self.items["loras"], "total_pages": 1}
        for payload in (
            {**good, "items": {}}, {**good, "items": ["invalid"]},
            {**good, "items": [{"file_path": "relative.safetensors"}]},
            {**good, "total_pages": "1"}, {**good, "total_pages": True},
            {**good, "total_pages": -1}, {**good, "total_pages": 0},
            {**good, "page": 2}, {**good, "page_size": 1},
            {**good, "total": 2}, {**good, "total": True},
            {"items": [], "total_pages": 2},
        ):
            with self.subTest(payload=payload):
                self.overrides["/api/lm/loras/list?page=1"] = payload
                with self.assertRaisesRegex(ComfyError, "LoRA Manager"):
                    await self.client.lora_inventory(refresh=True)

    async def test_repeated_or_changed_pages_are_rejected(self):
        self.overrides["/api/lm/loras/list?page=1"] = {"items": self.items["loras"], "total_pages": 2}
        for page_two in (
            {"items": self.items["loras"], "total_pages": 2},
            {"items": self.items["loras"], "total_pages": 3},
            {"items": [], "total_pages": 2},
        ):
            with self.subTest(page_two=page_two):
                self.overrides["/api/lm/loras/list?page=2"] = page_two
                with self.assertRaisesRegex(ComfyError, "LoRA Manager"):
                    await self.client.lora_inventory(refresh=True)

    async def test_invalid_roots_and_loader_info_are_rejected(self):
        for payload in ({"roots": []}, {"success": False, "roots": []}, {"success": True, "roots": "F:/loras"}, {"success": True, "roots": [None]}):
            with self.subTest(payload=payload):
                self.overrides["/api/lm/loras/roots"] = payload
                with self.assertRaisesRegex(ComfyError, "LoRA Manager"):
                    await self.client.lora_inventory(refresh=True)
        self.overrides.clear()
        for node in ({}, {"input": []}, {"input": {"required": {"lora_name": [[123]]}}}):
            with self.subTest(node=node):
                self.info["LoraLoader"] = node
                with self.assertRaisesRegex(ComfyError, "LoraLoader"):
                    await self.client.lora_inventory(refresh=True)

    async def test_empty_plugin_cache_does_not_assign_unknown_loader_choices(self):
        self.items["loras"] = []
        result = await self.client.lora_inventory()
        self.assertEqual(result["items"][0]["classification_status"], "unindexed")
        self.assertIsNone(result["items"][0]["model_profile"])

    async def test_empty_loader_inventory_is_valid_and_not_filled_by_plugin(self):
        self.info["LoraLoader"]["input"]["required"]["lora_name"] = [[]]
        self.assertEqual((await self.client.lora_inventory())["items"], [])

    async def test_combo_options_are_supported(self):
        self.info["UNETLoader"]["input"]["required"]["unet_name"] = ["COMBO", {"options": ["model.safetensors"]}]
        result = await self.client.resource_classifications("models")
        self.assertEqual(result["items"][0]["model_profile"], "krea2")

    async def test_classification_cache_is_shared_with_lora_inventory_and_refreshes_both_sources(self):
        first = await self.client.lora_inventory()
        self.assertIs(await self.client.resource_classifications("loras"), first)
        self.items["loras"][0]["base_model"] = "Krea 2"
        self.assertEqual((await self.client.lora_inventory())["items"][0]["model_profile"], "anima")
        self.info["LoraLoader"]["input"]["required"]["lora_name"][0].append("new.safetensors")
        refreshed = await self.client.resource_classifications("loras", refresh=True)
        self.assertEqual(refreshed["items"][0]["model_profile"], "krea2")
        self.assertEqual(refreshed["items"][1]["classification_status"], "unindexed")
        self.assertIs(await self.client.lora_inventory(), refreshed)
        self.assertEqual(self.calls["/object_info/LoraLoader"], 2)
        self.assertEqual(self.calls["/object_info"], 0)
        self.assertEqual(self.calls["/api/lm/loras/list"], 2)

    async def test_node_endpoint_falls_back_only_when_explicitly_unsupported(self):
        self.overrides["/object_info/LoraLoader"] = web.Response(status=404, text="Not Found")
        self.assertEqual((await self.client.lora_inventory())["count"], 1)
        await self.client.lora_inventory(refresh=True)
        self.assertEqual(self.calls["/object_info/LoraLoader"], 1)
        self.assertEqual(self.calls["/object_info"], 2)

    async def test_failed_or_malformed_node_endpoint_does_not_silently_fall_back(self):
        for response in (web.Response(status=503, text="busy"), {}, {"LoraLoader": {}}):
            with self.subTest(response=response):
                self.overrides["/object_info/LoraLoader"] = response
                with self.assertRaises(ComfyError):
                    await self.client.lora_inventory(refresh=True)
        self.assertEqual(self.calls["/object_info"], 0)

    async def test_concurrent_forced_refreshes_share_one_fetch_and_survive_waiter_cancellation(self):
        await self.client.lora_inventory()
        started, release = asyncio.Event(), asyncio.Event()
        original = self.client._json

        async def delayed(method, path, **kwargs):
            if path == "/object_info/LoraLoader":
                started.set()
                await release.wait()
            return await original(method, path, **kwargs)

        self.client._json = delayed
        first = asyncio.create_task(self.client.lora_inventory(refresh=True))
        await asyncio.wait_for(started.wait(), 2)
        others = [asyncio.create_task(self.client.lora_inventory(refresh=True)) for _ in range(8)]
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        results = await asyncio.gather(*others)
        self.assertTrue(all(result is results[0] for result in results))
        self.assertEqual(self.calls["/object_info/LoraLoader"], 2)
        self.assertEqual(self.calls["/api/lm/loras/list"], 2)

    async def test_expired_cache_reloads_and_failed_refresh_does_not_return_stale_classification(self):
        await self.client.lora_inventory()
        _, result = self.client._classification_cache["loras"]
        self.client._classification_cache["loras"] = (-10.0, result)
        self.items["loras"][0]["base_model"] = "Krea 2"
        self.assertEqual((await self.client.lora_inventory())["items"][0]["model_profile"], "krea2")
        self.overrides["/api/lm/loras/roots"] = web.Response(status=500, text="broken")
        with self.assertRaisesRegex(ComfyError, "LoRA Manager"):
            await self.client.lora_inventory(refresh=True)
        with self.assertRaisesRegex(ComfyError, "LoRA Manager"):
            await self.client.lora_inventory()

    async def test_refresh_waits_for_older_fetch_and_remains_the_cached_result(self):
        started, release = asyncio.Event(), asyncio.Event()
        original = self.client._json

        async def delayed(method, path, **kwargs):
            payload = await original(method, path, **kwargs)
            if path.startswith("/api/lm/loras/list?") and not started.is_set():
                started.set()
                await release.wait()
            return payload

        self.client._json = delayed
        old_request = asyncio.create_task(self.client.lora_inventory())
        await asyncio.wait_for(started.wait(), 2)
        self.items["loras"][0]["base_model"] = "Krea 2"
        refresh_request = asyncio.create_task(self.client.lora_inventory(refresh=True))
        await asyncio.sleep(0)
        self.assertFalse(refresh_request.done())
        release.set()
        old, fresh = await asyncio.gather(old_request, refresh_request)
        self.assertEqual(old["items"][0]["model_profile"], "anima")
        self.assertEqual(fresh["items"][0]["model_profile"], "krea2")
        self.assertIs(await self.client.lora_inventory(), fresh)
        self.assertEqual(self.calls["/api/lm/loras/list"], 2)

    async def test_old_object_info_cannot_overwrite_refreshed_object_cache(self):
        started, release = asyncio.Event(), asyncio.Event()
        original = self.client._json

        async def delayed(method, path, **kwargs):
            payload = await original(method, path, **kwargs)
            if path == "/object_info" and not started.is_set():
                started.set()
                await release.wait()
            return payload

        self.client._json = delayed
        old_request = asyncio.create_task(self.client.object_info())
        await asyncio.wait_for(started.wait(), 2)
        self.info["LoraLoader"]["input"]["required"]["lora_name"][0].append("new.safetensors")
        fresh = await self.client.lora_inventory(refresh=True)
        self.assertEqual(fresh["count"], 2)
        release.set()
        await old_request
        info = await self.client.object_info()
        self.assertEqual(info["LoraLoader"]["input"]["required"]["lora_name"][0], ["style\\one.safetensors", "new.safetensors"])


class WaitForHistoryTests(unittest.IsolatedAsyncioTestCase):
    def make_client(self, history_responses, queued=False):
        client = ComfyClient(poll_interval=0.001)
        calls = {"history": 0}

        async def fake_json(method, path, **kwargs):
            if path.startswith("/history/"):
                calls["history"] += 1
                index = min(calls["history"] - 1, len(history_responses) - 1)
                return history_responses[index]
            if path == "/queue":
                return {
                    "queue_running": [[0, "prompt-1"]] if queued else [],
                    "queue_pending": [],
                }
            raise AssertionError(f"unexpected request: {path}")

        client._json = fake_json
        return client

    async def test_abort_raises_before_polling(self):
        # 回归 #P1-3:停止请求应在轮询循环内立即生效。
        client = ComfyClient(poll_interval=0.001)

        async def unexpected(method, path, **kwargs):
            raise AssertionError("收到停止请求后不应继续发起请求")

        client._json = unexpected
        with self.assertRaises(ComfyAborted):
            await client.wait_for_history("prompt-1", should_abort=lambda: True)

    async def test_vanished_prompt_times_out_instead_of_hanging(self):
        # 回归 #P1-3:任务既不在 history 也不在队列(历史被清空/ComfyUI 重启)时,
        # 必须在 missing_timeout 内报错,而不是永久卡死批次。
        client = self.make_client([{}], queued=False)
        with self.assertRaisesRegex(ComfyError, "找不到该任务"):
            await client.wait_for_history("prompt-1", missing_timeout=0.05)

    async def test_queued_prompt_keeps_waiting_until_history_appears(self):
        entry = {"outputs": {}, "status": {"status_str": "success", "completed": True}}
        client = self.make_client([{}, {}, {}, {"prompt-1": entry}], queued=True)
        result = await client.wait_for_history("prompt-1", missing_timeout=0.01)
        self.assertEqual(result, entry)

    async def test_error_status_raises_comfy_error(self):
        entry = {"status": {"status_str": "error", "messages": ["boom"]}}
        client = self.make_client([{"prompt-1": entry}])
        with self.assertRaisesRegex(ComfyError, "执行失败"):
            await client.wait_for_history("prompt-1")


class PositivePromptTests(unittest.TestCase):
    def test_rebuilds_prompt_when_history_contains_connection_placeholder(self):
        entry = {
            "prompt": [0, 0, {}, {"extra_pnginfo": {
                "anima_prompt": {"42": {"positive": "quality, ['60', 0], "}},
                "anima_prompt_composer": {"60": {"resolved_prompt": "character, pose, "}},
                "anima_random_webui": {"settings": {
                    "quality_prompt": "quality",
                    "manual_artist": "artist, @second",
                    "extra_prompt": "lighting",
                }},
            }}],
        }
        self.assertEqual(extract_positive_prompt(entry), "quality, @artist, @second, character, pose, lighting, ")

    def test_rebuild_includes_fixed_categories_without_repeating_extra_prompt(self):
        entry = {
            "prompt": [0, 0, {}, {"extra_pnginfo": {
                "anima_prompt": {"42": {"positive": "quality, ['60', 0], "}},
                "anima_prompt_composer": {"60": {"resolved_prompt": "lighting, "}},
                "anima_random_webui": {"settings": {
                    "quality_prompt": "quality",
                    "manual_artist": "",
                    "random_character": False,
                    "random_clothing": False,
                    "random_pose": False,
                    "random_background": False,
                    "fixed_character": "hero",
                    "fixed_clothing": "red coat",
                    "fixed_pose": "standing",
                    "fixed_background": "city",
                    "extra_prompt": "lighting",
                }},
            }}],
        }

        self.assertEqual(
            extract_positive_prompt(entry),
            "quality, hero, red coat, standing, city, lighting, ",
        )


class ImageExtractionTests(unittest.TestCase):
    def test_ignores_temporary_preview_images(self):
        entry = {
            "outputs": {
                "save": {"images": [{"filename": "final.png", "type": "output"}]},
                "preview": {"images": [{"filename": "preview.png", "type": "temp"}]},
                "legacy": {"images": [{"filename": "legacy.png"}]},
            }
        }
        self.assertEqual(
            [image["filename"] for image in extract_images(entry)],
            ["final.png", "legacy.png"],
        )


if __name__ == "__main__":
    unittest.main()
