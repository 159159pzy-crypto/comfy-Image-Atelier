import asyncio
import copy
import json
from pathlib import Path

import pytest

from anima_webui.comfy import ComfyClient, ComfyError
from anima_webui.comfy_extension.atelier_resources.inspector import inspect_file, read_header, recognize_header
from anima_webui.resource_resolution import build_resource_catalog, resolve_resources
from anima_webui.resource_usage import ResourceUsageStore
from anima_webui.workflow import WorkflowError, validate_settings


def write_model(path, tensors):
    header = {key: {"dtype": "F16", "shape": shape, "data_offsets": [0, 2]} for key, shape in tensors.items()}
    raw = json.dumps(header).encode()
    Path(path).write_bytes(len(raw).to_bytes(8, "little") + raw + b"\0\0")


def catalog_inventory(settings, **extra):
    records = [("models", settings["model_name"], [settings["model_profile"] + ".model"]),
               ("clips", settings["clip_name"], [settings["model_profile"] + ".clip"]),
               ("vaes", settings["vae_name"], [settings["model_profile"] + ".vae"])]
    result = {kind: [name for item_kind, name, _ in records if item_kind == kind] for kind in ("models", "clips", "vaes")}
    result["resource_catalog"] = [{"kind": kind, "name": name, "roles": roles, "status": "recognized", "source": "header", "fingerprint": name} for kind, name, roles in records]
    result.update(extra)
    return result


@pytest.mark.parametrize("available,expected", [
    (["4x-AnimeSharp.pth"], "4x-AnimeSharp.pth"),
    (["4x-AnimeSharp.pth", "4x_foolhardy_Remacri.pth"], "4x_foolhardy_Remacri.pth"),
    ([], None),
])
def test_launcher_pixel_download_preserves_existing_selection_and_resolves_new_install(available, expected):
    settings = validate_settings({"pipeline_version": 5, "base_mode": "normal",
                                  "upscalers": {"pixel_hires": {"enabled": True}}})
    original = copy.deepcopy(settings)
    inventory = catalog_inventory(settings, upscale_models=available)
    inventory["resource_catalog"].extend(
        {"kind": "upscale_models", "name": name, "roles": ["upscale"], "status": "recognized"}
        for name in available
    )
    result = resolve_resources(settings, inventory)
    assert settings == original
    assert settings["upscalers"]["pixel_hires"]["model_name"] == "4x_foolhardy_Remacri.pth"
    assert result["ready"] is (expected is not None)
    if expected is None:
        assert any(issue["module"] == "pixel_hires" and issue["code"] == "missing_model" for issue in result["issues"])
    else:
        assert result["effective_settings"]["upscalers"]["pixel_hires"]["model_name"] == expected
        replacements = [item for item in result["replacements"] if item["module"] == "pixel_hires"]
        assert bool(replacements) is (expected == "4x-AnimeSharp.pth")
        if replacements:
            assert replacements[0]["reason"] == "missing_model"


@pytest.mark.parametrize("kind,tensors,roles", [
    ("models", {"blocks.0.mlp.layer1.weight": [1], "llm_adapter.blocks.0.cross_attn.q_proj.weight": [1]}, ["anima.model"]),
    ("models", {"net.blocks.0.mlp.layer1.weight": [1], "net.llm_adapter.blocks.0.cross_attn.q_proj.weight": [1]}, ["anima.model"]),
    ("models", {"txtfusion.projector.weight": [1], "first.weight": [1], "blocks.0.attn.wq.weight": [1]}, ["krea2.model"]),
    ("models", {"blocks.31.mlp.all.proj_in_gate.weight": [1]}, ["seedvr2.model"]),
    ("models", {"blocks.35.mlp.vid.proj_out.weight": [3072, 1]}, ["seedvr2.model"]),
    ("clips", {"model.layers.0.self_attn.q_norm.weight": [1], "model.layers.0.post_attention_layernorm.weight": [1024]}, ["anima.clip"]),
    ("clips", {"model.visual.deepstack_merger_list.0.norm.weight": [1], "model.visual.merger.linear_fc2.weight": [2560, 1]}, ["krea2.clip"]),
    ("vaes", {"decoder.up_blocks.2.upsamplers.0.upscale_conv.weight": [1]}, ["seedvr2.vae"]),
    ("vaes", {"decoder.middle.0.residual.0.gamma": [1], "decoder.head.2.weight": [3, 1], "encoder.conv1.weight": [1, 3]}, ["anima.vae", "krea2.vae"]),
])
def test_renamed_models_are_identified_from_headers(tmp_path, kind, tensors, roles):
    path = tmp_path / "entirely-renamed.safetensors"
    write_model(path, tensors)
    item = inspect_file(kind, path.name, path)
    assert item["roles"] == roles
    assert item["status"] == "recognized"
    assert item["fingerprint"].startswith("v2:")
    assert item["legacy_fingerprint"].startswith("v1:")


