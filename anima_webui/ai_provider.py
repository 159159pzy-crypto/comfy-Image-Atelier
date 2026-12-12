"""Launcher-owned AI configuration and one-shot, non-streaming provider requests."""
from __future__ import annotations

import asyncio
import base64
import ctypes
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import aiohttp

from .http_security import strict_json_loads
from .workflow import WorkflowError


CONFIG_LIMIT = 16 * 1024 * 1024
RESPONSE_LIMIT = 2 * 1024 * 1024
INVALID_CONFIG = "AI 配置无效，请在启动器「设置 → 提示词助手」中检查服务与模型"
KEY_ERROR = "无法解密 AI 密钥，请在当前 Windows 用户的启动器中重新填写"


@dataclass(frozen=True)
class Provider:
    # This object is private to the process. Never put it in a job snapshot.
    service_id: str
    name: str
    kind: str
    base_url: str = field(repr=False)
    encrypted_key: str = field(repr=False)
    advanced: bool
    models: dict[str, dict[str, Any]]

    def public(self) -> dict[str, Any]:
        return {"id": self.service_id, "name": self.name, "type": self.kind,
                "models": [{"name": name, "is_default": model.get("is_default", False)}
                           for name, model in self.models.items()]}


def _string(value: Any, limit: int = 512) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError
    value.encode("utf-8")
    return value


def _provider(item: dict[str, Any], reverse: bool) -> Provider:
    kind = item["type"]
    if kind not in ("openai_compatible", "ollama"):
        raise ValueError
    url = _string(item["base_url"], CONFIG_LIMIT).strip().rstrip("/")
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.port == 0 or "?" in url or "#" in url or "\\" in url
            or any(ch.isspace() or ord(ch) < 32 for ch in url)):
        raise ValueError
    if kind == "openai_compatible" and not parsed.path:
        url += "/v1"
    encrypted = item.get("api_key_dpapi", "")
    advanced = item.get("enable_advanced_params", False)
    if not isinstance(encrypted, str) or type(advanced) is not bool or "api_key" in item:
        raise ValueError
    models = {}
    entries = item.get("vlm_models" if reverse else "llm_models", [])
    if not isinstance(entries, list):
        raise ValueError
    for model in entries:
        name = _string(model["name"])
        temperature = model.get("temperature", .7)
        top_p = model.get("top_p", .9)
        max_tokens = model.get("max_tokens", 4096)
        if (name in models or type(temperature) not in (int, float) or not 0 <= temperature <= 2
                or type(top_p) not in (int, float) or not 0 <= top_p <= 1
                or type(max_tokens) is not int or max_tokens <= 0 or type(model.get("is_default", False)) is not bool):
            raise ValueError
        models[name] = {"temperature": temperature, "top_p": top_p, "max_tokens": max_tokens,
                        "is_default": model.get("is_default", False)}
    return Provider(_string(item["id"]), _string(item["name"]), kind, url, encrypted, advanced, models)


def read_catalog(path: Path, kind: str) -> tuple[dict[str, Provider], list[dict[str, str]]]:
    """Read a fresh atomic snapshot. Missing settings are a normal first-run state."""
    reverse = kind == "reverse"
    try:
        with path.open("rb") as source:
            raw = source.read(CONFIG_LIMIT + 1)
        if len(raw) > CONFIG_LIMIT:
            raise ValueError
        data = strict_json_loads(raw.decode("utf-8-sig"))
        if type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["services"], list):
            raise ValueError
        providers = {}
        for item in data["services"]:
            service = _provider(item, reverse)
            if service.service_id in providers:
                raise ValueError
            providers[service.service_id] = service
        templates = []
        for key, item in data.get("vision_prompts" if reverse else "expand_prompts", {}).items():
            if key.startswith("builtin:"):
                raise ValueError
            category = item.get("category", "")
            if not isinstance(category, str):
                raise ValueError
            templates.append({"id": _string(key), "name": _string(item["name"]),
                              "category": category, "content": _string(item["content"], 100000)})
        return providers, templates
    except FileNotFoundError:
        return {}, []
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise WorkflowError(INVALID_CONFIG) from None


