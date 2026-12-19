"""The only transition from verified state to a Comfy MODEL is the check node."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import inspect
import logging
import uuid

from .model_cache import Source, Sources
from .model_protocol import CHECK, FORMATS, LOADER, SOURCE_SOCKET, VERSION, WEIGHT_DTYPES, ModelTarget
from .model_source import protection_available

_SOURCES = Sources()


def _fields():
    import folder_paths
    names = [name for name in folder_paths.get_filename_list("diffusion_models")
             if name.casefold().endswith(FORMATS)]
    return {"unet_name": (names,), "weight_dtype": (list(WEIGHT_DTYPES),),
            "fingerprint": ("STRING",), "sha256": ("STRING",)}


def _options(torch, weight_dtype):
    if weight_dtype == "default":
        return {}
    if weight_dtype == "fp8_e5m2":
        return {"dtype": torch.float8_e5m2}
    if weight_dtype in ("fp8_e4m3fn", "fp8_e4m3fn_fast"):
        options = {"dtype": torch.float8_e4m3fn}
        if weight_dtype == "fp8_e4m3fn_fast":
            options["fp8_optimizations"] = True
        return options
    raise ValueError("主模型加载精度不支持")


@dataclass(frozen=True, eq=False)
class _Loaded:
    source: Source
    weight_dtype: str
    model: object
    load_id: str

    @property
    def proof(self):
        return self.source.proof


def _build_model(proof, weight_dtype, *, disable_dynamic=False):
    """The optional Comfy clone factory must never capture a filesystem path."""
    import folder_paths
    import torch
    from comfy import sd

    options = _options(torch, weight_dtype)
    proof.check(folder_paths)
    state, metadata = proof.state_dict(torch)
    proof.check(folder_paths)
    extra = {"disable_dynamic": True} if disable_dynamic else {}
    model = sd.load_diffusion_model_state_dict(state, model_options=options, metadata=metadata, **extra)
    if model is None or getattr(model, "cached_patcher_init", None) is not None:
        raise ValueError("当前 ComfyUI 无法保持可核验的主模型来源")
    if hasattr(model, "cached_patcher_init"):
        model.cached_patcher_init = (_build_model, (proof, weight_dtype))
    proof.check(folder_paths)
    return model


class VerifiedLoader:
    CATEGORY = "Atelier"
    RETURN_TYPES = (SOURCE_SOCKET,)
    FUNCTION = "load_model"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": _fields()}

    @classmethod
    def IS_CHANGED(cls, unet_name, fingerprint, **kwargs):
        # Comfy includes class, weight_dtype and all literal inputs (including
        # SHA-256) in the key. Only change the extra stamp when proof is lost.
        source = _SOURCES.get(unet_name, fingerprint)
        _SOURCES.reserve(source)
        return source.revision

    def load_model(self, unet_name, weight_dtype, fingerprint, sha256):
        import folder_paths

        target = ModelTarget(unet_name, fingerprint, sha256)
        if weight_dtype not in WEIGHT_DTYPES:
            raise ValueError("主模型加载精度不支持")
        source = _SOURCES.get(unet_name, fingerprint)
        proof = source.acquire(folder_paths)
        if proof.target != target:
            raise ValueError("主模型内容摘要与本次选择不一致")
        model = _build_model(proof, weight_dtype)
        weights = _Loaded(source, weight_dtype, model, uuid.uuid4().hex)
        _SOURCES.issue(weights)
        return (weights,)


class CheckModelLoad:
    CATEGORY = "Atelier"
    RETURN_TYPES = ("MODEL",)
    FUNCTION = "check_model"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"source": (SOURCE_SOCKET,), **_fields(), "attempt_id": ("STRING",)}}

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        # A dragged PNG can be submitted repeatedly with the same attempt id.
        # Also invalidate the dependent branch in that case, not the loader.
        return uuid.uuid4().hex

    def check_model(self, source, unet_name, weight_dtype, fingerprint, sha256, attempt_id):
        import folder_paths
        target = ModelTarget(unet_name, fingerprint, sha256)
        attempt = target.for_attempt(attempt_id)
        if (type(source) is not _Loaded or not _SOURCES.owns(source)
                or source.proof is None or source.proof.target != target
                or source.weight_dtype != weight_dtype or source.model is None):
            raise ValueError("主模型加载来源或精度与本次尝试不匹配")
        factory = (_build_model, (source.proof, weight_dtype))
        if getattr(source.model, "cached_patcher_init", factory) != factory:
            raise ValueError("主模型延迟读取来源已变化")
        source.proof.check(folder_paths)
        evidence = attempt.evidence(weight_dtype, source.load_id)
        return {"ui": {"atelier_model_load": [evidence]}, "result": (source.model,)}


CLASSES = {LOADER: VerifiedLoader, CHECK: CheckModelLoad}


def capability(folders, nodes, *, guarded: bool):
    unavailable = {"version": VERSION, "supported": False}
    if not guarded:
        return unavailable
    if not all(getattr(nodes, "NODE_CLASS_MAPPINGS", {}).get(name) is cls for name, cls in CLASSES.items()):
        return unavailable
    if not protection_available() or not all(callable(getattr(folders, name, None)) for name in
                                              ("get_filename_list", "get_full_path", "get_folder_paths")):
        return unavailable
    try:
        from comfy import sd
        import torch
        inspect.signature(sd.load_diffusion_model_state_dict).bind({}, model_options={}, metadata={})
        if not callable(torch.frombuffer):
            return unavailable
    except (ImportError, AttributeError, TypeError, ValueError):
        return unavailable
    return {"version": VERSION, "supported": True, "loader": LOADER, "check": CHECK,
            "formats": list(FORMATS), "scope": "attempt"}


def reset_model_cache_stamps(request):
    """Discard runtime cache stamps carried back by a PNG or history prompt.

    Comfy trusts an existing is_changed before asking the node. Recomputing
    both stamps keeps a live loader reusable but always reruns the check.
    """
    graph = request.get("prompt") if isinstance(request, dict) else None
    if isinstance(graph, dict):
        for node in graph.values():
            if isinstance(node, dict) and node.get("class_type") in (LOADER, CHECK):
                node.pop("is_changed", None)
    return request


def _guard_active(server):
    handlers = getattr(server, "on_prompt_handlers", None)
    return isinstance(handlers, (list, tuple)) and any(h is reset_model_cache_stamps for h in handlers)


def _install_guard(server) -> bool:
    register = getattr(server, "add_on_prompt_handler", None)
    if not callable(register):
        return False
    if not _guard_active(server):
        try:
            register(reset_model_cache_stamps)
        except Exception:
            logging.getLogger(__name__).exception("无法注册主模型核验保护")
            return False
    return _guard_active(server)


def register_load_routes(server, web, folders, nodes) -> bool:
    registered = _install_guard(server)
    routes = server.routes
    budget = asyncio.Semaphore(1)

    def current_capability():
        return capability(folders, nodes, guarded=registered and _guard_active(server))

    @routes.get("/anima/model-load")
    async def model_load(request):
        return web.json_response(current_capability())

    @routes.post("/anima/model-load/target")
    async def target(request):
        if not current_capability()["supported"]:
            return web.json_response({"error": "当前 ComfyUI 缺少主模型核验能力"}, status=501)
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            body = None
        if (not isinstance(body, dict) or set(body) != {"version", "unet_name", "fingerprint"}
                or type(body["version"]) is not int or body["version"] != VERSION):
            return web.json_response({"error": "主模型核验请求格式或版本无效"}, status=400)
        try:
            async with budget:
                proof = await asyncio.to_thread(_SOURCES.prepare, folders, body["unet_name"], body["fingerprint"])
            return web.json_response({"version": VERSION, **asdict(proof.target)})
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=409)
        except (KeyError, OSError, RuntimeError):
            return web.json_response({"error": "无法核验当前主模型文件，请刷新后重试"}, status=409)

    return registered
