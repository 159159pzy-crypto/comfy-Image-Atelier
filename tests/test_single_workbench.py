import copy
import json
from pathlib import Path

import pytest

from anima_webui.single_workbench import compose_single_prompt, effective_single_prompts, single_resource_issues
from anima_webui.model_profiles import get_model_profile
from anima_webui.resource_resolution import resolve_resources
from anima_webui.workflow import WorkflowError, WorkflowTemplates, migrate_settings, validate_settings


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def templates():
    return WorkflowTemplates.load(ROOT / "templates")


def submit(templates, overrides=None, runtime=None):
    settings = {"workbench": "single", "single": {"positive_prompt": "a cat"}}
    settings.update(overrides or {})
    return templates.submission(settings, 123, 456, "Single/test", "client", 1, single_runtime=runtime)


def assert_connected(api):
    for node_id, node in api.items():
        for name, value in node["inputs"].items():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and isinstance(value[1], int):
                assert value[0] in api, f"{node_id}.{name} -> {value}"


def test_single_defaults_preserve_random_contract():
    old = validate_settings({"steps": 8})
    assert old["workbench"] == "random"
    single = validate_settings({"workbench": "single"})
    assert single["count"] == 1
    assert single["base_mode"] == "normal"
    assert single["single"]["resize_mode"] == "crop"
    assert single["single"]["dual"]["scale"] == 1.0
    assert single["single"]["lora_prefix_managed_triggers"] == []
    assert not any(stage["enabled"] for stage in single["upscalers"].values())
    assert not any(stage["enabled"] for stage in single["single"]["prompt_processing"].values())


def test_single_prefix_trigger_ownership_is_independent_of_generation_triggers():
    raw = {"workbench": "single", "lora_managed_triggers": ["handwritten", "auto word"],
           "single": {"prefix": "handwritten, auto word",
                      "lora_prefix_managed_triggers": [" auto word ", "AUTO WORD", ""]}}
    before = copy.deepcopy(raw)
    settings = validate_settings(raw)
    assert settings["single"]["prefix"] == "handwritten, auto word"
    assert settings["single"]["lora_prefix_managed_triggers"] == ["auto word"]
    assert settings["lora_managed_triggers"] == ["handwritten", "auto word"]
    assert raw == before
    # Historical settings predate ownership tracking: do not claim handwritten text.
    del raw["single"]["lora_prefix_managed_triggers"]
    legacy = validate_settings(raw)
    assert legacy["single"]["lora_prefix_managed_triggers"] == []
    assert legacy["single"]["prefix"] == raw["single"]["prefix"]


@pytest.mark.parametrize("single", [
    {"runtime": {"input_image": "x.png"}}, {"input_image_id": "../x.png"},
    {"resize_mode": "original"}, {"denoise": float("nan")}, {"denoise": True},
    {"vae_decode": {"overlap": 512}}, {"dual": {"switch_step": 30}},
    {"vae_decode": {"temporal_overlap": 0}},
    {"dual": {"scale": 2.1}}, {"dlss": {"intensity": 1.1}},
    {"prompt_processing": {"expand": {"enabled": True}}},
    {"lora_prefix_managed_triggers": "word"},
    {"lora_prefix_managed_triggers": [1]},
    {"lora_prefix_managed_triggers": ["x" * 501]},
])
def test_reject_invalid_single_settings(single):
    with pytest.raises(WorkflowError):
        validate_settings({"workbench": "single", "base_mode": "dual_sampler", "single": single})


@pytest.mark.parametrize("workbench", ["random", "single"])
@pytest.mark.parametrize("legacy_unlock", [False, True])
def test_resource_choices_are_preserved_in_both_workbenches(workbench, legacy_unlock):
    custom = {"model_profile": "anima", "clip_name": "custom-clip", "vae_name": "custom-vae", "clip_type": "custom"}
    settings = validate_settings({**custom, "workbench": workbench, "single": {"unlock_resources": legacy_unlock}})
    for field in ("clip_name", "vae_name", "clip_type"):
        assert settings[field] == custom[field]