def test_wrong_named_model_is_not_recognized_and_malformed_headers_are_bounded(tmp_path):
    path = tmp_path / "anima-base-v1.0.safetensors"
    write_model(path, {"head.modulation": [1]})
    assert inspect_file("models", path.name, path)["status"] == "incompatible"
    path.write_bytes((2**40).to_bytes(8, "little") + b"{}")
    with pytest.raises(ValueError, match="长度"):
        read_header(path)
    assert inspect_file("models", path.name, path)["status"] == "invalid"


def test_other_encoder_sizes_and_vae_layouts_are_incompatible():
    def tensor(shape):
        return {"shape": shape}
    header = {"model.layers.0.self_attn.q_norm.weight": tensor([1]), "model.layers.0.post_attention_layernorm.weight": tensor([2560])}
    assert recognize_header(header, "clips") == ([], "incompatible")
    header = {"decoder.middle.0.residual.0.gamma": tensor([1]), "decoder.upsamples.0.upsamples.0.residual.2.weight": tensor([1])}
    assert recognize_header(header, "vaes") == ([], "incompatible")


def test_known_encoder_in_unet_or_upscale_folder_reports_structural_conflict():
    header = {"model.layers.0.self_attn.q_norm.weight": {"shape": [1]},
              "model.layers.0.post_attention_layernorm.weight": {"shape": [1024]}}
    assert recognize_header(header, "models") == ([], "incompatible")
    assert recognize_header(header, "upscale_models") == ([], "incompatible")


def test_manual_roles_are_bound_to_file_identity_and_persist(tmp_path):
    path = tmp_path / "unknown.safetensors"
    write_model(path, {"unknown": [1]})
    first = inspect_file("models", path.name, path)
    store = ResourceUsageStore(tmp_path / "roles.json")
    asyncio.run(store.set_usage("models", path.name, ["anima.model"], first["fingerprint"]))
    store = ResourceUsageStore(store.path)
    inventory = {"models": [path.name], "resource_inspection": {"items": [first]}}
    assert build_resource_catalog(inventory, [], store)[0]["source"] == "manual"
    write_model(path, {"different_unknown": [1]})
    inventory["resource_inspection"]["items"] = [inspect_file("models", path.name, path)]
    assert build_resource_catalog(inventory, [], store)[0]["status"] == "unknown"
    with pytest.raises(WorkflowError, match="不能覆盖"):
        asyncio.run(store.set_usage("models", path.name, ["anima.model"], "new-id", source_status="incompatible"))
    with pytest.raises(WorkflowError, match="不兼容"):
        asyncio.run(store.set_usage("clips", path.name, ["seedvr2.model"], "new-id"))
    for kind in ([], {}, None, 1):
        with pytest.raises(WorkflowError, match="类型"):
            asyncio.run(store.set_usage(kind, path.name, ["anima.model"], "new-id"))
        with pytest.raises(WorkflowError, match="类型"):
            asyncio.run(store.remove_usage(kind, path.name))


