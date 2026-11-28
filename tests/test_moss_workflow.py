import json
import asyncio
from pathlib import Path

import pytest

from anima_webui.launcher import configure_resources
from anima_webui.comfy import ComfyClient
from anima_webui.model_profiles import MOSS_VARIANTS, profile_public
from anima_webui.moss_workflow import SPECTRUM_INPUTS, spectrum_parameters
from anima_webui.pipeline_v3 import required_node_classes
from anima_webui.resource_resolution import resolve_resources
from anima_webui.resource_service import ResourceService
from anima_webui.workflow import WorkflowError, WorkflowTemplates, default_settings_for_profile, validate_settings


@pytest.fixture(scope="module")
def templates():
    return WorkflowTemplates.load(Path(__file__).resolve().parents[1] / "templates")


def submit(templates, settings, **extra):
    return templates.submission(settings, 42, 23, "moss/test", "test", 1,
                                resolved_prompt_full="a red house", execution_nonce=11, **extra)


def test_launcher_fallback_keeps_native_backslashes(templates):
    local = WorkflowTemplates(templates.api.copy(), templates.ui.copy())
    settings = default_settings_for_profile("moss_image")
    exact = "MOSS-Image\\" + settings["model_name"]
    configure_resources(local, {settings["model_name"]: exact})
    assert submit(local, settings)["prompt"]["moss:model"]["inputs"]["unet_name"] == exact


@pytest.mark.parametrize("separator", ["/", "\\"])
def test_live_loader_names_survive_resolution_and_submission(templates, separator):
    settings = default_settings_for_profile("moss_image")
    fields = [("models", "model_name", "sft", "moss:model", "unet_name"),
              ("clips", "clip_name", "clip", "moss:clip", "clip_name"),
              ("vaes", "vae_name", "vae", "moss:vae", "vae_name")]
    inventory = {"clip_types": ["moss_image"], "resource_inspection": {"items": []}}
    for kind, key, role, _, _ in fields:
        filename = "MOSS-Image" + separator + settings[key]
        inventory[kind] = [filename]
        inventory["resource_inspection"]["items"].append(
            {"kind": kind, "name": filename.replace("\\", "/"), "source": "header",
             "status": "recognized", "roles": ["moss_image." + role]})
    resolved = resolve_resources(settings, inventory)
    assert not resolved["issues"]
    graph = submit(templates, resolved["effective_settings"])["prompt"]
    for kind, _, _, node, name in fields:
        assert graph[node]["inputs"][name] == inventory[kind][0]


@pytest.mark.parametrize("workbench", ["single", "random"])
@pytest.mark.parametrize("variant", ["sft", "base"])
def test_plain_graph_and_public_inventory(templates, workbench, variant):
    settings = validate_settings({"model_profile": "moss_image", "moss_variant": variant, "workbench": workbench})
    assert settings["pipeline_version"] == 5
    graph = submit(templates, settings)["prompt"]
    assert graph["moss:model"]["inputs"]["unet_name"] == MOSS_VARIANTS[variant]
    assert graph["moss:clip"]["inputs"]["type"] == "moss_image"
    assert graph["moss:empty"]["class_type"] == "EmptyFlux2LatentImage"
    assert "moss:spectrum" not in graph
    assert "LoraLoaderModelOnly" not in required_node_classes(settings)
    public = profile_public("moss_image", available={"models": [f"MOSS-Image/{MOSS_VARIANTS[variant]}"]})
    for name, value in public["variants"].items():
        assert value["available"] is (variant == name)