@pytest.mark.parametrize("profile_id,previous_id", [("krea2", "anima"), ("anima", "krea2")])
@pytest.mark.parametrize("clip_prefix", ["", "text_encoders/nested/", "text_encoders\\nested\\"])
def test_single_resolves_other_profile_resources_from_live_compatibility(templates, profile_id, previous_id, clip_prefix):
    profile, previous = get_model_profile(profile_id), get_model_profile(previous_id)
    raw = {"workbench": "single", "model_profile": profile_id, "model_name": profile["model_name"],
           "clip_name": clip_prefix + previous["clip_name"].upper(), "clip_type": previous["clip_type"],
           "single": {"unlock_resources": True, "positive_prompt": "a cat"}}
    before = copy.deepcopy(raw)
    for settings in (migrate_settings(raw), validate_settings(raw)):
        assert settings["clip_name"] == raw["clip_name"]
        assert settings["clip_type"] == raw["clip_type"]
    inventory = {
        "models": [profile["model_name"]], "clips": [raw["clip_name"], profile["clip_name"]],
        "vaes": [profile["vae_name"]],
        "resource_catalog": [
            {"kind": kind, "name": name, "roles": [role], "status": "recognized"}
            for kind, name, role in (
                ("models", profile["model_name"], profile_id + ".model"),
                ("clips", raw["clip_name"], previous_id + ".clip"),
                ("clips", profile["clip_name"], profile_id + ".clip"),
                ("vaes", profile["vae_name"], profile_id + ".vae"),
            )
        ],
    }
    resolution = resolve_resources(validate_settings(raw), inventory)
    assert resolution["ready"]
    assert {row["field"] for row in resolution["replacements"]} == {"clip_name", "clip_type"}
    payload = submit(templates, resolution["effective_settings"])
    clip = payload["prompt"]["167:57"]["inputs"]
    assert clip["clip_name"] == profile["clip_name"]
    assert clip["type"] == profile["clip_type"]
    metadata = payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]["settings"]
    assert metadata["clip_name"] == clip["clip_name"]
    assert metadata["clip_type"] == clip["type"]
    assert raw == before


def test_single_krea_preserves_custom_encoder_and_vae(templates):
    raw = {"model_profile": "krea2", "clip_name": "custom/qwen3vl_4b_bf16.safetensors",
           "clip_type": "krea2", "vae_name": "custom/vae.safetensors"}
    clip = submit(templates, raw)["prompt"]["167:57"]["inputs"]
    assert clip["clip_name"] == raw["clip_name"]
    assert clip["type"] == "krea2"
    assert validate_settings({**raw, "workbench": "single"})["vae_name"] == raw["vae_name"]


@pytest.mark.parametrize("manual,other_type", [(True, True), (False, False)])
def test_stale_encoder_migration_never_overrides_an_individual_selection(manual, other_type):
    before, current = get_model_profile("anima"), get_model_profile("krea2")
    settings = validate_settings({"model_profile": "krea2", "workbench": "single",
                                  "clip_name": before["clip_name"],
                                  "clip_type": (before if other_type else current)["clip_type"]})
    inventory = {"clips": [before["clip_name"], current["clip_name"]], "resource_catalog": [
        {"kind": "clips", "name": before["clip_name"], "roles": ["anima.clip"], "status": "recognized",
         "source": "manual" if manual else "header"},
        {"kind": "clips", "name": current["clip_name"], "roles": ["krea2.clip"], "status": "recognized"},
    ]}
    result = resolve_resources(settings, inventory)
    assert not result["ready"]
    assert result["effective_settings"]["clip_name"] == before["clip_name"]
    assert any(row.get("suggestion") == current["clip_name"] for row in result["issues"])


def test_prompt_composition_never_duplicates_managed_words():
    settings = validate_settings({"workbench": "single", "lora_managed_triggers": ["CAT", "soft fur"],
                                  "single": {"prefix": "prefix", "positive_prompt": "cat", "suffix": "suffix", "secondary_managed_triggers": ["dog"]}})
    assert compose_single_prompt(settings) == "prefix, cat, suffix"
    assert effective_single_prompts(settings, "cat") == {"primary": "cat, soft fur", "secondary": "cat, dog"}