def test_v1_usage_requires_unique_file_evidence_before_binding_to_an_environment(tmp_path):
    path = tmp_path / "resource_usages.json"
    old = {"kind": "models", "name": "Models/unknown.sft", "roles": ["anima.model"], "fingerprint": "v1:old"}
    path.write_text(json.dumps({"version": 1, "items": [old]}), encoding="utf-8")
    original = path.read_bytes()
    store = ResourceUsageStore(path)
    row = {**old, "fingerprint": "v2:A", "legacy_fingerprint": "v1:old"}
    asyncio.run(store.upgrade_fingerprints([row, {**row, "fingerprint": "v2:B"}], environment_id="first"))
    assert path.read_bytes() == original
    assert not store.lookup("models", row["name"], row["fingerprint"], environment_id="first")
    asyncio.run(store.upgrade_fingerprints([row], environment_id="first"))
    assert path.with_name(path.name + ".v1.bak").read_bytes() == original
    assert json.loads(path.read_text())["version"] == 2
    store = ResourceUsageStore(path)
    assert store.lookup("models", row["name"], "v2:A", environment_id="first")["roles"] == old["roles"]
    asyncio.run(store.upgrade_fingerprints([row], environment_id="second"))
    assert store.lookup("models", row["name"], "v2:A", environment_id="second") is None
    assert len(list(path.parent.glob("*.bak"))) == 1


@pytest.mark.parametrize("version", [1, 3])
def test_future_or_ambiguous_usage_file_is_kept_intact(tmp_path, version):
    path = tmp_path / "resource_usages.json"
    item = {"kind": "clips", "name": "a", "roles": ["anima.clip"], "fingerprint": "v2:A"}
    path.write_text(json.dumps({"version": version, "items": [item, {**item, "roles": ["krea2.clip"]}]}))
    original = path.read_bytes()
    store = ResourceUsageStore(path)
    assert store.read_only_reason and not store.entries
    assert path.read_bytes() == original


def test_default_compatibility_order_does_not_promote_conflicting_overrides():
    settings = validate_settings({"base_mode": "normal"})
    inventory = catalog_inventory(settings)
    catalog = inventory["resource_catalog"]
    prototype = catalog.pop(0)
    manual = {**prototype, "name": "A", "source": "manual", "automatic_roles": []}
    override = {**manual, "name": "B", "manual_conflict": True}
    auto = {**prototype, "name": "Z"}
    catalog.extend([override, manual, auto])
    inventory["models"] = ["A", "B", "Z"]
    assert resolve_resources(settings, inventory)["effective_settings"]["model_name"] == "Z"
    catalog.remove(auto)
    assert resolve_resources(settings, inventory)["effective_settings"]["model_name"] == "A"
    catalog.remove(manual)
    assert not resolve_resources(settings, inventory)["ready"]
    explicit = resolve_resources({**settings, "model_name": "B"}, inventory)
    assert explicit["ready"] and explicit["effective_settings"]["model_name"] == "B"


def test_catalog_uses_classification_not_canonical_names_and_accepts_upscale_loader():
    inventory = {"models": ["anima-base-v1.0.safetensors", "renamed.safetensors"], "upscale_models": ["custom.pth"]}
    result = build_resource_catalog(inventory, [{"name": "renamed.safetensors", "model_profile": "anima", "classification_status": "recognized"}])
    assert next(row for row in result if row["name"].startswith("anima-base"))["status"] == "unknown"
    assert next(row for row in result if row["name"] == "renamed.safetensors")["roles"] == ["anima.model"]
    assert next(row for row in result if row["name"] == "custom.pth")["roles"] == ["upscale"]


def test_manual_lora_compatibility_prefers_file_evidence_and_preserves_raw_inventory(tmp_path):
    store = ResourceUsageStore(tmp_path / "roles.json")
    raw = {"items": [{"name": "test.safetensors", "classification_status": "recognized", "model_profile": "anima",
                      "classification_source": "lora-manager", "fingerprint": "v2:current", "legacy_fingerprint": "stat-v1:old"}]}
    asyncio.run(store.set_usage("loras", "test.safetensors", ["krea2.lora"], "stat-v1:old"))
    asyncio.run(store.upgrade_fingerprints(raw["items"], kind="loras"))
    store = ResourceUsageStore(store.path)
    item, = store.classify_loras(raw)["items"]
    assert (item["model_profile"], item["automatic_roles"], item["manual_roles"]) == ("krea2", ["anima.lora"], ["krea2.lora"])
    assert raw["items"][0]["model_profile"] == "anima"
    structural = {**raw["items"][0], "structural_status": "recognized", "structural_roles": ["anima.lora"]}
    item, = store.classify_loras({"items": [structural]})["items"]
    assert item["assignable_roles"] == ["anima.lora"] and item["manual_roles"] is None
    item, = store.classify_loras({"items": [{**structural, "structural_status": "invalid"}]})["items"]
    assert not item["can_assign"] and item["model_profile"] is None and item["classification_status"] == "invalid"
    raw["items"][0].update(fingerprint="v2:replacement")
    asyncio.run(store.upgrade_fingerprints(raw["items"], kind="loras"))
    assert store.classify_loras(raw)["items"][0]["manual_roles"] is None


