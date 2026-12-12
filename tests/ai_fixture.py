"""Local HTTP fixture. Never contacts a third-party provider or user's configuration."""
import asyncio
import json
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer


class LocalProvider:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "ai" / "config.json"
        self.path.parent.mkdir(parents=True)
        self.requests = []
        self.block = None
        self.status = 200
        self.result = json.dumps({"title": "林间少女", "subtitle": "午后的柔和光线", "prompt": "expanded final prompt"})
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self.chat)
        app.router.add_post("/api/chat", self.chat)
        self.server = TestServer(app)
        self.service = {
            "id": "service_1", "name": "My provider", "type": "openai_compatible",
            "api_key_dpapi": "", "enable_advanced_params": True,
            "llm_models": [{"name": "test/model", "temperature": .55, "top_p": .85,
                            "max_tokens": 1400, "is_default": True}],
            "vlm_models": [{"name": "vision/model"}],
        }
        self.config = {
            "version": 1, "services": [self.service],
            "expand_prompts": {"expand_custom": {"name": "My template", "content": "Only the user's system instructions.",
                                                  "category": "Personal"}},
            "vision_prompts": {"vision_custom": {"name": "Visual template", "content": "Describe the picture."}},
        }

    async def start(self):
        await self.server.start_server()
        self.service["base_url"] = str(self.server.make_url("/"))
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.config), encoding="utf8")

    async def chat(self, request):
        payload = await request.json()
        self.requests.append((request.path, payload, request.headers.get("Authorization")))
        if self.block:
            await self.block.wait()
        if self.status != 200:
            return web.json_response({"error": "private-provider-secret"}, status=self.status)
        message = {"content": self.result}
        if request.path == "/api/chat":
            return web.json_response({"message": message, "done": True})
        return web.json_response({"choices": [{"message": message}]})

    async def submitted(self, count=1):
        async with asyncio.timeout(4):
            while len(self.requests) < count:
                await asyncio.sleep(.005)

    async def close(self):
        if self.block:
            self.block.set()
        await self.server.close()