@pytest.mark.parametrize("prose", ["girl's smile", "don't", "artists' style", "James' style"])
def test_single_prefix_apostrophes_do_not_duplicate_lora_triggers(prose):
    settings = validate_settings({"workbench": "single", "lora_managed_triggers": ["blue ink"],
                                  "single": {"prefix": f"{prose}, blue ink", "positive_prompt": "portrait",
                                             "lora_prefix_managed_triggers": ["blue ink"]}})
    positive = compose_single_prompt(settings)
    assert effective_single_prompts(settings, positive)["primary"] == f"{prose}, blue ink, portrait"


@pytest.mark.parametrize("version", [2, 3, 4])
def test_workflow_export_preserves_nonempty_prefix_ownership(templates, version):
    result = templates.submission({
        "pipeline_version": version, "workbench": "single", "base_mode": "normal",
        "single": {"prefix": "blue ink", "positive_prompt": "portrait",
                   "lora_prefix_managed_triggers": ["blue ink"]},
    }, 12345, 67890, "Prefix/export", "client", 1)
    png = result["extra_data"]["extra_pnginfo"]
    assert png["workflow"]["extra"]["single_workbench"]["settings"]["lora_prefix_managed_triggers"] == ["blue ink"]
    assert png["anima_random_webui"]["settings"]["single"]["lora_prefix_managed_triggers"] == ["blue ink"]


@pytest.mark.parametrize("profile", ["anima", "krea2", "moss_image"])
def test_secondary_uses_only_its_owned_or_handwritten_triggers(profile):
    from anima_webui.workflow import default_settings_for_profile
    settings = default_settings_for_profile(profile, "single")
    settings.update(lora_managed_triggers=["inkmark", "shared"])
    settings["single"].update(normal_pipeline="secondary", positive_prompt="A sign.",
                              prefix="hand, inkmark, shared, (red, blue:1.2)", suffix="soft light",
                              secondary_managed_triggers=["shared", "chalkmark"],
                              lora_prefix_managed_triggers=["inkmark", "shared"])
    actual = effective_single_prompts(settings, compose_single_prompt(settings))
    assert "inkmark" in actual["primary"] and "inkmark" not in actual["secondary"]
    assert "chalkmark" in actual["secondary"] and "chalkmark" not in actual["primary"]
    for output in actual.values():
        assert output.count("shared") == 1 and "(red, blue:1.2)" in output
    if profile != "anima":
        assert "A sign.\nsoft light" in actual["primary"]
    settings["single"]["lora_prefix_managed_triggers"] = []
    assert "inkmark" in effective_single_prompts(settings, compose_single_prompt(settings))["secondary"]


def test_normal_uses_frozen_per_pipeline_prompt_and_prunes_llm(templates):
    payload = submit(templates, {"single": {"normal_pipeline": "secondary", "secondary_zero_negative": True,
        "loras_secondary": [{"filename": "example.safetensors", "enabled": True, "strength": 0.7}] }},
        {"positive": "edited", "effective_positive": {"primary": "one", "secondary": "two"}})
    api = payload["prompt"]
    assert_connected(api)
    sampler = api["691:1240"]["inputs"]
    assert sampler["model"] == ["243", 0]
    assert api["single:secondary:positive"]["inputs"]["text"] == "two"
    assert api["single:secondary:zero"]["class_type"] == "ConditioningZeroOut"
    assert api["243"]["inputs"]["text"] == ""
    assert "72" not in api
    assert not any(n["class_type"] in {"PromptExpand", "PreviewAny", "AaaliceImagePicker"} for n in api.values())
    metadata = payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]
    assert metadata["single_runtime"]["effective_positive"]["secondary"] == "two"


def test_img2img_requires_internal_uploaded_image(templates):
    settings = {"generation_mode": "img2img", "single": {"input_image_id": "asset123", "denoise": 0.37}}
    validate_settings({"workbench": "single", "generation_mode": "img2img"})  # draft without upload
    with pytest.raises(WorkflowError):
        submit(templates, settings)
    with pytest.raises(WorkflowError):
        submit(templates, settings, {"input_image": "C:/private.png"})
    api = submit(templates, settings, {"input_image": "single/asset123.png"})["prompt"]
    assert_connected(api)
    assert api["single:input"]["inputs"]["image"] == "single/asset123.png"
    assert api["single:encode"]["class_type"] == "VAEEncodeTiled"
    assert api["691:1240"]["inputs"]["latent_image"] == ["single:encode", 0]
    assert api["691:1240"]["inputs"]["denoise"] == 0.37
    assert "691:53" not in api
    with pytest.raises(WorkflowError):
        submit(templates, {**settings, "base_mode": "dual_sampler"})