def test_flux2_vae_architecture_is_independent_of_moss_usage(tmp_path):
    model = tmp_path / "renamed.safetensors"
    tensors = {"bn.running_mean": [128], "bn.running_var": [128], "post_quant_conv.weight": [32, 32, 1, 1],
               "decoder.conv_in.weight": [384, 32, 3, 3]}
    write_model(model, tensors)
    probe = inspect_file("vaes", model.name, model)
    store = ResourceUsageStore(tmp_path / "usage.json")
    asyncio.run(store.set_usage("vaes", model.name, [], probe["fingerprint"]))
    row, = build_resource_catalog({"vaes": [model.name], "resource_inspection": {"items": [probe]}}, usage_store=store)
    assert row["architecture"] == "flux2_vae" and row["automatic_roles"] == ["moss_image.vae"]
    assert row["roles"] == [] and row["manual_roles"] == []
    assert row["assignable_roles"] == ["moss_image.vae"] and row["evidence"]
    tensors["post_quant_conv.weight"] = [16, 16, 1, 1]
    write_model(model, tensors)
    other = inspect_file("vaes", model.name, model)
    assert other.get("architecture") != "flux2_vae" and "moss_image.vae" not in other["roles"]


@pytest.mark.parametrize("kind,tensors,moss_role,other_role", [
    ("models", {"layers.0.proj.qkv.weight": [6144, 2048], "text_embedder.blocks.0.qkv.weight": [9216, 3072],
                "text_embedder.blocks.1.q_norm.weight": [128]}, "moss_image.base", "anima.model"),
    ("clips", {"model.language_model.embed_tokens.weight": [248320, 3072], "model.language_model.layers.0.linear_attn.A_log": [32],
               "model.language_model.layers.3.self_attn.q_norm.weight": [256]}, "moss_image.clip", "anima.clip"),
])
def test_mismatched_moss_dimensions_exclude_only_proven_roles(tmp_path, kind, tensors, moss_role, other_role):
    file = tmp_path / "renamed.safetensors"
    write_model(file, tensors)
    probe = inspect_file(kind, file.name, file)
    excluded = {"moss_image.model", "moss_image.base", "moss_image.sft"} if kind == "models" else {moss_role}
    assert probe["status"] == "unknown" and set(probe["incompatible_roles"]) == excluded
    assert any("expected" in reason for reason in probe["evidence"])
    store = ResourceUsageStore(tmp_path / "roles.json")
    asyncio.run(store.set_usage(kind, file.name, [moss_role], probe["fingerprint"]))
    def catalog(row):
        return build_resource_catalog({kind: [file.name], "resource_inspection": {"items": [row]}},
                                      [{"name": file.name, "model_profile": "moss_image", "classification_status": "recognized"}], store)[0]
    # Include an old use confirmation and an otherwise positive automatic label.
    for tagged in (probe, {**probe, "roles": [moss_role], "status": "recognized"}):
        row = catalog(tagged)
        assert not row["roles"] and not row["automatic_roles"] and row["manual_roles"] is None
        assert not excluded.intersection(row["assignable_roles"]) and other_role in row["assignable_roles"]
        assert not row.get("variant_assignment_only")
    write_model(file, dict([next(iter(tensors.items()))]))
    sparse = inspect_file(kind, file.name, file)
    assert sparse["status"] == "unknown" and sparse["incompatible_roles"] == []
    assert moss_role in catalog(sparse)["assignable_roles"]


