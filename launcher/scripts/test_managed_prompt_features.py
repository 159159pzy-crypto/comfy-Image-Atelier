"""Exercise prompt rewrite and local image tagging on an isolated managed runtime."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
import time
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from PIL import Image, ImageDraw


OPENER = build_opener(ProxyHandler({}))
MODEL = "atelier-acceptance-fixture"
PROMPT = {"title": "Library crop", "subtitle": "Midday light", "prompt": "a quiet library in midday light"}


class FixtureProvider(BaseHTTPRequestHandler):
    calls = 0
    stream_calls = 0

    def log_message(self, *args) -> None:
        pass

    def send_body(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data: dict) -> None:
        self.send_body(json.dumps(data).encode(), "application/json")

    def do_GET(self) -> None:
        if self.path != "/v1/models":
            self.send_error(404)
            return
        self.send_json({"object": "list", "data": [{"id": MODEL, "object": "model"}]})

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("model") != MODEL or not body.get("messages"):
            self.send_error(400)
            return
        type(self).calls += 1
        metadata = {"id": "chatcmpl-atelier-test", "created": 0, "model": MODEL}
        content = json.dumps(PROMPT)
        if body.get("stream"):
            type(self).stream_calls += 1
            chunks = [({"role": "assistant"}, None), ({"content": content}, None), ({}, "stop")]
            events = ["data: " + json.dumps({**metadata, "object": "chat.completion.chunk",
                                           "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]})
                      for delta, reason in chunks]
            events.append("data: [DONE]")
            self.send_body(("\n\n".join(events) + "\n\n").encode(), "text/event-stream")
            return
        self.send_json({**metadata, "object": "chat.completion",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 32, "completion_tokens": 20, "total_tokens": 52}})


def http(url: str, method: str = "GET", data: dict | bytes | None = None, content_type: str = "application/json") -> dict:
    payload = json.dumps(data).encode() if isinstance(data, dict) else data
    with OPENER.open(Request(url, payload, {"Content-Type": content_type}, method=method), timeout=45) as response:
        return json.load(response)


def check_loopback(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Acceptance requires an explicit IPv4 loopback URL and port.")
    return url.rstrip("/")


def finish_job(workbench: str, request: dict) -> dict:
    created = http(workbench + "/api/prompt-jobs", "POST", request)
    url = workbench + "/api/prompt-jobs/" + quote(created["id"], safe="")
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        job = http(url)
        if job["status"] == "completed":
            return job
        if job["status"] in ("error", "failed", "cancelled", "interrupted", "stopped"):
            raise RuntimeError(f"{request['kind']} ended as {job['status']}: {job.get('error', '')}")
        time.sleep(1)
    raise TimeoutError(f"{request['kind']} did not finish")


def main() -> None:
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--comfy", required=True, type=check_loopback)
    args.add_argument("--workbench", required=True, type=check_loopback)
    args.add_argument("--workspace", required=True, type=Path)
    config = args.parse_args()
    root = config.workspace.resolve()
    owner = root / "owner.txt"
    if not owner.is_file() or owner.read_text(encoding="utf-8-sig").strip() != "Comfy Image Atelier onboarding acceptance 20261031 v1":
        raise ValueError("An owned onboarding acceptance workspace is required.")
    stats = http(config.comfy + "/system_stats")["system"]
    if Path(stats["argv"][0]).resolve() != (root / "ComfyUI" / "main.py").resolve():
        raise ValueError("ComfyUI does not belong to this acceptance workspace.")
    workbench = config.workbench
    health = http(workbench + "/api/launcher-health")
    if health["comfy_url"].rstrip("/") != config.comfy or not Path(health["data_dir"]).resolve().is_relative_to(root):
        raise ValueError("Workbench points at a different ComfyUI.")

    node = http(config.comfy + "/object_info/PromptExpand")["PromptExpand"]
    plugin = node["python_module"].split(".")[1]
    service_url = config.comfy + "/" + quote(plugin, safe="") + "/api/services"
    provider = ThreadingHTTPServer(("127.0.0.1", 0), FixtureProvider)
    thread = Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    try:
        service = http(service_url, "POST", {"type": "openai_compatible", "name": "Acceptance " + uuid4().hex[:10],
                                            "base_url": f"http://127.0.0.1:{provider.server_port}/v1",
                                            "api_key": "local-acceptance-fixture"})
        service_id = service["service_id"]
        service_endpoint = service_url + "/" + quote(service_id, safe="")
        try:
            http(service_endpoint + "/models", "POST", {"model_type": "llm", "model_name": MODEL,
                                                           "temperature": 0.7, "top_p": 0.9, "max_tokens": 512})
            rewrite = finish_job(workbench, {"kind": "rewrite", "model_profile": "anima", "source_text": "A daylight library",
                                             "service_id": service_id, "model_name": MODEL,
                                             "template_id": "builtin:rewrite:anima:cinematic"})
            if rewrite["result"]["pool_item"] != PROMPT or FixtureProvider.stream_calls < 1:
                raise RuntimeError("The real rewrite path did not consume the fixture response.")
        finally:
            http(service_endpoint, "DELETE")
    finally:
        provider.shutdown()
        provider.server_close()
        thread.join(timeout=5)

    image = Image.new("RGB", (320, 320), "#87bce0")
    drawing = ImageDraw.Draw(image)
    drawing.rectangle((0, 230, 320, 320), fill="#76ab55")
    drawing.rectangle((115, 136, 215, 242), fill="#e4bd71")
    drawing.polygon([(94, 142), (165, 82), (235, 142)], fill="#ae4d32")
    drawing.rectangle((154, 184, 181, 243), fill="#87532f")
    with io.BytesIO() as encoded:
        image.save(encoded, format="PNG")
        image_bytes = encoded.getvalue()
    boundary = uuid4().hex
    start = f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="atelier-test.png"\r\nContent-Type: image/png\r\n\r\n'.encode()
    image_asset = http(workbench + "/api/prompt-images", "POST", start + image_bytes + f"\r\n--{boundary}--\r\n".encode(),
                       "multipart/form-data; boundary=" + boundary)
    model = "pixai-tagger-v0.9-timm"
    reverse = finish_job(workbench, {"kind": "reverse", "method": "tagger", "model_profile": "anima",
                                     "image_id": image_asset["id"], "tagger": {"model": model, "general_threshold": 0.15}})
    tagged = reverse["result"]
    if tagged["method"] != "tagger" or tagged["recognition"]["model"] != model or not tagged["text"].strip():
        raise RuntimeError("The local Timm vision model produced no tags.")

    evidence = root / "evidence" / "managed-prompt-features.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(json.dumps({"assistant": {"provider": "loopback protocol fixture", "requests": FixtureProvider.calls,
                                                   "stream_requests": FixtureProvider.stream_calls,
                                                   "job": rewrite["id"], "result": rewrite["result"]},
                                    "reverse": {"model": model, "job": reverse["id"], "result": reverse["result"],
                                                "input_sha256": hashlib.sha256(image_bytes).hexdigest()}},
                                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Managed prompt rewrite and real local Timm image tagging passed.")


if __name__ == "__main__":
    main()