def test_dual_has_independent_samplers_loras_and_real_sesqui(templates):
    """The attachment runs a full first pass, then a partial second pass."""
    api = submit(templates, {"base_mode": "dual_sampler", "steps": 24, "cfg": 3,
        "single": {"dual": {"switch_step": 10, "scale": 1.7, "second_cfg": 5,
                             "second_pipeline": "secondary", "second_sampler_name": "heun", "second_scheduler": "beta"}}})["prompt"]
    assert_connected(api)
    first, second = [api[node]["inputs"] for node in ("701:1245", "701:1246")]
    assert first["steps"] == first["end_at_step"] == second["steps"] == second["end_at_step"] == 24
    assert first["cfg"] == 3 and second["cfg"] == 5
    assert second["start_at_step"] == 10 and second["model"] == ["243", 0]
    assert second["sampler_name"] == "heun" and second["scheduler"] == "beta"
    assert api["701:1450"]["class_type"] == "SesquiLatentUpscale"
    assert api["701:1450"]["inputs"]["scale"] == 1.7


@pytest.mark.parametrize("base", ["normal", "dual_sampler"])
@pytest.mark.parametrize("nvidia", [False, True])
def test_all_postprocess_stages_connect_and_dlss_is_real(templates, base, nvidia):
    payload = submit(templates, {"base_mode": base, "single": {"dlss": {"enabled": True}, "vae_decode": {"tiled": False}},
        "upscalers": {"latent": {"enabled": True}, "seedvr2": {"enabled": True},
                      "nvidia": {"enabled": nvidia}, "face_refine": {"enabled": True}}})
    api = payload["prompt"]
    assert_connected(api)
    assert api["704:1064"]["class_type"] == "SesquiLatentUpscale"
    assert api["704:359"]["class_type"] == "VAEDecode"
    assert any(node["class_type"] == "DLSS5NeuralRender" for node in api.values()) == nvidia
    assert api["1253:1215"]["inputs"]["model"] == ["243", 0]


def test_no_runtime_or_template_mutation(templates):
    runtime = {"positive": "frozen", "effective_positive": {"primary": "a", "secondary": "b"}}
    before = copy.deepcopy(runtime)
    template_before = json.dumps(templates.api, sort_keys=True)
    submit(templates, runtime=runtime)
    assert runtime == before
    assert json.dumps(templates.api, sort_keys=True) == template_before


def test_resource_checks_are_specific_to_enabled_single_features():
    settings = validate_settings({"workbench": "single", "base_mode": "dual_sampler", "upscalers": {"nvidia": {"enabled": True}}})
    issues = single_resource_issues(settings, {"node_types": [], "samplers": ["heun"], "schedulers": ["simple"]})
    names = {item["name"] for item in issues}
    assert {"DLSS5NeuralRender", "SesquiLatentUpscale", "euler"} <= names
    assert "PromptExpand" not in names
    assert single_resource_issues(validate_settings({}), {"node_types": []}) == []


def test_runtime_asset_and_job_ids_are_retained_in_png_metadata(templates):
    payload = submit(templates, runtime={"positive": "saved", "prompt_job_id": "job_123", "input_image_id": "asset_123"})
    runtime = payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]["single_runtime"]
    assert runtime["prompt_job_id"] == "job_123"
    assert runtime["input_image_id"] == "asset_123"


def test_live_face_contract_rejects_stale_rotation_and_wide_saved_ranges():
    settings = validate_settings({"workbench": "single", "upscalers": {"face_refine": {
        "enabled": True, "manual_rotation": "90", "steps": 120, "processing_resolution": 256}}})
    resources = {"node_inputs": {"ForbiddenVisionFaceProcessorIntegrated": {
        "manual_rotation": [["None", "90° CW", "90° CCW", "180°"]],
        "steps": ["INT", {"min": 1, "max": 100}],
        "processing_resolution": ["INT", {"min": 512, "max": 2048}],
    }}}
    names = {issue["name"] for issue in single_resource_issues(settings, resources)}
    assert names == {"manual_rotation=90", "steps=120", "processing_resolution=256"}
    settings["upscalers"]["face_refine"]["enabled"] = False
    assert single_resource_issues(settings, resources) == []
    settings["workbench"] = "random"
    settings["upscalers"]["face_refine"]["enabled"] = True
    assert single_resource_issues(settings, resources) == []


