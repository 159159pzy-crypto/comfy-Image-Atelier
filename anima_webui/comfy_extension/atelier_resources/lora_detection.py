"""Safetensors LoRA detectors. Match target dimensions, independent of adapter rank."""
from __future__ import annotations

import json
import re


PROFILES = {"anima": "Anima", "krea2": "Krea 2", "moss_image": "MOSS-Image"}
LORA_ROLES = tuple(f"{family}.lora" for family in PROFILES)
_PAIR = re.compile(r"^(.+)\.(lora_down|lora_up|lora_A|lora_B)(?:\.([^.]+))?\.weight$")
_BLOCK = re.compile(r"(^|_)\d+(?=_)")
_ALIASES = {
    "anima": "anima", "animapreview": "anima",
    "krea2": "krea2", "krea2turbo": "krea2",
    "mossimage": "moss_image", "mossimagebase": "moss_image", "mossimagesft": "moss_image",
}
_OTHER_DECLARATIONS = {
    "sdv1": "sd1", "sd1": "sd1", "sd1.5": "sd1", "sd15": "sd1",
    "stablediffusionv1": "sd1", "stablediffusionv15": "sd1",
    "sdxl": "sdxl", "sdxlbase1.0": "sdxl", "sdxlbasev10": "sdxl", "stablediffusionxlv1base": "sdxl",
    "pony": "pony", "flux": "flux1", "flux.1": "flux1", "flux1": "flux1", "flux.1dev": "flux1",
}


def architecture_declaration(value):
    if not isinstance(value, str) or len(value) > 256:
        return None
    # modelspec uses family/lora, while base_model commonly contains owner/repo.
    parts = value.strip().casefold().removesuffix("/lora").split("/")
    key = re.sub(r"[\s_-]", "", parts[-1])
    return _ALIASES.get(key) or _OTHER_DECLARATIONS.get(key)


def declared_family(value):
    family = architecture_declaration(value)
    return family if family in PROFILES else None


def _targets(header):
    pairs = {}
    for key, spec in header.items():
        match = _PAIR.match(key)
        if not match or not isinstance(spec, dict):
            continue
        shape = spec.get("shape", [])
        if len(shape) != 2 or min(shape) < 1:
            continue
        target, side, adapter = match.groups()
        pairs.setdefault((target, adapter), {})["down" if side in {"lora_down", "lora_A"} else "up"] = shape

    targets = set()
    broken = None
    for (target, _), pair in pairs.items():
        down, up = pair.get("down"), pair.get("up")
        if not down or not up:
            continue
        if down[0] != up[1]:
            broken = f"{target}: adapter rank {down[0]} / {up[1]}"
            continue
        for prefix in ("base_model.model.", "model.diffusion_model.", "diffusion_model.",
                       "transformer.", "lora_unet_", "lora_transformer_"):
            target = target.removeprefix(prefix)
        key = _BLOCK.sub(r"\1#", target.replace(".", "_"))
        targets.add((key, down[1], up[0]))
    lycoris = any(k.endswith((".lokr_w1", ".lokr_w1_a", ".lokr_w2", ".hada_w1_a")) for k in header)
    return targets, bool(targets) or lycoris, broken


# Each signature contains independent adapter targets with their input/output
# dimensions. Anima's plain 2B Cosmos blocks alone are shared by Predict2.
LORA_DETECTORS = {
    "anima": (
        (("llm_adapter_blocks_#_cross_attn_k_proj", 1024, 1024),
         ("llm_adapter_blocks_#_cross_attn_q_proj", 1024, 1024)),
    ),
    "krea2": (
        (("blocks_#_attn_gate", 6144, 6144), ("blocks_#_attn_wk", 6144, 1536)),
        (("text_fusion_layerwise_blocks_#_attn_to_gate", 2560, 2560),
         ("text_fusion_layerwise_blocks_#_attn_to_k", 2560, 2560)),
    ),
    "moss_image": (
        (("layers_#_proj_ffn_up_gate", 3072, 16384), ("layers_#_proj_ffn_down", 8192, 3072)),
        (("layers_#_proj_qkv", 3072, 9216), ("layers_#_proj_ffn_up_gate", 3072, 16384)),
    ),
    # FLUX.1's image and text double-stream projections are structurally
    # different from every profile supported by this workbench.
    "flux1": (
        (("double_blocks_#_img_attn_qkv", 3072, 9216), ("double_blocks_#_txt_attn_qkv", 3072, 9216)),
    ),
}


