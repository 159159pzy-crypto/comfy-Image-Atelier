"""One pure resource-selection contract for the editor, queue and history."""
from __future__ import annotations

import copy
from collections import Counter
from typing import Any

from .model_profiles import MODEL_PROFILE_IDS, MOSS_VARIANTS, base_resource_roles, get_model_profile
from .comfy_extension.atelier_resources.inspector import MOSS_MODEL_DIGESTS
from .resource_usage import RESOURCE_ROLES, ResourceUsageStore, apply_usage


_RESOURCE_KINDS = {
    "model_name": "models", "clip_name": "clips", "vae_name": "vaes",
    "upscalers.pixel_hires.model_name": "upscale_models", "upscalers.face_refine.upscaler_model": "upscale_models",
    "upscalers.seedvr2.model_name": "models", "upscalers.seedvr2.vae_name": "vaes",
}
RESOURCE_FIELDS = frozenset(_RESOURCE_KINDS)
FACE_RESIZERS = frozenset({"Fast 4x (Bicubic AA)", "Fast 4x (Lanczos)", "Fast 2x (Bicubic AA)", "Fast 2x (Lanczos)"})


def face_upscaler_problem(name: object) -> str | None:
    """Forbidden Vision lists literal filenames but decodes %20 before opening a model."""
    if not isinstance(name, str) or not name or (name.startswith("Fast ") and name not in FACE_RESIZERS):
        return f"当前人脸节点不支持预放大选项：{name}"
    if "%20" in name:
        return "脸部细化节点会把路径中的 %20 替换为空格，无法确认实际加载文件。请选择其他预放大方式或关闭预放大。"
    return None


def dispatch_files(settings: dict) -> dict[str, list[str]]:
    """An admitted image uses resolved names, including its own automatic adapters."""
    from .single_workbench import active_lora_pipelines

    selected: dict[str, list[str]] = {}
    for field, kind in _RESOURCE_KINDS.items():
        if field.startswith("upscalers."):
            stage = field.split(".")[1]
            config = settings["upscalers"][stage]
            if not config["enabled"] or (stage == "pixel_hires" and settings["pipeline_version"] < 3):
                continue
            if stage == "face_refine" and (not config["enable_pre_upscale"] or config["upscaler_model"] in FACE_RESIZERS):
                continue
        value = _get(settings, field)
        if value and value not in selected.get(kind, ()):
            selected.setdefault(kind, []).append(value)
    active = active_lora_pipelines(settings)
    stacks = {"primary": settings["loras"], "secondary": settings["single"]["loras_secondary"]}
    loras = sorted({row["filename"] for pipe in active for row in stacks[pipe] if row["enabled"]})
    if loras:
        selected["loras"] = loras
    return selected


def _identity(value: Any) -> str:
    return str(value or "").replace("\\", "/").casefold()


def _previous_encoder_pair(settings: dict, selected: dict) -> bool:
    """Older single-image drafts carried both defaults across profile changes."""
    if (settings.get("workbench") != "single" or selected.get("source") == "manual"
            or selected.get("manual_roles") is not None or selected.get("status") != "recognized"):
        return False
    basename = _identity(selected["name"]).rsplit("/", 1)[-1]
    for other in MODEL_PROFILE_IDS:
        if other == settings["model_profile"] or selected.get("roles") != [other + ".clip"]:
            continue
        previous = get_model_profile(other)
        if settings["clip_type"] == previous["clip_type"] and basename == _identity(previous["clip_name"]):
            return True
    return False


def default_resources(items: list[dict], role: str, recommended: str) -> list[dict]:
    """Automatic compatibility wins. Conflicting overrides are opt-in only."""
    preferred = _identity(recommended)

    def rank(row):
        name = _identity(row["name"])
        return (row.get("source") == "manual" and role not in row.get("automatic_roles", []),
                name != preferred, name.rsplit("/", 1)[-1] != preferred.rsplit("/", 1)[-1], name, row["name"])

    return sorted((row for row in items if row.get("status") == "recognized" and role in row.get("roles", [])
                   and not row.get("manual_conflict")), key=rank)