@pytest.mark.parametrize("workbench", ["single", "random"])
def test_dual_spectrum_and_repair_use_correct_model_and_seed(templates, workbench):
    settings = default_settings_for_profile("moss_image", workbench)
    settings.update(base_mode="dual_sampler", spectrum_enabled=True)
    settings["upscalers"]["post_sampler"]["enabled"] = True
    settings["loras"] = [{"filename": r"moss\ink.safetensors", "enabled": True, "strength": 0.4}]
    payload = submit(templates, settings, spectrum_inputs=spectrum_parameters(spectrum_schema(False)))
    graph = payload["prompt"]
    sampling = payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]["execution_context"]["moss_sampling"]
    first, second, post = sampling["stages"]
    assert [s["stage"] for s in (first, second, post)] == ["base_first", "base_second", "post_sampler"]
    assert [s["seed"] for s in (first, second)] == [42, 42]
    assert [s["spectrum_enabled"] for s in (first, second, post)] == [True, False, False]
    assert first["cfg"] == second["cfg"] == 2.5
    assert (second["start_at_step"], second["end_at_step"], second["steps"]) == (8, 25, 25)
    assert post["denoise"] == graph["v3:post"]["inputs"]["denoise"]
    assert sampling["dual_upscale"] == {"method": "bicubic", "scale": 1.5}
    assert sampling["spectrum"] == spectrum_parameters(spectrum_schema(False))
    assert graph["moss:primary:lora:0"]["inputs"]["lora_name"] == r"moss\ink.safetensors"
    assert graph["moss:primary:slg"]["inputs"]["model"] == ["moss:primary:lora:0", 0]
    assert graph["moss:first"]["inputs"]["model"] == ["moss:spectrum", 0]
    assert graph["moss:second"]["inputs"]["model"] == graph["v3:post"]["inputs"]["model"] == ["moss:primary:slg", 0]
    assert graph["moss:first"]["inputs"]["noise_seed"] == ["v3:run:gate", 1]
    assert graph["v3:run:seed"]["inputs"]["value"] == graph["moss:second"]["inputs"]["noise_seed"] == 42
    assert graph["moss:second"]["inputs"]["start_at_step"] == 8
    assert graph["moss:enlarge"]["inputs"] == {"samples": ["moss:first", 0], "upscale_method": "bicubic", "scale_by": 1.5}
    assert required_node_classes(settings) >= {"SpectrumMOSSImageAdaptive", "LoraLoaderModelOnly"}


def test_img2img_layout_is_compiled_once_and_frozen_for_replay(templates):
    settings = default_settings_for_profile("moss_image", "single")
    settings.update(generation_mode="img2img", width=1024, height=768)
    settings["single"].update(positive_prompt="an orchard", denoise=0.45)
    settings["moss_layout"] = {"items": [{"label": "text", "caption": "a sign", "text": "春",
                                          "bbox": [0, 0.25, 0.5, 0.75]}]}
    settings["lora_managed_triggers"] = ["ink"]
    result = submit(templates, settings, single_runtime={"input_image": "prepared/source.png"})
    graph = result["prompt"]
    assert graph["moss:sample"]["inputs"]["denoise"] == 0.45
    sampling = result["extra_data"]["extra_pnginfo"]["anima_random_webui"]["execution_context"]["moss_sampling"]
    assert sampling["spectrum"] is None
    assert sampling["stages"][0]["denoise"] == 0.45
    assert graph["moss:sample"]["inputs"]["latent_image"] == ["moss:input:encode", 0]
    assert "moss:empty" not in graph
    ref = graph["moss:primary:positive"]["inputs"]["text"]
    assert graph[ref[0]]["class_type"] == "PrimitiveStringMultiline"
    text = graph[ref[0]]["inputs"]["value"]
    assert json.loads(text)["items"][0]["bbox"] == [-384, -256, 0, 256]
    assert json.loads(text)["summary"]["caption"] == "an orchard\nink"
    png = result["extra_data"]["extra_pnginfo"]
    frozen = png["anima_random_webui"]["single_runtime"]
    assert frozen["effective_positive"]["primary"] == text
    replay = submit(templates, settings, single_runtime=frozen)["prompt"]
    assert replay == graph
    ids = png["workflow"]["extra"]["pipeline_api_ids"]
    assert set(ids.values()) == set(graph)