def _decrypt_key(encrypted: str) -> str:
    if not encrypted:
        return ""
    # Same-user DPAPI with no optional entropy, matching the Windows launcher.
    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    try:
        raw = base64.b64decode(encrypted, validate=True)
        buffer = ctypes.create_string_buffer(raw)
        source = Blob(len(raw), ctypes.addressof(buffer))
        result = Blob()
        decrypt = ctypes.WinDLL("crypt32").CryptUnprotectData
        decrypt.argtypes = [ctypes.POINTER(Blob), *([ctypes.c_void_p] * 4), ctypes.c_uint32, ctypes.POINTER(Blob)]
        decrypt.restype = ctypes.c_int
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        if not decrypt(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
            raise ValueError
        try:
            value = ctypes.string_at(result.data, result.size).decode("utf-8")
            if not value.strip() or any(ord(ch) < 32 for ch in value):
                raise ValueError
            return value
        finally:
            ctypes.memset(result.data, 0, result.size)
            free(result.data)
    except (AttributeError, OSError, ValueError):
        raise WorkflowError(KEY_ERROR) from None


def _payload(service: Provider, settings: dict[str, Any], image: bytes | None) -> dict[str, Any]:
    ollama = service.kind == "ollama"
    model = settings["model_name"]
    content = settings.get("source_text", "")
    user = {"role": "user", "content": content}
    if image is not None:
        encoded = base64.b64encode(image).decode("ascii")
        instruction = "Analyze this image according to the system instructions."
        if ollama:
            user.update(content=instruction, images=[encoded])
        else:
            user["content"] = [{"type": "text", "text": instruction},
                               {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}}]
    payload = {"model": model, "stream": False,
               "messages": [{"role": "system", "content": settings["template_content"]}, user]}
    params = {}
    if service.advanced:
        config = service.models[model]
        params = {"temperature": config["temperature"], "top_p": config["top_p"],
                  "num_predict" if ollama else "max_tokens": config["max_tokens"]}
    if "seed" in settings:
        params["seed"] = int(settings["seed"])
    if ollama:
        payload.update(options=params, keep_alive=0)
    else:
        payload.update(params)
    return payload


def _http_error(status: int) -> WorkflowError:
    if 300 <= status < 400:
        return WorkflowError(f"AI 服务要求重定向（HTTP {status}），请在启动器填写最终 API 地址")
    if status in (401, 403):
        return WorkflowError("AI 服务拒绝访问，请在启动器检查密钥及模型权限")
    if status == 404:
        return WorkflowError("AI 服务地址或模型不存在，请检查 API 地址及模型名称")
    if status == 429:
        return WorkflowError("AI 服务请求受限，请检查额度或稍后重试")
    if status in (400, 413, 422):
        return WorkflowError("AI 服务拒绝请求，请检查模型、图像支持、反推种子及模型参数")
    if status >= 500:
        return WorkflowError(f"AI 服务异常（HTTP {status}），请检查服务状态。"
                             "若本机模型与生图同时运行，可能显存不足，可等生图结束后重试")
    return WorkflowError(f"AI 服务请求失败（HTTP {status}），请检查服务配置")


def _validate_output(value: Any, key: str, encrypted: str) -> None:
    """Check both message content and decoded fields before persisting any result."""
    if isinstance(value, str):
        value.encode("utf-8")
        if encrypted and encrypted in value:
            raise ValueError
        if key and key in value:
            # Very short local placeholders also occur inside ordinary words.
            if len(key) >= 8 or re.search(r"(?<!\w)" + re.escape(key) + r"(?!\w)", value):
                raise ValueError
    elif isinstance(value, dict):
        for field in value.values():
            _validate_output(field, key, encrypted)
    elif isinstance(value, list):
        for item in value:
            _validate_output(item, key, encrypted)


async def complete(service: Provider, settings: dict[str, Any], image: bytes | None,
                   parse: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
    """Send once. Never propagate URLs, headers, response errors or arbitrary exception text."""
    payload = await asyncio.to_thread(_payload, service, settings, image)
    key = await asyncio.to_thread(_decrypt_key, service.encrypted_key)
    headers = {"Authorization": "Bearer " + key} if key else {}
    ollama = service.kind == "ollama"
    endpoint = service.base_url + ("/api/chat" if ollama else "/chat/completions")
    try:
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=None)) as client:
            async with client.post(endpoint, json=payload, headers=headers, allow_redirects=False) as response:
                if not 200 <= response.status < 300:
                    raise _http_error(response.status)
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > RESPONSE_LIMIT:
                        raise WorkflowError("AI 服务返回内容过长，请缩短模型输出")
    except WorkflowError:
        raise
    except (aiohttp.ClientError, OSError, ValueError):
        raise WorkflowError("无法连接 AI 服务，请检查服务地址、网络或本地模型运行状态") from None
    try:
        data = strict_json_loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict) or data.get("error"):
            raise ValueError
        message = data["message"] if ollama else data["choices"][0]["message"]
        text = message["content"]
        if not isinstance(text, str) or not text.strip():
            raise WorkflowError("AI 服务未返回非空文本，请检查模型与输出限制")
        _validate_output(text, key, service.encrypted_key)
        result = parse(text)
        _validate_output(result, key, service.encrypted_key)
        return result
    except WorkflowError:
        raise
    except (TypeError, KeyError, IndexError, ValueError, RecursionError):
        raise WorkflowError("AI 服务返回格式异常，请检查模型与接口类型") from None