def build_resource_catalog(inventory: dict[str, Any], model_items: list[dict[str, Any]] | None = None,
                           usage_store: ResourceUsageStore | None = None) -> list[dict[str, Any]]:
    """Join real loader names to inspected file roles and current confirmations.

    A manager classification can identify a base model, but a filename cannot.
    The inspector is authoritative about malformed or recognized tensor data.
    """
    inspection = inventory.get("resource_inspection") or {}
    inspected = {}
    for row in inspection.get("items", []):
        if isinstance(row, dict):
            key = (row.get("kind"), _identity(row.get("name")))
            inspected[key] = row if key not in inspected else {"structural_status": "ambiguous"}
    classified = {_identity(item.get("name") or item.get("filename")): item
                  for item in model_items or inventory.get("model_items", [])}
    result = []
    for kind in RESOURCE_ROLES:
        if kind == "loras":
            continue  # LoRA loader rows are merged with their library metadata separately.
        seen = set()
        names = Counter(_identity(name) for name in inventory.get(kind) or [])
        for raw_name in inventory.get(kind) or []:
            # Combo validation compares the exact loader string on the peer.
            # Normalize only the identity used to find the corresponding row.
            name = str(raw_name)
            identity = _identity(name)
            if identity in seen:
                continue
            seen.add(identity)
            item = {"kind": kind, "name": name, "roles": [], "source": "inventory",
                    "status": "unknown", "fingerprint": "", "architecture": None, "evidence": []}
            probe = inspected.get((kind, identity))
            if probe:
                item.update({key: copy.deepcopy(probe[key]) for key in
                             ("roles", "source", "status", "fingerprint", "legacy_fingerprint", "message",
                              "architecture", "evidence", "structural_status", "structural_roles",
                              "incompatible_roles") if key in probe})
                item["roles"] = [role for role in item["roles"] if role in RESOURCE_ROLES[kind]]
                if probe.get("sha256"):
                    item["verified_sha256"] = probe["sha256"]
                if not item["architecture"] and item["source"] in {"header", "local-header"}:
                    # Older protocol-v1 inspectors returned roles without the family.
                    if item["roles"] == ["moss_image.vae"]:
                        item["architecture"] = "flux2_vae"
                    elif set(item["roles"]) == {"anima.vae", "krea2.vae"}:
                        item["architecture"] = "wan21_vae"
            metadata = classified.get(identity) if kind == "models" else None
            digest = (probe if probe else metadata or {}).get("sha256") or ""
            verified_variant = MOSS_MODEL_DIGESTS.get(str(digest).lower()) if kind == "models" else None
            if metadata:
                item.update({key: metadata[key] for key in ("classification_reason", "base_model", "manager_indexed") if key in metadata})
                if metadata.get("base_model"):
                    item["evidence"].append("LoRA Manager: " + str(metadata["base_model"]))
            if item["status"] == "unknown" and metadata:
                profile = metadata.get("model_profile")
                status = metadata.get("classification_status")
                if verified_variant:
                    item.update(roles=["moss_image.model"], status="recognized", source="manifest-sha256",
                                architecture="moss_image", evidence=["MOSS SHA-256"])
                elif profile in MODEL_PROFILE_IDS and status in {None, "recognized"}:
                    item.update(roles=[profile + ".model"], status="recognized", source="lora-manager")
                elif status == "unsupported":
                    item.update(status="incompatible", source="lora-manager",
                                message=metadata.get("classification_reason", "模型架构不受支持"))
                if not item["fingerprint"] and metadata.get("sha256"):
                    item["fingerprint"] = "sha256:" + str(metadata["sha256"]).lower()
            if kind == "upscale_models" and item["status"] == "unknown":
                item.update(roles=["upscale"], status="recognized", source="loader")
            if item["roles"] == ["moss_image.model"] and verified_variant:
                item["roles"].append("moss_image." + verified_variant)
            if names[identity] > 1:
                item["structural_status"] = "ambiguous"
            apply_usage(item, usage_store, environment_id=inventory.get("environment_id", ""))
            if item["automatic_roles"] == ["moss_image.model"]:
                item["variant_assignment_only"] = True
            for variant in MOSS_VARIANTS:
                if f"moss_image.{variant}" in item["roles"]:
                    item["moss_variant"] = variant
                    if "moss_image.model" not in item["roles"]:
                        item["roles"] = ["moss_image.model", *item["roles"]]
                    break
            result.append(item)
    return sorted(result, key=lambda item: (item["kind"], _identity(item["name"]), item["name"]))


def _get(settings: dict[str, Any], field: str, default: Any = None) -> Any:
    value: Any = settings
    for part in field.split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


def _set(settings: dict[str, Any], field: str, value: Any) -> None:
    target = settings
    parts = field.split(".")
    for part in parts[:-1]:
        target = target.setdefault(part, {})
    target[parts[-1]] = value