def test_frozen_resources_accept_old_fingerprint_only_against_current_file():
    from anima_webui.resource_resolution import changed_frozen_resources
    old = {"field": "vae_name", "kind": "vaes", "name": "ae.safetensors", "fingerprint": "v1:legacy"}
    current = {**old, "fingerprint": "v2:current", "legacy_fingerprint": "v1:legacy"}
    assert not changed_frozen_resources({"resources": [old]}, {"resources": [current]})
    replaced = {**current, "fingerprint": "v2:replacement"}
    assert changed_frozen_resources({"resources": [current]}, {"resources": [replaced]})


def test_legacy_confirmation_migration_respects_read_only_and_write_failures(tmp_path, monkeypatch):
    store = ResourceUsageStore(tmp_path / "roles.json")
    asyncio.run(store.set_usage("models", "sample.sft", ["anima.model"], "v1:old"))
    original = store.path.read_bytes()
    row = {"kind": "models", "name": "sample.sft", "fingerprint": "v2:current", "legacy_fingerprint": "v1:old"}
    store.read_only_reason = "只读"
    asyncio.run(store.upgrade_fingerprints([row]))
    assert store.path.read_bytes() == original and store.lookup("models", "sample.sft", "v2:current") is None
    store.read_only_reason = None
    def fail(*_args):
        raise OSError("read-only volume")
    monkeypatch.setattr(store, "_write", fail)
    asyncio.run(store.upgrade_fingerprints([row]))
    assert store.path.read_bytes() == original and store.entries == ResourceUsageStore(store.path).entries
    assert store.load_warnings and store.lookup("models", "sample.sft", "v2:current") is None


def test_legacy_model_sha_is_verified_only_for_referenced_files(tmp_path):
    from anima_webui.resource_service import ResourceService, compare_frozen_resources
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    digest = "a" * 64
    model = {"kind": "models", "name": "model.sft", "fingerprint": "v2:current", "legacy_fingerprint": "v1:old",
             "roles": [], "status": "unknown", "source": "header"}
    peer = SimpleNamespace(resource_file_sha256=AsyncMock(return_value=digest),
                           resource_inventory=AsyncMock(return_value={"models": [model["name"]]}),
                           resource_classifications=AsyncMock(return_value={"items": []}),
                           resource_inspection=AsyncMock(return_value={"items": [model], "supported": True}))
    expected = {"resources": [{"field": "model_name", "kind": "models", "name": "model.sft", "fingerprint": "sha256:" + digest}]}
    actual = {"resources": [{"field": "model_name", **model}, {**model, "field": "other_model", "name": "other.sft"}]}
    assert not asyncio.run(compare_frozen_resources(peer, expected, actual))
    peer.resource_file_sha256.assert_awaited_once_with("models", "model.sft", "v2:current")
    store = ResourceUsageStore(tmp_path / "roles.json")
    asyncio.run(store.set_usage("models", "model.sft", ["anima.model"], "sha256:" + digest))
    service = ResourceService(peer, store)
    peer.resource_file_sha256.return_value = "b" * 64
    assert asyncio.run(compare_frozen_resources(peer, expected, actual))
    assert asyncio.run(service.inventory())["resource_catalog"][0]["manual_roles"] is None
    peer.resource_file_sha256.return_value = digest
    assert asyncio.run(service.inventory())["resource_catalog"][0]["manual_roles"] == ["anima.model"]
    assert ResourceUsageStore(store.path).lookup("models", "model.sft", "v2:current")
    peer.resource_file_sha256.reset_mock()
    model["fingerprint"] = "v2:other"
    assert asyncio.run(service.inventory())["resource_catalog"][0]["manual_roles"] is None
    peer.resource_file_sha256.assert_not_called()