def _check_signatures(targets, evidence):
    dimensions = {}
    for key, start, end in targets:
        dimensions.setdefault(key, set()).add((start, end))
    matches, excluded = [], set()
    for family, signatures in LORA_DETECTORS.items():
        matched = False
        for signature in signatures:
            if not all(key in dimensions for key, _, _ in signature):
                continue
            # A single generic target cannot disprove a family. Once the
            # complete signature is present, every targeted block must fit.
            for key, start, end in signature:
                different = dimensions[key] - {(start, end)}
                if different:
                    excluded.add(family)
                    observed = ", ".join(f"{a}→{b}" for a, b in sorted(different)[:3])
                    evidence.append(f"{family} {key}: {observed}，需要 {start}→{end}")
            if targets.issuperset(signature):
                matched = True
                evidence.extend(f"{key} ({start}→{end})" for key, start, end in signature)
        if matched and family not in excluded:
            matches.append(family)
    return matches, excluded


def detect_lora(header):
    targets, is_adapter, broken = _targets(header)
    evidence = []
    matches, excluded = _check_signatures(targets, evidence)

    declared = set()
    declarations = []
    metadata = header.get("__metadata__", {})
    for key in ("ss_base_model_version", "base_model", "modelspec.architecture", "ss_network_module"):
        value = metadata.get(key)
        if not isinstance(value, str) or len(value) > 256:
            continue
        family = ("anima" if key == "ss_network_module" and value == "networks.lora_anima"
                  else architecture_declaration(value) if key != "ss_network_module" else None)
        if family in PROFILES:
            declared.add(family)
        if family:
            declarations.append((family, f"{key}={value}"))
        evidence.append(f"{key}={value}")
    # LyCORIS trainers also identify Anima with a structured network preset.
    args = metadata.get("ss_network_args")
    if isinstance(args, str) and len(args) <= 16384:
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            args = None
        if isinstance(args, dict) and args.get("preset") == "anima_full":
            declared.add("anima")
            declarations.append(("anima", "ss_network_args.preset=anima_full"))
            evidence.append("ss_network_args.preset=anima_full")

    structural = "unknown"
    family = None
    status, source = "unknown", "header"
    reasons = []
    blocked_roles = {f"{f}.lora" for f in excluded if f in PROFILES}
    if blocked_roles:
        labels = "、".join(PROFILES[f] for f in sorted(excluded) if f in PROFILES)
        reasons.append(f"成组目标张量的维度与 {labels} 不兼容")
    if broken:
        evidence.append(broken)
        status, structural = "invalid", "invalid"
    elif len(matches) == 1:
        family = matches[0]
        structural = "recognized" if family in PROFILES else "incompatible"
        status = "recognized" if family in PROFILES else "unsupported"
        conflicts = [label for f, label in declarations if f != family]
        if conflicts:
            reasons.append(f"张量结构识别为 {PROFILES.get(family, family)}，与文件头声明 {'、'.join(conflicts)} 不一致")
    elif len(matches) > 1:
        status = "ambiguous"
    elif is_adapter and len(declared) == 1 and declared.isdisjoint(excluded):
        family = next(iter(declared))
        status, source = "recognized", "header-metadata"
    roles = [f"{family}.lora"] if family in PROFILES else []
    return {"architecture": family, "roles": roles, "source": source,
            "adapter_tensors": is_adapter, "conflict": not matches and len(declared) > 1,
            "structural_status": structural, "structural_roles": roles if structural == "recognized" else [],
            "incompatible_roles": sorted(set(LORA_ROLES) - set(roles) if structural != "unknown" else blocked_roles),
            "classification_reason": "；".join(reasons),
            "classification_status": status, "evidence": evidence}