def merge_resource_replacements(*groups: list[dict[str, str]]) -> list[dict[str, str]]:
    """Keep one original-to-effective record per field across rechecks."""
    records: dict[str, dict[str, str]] = {}
    for group in groups:
        for change in group:
            field = change["field"]
            previous = records.get(field)
            record = dict(change)
            if previous:
                record["from"] = previous["from"]
                if change.get("reason") == "path_normalized":
                    record["reason"] = previous.get("reason", "missing_model")
            records[field] = record
    return [item for item in records.values() if item["from"] != item["to"] or item.get("reason") == "fingerprint_changed"]


def resources_changed(replacements: list[dict[str, str]]) -> bool:
    return any(item.get("reason") not in {"path_normalized", "verified_move"} for item in replacements)


def _same_file_evidence(old: dict[str, Any], current: dict[str, Any]) -> bool:
    # Independent content evidence takes precedence over metadata. A
    # missing digest must not turn a SHA-only binding into a name-only one.
    before, after = old.get("verified_sha256"), current.get("verified_sha256")
    if before and after:
        return before == after
    fingerprint = old.get("fingerprint")
    if not fingerprint:
        return not before
    return fingerprint in (current.get("fingerprint"), current.get("legacy_fingerprint"),
                           "sha256:" + after if after else None)


def changed_frozen_resources(expected: dict[str, Any], actual: dict[str, Any]) -> list[dict[str, str]]:
    by_field = {row["field"]: row for row in actual.get("resources", [])}
    issues = []
    for old in expected.get("resources", []):
        current = by_field.get(old["field"], {})
        if _identity(current.get("name")) != _identity(old["name"]) or not _same_file_evidence(old, current):
            issues.append({"module": old["kind"], "field": old["field"], "code": "historical_resource_changed",
                           "message": f"历史文件已改变或不可用：{old['name']}"})
    return issues


def capability_issue(inventory: dict[str, Any], profile_id: str, module: str, key: str) -> dict[str, str] | None:
    """Share the legacy-peer policy between plan checks and the rendered graph."""
    capabilities = inventory.get("capabilities") or (inventory.get("resource_inspection") or {}).get("capabilities") or {}
    value = capabilities.get(key)
    if not isinstance(value, dict):
        # Legacy peers may not support capability inspection. A missing report
        # is not a successful probe. MOSS Sesqui requires an explicit Flux2 result.
        if profile_id != "moss_image" or key != "sesqui.Flux2":
            return None
        value = {"message": "未能确认 upscaler_Flux2.safetensors，请更新 ComfyUI 资源检查扩展或改用 bicubic 放大"}
    if value.get("status") == "ready":
        return None
    return {"module": module, "field": "capabilities." + key, "code": "dependency_" + str(value.get("status") or "unknown"),
            "message": str(value.get("message") or "尚未确认模块依赖，请检查运行环境")}