def test_disabled_stages_do_not_report_missing_and_enabled_seed_uses_other_model():
    settings = validate_settings({"base_mode": "normal"})
    inventory = catalog_inventory(settings)
    before = copy.deepcopy((settings, inventory))
    assert resolve_resources(settings, inventory)["ready"]
    settings["upscalers"]["seedvr2"]["enabled"] = True
    missing = resolve_resources(settings, inventory)
    assert {item["module"] for item in missing["issues"]} == {"seedvr2"}
    for kind, name, role in (("models", "Repair/renamed-7b.safetensors", "seedvr2.model"), ("vaes", "Repair/renamed-vae.safetensors", "seedvr2.vae")):
        inventory[kind].append(name)
        inventory["resource_catalog"].append({"kind": kind, "name": name, "roles": [role], "status": "recognized"})
    selected = resolve_resources(settings, inventory)
    assert selected["ready"] and len(selected["replacements"]) == 2
    assert settings["upscalers"]["seedvr2"]["model_name"] == before[0]["upscalers"]["seedvr2"]["model_name"]


def test_missing_custom_selection_is_kept_and_only_a_template_default_uses_stable_order():
    settings = validate_settings({"base_mode": "normal", "model_name": "other.safetensors"})
    inventory = catalog_inventory(settings)
    inventory["models"] += ["z.safetensors", "a.safetensors"]
    inventory["resource_catalog"] += [{"kind": "models", "name": name, "roles": ["anima.model"], "status": "recognized"} for name in ["z.safetensors", "a.safetensors"]]
    assert resolve_resources(settings, inventory)["replacements"] == []
    settings["model_name"] = "missing.safetensors"
    missing = resolve_resources(settings, inventory)
    assert not missing["ready"] and missing["effective_settings"]["model_name"] == "missing.safetensors"
    assert missing["issues"][0]["suggestion"] == "a.safetensors"
    fresh = resolve_resources(settings, inventory, default_fields=frozenset({"model_name"}))
    assert fresh["effective_settings"]["model_name"] == "a.safetensors"
    settings["model_name"] = "previous/a.safetensors"
    assert resolve_resources(settings, inventory)["effective_settings"]["model_name"] == "previous/a.safetensors"


def test_basename_collision_does_not_silently_select_a_path():
    settings = validate_settings({"base_mode": "normal", "model_name": "same.safetensors"})
    inventory = catalog_inventory(settings)
    inventory["models"] = ["A/same.safetensors", "B/same.safetensors"]
    inventory["resource_catalog"] = [row for row in inventory["resource_catalog"] if row["kind"] != "models"]
    inventory["resource_catalog"] += [{"kind": "models", "name": name, "roles": ["anima.model"], "status": "recognized"} for name in inventory["models"]]
    result = resolve_resources(settings, inventory)
    assert result["issues"][0]["code"] == "ambiguous_path"
    assert result["effective_settings"]["model_name"] == settings["model_name"]


def test_dual_sampling_depends_on_sesqui_even_with_repair_disabled():
    settings = validate_settings({"base_mode": "dual_sampler"})
    inventory = catalog_inventory(settings, capabilities={"sesqui.Wan 2.1": {"status": "missing", "message": "missing weight"}})
    result = resolve_resources(settings, inventory)
    assert {row["module"] for row in result["issues"]} == {"base_dual"}


def test_native_and_face_dependencies_are_checked_independently():
    settings = validate_settings({"pipeline_version": 5, "base_mode": "normal", "upscalers": {"nvidia": {"enabled": True}, "face_refine": {"enabled": True, "enable_segmentation": False}}})
    inventory = catalog_inventory(settings, capabilities={"nvidia.vsr": {"status": "ready"}, "nvidia.dlss": {"status": "missing"}, "face.detect": {"status": "ready"}, "face.segment": {"status": "missing"}})
    assert resolve_resources(settings, inventory)["ready"]
    settings["upscalers"]["dlss"]["enabled"] = True
    assert {row["module"] for row in resolve_resources(settings, inventory)["issues"]} == {"dlss"}


def test_missing_enabled_lora_never_replaced():
    settings = validate_settings({"base_mode": "normal", "loras": [{"filename": "old.safetensors", "enabled": True, "strength": 1}]})
    result = resolve_resources(settings, catalog_inventory(settings, loras=["other.safetensors"]))
    assert result["issues"][0]["code"] == "missing_lora"
    assert result["effective_settings"]["loras"] == settings["loras"]


