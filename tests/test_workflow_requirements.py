"""Exercise the HTTP resolver, queue and real graph renderer against an isolated peer."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import FormData
from aiohttp.test_utils import TestServer
from generation_client import ConfirmingClient, approved_fixture_models

from anima_webui.model_profiles import MODEL_PROFILE_IDS
from anima_webui.server import MANAGER_KEY, create_app
from anima_webui.workflow import WorkflowError, WorkflowTemplates, default_settings_for_profile, validate_settings
from test_resource_resolution_api import InspectedComfy
from test_server import APP_DIR, _write_fake_tools
from test_single_backend import png


def settings_for(profile, workbench, mode="normal"):
    raw = default_settings_for_profile(profile, workbench)
    for stage in raw["upscalers"].values():
        stage["enabled"] = False
    raw["single"]["positive_prompt"] = "apple"
    raw.update(base_mode=mode, count=1, extra_prompt="apple", loras=[])
    return validate_settings(raw)


def classes(graph):
    return {node["class_type"] for node in graph.values()}


class VersionedGraphTests(unittest.TestCase):
    def test_face_pre_upscale_rechecks_graph_filename_and_algorithm(self):
        from anima_webui.workflow_requirements import graph_issues
        templates = WorkflowTemplates.load(APP_DIR / "templates")
        for version in (2, 5):
            raw = settings_for("anima", "random")
            raw["pipeline_version"] = version
            raw["upscalers"]["face_refine"].update(
                enabled=True, enable_pre_upscale=True, upscaler_model="sub%20dir/model.pth")
            settings = validate_settings(raw)
            graph = templates.submission(settings, 42, 23, "test", "test", 1, resolved_prompt_full="apple",
                                         execution_nonce=11, resolved_resources=True)["prompt"]
            face = next(node["inputs"] for node in graph.values()
                        if node["class_type"] == "ForbiddenVisionFaceProcessorIntegrated")
            for name in ("sub%20dir/model.pth", "Fast 4x (Lanczos)", ["1", 0], None):
                with self.subTest(version=version, name=name):
                    face["upscaler_model"] = name
                    issues = graph_issues(graph, settings, {})
                    self.assertTrue(any(i["field"] == "upscalers.face_refine.upscaler_model"
                                        for i in issues), issues)
            face.update(enable_pre_upscale=False, upscaler_model="Fast 4x (Lanczos)")
            issues = graph_issues(graph, settings, {})
            self.assertTrue(any(i["field"] == "upscalers.face_refine.upscaler_model" for i in issues), issues)

    def test_flattened_workflows_skip_unrelated_attachment_data_and_isolate_outputs(self):
        class UnusedAttachment(dict):
            def __deepcopy__(self, memo):
                raise AssertionError("per-request copy of an unused editor attachment")

        templates = WorkflowTemplates.load(APP_DIR / "templates")
        original = copy.deepcopy(templates.ui)
        templates.ui["unrelated"] = UnusedAttachment()
        for bench in ("random", "single"):
            for version in (3, 4, 5):
                with self.subTest(workbench=bench, version=version):
                    settings = settings_for("anima", bench)
                    settings["pipeline_version"] = version
                    preview = templates.preview_graph(settings)
                    payload = templates.submission(settings, 1, 1, "preview", "test", 1,
                                                   resolved_prompt_full="preview", execution_nonce=1,
                                                   resolved_resources=True)
                    self.assertEqual(preview, payload["prompt"])
                    ui = payload["extra_data"]["extra_pnginfo"]["workflow"]
                    self.assertNotIn("unrelated", ui)
                    self.assertTrue(ui["nodes"])
                    ui["nodes"][0]["properties"].clear()
                    ui["nodes"].clear()
        del templates.ui["unrelated"]
        self.assertEqual(templates.ui, original)

    def test_all_supported_renderers_agree_with_their_attachments_and_main_model(self):
        from anima_webui.workflow_requirements import main_model_loader, submission_issues
        templates = WorkflowTemplates.load(APP_DIR / "templates")
        for profile in MODEL_PROFILE_IDS:
            for version in (2, 3, 4, 5):
                if profile == "moss_image" and version < 5:
                    with self.assertRaisesRegex(WorkflowError, "MOSS-Image 需要 v5"):
                        validate_settings({"model_profile": profile, "pipeline_version": version})
                    continue
                for bench in ("random", "single"):
                    for mode in ("normal", "dual_sampler"):
                        for enabled in (False, True):
                            with self.subTest(profile=profile, bench=bench, version=version, mode=mode, repair=enabled):
                                raw = settings_for(profile, bench, mode)
                                raw["pipeline_version"] = version
                                for stage in raw["upscalers"].values():
                                    stage["enabled"] = enabled
                                settings = validate_settings(raw)
                                payload = templates.submission(
                                    settings, 42, 23, "test", "test", 1, resolved_prompt_full="apple",
                                    execution_nonce=11, resolved_resources=True,
                                )
                                graph = payload["prompt"]
                                loader = graph[main_model_loader(graph)]
                                self.assertEqual(loader["inputs"]["unet_name"], settings["model_name"])
                                self.assertEqual(submission_issues(payload, settings, {"node_types": list(classes(graph))}), [])


class WorkflowRequirementsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.comfy = InspectedComfy()
        app = create_app(app_dir=APP_DIR, data_dir=root / "data", comfy=self.comfy,
                         anima_tools_dir=_write_fake_tools(root))
        self.manager = app[MANAGER_KEY]
        self.client = ConfirmingClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def configure(self, settings, **extra):
        profile = settings["model_profile"]
        supported = [settings["clip_type"]]
        runtime = {"input_image": "reference.png"} if settings["generation_mode"] == "img2img" else None
        graph = self.manager.templates.submission(
            settings, 42, 23, "test", "test", 1, resolved_prompt_full="apple", execution_nonce=11,
            single_runtime=runtime, resolved_resources=True,
        )["prompt"]
        inventory = self.comfy.inventory = {
            "node_types": sorted(classes(graph)), "clip_types": supported,
            "node_inputs": {"CLIPLoader": {"type": [supported]}},
            "samplers": ["euler", "er_sde"], "schedulers": ["simple", "normal"],
            **extra,
        }
        self.comfy.probes = []
        for kind, field, role in (("models", "model_name", "sft" if profile == "moss_image" else "model"),
                                  ("clips", "clip_name", "clip"), ("vaes", "vae_name", "vae")):
            inventory[kind] = [settings[field]]
            self.comfy.probes.append(self.comfy.item(kind, settings[field], [profile + "." + role]))
        return inventory

    async def resolve(self, settings):
        response = await self.client.post("/api/resources/resolve", json={"settings": settings})
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def generate(self, settings):
        result = await self.resolve(settings)
        self.assertTrue(result["ready"], result["issues"])
        self.assertFalse(result["replacements"])
        before = len(self.comfy.submissions)
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed", self.manager.snapshot())
        self.assertEqual(len(self.comfy.submissions), before + 1)
        return self.comfy.submissions[-1]

    async def blocked(self, settings, detail):
        result = await self.resolve(settings)
        self.assertFalse(result["ready"])
        self.assertTrue(any(detail in issue["message"] for issue in result["issues"]), result["issues"])
        before = len(self.comfy.submissions)
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 400, await response.text())
        self.assertIn(detail, (await response.json())["error"])
        self.assertEqual(len(self.comfy.submissions), before)

    async def test_all_12_v5_graphs_reject_every_missing_class_and_bad_encoder(self):
        # Original audit removed 150 individual classes. Derive the full matrix again
        # from actual submissions so adding a dependency also adds its negative case.
        deleted = 0
        for profile in MODEL_PROFILE_IDS:
            for bench in ("random", "single"):
                for mode in ("normal", "dual_sampler"):
                    with self.subTest(profile=profile, bench=bench, mode=mode):
                        settings = settings_for(profile, bench, mode)
                        inventory = self.configure(settings)
                        payload = await self.generate(settings)
                        required = classes(payload["prompt"])
                        self.assertEqual(set(inventory["node_types"]), required)
                        for node in sorted(required):
                            with self.subTest(node=node):
                                inventory["node_types"] = sorted(required - {node})
                                await self.blocked(settings, node)
                                deleted += 1
                        inventory["node_types"] = sorted(required)
                        inventory["clip_types"] = ["incompatible"]
                        inventory["node_inputs"]["CLIPLoader"]["type"] = [["incompatible"]]
                        await self.blocked(settings, "CLIPLoader")
        self.assertGreaterEqual(deleted, 150)
        self.assertEqual(len(self.comfy.submissions), 12)

    async def test_moss_cards_and_all_reference_paths_reach_submission(self):
        settings = settings_for("moss_image", "random")
        settings.update(prompt_source="krea_cards", krea_cast={
            "enabled": True, "version": 2, "character_mode": "off", "clothing_mode": "off",
            "motif_mode": "fixed", "motif_fixed": "Moonlit lake.",
        })
        self.configure(settings)
        payload = await self.generate(settings)
        self.assertIn("Moonlit lake.", payload["prompt"]["moss:primary:positive"]["inputs"]["text"])

        form = FormData()
        form.add_field("image", png(), filename="reference.png", content_type="image/png")
        asset = await (await self.client.post("/api/input-images", data=form)).json()
        self.comfy.upload_image = AsyncMock(return_value="Atelier/reference.png")
        for profile in MODEL_PROFILE_IDS:
            with self.subTest(profile=profile):
                settings = settings_for(profile, "single")
                settings["generation_mode"] = "img2img"
                settings["single"]["input_image_id"] = asset["id"]
                inventory = self.configure(settings)
                self.assertIn("LoadImage", inventory["node_types"])
                self.assertNotIn("EmptyLatentImage", inventory["node_types"])
                submitted = await self.generate(settings)
                self.assertIn("Atelier/reference.png", [node["inputs"].get("image") for node in submitted["prompt"].values()])
                inventory["node_types"].remove("LoadImage")
                await self.blocked(settings, "LoadImage")

    async def test_node_added_by_the_renderer_after_admission_is_checked_before_dispatch(self):
        settings = settings_for("anima", "single")
        self.configure(settings)
        original = self.manager.templates.submission

        def changed(*args, **kwargs):
            payload = original(*args, **kwargs)
            next(node for node in payload["prompt"].values() if node["class_type"] == "EmptyLatentImage")["class_type"] = "NewLatentNode"
            return payload

        with patch.object(self.manager.templates, "submission", changed):
            response = await self.client.post("/api/batches", json=settings)
            self.assertEqual(response.status, 201, await response.text())
            await self.manager.wait()
        self.assertEqual(self.comfy.submissions, [])
        self.assertIn("NewLatentNode", self.manager.snapshot()["error"])

    async def test_actual_parameter_and_encoder_options_are_not_inferred_from_their_defaults(self):
        settings = settings_for("krea2", "random")
        inventory = self.configure(settings)
        inventory["node_inputs"]["EmptyLatentImage"] = {"width": ["INT", {"max": settings["width"] - 1}]}
        await self.blocked(settings, "width")
        inventory["node_inputs"] = {"CLIPLoader": {"type": ["COMBO", {"options": ["stable_diffusion"]}]}}
        await self.blocked(settings, "CLIPLoader")
        inventory["node_inputs"] = {}
        inventory["clip_types"] = []
        await self.blocked(settings, "CLIPLoader")

    async def test_legacy_attachment_keeps_group_controls_but_uses_selected_loader_values(self):
        from anima_webui.workflow_requirements import submission_issues
        for bench in ("single", "random"):
            settings = settings_for("krea2", bench)
            settings.update(pipeline_version=2, model_name="local/primary.safetensors",
                            clip_name="local/encoder.safetensors", vae_name="local/decoder.safetensors")
            settings["upscalers"]["seedvr2"].update(enabled=True, model_name="other/repair.safetensors")
            args = (settings, 1, 2, "test", "client", 1)
            archived = self.manager.templates.submission(*args, resolved_prompt_full="hello")
            payload = self.manager.templates.submission(*args, resolved_prompt_full="hello", resolved_resources=True)
            graph = payload["prompt"]
            self.assertEqual(graph, archived["prompt"])
            self.assertNotIn("pipeline", archived["extra_data"]["extra_pnginfo"]["workflow"]["extra"])
            workflow = payload["extra_data"]["extra_pnginfo"]["workflow"]
            groups = {group["id"]: group for group in workflow["definitions"]["subgraphs"]}
            for key, field in (("167:56", "unet_name"), ("167:57", "clip_name"),
                               ("167:58", "vae_name"), ("712:716", "unet_name")):
                parent, child = map(int, key.split(":"))
                group = next(node["type"] for node in workflow["nodes"] if node["id"] == parent)
                visual = next(node for node in groups[group]["nodes"] if node["id"] == child)
                self.assertEqual(visual["widgets_values"][0], graph[key]["inputs"][field])
                if field == "clip_name":
                    self.assertEqual(visual["widgets_values"][1], "krea2")
            self.assertEqual(submission_issues(payload, settings, {}), [])
            visual["widgets_values"][0] = "stale"
            self.assertIn("workflow_mismatch", [i["code"] for i in submission_issues(payload, settings, {})])

    async def test_resolved_v2_attachment_and_png_follow_dispatch(self):
        settings = settings_for("krea2", "random")
        settings.update(pipeline_version=2, model_name="custom/model.safetensors")
        self.configure(settings)
        payload = await self.generate(settings)
        workflow = payload["extra_data"]["extra_pnginfo"]["workflow"]
        self.assertEqual(workflow["extra"]["pipeline"]["api_prompt"], payload["prompt"])
        outer = next(node for node in workflow["nodes"] if node["id"] == 167)
        group = next(group for group in workflow["definitions"]["subgraphs"] if group["id"] == outer["type"])
        unet = next(node for node in group["nodes"] if node["type"] == "UNETLoader")
        self.assertEqual(unet["widgets_values"][0], settings["model_name"])

    async def test_native_v2_dispatch_preserves_actual_prompts_sampling_and_output_in_the_editor(self):
        from anima_webui._vendor.sd_prompt_reader.comfyui import parse_comfyui
        from anima_webui.pipeline_v3 import attached_nodes
        from anima_webui.workflow_requirements import submission_issues

        for profile, bench in (("krea2", "random"), ("anima", "single")):
            with self.subTest(profile=profile, workbench=bench):
                settings = settings_for(profile, bench)
                settings.update(pipeline_version=2, width=704, height=976, steps=13, cfg=5.25,
                                zero_negative=False, extra_prompt="blue stone", negative_prompt="fog")
                settings["single"]["positive_prompt"] = "blue stone"
                if bench == "random":
                    settings["krea_cast"] = {"enabled": True, "version": 2, "character_mode": "off",
                                             "clothing_mode": "off", "motif_mode": "fixed", "motif_fixed": "lake"}
                self.configure(settings)
                payload = await self.generate(settings)
                workflow = payload["extra_data"]["extra_pnginfo"]["workflow"]
                graph = payload["prompt"]
                self.assertIn("UNETLoader", classes(graph))
                self.assertNotIn("AtelierVerifiedUNETLoader", classes(graph))
                self.assertEqual(submission_issues(payload, settings, {}), [])
                self.assertEqual(workflow["extra"]["pipeline"]["api_prompt"], graph)
                self.assertEqual(attached_nodes(workflow)["167:56"]["widgets_values"][0], settings["model_name"])
                nodes = workflow["nodes"]
                texts = [n["widgets_values"][0] for n in nodes if n["type"] == "CLIPTextEncode"]
                encoded = [n["inputs"]["text"] for n in graph.values() if n["class_type"] == "CLIPTextEncode"]
                self.assertTrue(any("blue stone" in text for text in encoded))
                self.assertCountEqual(texts, encoded)
                sampler = next(n for n in nodes if n["type"] == "KSampler")
                selected = graph["691:1240"]["inputs"]
                self.assertEqual(sampler["widgets_values"][:4], [selected["seed"], "fixed", 13, 5.25])
                self.assertEqual([n["widgets_values"][0] for n in nodes if n["type"] == "SaveImage"],
                                 [graph["v2:output"]["inputs"]["filename_prefix"]])
                imported, = parse_comfyui(workflow)["candidates"]
                self.assertIn("blue stone", imported["text"])
                self.assertEqual(imported["negative"], "fog")
                self.assertEqual(imported["parameters"]["model"], settings["model_name"])
                self.assertEqual(imported["parameters"]["seed"], str(selected["seed"]))
                sampler["widgets_values"][2] = 20
                self.assertIn("workflow_mismatch", {i["code"] for i in submission_issues(payload, settings, {})})

    async def test_native_v2_editor_missing_a_group_connection_cannot_be_dispatched(self):
        from anima_webui import native_v2_workflow

        settings = settings_for("anima", "single")
        settings.update(pipeline_version=2, zero_negative=False)
        self.configure(settings)
        render = native_v2_workflow.prepare_native_v2

        def disconnect(payload, template):
            render(payload, template)
            workflow = payload["extra_data"]["extra_pnginfo"]["workflow"]
            workflow["definitions"]["subgraphs"][0]["links"].pop()

        with patch.object(native_v2_workflow, "prepare_native_v2", disconnect):
            response = await self.client.post("/api/batches", json=settings)
            self.assertEqual(response.status, 201, await response.text())
            await self.manager.wait()
        self.assertEqual(self.comfy.submissions, [])
        self.assertIn("可编辑工作流不一致", self.manager.snapshot()["error"])

    async def test_embedded_v1_template_keeps_its_own_loader_contract(self):
        from anima_webui.workflow import DEFAULT_SETTINGS, read_json
        from anima_webui.workflow_requirements import submission_issues
        templates = WorkflowTemplates(read_json(APP_DIR / "templates/workflow_api.json"),
                                      read_json(APP_DIR / "templates/workflow_ui.json"))
        settings = validate_settings({**DEFAULT_SETTINGS, "loras": [
            {"enabled": True, "filename": "style.safetensors", "strength": 0.5},
        ]})
        payload = templates.submission(settings, 1, 2, "test", "client", 1, resolved_prompt_full="hello")
        ui = payload["extra_data"]["extra_pnginfo"]["workflow"]
        loader = next(n for n in ui["nodes"] if str(n["id"]) == "1")
        self.assertEqual(loader["widgets_values"][0], payload["prompt"]["1"]["inputs"]["unet_name"])
        self.assertNotIn("models", loader["properties"])  # Original template suggests a different preview model.
        inventory = {"node_types": sorted(classes(payload["prompt"]))}
        self.assertEqual(submission_issues(payload, settings, inventory), [])
        inventory["node_types"].remove("EmptyLatentImage")
        issues = submission_issues(payload, settings, inventory)
        self.assertEqual([issue["field"] for issue in issues], ["nodes.EmptyLatentImage"])

    async def test_required_inputs_optional_choices_and_late_schema_changes(self):
        settings = settings_for("anima", "random")
        inventory = self.configure(settings)
        schemas = {name: {} for name in inventory["node_types"]}
        self.comfy.workflow_schemas = AsyncMock(return_value=schemas)
        schemas["EmptyLatentImage"]["required"] = {"extra": ["INT"]}
        await self.blocked(settings, "extra")
        schemas["EmptyLatentImage"] = {"optional": {"width": ["COMBO", {"options": [64, 128]}]}}
        await self.blocked(settings, "width")
        schemas["EmptyLatentImage"] = {"required": {"width": ["BOOLEAN"]}}
        await self.blocked(settings, "width")
        schemas["EmptyLatentImage"] = {"required": {"width": ["INT", {"max": settings["width"]}]}}
        await approved_fixture_models(self.client.server.app, fingerprints={
            item["name"]: item["fingerprint"] for item in self.comfy.probes if item["kind"] == "models"
        })
        # Admission sees the node; final confirmation sees the same peer after
        # an extension change. No renderer modification is needed to trigger it.
        late = {name: data for name, data in schemas.items() if name != "VAEDecodeTiled"}
        self.comfy.workflow_schemas = AsyncMock(side_effect=[schemas, late])
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.comfy.submissions, [])
        self.assertIn("VAEDecodeTiled", self.manager.snapshot()["error"])

    async def test_all_repair_stages_and_hidden_dependencies(self):
        settings = settings_for("anima", "random")
        stages = settings["upscalers"]
        for stage in stages.values():
            stage["enabled"] = True
        inventory = self.configure(settings, upscale_models=[stages["pixel_hires"]["model_name"]])
        for kind, field, role in (("models", "model_name", "model"), ("vaes", "vae_name", "vae")):
            name = stages["seedvr2"][field]
            inventory[kind].append(name)
            self.comfy.probes.append(self.comfy.item(kind, name, ["seedvr2." + role]))
        for sampler in (stages["seedvr2"]["sampler"], stages["post_sampler"], stages["latent"]["sampler"]):
            inventory["samplers"].append(sampler["sampler_name"])
            inventory["schedulers"].append(sampler["scheduler"])
        inventory["samplers"].append(stages["face_refine"]["sampler"])
        inventory["schedulers"].append(stages["face_refine"]["scheduler"])
        caps = {name: {"status": "ready"} for name in (
            "sesqui.Wan 2.1", "face.detect", "face.segment", "nvidia.vsr", "nvidia.dlss",
        )}
        inspect = self.comfy.resource_inspection

        async def inspected(**kwargs):
            return {**await inspect(**kwargs), "capabilities": caps}

        self.comfy.resource_inspection = inspected
        payload = await self.generate(settings)
        submitted = classes(payload["prompt"])
        for name in ("UpscaleModelLoader", "ImageUpscaleWithModel", "ImageScaleBy", "SesquiLatentUpscale",
                     "ForbiddenVisionFaceProcessorIntegrated", "SeedVR2Conditioning", "SeedVR2Preprocess",
                     "SeedVR2PostProcessing", "RTXVideoSuperResolution", "DLSS5NeuralRender"):
            with self.subTest(name=name):
                self.assertIn(name, submitted)
                inventory["node_types"] = sorted(submitted - {name})
                await self.blocked(settings, name)
        inventory["node_types"] = sorted(submitted)
        for key in caps:
            with self.subTest(key=key):
                caps[key] = {"status": "missing", "message": "unavailable " + key}
                await self.blocked(settings, "unavailable " + key)
                caps[key] = {"status": "ready"}

    async def test_mismatched_lora_and_reference_are_detected_independently_from_workflow_metadata(self):
        from anima_webui.workflow_requirements import graph_issues
        settings = settings_for("anima", "single")
        inventory = self.configure(settings)
        graph = (await self.generate(settings))["prompt"]
        loader = next(n for n in graph.values() if n["class_type"] == "Lora Loader (LoraManager)")
        loader["inputs"]["loras"] = {"__value__": [{"active": True, "name": "another.safetensors", "strength": 1}]}
        self.assertIn("wrong_resource", [item["code"] for item in graph_issues(graph, settings, inventory)])
        loader["inputs"]["loras"] = {"__value__": []}
        graph["other"] = {"class_type": "LoadImage", "inputs": {"image": "other.png"}}
        inventory["node_types"].append("LoadImage")
        self.assertIn("wrong_resource", [item["code"] for item in graph_issues(graph, settings, inventory)])

    async def test_seed_model_and_vae_are_not_interchangeable_with_the_primary_loaders(self):
        from anima_webui.workflow_requirements import main_model_loader, submission_issues
        for profile in MODEL_PROFILE_IDS:
            with self.subTest(profile=profile):
                settings = settings_for(profile, "single", "dual_sampler")
                seed = settings["upscalers"]["seedvr2"]
                seed["enabled"] = True
                inventory = self.configure(settings)
                for kind, field, role in (("models", "model_name", "model"), ("vaes", "vae_name", "vae")):
                    inventory[kind].append(seed[field])
                    self.comfy.probes.append(self.comfy.item(kind, seed[field], ["seedvr2." + role]))
                payload = await self.generate(settings)
                graph = payload["prompt"]
                main = main_model_loader(dict(reversed(graph.items())))
                self.assertEqual(graph[main]["inputs"]["unet_name"], settings["model_name"])
                self.assertNotEqual(main, "v3:seed:model")
                self.assertEqual(submission_issues(payload, settings, inventory), [])
                hacked = copy.deepcopy(payload)
                first = next(n for n in hacked["prompt"].values() if n["class_type"] == "KSamplerAdvanced")
                first["inputs"]["model"] = ["v3:seed:model", 0]
                self.assertIn("main_model", [i["code"] for i in submission_issues(hacked, settings, inventory)])
                hacked = copy.deepcopy(payload)
                hacked["prompt"]["v3:seed:vae"]["inputs"]["vae_name"] = settings["vae_name"]
                self.assertIn("wrong_resource", [i["code"] for i in submission_issues(hacked, settings, inventory)])
                hacked = copy.deepcopy(payload)
                ui = hacked["extra_data"]["extra_pnginfo"]["workflow"]
                ui["extra"]["pipeline"]["api_prompt"][main]["inputs"]["unet_name"] = "stale"
                self.assertIn("workflow_mismatch", [i["code"] for i in submission_issues(hacked, settings, inventory)])
                hacked = copy.deepcopy(payload)
                ui = hacked["extra_data"]["extra_pnginfo"]["workflow"]
                next(n for n in ui["nodes"] if n["properties"]["pipeline_api_id"] == main)["widgets_values"][0] = "other"
                self.assertIn("workflow_mismatch", [i["code"] for i in submission_issues(hacked, settings, inventory)])