def resolve_resources(settings: dict[str, Any], inventory: dict[str, Any], *, frozen_spectrum: dict | None = None,
                      default_fields: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Resolve missing weights without mutating settings or choosing unknowns.

    Missing enabled LoRAs remain errors. Every caller, including historical
    regeneration, receives the actual substitutions and can label them.
    """
    effective = copy.deepcopy(settings)
    issues: list[dict[str, str]] = []
    replacements: list[dict[str, str]] = []
    selected_resources: list[dict[str, str]] = []
    profile = get_model_profile(settings.get("model_profile", "anima"))
    profile_id = profile["id"]
    stages = settings.get("upscalers") or {}
    version = settings.get("pipeline_version", 2)
    catalog = inventory.get("resource_catalog")
    if not isinstance(catalog, list):
        catalog = build_resource_catalog(inventory)
    by_kind = {kind: [item for item in catalog if item.get("kind") == kind] for kind in RESOURCE_ROLES}

    def issue(module: str, field: str, code: str, message: str) -> None:
        entry = {"module": module, "field": field, "code": code, "message": message}
        if entry not in issues:
            issues.append(entry)

    def choose(module: str, field: str, kind: str, role: str, recommended: str) -> None:
        if kind not in inventory and not by_kind[kind]:
            # Embedded/legacy clients may not advertise codecs at all. An
            # explicitly advertised [] is missing and does not take this path.
            if profile_id == "moss_image":
                issue(module, field, "missing_inventory", f"当前 ComfyUI 未提供 {kind} 清单，无法核验 MOSS 资源")
            return
        current = str(_get(settings, field, recommended) or "")
        items = by_kind[kind]
        compatible = [item for item in items if item.get("status") == "recognized" and role in item.get("roles", [])]
        exact = next((item for item in items if _identity(item["name"]) == _identity(current)), None)
        # A basename is accepted only when it names one actual loader choice.
        matches = [item for item in items if _identity(item["name"]).rsplit("/", 1)[-1] == _identity(current)] if current else []
        if not exact and len(matches) > 1:
            issue(module, field, "ambiguous_path", f"{current} 的 basename 匹配不唯一，请选择完整模型路径")
            return
        selected = exact or (matches[0] if len(matches) == 1 else None)
        initial = field in default_fields or not _get(settings, field)
        defaults = default_resources(compatible, role, current if initial and current else recommended)
        if (field == "model_name" and selected is None and not initial
                and _identity(current) not in {_identity(name) for name in (recommended, *profile.get("legacy_model_names", ()))}):
            message = f"所选主模型不在加载器清单中：{current}"
            same_name = [item for item in items
                         if _identity(item["name"]).rsplit("/", 1)[-1] == _identity(current).rsplit("/", 1)[-1]]
            if len(same_name) == 1 and same_name[0].get("status") == "recognized" and role not in same_name[0]["roles"]:
                message += f"；同名文件 {same_name[0]['name']} 也不适用于当前模块"
            issue(module, field, "missing_model", message)
            if defaults:
                issues[-1].update(kind=kind, name=current, suggestion=defaults[0]["name"])
            return
        if initial and selected in compatible and selected.get("manual_conflict") and not defaults:
            issue(module, field, "explicit_choice_required", f"{current} 与文件结构冲突，必须主动选择后才可使用")
            issues[-1].update(kind=kind, name=selected["name"])
            return
        if initial and defaults and defaults[0] is not selected:
            selected = None
        if kind == "models" and role in {"moss_image.base", "moss_image.sft"} and selected:
            selected_variant = selected.get("moss_variant")
            if selected_variant and role != "moss_image." + selected_variant:
                issue(module, field, "incompatible_variant", f"{current} 属于 {selected_variant.upper()}，与所选 MOSS 变体不符")
                return
            if selected.get("roles") == ["moss_image.model"]:
                issue(module, field, "unknown_variant", f"请先确认 {current} 的 MOSS 变体（Base 或 SFT）")
                return
        # Keep a present loader choice, even if classification has changed.
        # A replacement for a missing default must not overwrite that choice.
        target = selected if selected in compatible else (defaults[0] if not selected and defaults else None)
        old_pair = (field == "clip_name" and selected is not None and target is None
                    and bool(defaults) and _previous_encoder_pair(settings, selected))
        if old_pair:
            target = defaults[0]
        if target:
            _set(effective, field, target["name"])
            selected_resources.append({"field": field, "kind": kind, "name": target["name"],
                                       "fingerprint": str(target.get("fingerprint") or ""),
                                       **{k: target[k] for k in ("legacy_fingerprint", "verified_sha256") if target.get(k)}})
            if current != target["name"]:
                reason = "template_default" if initial else "missing_model"
                if old_pair:
                    reason = "incompatible_encoder_pair"
                if selected is target:
                    reason = "path_normalized"
                replacements.append({"module": module, "field": field, "from": current, "to": target["name"], "reason": reason})
            return
        status = selected.get("status") if selected else None
        if status == "unknown":
            reason = selected.get("classification_reason") or selected.get("base_model") or "Unknown"
            issue(module, field, "unknown_compatibility", f"无法确认 {current} 的兼容用途（{reason}），请先指定用途或安装兼容模型")
        elif status in {"invalid", "incompatible"} or selected and role not in selected.get("roles", []):
            reason = selected.get("classification_reason") or selected.get("base_model") or ", ".join(selected.get("roles", []))
            issue(module, field, "incompatible_model", f"{current} 不适用于当前模块（{reason}），请核对用途或更换模型")
        elif len(matches) > 1:
            issue(module, field, "ambiguous_model", f"{current} 存在多个同名路径，请选择完整模型路径")
        else:
            issue(module, field, "missing_model", f"缺少可用于当前模块的模型：{current or recommended}")
        if selected:
            issues[-1].update(kind=kind, name=selected["name"])
            if defaults:
                issues[-1]["suggestion"] = defaults[0]["name"]

    roles = base_resource_roles(settings)
    if profile_id == "moss_image":
        variant = settings.get("moss_variant", "sft")
        choose("base", "model_name", "models", roles["model_name"], MOSS_VARIANTS[variant])
        if "moss_image" not in (inventory.get("clip_types") or []):
            issue("base", "clip_type", "missing_encoder_type", "当前 ComfyUI 的 CLIPLoader 未提供 moss_image 类型")
    else:
        choose("base", "model_name", "models", roles["model_name"], profile["model_name"])
    choose("base", "clip_name", "clips", roles["clip_name"], profile["clip_name"])
    choose("base", "vae_name", "vaes", roles["vae_name"], profile["vae_name"])
    if effective.get("clip_type") != profile["clip_type"]:
        replacements.append({"module": "base", "field": "clip_type", "from": str(effective.get("clip_type") or ""), "to": profile["clip_type"], "reason": "incompatible_encoder_type"})
        effective["clip_type"] = profile["clip_type"]
    if version >= 3 and stages.get("pixel_hires", {}).get("enabled"):
        choose("pixel_hires", "upscalers.pixel_hires.model_name", "upscale_models", "upscale", profile["pixel_hires_model"])
    if stages.get("seedvr2", {}).get("enabled"):
        choose("seedvr2", "upscalers.seedvr2.model_name", "models", "seedvr2.model", profile["seedvr2_model"])
        choose("seedvr2", "upscalers.seedvr2.vae_name", "vaes", "seedvr2.vae", profile["seedvr2_vae"])
    face = stages.get("face_refine") or {}
    if face.get("enabled") and face.get("enable_pre_upscale"):
        face_model = str(face.get("upscaler_model") or "")
        if face_model and not face_model.startswith("Fast "):
            choose("face_refine", "upscalers.face_refine.upscaler_model", "upscale_models", "upscale", profile["pixel_hires_model"])
        face_schema = (inventory.get("node_inputs") or {}).get("ForbiddenVisionFaceProcessorIntegrated", {}).get("upscaler_model")
        face_choices = None
        if isinstance(face_schema, list) and face_schema:
            face_choices = face_schema[0] if isinstance(face_schema[0], list) else (face_schema[1].get("options") if len(face_schema) > 1 and isinstance(face_schema[1], dict) else None)
        resolved_face = _get(effective, "upscalers.face_refine.upscaler_model", "")
        if problem := face_upscaler_problem(resolved_face):
            issue("face_refine", "upscalers.face_refine.upscaler_model", "invalid_choice", problem)
        elif face_choices is not None and resolved_face not in face_choices:
            issue("face_refine", "upscalers.face_refine.upscaler_model", "invalid_choice", f"当前人脸节点不支持预放大选项：{resolved_face}")

    node_types = inventory.get("node_types")
    nodes = set(node_types) if isinstance(node_types, list) else None
    if nodes is None and isinstance(inventory.get("nodes"), dict):
        # Compact old inventories only describe selected classes, not the
        # entire graph; missing keys are unknown rather than absent.
        flags = inventory["nodes"]
    else:
        flags = {}

    def node(module: str, name: str) -> None:
        if nodes is not None and name not in nodes or nodes is None and flags.get(name) is False:
            issue(module, "nodes." + name, "missing_node", f"缺少节点：{name}")

    for name in ("UNETLoader", "CLIPLoader", "VAELoader", "CLIPTextEncode", "SaveImage"):
        node("base", name)
    dual = settings.get("base_mode") == "dual_sampler"
    node("base_dual" if dual else "base", "KSamplerAdvanced" if dual else "KSampler")
    stage_nodes = {
        "pixel_hires": ("UpscaleModelLoader", "ImageUpscaleWithModel"),
        "latent": (), "post_sampler": ("KSampler",),
        "face_refine": ("ForbiddenVisionFaceProcessorIntegrated",),
        "seedvr2": ("UNETLoader", "VAELoader", "SeedVR2Preprocess", "SeedVR2Conditioning", "SeedVR2PostProcessing", "VAEEncodeTiled", "VAEDecodeTiled", "KSampler", "ImageScaleBy"),
        "nvidia": ("RTXVideoSuperResolution",), "dlss": ("DLSS5NeuralRender",),
    }
    for module, names in stage_nodes.items():
        if stages.get(module, {}).get("enabled") and not (version < 3 and module in {"pixel_hires", "post_sampler", "dlss"}):
            for name in names:
                node(module, name)
    if version >= 3 and stages.get("pixel_hires", {}).get("enabled"):
        from .sampling import pixel_hires_resizes
        if pixel_hires_resizes(settings):
            node("pixel_hires", "ImageScaleBy")
    if stages.get("latent", {}).get("enabled") and (version >= 4 or version < 3 and stages["latent"].get("second_sampler", {}).get("enabled")):
        node("latent", "KSampler")
    if version < 3 and stages.get("nvidia", {}).get("enabled"):
        node("nvidia", "DLSS5NeuralRender")

    def capability(module: str, key: str) -> None:
        missing = capability_issue(inventory, profile_id, module, key)
        if missing:
            issues.append(missing)

    if dual:
        config = (settings.get("single") or {}).get("dual", {}) if settings.get("workbench") == "single" else settings.get("dual") or stages.get("latent", {})
        node("base_dual", "SesquiLatentUpscale" if config.get("upscale_method", "sesqui") == "sesqui" else "LatentUpscaleBy")
        if config.get("upscale_method", "sesqui") == "sesqui":
            capability("base_dual", "sesqui." + config.get("model_format", "Wan 2.1"))
    if stages.get("latent", {}).get("enabled"):
        config = (settings.get("single") or {}).get("latent", {}) if settings.get("workbench") == "single" else stages["latent"]
        node("latent", "SesquiLatentUpscale" if config.get("upscale_method", "sesqui") == "sesqui" else "LatentUpscaleBy")
        if config.get("upscale_method", "sesqui") == "sesqui":
            capability("latent", "sesqui." + config.get("model_format", "Wan 2.1"))
    if face.get("enabled"):
        capability("face_refine", "face.detect")
        if face.get("enable_segmentation", True):
            capability("face_refine", "face.segment")
    for module, key in (("nvidia", "nvidia.vsr"), ("dlss", "nvidia.dlss")):
        if stages.get(module, {}).get("enabled") and not (module == "dlss" and version < 3):
            capability(module, key)
    if version < 3 and stages.get("nvidia", {}).get("enabled"):
        capability("nvidia", "nvidia.dlss")

    # This layer never replaces a LoRA with a semantically different LoRA.
    # The API's ownership and frozen-binding checks remain authoritative too.
    lora_names = inventory.get("loras")
    lora_files = inventory.get("lora_files")
    file_identities = {}
    if isinstance(lora_files, list):
        file_identities = {_identity(item.get("name")): item for item in lora_files
                           if isinstance(item, dict) and isinstance(item.get("name"), str)}
        lora_names = list(file_identities)
    if isinstance(lora_names, list):
        available = {_identity(item.get("filename") or item.get("name")) if isinstance(item, dict) else _identity(item) for item in lora_names}
        from .single_workbench import active_lora_pipelines
        try:
            active = active_lora_pipelines(settings)
        except (KeyError, TypeError):
            active = {"primary"}
        for stack, values in (("loras", settings.get("loras") or []),
                              ("single.loras_secondary", _get(settings, "single.loras_secondary", []))):
            if (stack == "loras" and "primary" not in active or stack != "loras" and "secondary" not in active):
                continue
            for index, value in enumerate(values):
                if not value.get("enabled"):
                    continue
                field = f"{stack}.{index}.filename"
                name = value.get("filename", "")
                identity = _identity(name)
                if identity not in available:
                    issue("loras", field, "missing_lora", f"启用的 LoRA 不存在：{name}")
                    continue
                file = file_identities.get(identity)
                if file is not None:
                    fingerprint = file.get("fingerprint")
                    if file.get("status") == "invalid" or not isinstance(fingerprint, str) or not fingerprint:
                        issue("loras", field, "invalid_lora", f"无法确认启用的 LoRA 文件身份：{name}")
                    else:
                        selected_resources.append({"field": field, "kind": "loras", "name": file["name"],
                                                   "fingerprint": fingerprint,
                                                   **({"legacy_fingerprint": file["legacy_fingerprint"]} if file.get("legacy_fingerprint") else {})})
    spectrum_inputs = None
    if profile_id == "moss_image" and settings.get("spectrum_enabled"):
        from .moss_workflow import spectrum_parameters
        try:
            spectrum_inputs = spectrum_parameters((inventory.get("node_inputs") or {}).get("SpectrumMOSSImageAdaptive"), frozen_spectrum)
        except ValueError as error:
            issue("base", "spectrum_enabled", "incompatible_spectrum", str(error))
    return {"version": 1, "effective_settings": effective, "issues": issues,
            "replacements": replacements, "resources": selected_resources, "ready": not issues,
            **({"spectrum_inputs": spectrum_inputs} if spectrum_inputs is not None else {})}
