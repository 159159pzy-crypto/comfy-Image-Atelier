"""Bounded model-header inspection. No torch, pickle or weight loading here."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from .inspection_cache import InspectionCache, cache_for, file_identity, fingerprint
from .lora_detection import LORA_ROLES, PROFILES, architecture_declaration, detect_lora
from .rgthree_info import read_sidecar

MAX_HEADER_BYTES = 32 * 1024 * 1024
MAX_TENSORS = 200_000
MAX_INSPECTION_FILES = 256
KINDS = {"models": "diffusion_models", "clips": "text_encoders", "vaes": "vae", "upscale_models": "upscale_models"}
MOSS_MODEL_DIGESTS = {
    "b4d1475bc7eeffd7b809e82ea13a1fba1fb85c4e18365af3813722faa5c0fe4f": "sft",
    "f601c1e1161915fb3fea003da0c1782e374dd960fbb3978bc0e4e3fa1f2d8e6f": "base",
}
MOSS_QUANTIZED_BYTES = 5413698958


def read_header(path: str | Path) -> tuple[dict[str, Any], str]:
    """Read only a safetensors JSON header and verify offsets are in bounds."""
    file = Path(path)
    before = file.stat()
    before_identity = file_identity(file, before)
    with file.open("rb") as stream:
        prefix = stream.read(8)
        if len(prefix) != 8:
            raise ValueError("模型头不完整")
        length = int.from_bytes(prefix, "little")
        if not 2 <= length <= MAX_HEADER_BYTES or length > before.st_size - 8:
            raise ValueError("模型头长度无效或超过检查上限")
        raw = stream.read(length)
    if len(raw) != length:
        raise ValueError("模型头读取不完整")
    header = json.loads(raw)
    if not isinstance(header, dict) or len(header) > MAX_TENSORS:
        raise ValueError("模型头格式无效")
    payload = before.st_size - 8 - length
    tensors = 0
    for key, value in header.items():
        if key == "__metadata__":
            if not isinstance(value, dict):
                raise ValueError("模型元数据格式无效")
            continue
        tensors += 1
        if not isinstance(value, dict) or not isinstance(value.get("dtype"), str):
            raise ValueError("张量信息无效")
        shape, offsets = value.get("shape"), value.get("data_offsets")
        if not isinstance(shape, list) or any(type(n) is not int or n < 0 for n in shape):
            raise ValueError("张量维度无效")
        if not isinstance(offsets, list) or len(offsets) != 2 or any(type(n) is not int for n in offsets) or not 0 <= offsets[0] <= offsets[1] <= payload:
            raise ValueError("张量数据范围无效")
    if not tensors:
        raise ValueError("模型没有张量")
    after = file.stat()
    if before_identity != file_identity(file, after):
        raise ValueError("检查期间模型文件发生变化，请刷新重试")
    identity = f"{file.resolve()}|{after.st_dev}|{after.st_ino}|{after.st_size}|{after.st_mtime_ns}|{hashlib.sha256(raw).hexdigest()}"
    return header, "v1:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def file_fingerprint(path: str | Path) -> str:
    """Identity for formats that are never deserialized by this extension."""
    file = Path(path)
    stat = file.stat()
    identity = f"{file.resolve()}|{stat.st_dev}|{stat.st_ino}|{stat.st_size}|{stat.st_mtime_ns}"
    return "stat-v1:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


class TensorShapes:
    """Record the actual keys/shapes used by a successful detector."""
    def __init__(self, header):
        self.tensors = {k: v for k, v in header.items() if k != "__metadata__"}
        for prefix in ("model.diffusion_model.", "diffusion_model.", "first_stage_model.", "net."):
            if self.tensors and all(k.startswith(prefix) for k in self.tensors):
                self.tensors = {k[len(prefix):]: v for k, v in self.tensors.items()}
        self.evidence = []

    def shape(self, key):
        tensor = self.tensors.get(key)
        if isinstance(tensor, dict):
            shape = tensor.get("shape", [])
            self.evidence.append(f"{key} {shape[:12]}")
            return shape
        return []

    def has(self, *keys):
        for key in keys:
            if key not in self.tensors:
                return False
            self.shape(key)
        return True

    def matches_shapes(self, signature):
        return all(self.shape(key) == expected for key, expected in signature.items())


_MOSS_MODEL_SHAPES = {"layers.0.proj.qkv.weight": [9216, 3072],
                      "text_embedder.blocks.0.qkv.weight": [9216, 3072],
                      "text_embedder.blocks.1.q_norm.weight": [128]}
_QWEN35_9B_SHAPES = {"model.language_model.embed_tokens.weight": [248320, 4096],
                      "model.language_model.layers.0.linear_attn.A_log": [32],
                      "model.language_model.layers.3.self_attn.q_norm.weight": [256]}
_DIMENSION_REQUIREMENTS = {
    "models": (_MOSS_MODEL_SHAPES, {"moss_image.model", "moss_image.sft", "moss_image.base"}),
    "clips": (_QWEN35_9B_SHAPES, {"moss_image.clip"}),
}


# Each entry has a physical architecture, compatible workbench roles and a
# predicate derived from a Comfy loader signature. Files can share roles.
DETECTORS = {
    "models": (
        ("anima", ["anima.model"], lambda t: t.has("blocks.0.mlp.layer1.weight", "llm_adapter.blocks.0.cross_attn.q_proj.weight")),
        ("krea2", ["krea2.model"], lambda t: t.has("txtfusion.projector.weight", "first.weight", "blocks.0.attn.wq.weight")),
        ("moss_image", ["moss_image.model"], lambda t: t.matches_shapes(_MOSS_MODEL_SHAPES)),
        ("seedvr2", ["seedvr2.model"], lambda t: t.has("blocks.31.mlp.all.proj_in_gate.weight")
         or t.has("blocks.35.mlp.all.proj_in_gate.weight") or t.shape("blocks.35.mlp.vid.proj_out.weight")[:1] == [3072]),
    ),
    "clips": (
        ("qwen35_9b", ["moss_image.clip"], lambda t: t.matches_shapes(_QWEN35_9B_SHAPES)),
        ("qwen3vl_4b", ["krea2.clip"], lambda t: t.has("model.visual.deepstack_merger_list.0.norm.weight")
         and t.shape("model.visual.merger.linear_fc2.weight")[:1] == [2560]),
        ("qwen3_06b", ["anima.clip"], lambda t: t.has("model.layers.0.self_attn.q_norm.weight")
         and t.shape("model.layers.0.post_attention_layernorm.weight") == [1024]),
    ),
    "vaes": (
        ("flux2_vae", ["moss_image.vae"], lambda t: t.shape("bn.running_mean") == [128]
         and t.shape("bn.running_var") == [128] and t.shape("post_quant_conv.weight") == [32, 32, 1, 1]
         and t.shape("decoder.conv_in.weight")[1:] == [32, 3, 3]),
        ("seedvr2_vae", ["seedvr2.vae"], lambda t: t.has("decoder.up_blocks.2.upsamplers.0.upscale_conv.weight")),
        ("wan21_vae", ["anima.vae", "krea2.vae"], lambda t: t.has("decoder.middle.0.residual.0.gamma")
         and not t.has("decoder.upsamples.0.upsamples.0.residual.2.weight")
         and t.shape("decoder.head.2.weight")[:1] == [3] and t.shape("encoder.conv1.weight")[1:2] == [3]),
    ),
}
_OTHER_KEYS = {
    "models": ("input_blocks.0.0.weight", "double_blocks.0.img_attn.qkv.weight", "head.modulation"),
    "clips": ("model.visual.deepstack_merger_list.0.norm.weight", "text_model.encoder.layers.0.mlp.fc1.weight",
              "encoder.block.0.layer.0.SelfAttention.k.weight"),
    "vaes": ("decoder.conv_in.weight", "decoder.middle.0.residual.0.gamma"),
}
_KIND_ROLES = {kind: {role for _, roles, _ in detectors for role in roles} for kind, detectors in DETECTORS.items()}
_KIND_ROLES["models"].update({"moss_image.sft", "moss_image.base"})
_KIND_ROLES["upscale_models"] = {"upscale"}


def _model_detection(header, kind):
    shapes = TensorShapes(header)
    # Check the selected category first. Detection in another loader category
    # is positive evidence of incompatibility, including for generic upscalers.
    for category in dict.fromkeys((kind, *DETECTORS)):
        for architecture, roles, check in DETECTORS.get(category, ()):
            shapes.evidence.clear()
            if check(shapes):
                compatible = roles.copy() if category == kind else []
                allowed = set(compatible)
                if "moss_image.model" in allowed:
                    allowed.update({"moss_image.sft", "moss_image.base"})
                return {"architecture": architecture, "roles": compatible,
                        "status": "recognized" if compatible else "incompatible", "evidence": shapes.evidence.copy(),
                        "incompatible_roles": sorted(_KIND_ROLES[kind] - allowed)}
    shapes.evidence.clear()
    wrong_layout = any(shapes.has(key) for key in _OTHER_KEYS.get(kind, ()))
    if kind == "clips" and shapes.has("model.layers.0.self_attn.q_norm.weight", "model.layers.0.post_attention_layernorm.weight"):
        wrong_layout = True
    if any(key.endswith((".lora_up.weight", ".lora_down.weight", ".lora_A.weight", ".lora_B.weight", ".lora_A.default.weight", ".lora_B.default.weight")) for key in header):
        wrong_layout = True
        shapes.evidence.append("LoRA adapter tensor")
    if kind == "upscale_models" and not wrong_layout:
        return {"architecture": None, "roles": ["upscale"], "status": "recognized", "evidence": ["ComfyUI upscale loader"], "incompatible_roles": []}
    excluded = _KIND_ROLES[kind] if wrong_layout else set()
    required = _DIMENSION_REQUIREMENTS.get(kind)
    if not wrong_layout and required:
        signature, conflicting_roles = required
        if signature.keys() <= shapes.tensors.keys():
            # Exact matches already returned above. An isolated key cannot
            # establish that these dimensions refer to the expected component.
            excluded = conflicting_roles
            for key, expected in signature.items():
                if shapes.shape(key) != expected:
                    shapes.evidence.append(f"{key} expected {expected}")
    return {"architecture": None, "roles": [], "status": "incompatible" if wrong_layout else "unknown",
            "evidence": shapes.evidence.copy(), "incompatible_roles": sorted(excluded)}


def recognize_header(header: dict[str, Any], kind: str) -> tuple[list[str], str]:
    info = _model_detection(header, kind)
    return info["roles"], info["status"]


def inspect_file(kind: str, name: str, path: str | Path, *, cache: InspectionCache | None = None) -> dict[str, Any]:
    item = {"kind": kind, "name": name.replace("\\", "/"), "roles": [], "compatible_roles": [],
            "incompatible_roles": [], "architecture": None, "evidence": [], "source": "file",
            "status": "unknown", "fingerprint": "", "legacy_fingerprint": ""}
    actual = Path(path).resolve()
    cache = cache if cache is not None else cache_for()
    try:
        with cache.lock:
            identity = file_identity(actual)
            cached = cache.get(kind, actual, identity)
            if cached and "compatible_roles" in cached:
                if kind != "loras":
                    cached["sha256"] = (cache.get("sha256", actual, identity) or {}).get("sha256", "")
                return {**cached, "name": item["name"]}
            item["fingerprint"] = fingerprint(actual, identity)
            item["legacy_fingerprint"] = file_fingerprint(actual)
            if actual.suffix.casefold() in {".safetensors", ".sft"}:
                item["source"] = "header"
                try:
                    header, header_fingerprint = read_header(actual)
                    if kind == "loras":
                        item.update(detect_lora(header))
                        item["status"] = "invalid" if item["structural_status"] == "invalid" else "available"
                        if item["classification_status"] == "unknown" and not item["adapter_tensors"]:
                            known_full = any(key in header for keys in _OTHER_KEYS.values() for key in keys)
                            if known_full or any(_model_detection(header, k)["status"] == "recognized" for k in DETECTORS):
                                item.update(classification_status="unsupported", structural_status="incompatible",
                                            incompatible_roles=list(LORA_ROLES), evidence=["检测到完整模型张量"])
                    else:
                        item["legacy_fingerprint"] = header_fingerprint
                        item.update(_model_detection(header, kind))
                        if item["roles"] == ["moss_image.model"] and identity[2] == MOSS_QUANTIZED_BYTES:
                            variant = MOSS_MODEL_DIGESTS.get(cache.sha256(actual, identity))
                            if variant:
                                item["roles"].append("moss_image." + variant)
                                item["evidence"].append("MOSS manifest SHA-256: " + variant)
                                item["incompatible_roles"].append("moss_image." + ("sft" if variant == "base" else "base"))
                except (ValueError, UnicodeError, OverflowError, RecursionError) as error:
                    item.update(status="invalid", classification_status="invalid", structural_status="invalid", message=str(error))
            elif kind == "upscale_models":
                item.update(roles=["upscale"], source="loader", status="recognized")
            elif kind == "loras":
                item.update(status="available", classification_status="unknown", structural_status="unknown", structural_roles=[])
            if file_identity(actual) != identity:
                raise ValueError("检查期间模型文件发生变化，请刷新重试")
            item["compatible_roles"] = list(item["roles"])
            if kind != "loras":
                item["sha256"] = (cache.get("sha256", actual, identity) or {}).get("sha256", "")
            cache.put(kind, actual, identity, item)
    except (OSError, ValueError, UnicodeError, OverflowError) as error:
        item.update(status="invalid", classification_status="invalid", structural_status="invalid", message=str(error), roles=[], compatible_roles=[])
    return item


def requested_files(body: Any) -> dict[str, set[str]]:
    """Accept only bounded, relative loader names. Empty input never means 'everything'."""
    if (not isinstance(body, dict) or set(body) != {"version", "selection"}
            or type(body["version"]) is not int or body["version"] != 1):
        raise ValueError("资源复核协议版本或字段无效")
    selection = body["selection"]
    if not isinstance(selection, dict) or not selection or set(selection) - {*KINDS, "loras"}:
        raise ValueError("请提供需要复核的资源类别")
    result = {}
    count = 0
    for kind, names in selection.items():
        if not isinstance(names, list) or not names:
            raise ValueError("请提供需要复核的资源名称")
        count += len(names)
        # Two 64-slot adapter stacks plus the main and auxiliary loaders.
        if count > MAX_INSPECTION_FILES:
            raise ValueError("单次复核的文件过多")
        chosen = set()
        for value in names:
            name = _relative_name(value)
            if ":" in name or len(name) > 4096:
                raise ValueError("资源加载路径无效")
            chosen.add(name.casefold())
        result[kind] = chosen
    return result


def _registered_names(folder_paths, kind, selection):
    if selection is not None and kind not in selection:
        return []
    names = folder_paths.get_filename_list(KINDS.get(kind, kind))
    if selection is None:
        return names
    # Resolve only names actually advertised by the loader. Preserve collisions
    # and native separator/case for the same ambiguity checks as the full list.
    return [name for name in names if name.replace("\\", "/").casefold() in selection[kind]]


def inspect_inventory(folder_paths: Any, *, selection: dict[str, set[str]] | None = None) -> list[dict[str, Any]]:
    result = []
    cache = cache_for(folder_paths)
    for kind, category in KINDS.items():
        try:
            names = _registered_names(folder_paths, kind, selection)
        except (KeyError, OSError):
            names = []
        for name in names:
            try:
                path = folder_paths.get_full_path(category, name)
            except (KeyError, OSError):
                path = None
            if path:
                result.append(inspect_file(kind, name, path, cache=cache))
    return result


def _relative_name(name):
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError("资源加载路径无效")
    name = name.replace("\\", "/")
    if PureWindowsPath(name).drive or PurePosixPath(name).is_absolute() or any(p in {"", ".", ".."} for p in name.split("/")):
        raise ValueError("资源加载路径无效")
    return name


def _loader_roots(folder_paths, category):
    get_roots = getattr(folder_paths, "get_folder_paths", None)
    return [Path(p).absolute() for p in get_roots(category)] if get_roots else []


def _candidates(folder_paths, category, name, roots):
    files = {}
    for root in roots:
        path = root / name
        if path.is_file():
            real = path.resolve()
            files.setdefault(real, (path, root))
    if not files:
        path = folder_paths.get_full_path(category, name)
        if path and Path(path).is_file():
            file = Path(path).absolute()
            files[file.resolve()] = (file, next((r for r in roots if file.is_relative_to(r)), file.parent))
    return list(files.values())


def _lora_item(name, path, root, cache):
    actual = path.resolve()
    with cache.lock:
        current = file_identity(actual)
        item = inspect_file("loras", name, actual, cache=cache)
        item.update(file_path=path.as_posix(), root=root.as_posix(), size=current[2], modified=current[3] / 1e9,
                    display_name="", base_model="", trigger_words=[], trigger_metadata_available=False, metadata_source="")
        if item["status"] != "invalid":
            item.update(read_sidecar(path, current, cache))
            sidecar_family = architecture_declaration(item["base_model"])
            prohibited = sidecar_family and f"{sidecar_family}.lora" in item["incompatible_roles"]
            disagrees = (sidecar_family and item.get("structural_status") in {"recognized", "incompatible"}
                         and sidecar_family != item.get("architecture"))
            if prohibited or disagrees:
                warning = f"rgthree.baseModel={item['base_model']} 与目标张量结构不一致"
                item["classification_reason"] = "；".join(filter(None, (item.get("classification_reason"), warning)))
            elif sidecar_family in PROFILES and item["classification_status"] == "unknown" and not item.get("conflict"):
                item.update(architecture=sidecar_family, roles=[sidecar_family + ".lora"],
                            compatible_roles=[sidecar_family + ".lora"], classification_status="recognized", source="rgthree")
            if item["base_model"]:
                item["evidence"].append("rgthree.baseModel=" + item["base_model"])
            if item.get("metadata_warning"):
                item["evidence"].append(item["metadata_warning"])
        if file_identity(actual) != current:
            raise ValueError("检查期间 LoRA 文件发生变化")
        verified = cache.get("sha256", actual, current)
        item["sha256"] = (verified or {}).get("sha256", "")
        item["classification_source"] = item["source"]
        item["classification_reason"] = item.get("message") or item.get("classification_reason") or ("文件内的架构声明互相冲突" if item.get("conflict") else "") or {
            "recognized": "", "unknown": "缺少可区分架构的张量或元数据",
            "unsupported": "张量结构与支持的 LoRA 架构不兼容", "ambiguous": "识别证据指向多个架构",
            "invalid": "LoRA 张量结构无效",
        }.get(item["classification_status"], "")
        return item


def inspect_lora_files(folder_paths: Any, *, selection: dict[str, set[str]] | None = None) -> list[dict[str, Any]]:
    try:
        names = _registered_names(folder_paths, "loras", selection)
        if not names:
            return []
        roots = _loader_roots(folder_paths, "loras")
    except (KeyError, OSError):
        return []
    cache = cache_for(folder_paths)
    result = []
    for loader_name in names:
        try:
            name = _relative_name(loader_name)
            candidates = _candidates(folder_paths, "loras", name, roots)
            if not candidates:
                raise ValueError("LoRA 文件不可读取")
            for path, root in candidates:
                item = _lora_item(name, path, root, cache)
                if len(candidates) > 1:
                    item.update(classification_status="ambiguous", classification_reason="多个模型根目录包含同一加载路径")
                result.append(item)
        except (OSError, ValueError, OverflowError, RecursionError) as error:
            result.append({"kind": "loras", "name": str(loader_name).replace("\\", "/"), "fingerprint": "",
                           "file_path": "", "status": "invalid", "classification_status": "invalid",
                           "structural_status": "invalid", "classification_reason": str(error)})
    return result


def resource_sha256(folder_paths, kind, name, expected):
    if not isinstance(kind, str) or (kind not in KINDS and kind != "loras"):
        raise ValueError("未知资源类型")
    category = KINDS.get(kind, kind)
    name = _relative_name(name)
    if not isinstance(expected, str) or not expected.startswith("v2:") or len(expected) != 67:
        raise ValueError("缺少有效的文件指纹")
    names = folder_paths.get_filename_list(category)
    if not any(isinstance(n, str) and n.replace("\\", "/") == name for n in names):
        raise KeyError(name)
    candidates = _candidates(folder_paths, category, name, _loader_roots(folder_paths, category))
    if len(candidates) != 1:
        raise ValueError("资源文件不存在或加载路径不唯一")
    actual = candidates[0][0].resolve()
    identity = file_identity(actual)
    if fingerprint(actual, identity) != expected:
        raise ValueError("资源文件已替换，请刷新后重新检查")
    return {"kind": kind, "name": name, "fingerprint": expected, "sha256": cache_for(folder_paths).sha256(actual, identity)}


def lora_sha256(folder_paths, name, expected):
    result = resource_sha256(folder_paths, "loras", name, expected)
    return {key: result[key] for key in ("name", "fingerprint", "sha256")}