@pytest.mark.parametrize("native", [True, False])
def test_layout_only_png_exposes_the_actual_prompt(templates, native):
    from io import BytesIO
    from PIL import Image, PngImagePlugin
    from anima_webui.prompt_metadata import extract_metadata

    settings = default_settings_for_profile("moss_image", "single")
    settings["moss_layout"] = {"items": [{"label": "text", "caption": "blue ink", "text": "NORTH\nGATE",
                                         "bbox": [0.1, 0.2, 0.5, 0.7]}]}
    payload = submit(templates, settings)
    png = PngImagePlugin.PngInfo()
    png.add_text("prompt", json.dumps(payload["prompt"]))
    if native:
        for key, value in payload["extra_data"]["extra_pnginfo"].items():
            png.add_text(key, json.dumps(value))
    buffer = BytesIO()
    Image.new("RGB", (16, 16)).save(buffer, format="PNG", pnginfo=png)
    buffer.seek(0)
    with Image.open(buffer) as saved:
        result = extract_metadata(saved)
    assert len(result["candidates"]) == 1
    actual = payload["prompt"]["moss:primary:layout"]["inputs"]["value"]
    assert result["text"] == actual
    assert json.loads(result["text"])["items"][0]["text"] == "NORTH\nGATE"


def test_version_geometry_and_enabled_sesqui_only():
    with pytest.raises(WorkflowError, match="v5"):
        validate_settings({"model_profile": "moss_image", "pipeline_version": 4})
    with pytest.raises(WorkflowError, match="16"):
        validate_settings({"model_profile": "moss_image", "width": 520})
    settings = default_settings_for_profile("moss_image", "random")
    settings["dual"].update(model_format="Wan 2.1", upscale_method="sesqui")
    validate_settings(settings)
    with pytest.raises(WorkflowError, match="Flux2"):
        validate_settings({**settings, "base_mode": "dual_sampler"})
    cards = validate_settings({**settings, "prompt_source": "krea_cards"})
    assert cards["krea_cast"]["enabled"] and cards["krea_cast"]["version"] == 2


@pytest.mark.parametrize("workbench", ["single", "random"])
@pytest.mark.parametrize("stage", ["base_dual", "latent"])
def test_sesqui_flux2_is_required_only_for_active_stage(workbench, stage):
    settings = default_settings_for_profile("moss_image", workbench)
    dual = stage == "base_dual"
    config = (settings["single"]["dual" if dual else "latent"] if workbench == "single"
              else settings["dual"] if dual else settings["upscalers"]["latent"])
    config["upscale_method"] = "sesqui"

    def weight_issues(capabilities):
        errors = resolve_resources(validate_settings(settings), {"capabilities": capabilities})["issues"]
        return [row for row in errors if row["field"] == "capabilities.sesqui.Flux2"]

    missing = {"sesqui.Flux2": {"status": "missing", "message": "缺少 Sesqui 权重：upscaler_Flux2.safetensors"}}
    assert not weight_issues(missing)
    if dual:
        settings["base_mode"] = "dual_sampler"
    else:
        settings["upscalers"]["latent"]["enabled"] = True
    issue, = weight_issues(missing)
    assert issue["module"] == stage and issue["code"] == "dependency_missing"
    assert "upscaler_Flux2.safetensors" in issue["message"]
    assert weight_issues({})[0]["code"] == "dependency_unknown"
    assert not weight_issues({"sesqui.Flux2": {"status": "ready"}})
    config["upscale_method"] = "bicubic"
    assert not weight_issues(missing)


def spectrum_schema(new_plugin):
    schema = {"model": ["MODEL"], "warmup_steps": ["INT", {"default": 8, "min": 0, "max": 64}],
              "detail_guard_steps": ["INT", {"default": 8}], "tail_actual_steps": ["INT", {"default": 2}],
              "post_guard_horizon_cap": ["INT", {"default": 6}], "window_size": ["FLOAT", {"default": 2}],
              "flex_window": ["FLOAT", {"default": 0.5}], "cache_device": [["main_device", "cpu"]]}
    if new_plugin:
        schema.update(error_tolerance=["FLOAT", {"default": 1}], debug=["BOOLEAN", {"default": False}],
                      warn_unverified_sampler=["BOOLEAN", {"default": True}])
    else:
        schema.update(debug=["BOOLEAN", {"default": False}], error_tolerance=["FLOAT", {"default": 1}])
    return schema


