"""ComfyUI extension for Atelier resource discovery and idle memory cleanup."""
from __future__ import annotations

import asyncio
import logging

from .inspector import inspect_inventory, inspect_lora_files, requested_files, resource_sha256
from .memory_cleanup import CleanupUnavailable, cleanup_if_idle
from .model_nodes import CLASSES, register_load_routes

logger = logging.getLogger(__name__)

NODE_CLASS_MAPPINGS = CLASSES
NODE_DISPLAY_NAME_MAPPINGS = {}


def register_routes() -> bool:
    import folder_paths
    import nodes
    from aiohttp import web
    from comfy import model_management
    from server import PromptServer
    from .capabilities import inspect_capabilities, probe_native

    guarded = register_load_routes(PromptServer.instance, web, folder_paths, nodes)

    @PromptServer.instance.routes.post("/anima/resources/sha256")
    @PromptServer.instance.routes.post("/anima/resources/lora-sha256")
    async def hash_resource(request):
        lora_only = request.path.endswith("/lora-sha256")
        fields = {"name", "fingerprint"} if lora_only else {"kind", "name", "fingerprint"}
        try:
            body = await request.json()
        except (ValueError, UnicodeError, RecursionError):
            return web.json_response({"error": "需要有效的 JSON 对象"}, status=400)
        if not isinstance(body, dict) or set(body) != fields:
            return web.json_response({"error": "资源类型、加载名或当前文件指纹无效"}, status=400)
        try:
            item = await asyncio.to_thread(resource_sha256, folder_paths, "loras" if lora_only else body["kind"],
                                           body["name"], body["fingerprint"])
            if lora_only:
                item.pop("kind")
        except KeyError:
            return web.json_response({"error": "资源文件未注册"}, status=404)
        except (OSError, ValueError) as error:
            return web.json_response({"error": str(error)}, status=409)
        return web.json_response(item)

    @PromptServer.instance.routes.post("/anima/memory/cleanup")
    async def cleanup_memory(request):
        try:
            completed = await asyncio.to_thread(
                cleanup_if_idle, PromptServer.instance.prompt_queue, model_management.soft_empty_cache,
            )
        except CleanupUnavailable:
            return web.json_response({"error": "当前 ComfyUI 不支持安全清理，请更新并重启 ComfyUI"}, status=501)
        except Exception:
            logger.exception("ComfyUI 清缓存和垃圾回收失败")
            return web.json_response({"error": "清缓存和垃圾回收失败"}, status=500)
        if not completed:
            return web.json_response({"error": "ComfyUI 正忙，已跳过清缓存和垃圾回收"}, status=409)
        return web.json_response({"status": "completed"})

    @PromptServer.instance.routes.get("/anima/resources/inspect")
    @PromptServer.instance.routes.post("/anima/resources/inspect-selected")
    async def inspect(request):
        selection = None
        if request.method == "POST":
            try:
                selection = requested_files(await request.json())
            except (ValueError, UnicodeError, RecursionError):
                return web.json_response({"error": "无效的资源复核请求"}, status=400)
        requested = request.query.get("probe", "")
        modules = list(dict.fromkeys(value for value in requested.split(",") if value))
        if set(modules) - {"nvidia", "dlss"}:
            return web.json_response({"error": "未知能力检查"}, status=400)
        items = await asyncio.to_thread(inspect_inventory, folder_paths, selection=selection)
        lora_files = await asyncio.to_thread(inspect_lora_files, folder_paths, selection=selection)
        capabilities, context = await asyncio.to_thread(inspect_capabilities, folder_paths, nodes)
        if modules:
            running, _ = PromptServer.instance.prompt_queue.get_current_queue()
            if not running:
                try:
                    await asyncio.wait_for(probe_native(modules, capabilities, context), 18)
                except asyncio.TimeoutError:
                    for module in modules:
                        key = "nvidia.vsr" if module == "nvidia" else "nvidia.dlss"
                        if capabilities.get(key, {}).get("status") == "unknown":
                            capabilities[key]["message"] = "原生运行库检查超时，请稍后重试"
            else:
                for module in modules:
                    key = "nvidia.vsr" if module == "nvidia" else "nvidia.dlss"
                    if capabilities.get(key, {}).get("status") == "unknown":
                        capabilities[key]["message"] = "正在生成，原生能力验证将在空闲时进行"
        return web.json_response({"version": 1, "supported": True, "items": items, "lora_detection_version": 1,
                                  "selection_version": 1, "lora_files": lora_files, "capabilities": capabilities})

    return guarded


# The workbench also imports the inspector as a library. Only a ComfyUI
# custom-node import owns the running PromptServer and may register routes.
if not __name__.startswith("anima_webui."):
    try:
        import folder_paths as _folder_paths  # noqa: F401
    except ImportError:
        pass
    else:
        if not register_routes():
            # Keep inspect v1 available without making imported proof graphs executable.
            NODE_CLASS_MAPPINGS = {}