def test_lora_identity_only_freezes_enabled_entries_in_active_stacks():
    settings = validate_settings({"workbench": "single", "base_mode": "normal",
        "loras": [{"filename": "inactive.safetensors", "enabled": True, "strength": 1}],
        "single": {"normal_pipeline": "secondary", "loras_secondary": [
            {"filename": "selected.safetensors", "enabled": True, "strength": 1},
            {"filename": "disabled.safetensors", "enabled": False, "strength": 1}]}})
    inventory = catalog_inventory(settings, lora_files=[
        {"name": "selected.safetensors", "fingerprint": "file-v1", "status": "available"}])
    before = copy.deepcopy((settings, inventory))
    result = resolve_resources(settings, inventory)
    assert result["ready"] and not result["replacements"]
    assert [row for row in result["resources"] if row["kind"] == "loras"] == [{
        "field": "single.loras_secondary.0.filename", "kind": "loras",
        "name": "selected.safetensors", "fingerprint": "file-v1"}]
    assert (settings, inventory) == before
    inventory["lora_files"][0]["fingerprint"] = ""
    assert resolve_resources(settings, inventory)["issues"][0]["code"] == "invalid_lora"
    inventory["lora_files"] = []
    assert resolve_resources(settings, inventory)["issues"][0]["code"] == "missing_lora"


def test_encoder_type_follows_resolved_profile_and_is_reported():
    settings = validate_settings({"model_profile": "krea2", "base_mode": "normal"})
    settings["clip_type"] = "stable_diffusion"
    result = resolve_resources(settings, catalog_inventory(settings))
    assert result["effective_settings"]["clip_type"] == "krea2"
    assert {row["field"] for row in result["replacements"]} == {"clip_type"}


@pytest.mark.parametrize("version,post_enabled,expect_scale", [(2, False, False), (3, True, False), (4, True, False), (5, True, True)])
def test_pixel_node_requirements_follow_version(version, post_enabled, expect_scale):
    settings = validate_settings({"base_mode": "normal", "upscalers": {"pixel_hires": {"enabled": True}, "post_sampler": {"enabled": post_enabled}}})
    settings["pipeline_version"] = version
    inventory = catalog_inventory(settings, upscale_models=[settings["upscalers"]["pixel_hires"]["model_name"]],
                                  node_types=["UNETLoader", "CLIPLoader", "VAELoader", "CLIPTextEncode", "SaveImage", "KSampler", "UpscaleModelLoader", "ImageUpscaleWithModel"])
    inventory["resource_catalog"].append({"kind": "upscale_models", "name": settings["upscalers"]["pixel_hires"]["model_name"], "roles": ["upscale"], "status": "recognized"})
    result = resolve_resources(settings, inventory)
    assert any(row["field"] == "nodes.ImageScaleBy" for row in result["issues"]) is expect_scale


def test_invalid_fast_face_choice_is_not_treated_as_a_model_free_algorithm():
    settings = validate_settings({"base_mode": "normal", "upscalers": {"face_refine": {"enabled": True}}})
    settings["upscalers"]["face_refine"]["upscaler_model"] = "Fast imaginary option"
    result = resolve_resources(settings, catalog_inventory(settings))
    assert any(row["code"] == "invalid_choice" for row in result["issues"])


def test_empty_inventory_is_a_valid_configuration_state():
    class Empty(ComfyClient):
        async def object_info(self):
            return {"CLIPLoader": {"input": {"required": {"clip_name": [[]]}}}}
    client = Empty()
    inventory = asyncio.run(client.resource_inventory())
    assert inventory["models"] == inventory["clips"] == inventory["samplers"] == []
    result = resolve_resources(validate_settings({"base_mode": "normal"}), inventory)
    assert not result["ready"] and any(item["code"] == "missing_model" for item in result["issues"])


def test_missing_inspection_extension_does_not_raise_and_modules_are_explicit():
    class Client(ComfyClient):
        def __init__(self):
            super().__init__()
            self.paths = []
        async def _json(self, method, path, **kwargs):
            self.paths.append(path)
            raise ComfyError("404")
    async def run():
        client = Client()
        assert not (await client.resource_inspection())["supported"]
        await client.resource_inspection(modules=["nvidia"])
        assert client.paths == ["/anima/resources/inspect", "/anima/resources/inspect?probe=nvidia"]
    asyncio.run(run())