@pytest.mark.parametrize("new_plugin", [False, True])
def test_spectrum_honors_the_peer_order_and_numeric_boolean_defaults(templates, new_plugin):
    schema = spectrum_schema(new_plugin)

    async def checked_inventory():
        client = ComfyClient("http://127.0.0.1:8188")
        async def object_info():
            # Authoritative widget order is independent of JSON key ordering.
            return {"CLIPLoader": {}, "SpectrumMOSSImageAdaptive": {
                "input": {"required": dict(reversed(list(schema.items())))}, "input_order": {"required": list(schema)}}}
        client.object_info = object_info
        return await client.resource_inventory()

    inventory = asyncio.run(checked_inventory())
    settings = default_settings_for_profile("moss_image")
    settings["spectrum_enabled"] = True
    config = resolve_resources(settings, inventory)["spectrum_inputs"]
    result = submit(templates, settings, spectrum_inputs=config)
    inputs = result["prompt"]["moss:spectrum"]["inputs"]
    assert list(inputs) == list(schema)
    assert {key: inputs[key] for key in SPECTRUM_INPUTS} == SPECTRUM_INPUTS
    if new_plugin:
        assert inputs["warn_unverified_sampler"] is True
    widgets = next(row["widgets_values"] for row in result["extra_data"]["extra_pnginfo"]["workflow"]["nodes"]
                   if row["type"] == "SpectrumMOSSImageAdaptive")
    assert widgets == list(config.values()) and [type(v) for v in widgets] == [type(v) for v in config.values()]


def test_changed_spectrum_schema_requires_live_inputs_and_does_not_reuse_one_peers_config(templates):
    settings = default_settings_for_profile("moss_image")
    settings["spectrum_enabled"] = True
    with pytest.raises(WorkflowError, match="当前 ComfyUI"):
        submit(templates, settings)
    for revision in (True, False):
        schema = spectrum_schema(revision)
        config = spectrum_parameters(schema)
        actual = submit(templates, settings, spectrum_inputs=config)["prompt"]["moss:spectrum"]["inputs"]
        assert ("warn_unverified_sampler" in actual) == revision
    for key, spec in (("cache_key", ["STRING", {}]), ("adapter", ["MODEL"]), ("existing", ["FLOAT", {"forceInput": True}])):
        schema = {**spectrum_schema(True), key: spec}
        inventory = {"node_inputs": {"SpectrumMOSSImageAdaptive": schema}}
        result = resolve_resources(settings, inventory)
        assert "spectrum_inputs" not in result
        assert any(key in issue["message"] for issue in result["issues"])
        settings["spectrum_enabled"] = False
        assert all(key not in issue["message"] for issue in resolve_resources(settings, inventory)["issues"])
        settings["spectrum_enabled"] = True


def test_resource_refresh_reads_the_new_nodes_instead_of_the_prior_cached_schema():
    class ChangingPeer:
        cached = spectrum_schema(False)
        current = spectrum_schema(True)

        async def resource_classifications(self, kind, *, refresh=False):
            if refresh:
                self.cached = self.current
            return {"items": []}

        async def resource_inventory(self):
            return {"node_inputs": {"SpectrumMOSSImageAdaptive": self.cached}}

    peer = ChangingPeer()
    service = ResourceService(peer, None)
    for revision in (True, False):
        peer.current = spectrum_schema(revision)
        inventory = asyncio.run(service.inventory(refresh=True))
        actual = spectrum_parameters(inventory["node_inputs"]["SpectrumMOSSImageAdaptive"])
        assert ("warn_unverified_sampler" in actual) == revision