def test_live_nvidia_dynamic_combo_checks_selected_branch_and_quality():
    settings = validate_settings({"workbench": "single", "upscalers": {"nvidia": {
        "enabled": True, "scale": 8, "quality": "obsolete"}}})
    resources = {"node_inputs": {"RTXVideoSuperResolution": {
        "resize_type": ["COMFY_DYNAMICCOMBO_V3", {"options": [
            {"key": "scale by multiplier", "inputs": {"required": {"scale": ["FLOAT", {"min": 1, "max": 4}]}}},
            {"key": "target dimensions", "inputs": {"required": {"width": ["INT", {"min": 64, "max": 16384}]}}},
        ]}],
        "quality": ["COMBO", {"options": ["LOW", "MEDIUM", "HIGH", "ULTRA"]}],
    }}}
    names = {issue["name"] for issue in single_resource_issues(settings, resources)}
    assert names == {"resize_type.scale=8.0", "quality=obsolete"}
    nvidia = settings["upscalers"]["nvidia"]
    nvidia.update(scale=4, quality="HIGH")
    assert single_resource_issues(settings, resources) == []
    nvidia["resize_type"] = "target dimensions"
    assert {item["name"] for item in single_resource_issues(settings, resources)} == {"resize_type.width"}
    nvidia["enabled"] = False
    assert single_resource_issues(settings, resources) == []


def test_live_vae_contract_checks_only_encoders_that_will_run():
    settings = validate_settings({"workbench": "single", "single": {"vae_encode": {"temporal_overlap": 4}}})
    resources = {"node_inputs": {"VAEEncodeTiled": {"temporal_overlap": ["INT", {"min": 8, "max": 4096}]}}}
    # A txt2img base does not encode an image; saved img2img settings may differ.
    assert single_resource_issues(settings, resources) == []
    settings["generation_mode"] = "img2img"
    assert {item["name"] for item in single_resource_issues(settings, resources)} == {"temporal_overlap=4"}
    settings["single"]["vae_encode"]["tiled"] = False
    assert single_resource_issues(settings, resources) == []


def test_seedvr_tiles_use_the_same_live_vae_limits_as_base_tiles():
    settings = validate_settings({"workbench": "single", "upscalers": {"seedvr2": {
        "enabled": True, "encode": {"temporal_overlap": 0}, "decode": {"tile_size": 8192}}}})
    resources = {"node_inputs": {
        "VAEEncodeTiled": {"temporal_overlap": ["INT", {"min": 4, "max": 4096}]},
        "VAEDecodeTiled": {"tile_size": ["INT", {"min": 64, "max": 4096}]},
    }}
    issues = single_resource_issues(settings, resources)
    assert {item["name"] for item in issues} == {"temporal_overlap=0", "tile_size=8192"}
    assert all("SeedVR2" in item["label"] for item in issues)
    settings["upscalers"]["seedvr2"]["enabled"] = False
    assert single_resource_issues(settings, resources) == []


def test_live_single_optional_enums_can_change_without_invalidating_disabled_drafts():
    settings = validate_settings({"workbench": "single", "upscalers": {"nvidia": {"enabled": True}}})
    resources = {"node_inputs": {"DLSS5NeuralRender": {"style": [["自然"]]}}}
    assert {item["name"] for item in single_resource_issues(settings, resources)} == {"style=电影"}
    settings["upscalers"]["nvidia"]["enabled"] = False
    assert single_resource_issues(settings, resources) == []


def test_live_face_blur_strength_accepts_node_supported_values_above_one():
    settings = validate_settings({"workbench": "single", "upscalers": {"face_refine": {
        "enabled": True, "sampling_mask_blur_strength": 6}}})
    resources = {"node_inputs": {"ForbiddenVisionFaceProcessorIntegrated": {
        "sampling_mask_blur_strength": ["FLOAT", {"min": 0.1, "max": 6}],
    }}}
    assert single_resource_issues(settings, resources) == []
    settings["upscalers"]["face_refine"]["sampling_mask_blur_strength"] = 0
    assert single_resource_issues(settings, resources)
