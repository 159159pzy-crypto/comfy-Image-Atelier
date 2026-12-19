"""Resource selection crosses the HTTP, queue, graph and history boundaries."""
import copy
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestServer
from generation_client import ConfirmingClient

from test_server import APP_DIR, FakeComfy, _write_fake_tools
from anima_webui.comfy import ComfyError
from anima_webui.server import MANAGER_KEY, create_app
from anima_webui.workflow import DEFAULT_SETTINGS


class InspectedComfy(FakeComfy):
    def __init__(self):
        super().__init__()
        self.scan_calls = []
        self.lora_files = None
        self.inventory = {
            "models": ["custom-anima.safetensors", "seedvr2_7b_sharp_int8_convrot.safetensors"],
            "clips": ["renamed-encoder.safetensors"], "vaes": ["renamed-main-vae.safetensors", "seed-vae.safetensors"],
            "upscale_models": ["alternate.pth"], "samplers": ["euler", "er_sde"], "schedulers": ["simple", "normal"],
        }
        graph = json.loads((APP_DIR / "templates/workflow_api_v2.json").read_text(encoding="utf-8"))
        self.inventory["node_types"] = sorted({node["class_type"] for node in graph.values()} | {
            "PrimitiveInt", "ComfyMathExpression", "ImageUpscaleWithModel", "UpscaleModelLoader", "KSampler", "LatentUpscaleBy", "SaveImage", "ImageScaleBy", "VRAM_Debug"})
        self.probes = [
            self.item("models", "custom-anima.safetensors", ["anima.model"]),
            self.item("models", "seedvr2_7b_sharp_int8_convrot.safetensors", ["seedvr2.model"]),
            self.item("clips", "renamed-encoder.safetensors", ["anima.clip"]),
            self.item("vaes", "renamed-main-vae.safetensors", ["anima.vae", "krea2.vae"]),
            self.item("vaes", "seed-vae.safetensors", ["seedvr2.vae"]),
        ]

    @staticmethod
    def item(kind, name, roles):
        return {"kind": kind, "name": name, "roles": roles, "source": "header",
                "status": "recognized" if roles else "unknown", "fingerprint": "file-v1:" + name}

    async def scan_resources(self, kind):
        self.scan_calls.append(kind)

    async def resource_inventory(self):
        return copy.deepcopy(self.inventory)

    async def resource_inspection(self, *, refresh=False, modules=None):
        result = {"supported": True, "version": 1, "items": copy.deepcopy(self.probes), "capabilities": {}}
        if self.lora_files is not None:
            result["lora_files"] = copy.deepcopy(self.lora_files)
        return result


class ResourceResolutionApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.comfy = InspectedComfy()
        self.app = create_app(app_dir=APP_DIR, data_dir=root / "data", comfy=self.comfy,
                              anima_tools_dir=_write_fake_tools(root))
        self.client = ConfirmingClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.manager = self.app[MANAGER_KEY]

    def settings(self, **updates):
        value = copy.deepcopy(DEFAULT_SETTINGS)
        value.update(count=1, pipeline_version=5, base_mode="normal", loras=[])
        for section in ("artist", "character", "clothing", "pose", "background", "expression"):
            if f"random_{section}" in value:
                value[f"random_{section}"] = False
        for stage in value["upscalers"].values():
            stage["enabled"] = False
        value.update(updates)
        return value

    async def resolve(self, settings):
        response = await self.client.post("/api/resources/resolve", json={"settings": settings})
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def scan(self, kind, **overrides):
        if not hasattr(self, "instance_id"):
            self.instance_id = (await (await self.client.get("/api/status")).json())["instance_id"]
        body = {"kind": kind, "environment_id": self.comfy.environment_id, "instance_id": self.instance_id,
                "model_profile": "anima", **overrides}
        return await self.client.post("/api/resources/scan", json=body)

    async def test_explicit_scan_returns_current_environment_and_new_loader_items_per_kind(self):
        sequence = 0
        for path in ("/api/resources?refresh=1", "/api/resource-ownership?kind=loras&refresh=1", "/api/loras?refresh=1"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            data = await response.json()
            self.assertEqual(data["environment_id"], self.comfy.environment_id)
            self.assertGreater(data["read_sequence"], sequence)
            sequence = data["read_sequence"]
        row = await self.usage_row("models", "custom-anima.safetensors")
        save = await self.client.put("/api/resource-usages", json={
            "kind": "models", "name": row["name"], "fingerprint": row["fingerprint"],
            "roles": ["anima.model"], "usage_token": row["usage_token"],
        })
        self.assertEqual(save.status, 200, await save.text())
        self.assertEqual(self.comfy.scan_calls, [])

        async def populate(kind):
            self.comfy.scan_calls.append(kind)
            if kind == "models":
                self.comfy.inventory["models"].append("new.safetensors")
            else:
                self.comfy.preview_items = [{"filename": "new-lora.safetensors"}]

        self.comfy.scan_resources = populate
        for kind in ("models", "loras"):
            result = await self.scan(kind)
            self.assertEqual(result.status, 200, await result.text())
            data = await result.json()
            self.assertEqual((data["kind"], data["status"], data["environment_id"]),
                             (kind, "success", self.comfy.environment_id))
            self.assertEqual(data["inventory"]["model_profile"], "anima")
            self.assertGreater(data["inventory"]["read_sequence"], sequence)
            sequence = data["inventory"]["read_sequence"]
            if kind == "models":
                self.assertIn("new.safetensors", data["inventory"]["models"])
            else:
                self.assertEqual(data["inventory"]["items"][0]["filename"], "new-lora.safetensors")
            self.assertEqual(self.comfy.classification_calls[-1], (kind, True))
        self.assertEqual(self.comfy.scan_calls, ["models", "loras"])

    async def test_scan_rejects_unsupported_targets_and_stale_environments_before_and_after_calls(self):
        for kind, params, status in (("vaes", {}, 400), ("loras", {"environment_id": ""}, 400),
                                    ("loras", {"environment_id": "previous"}, 409),
                                    ("models", {"instance_id": "previous"}, 409),
                                    ("models", {"url": "https://example.invalid/"}, 400)):
            response = await self.scan(kind, **params)
            self.assertEqual(response.status, status, await response.text())
        self.assertEqual(self.comfy.scan_calls, [])

        async def changed_listener(expected):
            self.assertEqual(expected, self.comfy.environment_id)
            raise ComfyError("listener changed")

        self.comfy.verify_environment = changed_listener
        self.assertEqual((await self.scan("models")).status, 409)
        self.assertEqual(self.comfy.scan_calls, [])
        del self.comfy.verify_environment

        async def change_environment(kind):
            self.comfy.environment_id = "different"

        self.comfy.scan_resources = change_environment
        response = await self.scan("models")
        self.assertEqual(response.status, 409)
        self.assertEqual((await response.json())["code"], "scan_environment_changed")
        self.assertFalse(self.comfy.classification_calls)

    async def test_busy_scan_does_not_block_other_side_and_untrusted_readback_is_an_error(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def scan(kind):
            self.comfy.scan_calls.append(kind)
            if kind == "models":
                entered.set()
                await release.wait()
            else:
                raise TimeoutError()

        original = self.comfy.resource_classifications

        async def missing_index(kind, **options):
            if kind == "models":
                raise ComfyError("index failed")
            return await original(kind, **options)

        self.comfy.scan_resources = scan
        self.comfy.resource_classifications = missing_index
        first = asyncio.create_task(self.scan("models"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            duplicate = await self.scan("models")
            self.assertEqual(duplicate.status, 409)
            self.assertEqual((await duplicate.json())["code"], "scan_busy")
            other = await self.scan("loras")
            self.assertEqual(other.status, 504)
            self.assertEqual((await other.json())["code"], "scan_timeout")
        finally:
            release.set()
            result = await first
        self.assertEqual(result.status, 502)
        self.assertEqual((await result.json())["code"], "scan_read_failed")
        self.assertEqual(self.comfy.scan_calls, ["models", "loras"])
        self.comfy.resource_classifications = original
        self.assertEqual((await self.scan("models")).status, 200)

    async def test_disabled_seed_and_missing_recommendations_do_not_block_base(self):
        result = await self.resolve(self.settings())
        self.assertTrue(result["ready"], result["issues"])
        self.assertEqual(result["effective_settings"]["clip_name"], "renamed-encoder.safetensors")
        self.assertFalse(any(item["module"] == "seedvr2" for item in result["issues"] + result["replacements"]))

    async def test_selected_7b_is_frozen_in_graph_metadata_and_history(self):
        settings = self.settings()
        settings["upscalers"]["seedvr2"]["enabled"] = True
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        state = await response.json()
        self.assertTrue(state["resource_resolution"]["resourceChanged"])
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed", self.manager.snapshot())
        submission = self.comfy.submissions[-1]
        loaders = [node["inputs"] for node in submission["prompt"].values() if node["class_type"] == "UNETLoader"]
        self.assertIn("seedvr2_7b_sharp_int8_convrot.safetensors", [node["unet_name"] for node in loaders])
        meta = submission["extra_data"]["extra_pnginfo"]["anima_random_webui"]
        self.assertEqual(meta["settings"]["clip_name"], "renamed-encoder.safetensors")
        self.assertTrue(meta["resource_resolution"]["resourceChanged"])
        history = await (await self.client.get("/api/history")).json()
        record = history["items"][0]
        self.assertEqual(record["bound_resources"]["clip"], "renamed-encoder.safetensors")
        self.assertTrue(record["bound_resources"]["resource_resolution"]["resourceChanged"])

    async def test_empty_inventory_remains_configurable(self):
        for kind in ("models", "clips", "vaes", "upscale_models"):
            self.comfy.inventory[kind] = []
        inventory = await self.client.get("/api/resources")
        self.assertEqual(inventory.status, 200)
        self.assertEqual((await inventory.json())["models"], [])
        result = await self.resolve(self.settings())
        self.assertFalse(result["ready"])
        self.assertTrue(all(item["module"] == "base" for item in result["issues"]))

    async def test_old_single_lock_cannot_override_explicit_compatible_resources(self):
        settings = self.settings(workbench="single", clip_name="renamed-encoder.safetensors", vae_name="renamed-main-vae.safetensors",
                                 single={"unlock_resources": False})
        result = await self.resolve(settings)
        self.assertEqual(result["effective_settings"]["clip_name"], settings["clip_name"])
        self.assertEqual(result["effective_settings"]["vae_name"], settings["vae_name"])
        self.assertFalse(any(item["field"] in {"clip_name", "vae_name"} for item in result["replacements"]))

    async def usage_row(self, kind, name):
        if kind == "loras":
            response = await self.client.get("/api/resource-ownership?kind=loras")
            key = "items"
        else:
            response = await self.client.get("/api/resources")
            key = "resource_catalog"
        self.assertEqual(response.status, 200, await response.text())
        return next(row for row in (await response.json())[key] if row["kind"] == kind and row["name"] == name)

    @staticmethod
    def usage_target(row):
        return {key: row[key] for key in ("kind", "name", "fingerprint", "usage_token")}

    async def test_unknown_explicit_model_is_never_replaced_until_user_accepts_suggestion(self):
        name = "unclassified.safetensors"
        self.comfy.inventory["models"].append(name)
        self.comfy.base_models[name] = "Unknown"
        self.comfy.probes.append(self.comfy.item("models", name, []))
        settings = self.settings(model_name=name)
        result = await self.resolve(settings)
        self.assertFalse(result["ready"])
        self.assertEqual(result["effective_settings"]["model_name"], name)
        self.assertFalse(any(row["field"] == "model_name" for row in result["replacements"]))
        issue = next(row for row in result["issues"] if row["field"] == "model_name")
        self.assertEqual(issue["code"], "unknown_compatibility")
        self.assertEqual(issue["suggestion"], "custom-anima.safetensors")
        blocked = await self.client.post("/api/batches", json=settings)
        self.assertEqual(blocked.status, 400, await blocked.text())
        self.assertEqual(self.comfy.submissions, [])
        self.assertTrue((await self.resolve({**settings, "model_name": issue["suggestion"]}))["ready"])

    async def test_same_manual_conflict_can_be_selected_explicitly_but_never_as_a_template_default(self):
        seed = self.comfy.probes[1]
        saved = await self.client.put("/api/resource-usages", json={
            **self.usage_target(await self.usage_row("models", seed["name"])),
            "roles": ["anima.model"], "confirm_conflict": True,
        })
        self.assertEqual(saved.status, 200, await saved.text())
        settings = self.settings(model_name=seed["name"])
        explicit = await self.resolve(settings)
        self.assertTrue(explicit["ready"], explicit["issues"])
        self.assertEqual(explicit["effective_settings"]["model_name"], seed["name"])
        request = {"settings": settings, "default_fields": ["model_name"]}
        fresh = await (await self.client.post("/api/resources/resolve", json=request)).json()
        self.assertEqual(fresh["effective_settings"]["model_name"], self.comfy.probes[0]["name"])
        self.comfy.inventory["models"] = [seed["name"]]
        fresh = await (await self.client.post("/api/resources/resolve", json=request)).json()
        self.assertFalse(fresh["ready"])
        self.assertIn("explicit_choice_required", [issue["code"] for issue in fresh["issues"]])
        for invalid in (None, True, ["model_name", "positive_prompt"], [["model_name"]]):
            response = await self.client.post("/api/resources/resolve", json={**request, "default_fields": invalid})
            self.assertEqual(response.status, 400)

    async def test_all_five_loader_kinds_accept_explicit_structural_conflict_only_after_review(self):
        self.comfy.preview_items = [{"filename": "manual.lora", "structural_status": "recognized",
                                    "structural_roles": ["anima.lora"], "fingerprint": "v2:lora"}]
        self.comfy.probes.append({**self.comfy.item("upscale_models", "alternate.pth", []), "status": "incompatible"})
        for kind, name, role in (
            ("models", "custom-anima.safetensors", "seedvr2.model"),
            ("models", "seedvr2_7b_sharp_int8_convrot.safetensors", "anima.model"),
            ("clips", "renamed-encoder.safetensors", "krea2.clip"),
            ("vaes", "renamed-main-vae.safetensors", "moss_image.vae"),
            ("upscale_models", "alternate.pth", "upscale"),
            ("loras", "manual.lora", "krea2.lora"),
        ):
            with self.subTest(kind=kind, role=role):
                row = await self.usage_row(kind, name)
                self.assertIn(role, row["conflicting_roles"])
                target = self.usage_target(row)
                body = {**target, "roles": [role]}
                refused = await self.client.put("/api/resource-usages", json=body)
                self.assertEqual(refused.status, 400)
                self.assertIn("冲突", (await refused.json())["error"])
                saved = await self.client.put("/api/resource-usages", json={**body, "confirm_conflict": True})
                self.assertEqual(saved.status, 200, await saved.text())
                result = await self.usage_row(kind, name)
                self.assertEqual(result["manual_roles"], [role])
                self.assertTrue(result["manual_conflict"])
                self.assertEqual(result["automatic_roles"], row["automatic_roles"])
                stale = await self.client.delete("/api/resource-usages", json=target)
                self.assertEqual(stale.status, 400)
                self.assertEqual((await self.usage_row(kind, name))["manual_roles"], [role])

    async def test_aba_and_cross_environment_reuse_are_explicit_and_current(self):
        from anima_webui.server import RESOURCE_USAGE_KEY
        store = self.app[RESOURCE_USAGE_KEY]
        probe = self.comfy.probes[2]
        name = probe["name"]

        async def read():
            return await self.usage_row("clips", name)

        async def write(row, roles, expected=200, **extra):
            body = {**self.usage_target(row), "roles": roles, **extra}
            response = await self.client.put("/api/resource-usages", json=body)
            self.assertEqual(response.status, expected, await response.text())

        probe.update(fingerprint="v2:A", roles=[], status="unknown")
        await write(await read(), ["anima.clip"])
        probe["fingerprint"] = "v2:B"
        replacement = await read()
        self.assertIsNone(replacement["manual_roles"])
        self.assertEqual(replacement["carry_usage"]["roles"], ["anima.clip"])
        await write(replacement, ["krea2.clip"])
        probe["fingerprint"] = "v2:A"
        store.reload()
        self.assertEqual((await read())["manual_roles"], ["anima.clip"])
        probe["fingerprint"] = "v2:B"
        old = await read()
        self.assertEqual(old["manual_roles"], ["krea2.clip"])
        self.comfy.environment_id = "another-installation"
        alternate = await read()
        self.assertIsNone(alternate["manual_roles"])
        self.assertFalse(alternate["carry_usage"]["same_environment"])
        await write(old, ["anima.clip"], expected=400)
        probe["fingerprint"] = "v2:C"
        await write(alternate, ["krea2.clip"], expected=400, carry=True)
        self.assertIsNone((await read())["manual_roles"])
        probe["fingerprint"] = "v2:B"
        await write(await read(), ["krea2.clip"], carry=True)
        store.reload()
        self.assertEqual((await read())["manual_roles"], ["krea2.clip"])

    async def test_loader_choice_without_fingerprint_is_assignable_but_never_proves_the_file(self):
        from anima_webui.server import RESOURCE_USAGE_KEY
        name = "manual-unverified.safetensors"
        self.comfy.inventory["models"].append(name)
        self.comfy.base_models[name] = "Unknown"
        row = await self.usage_row("models", name)
        self.assertTrue(row["can_assign"])
        self.assertEqual(row["fingerprint"], "")
        target = self.usage_target(row)
        response = await self.client.put("/api/resource-usages", json={**target, "roles": ["anima.model"]})
        self.assertEqual(response.status, 200, await response.text())
        self.app[RESOURCE_USAGE_KEY].reload()
        self.assertEqual((await self.usage_row("models", name))["manual_roles"], ["anima.model"])
        result = await self.resolve(self.settings(model_name=name))
        self.assertTrue(result["ready"], result["issues"])
        actual = next(item for item in result["resources"] if item["field"] == "model_name")
        self.assertEqual(actual["fingerprint"], "")
        self.assertNotIn("verified_sha256", actual)
        self.comfy.probes.append(self.comfy.item("models", name, []))
        self.assertIsNone((await self.usage_row("models", name))["manual_roles"])

    async def test_undo_invalidates_delayed_save_and_duplicate_loader_names_block_claims(self):
        item = self.comfy.probes[2]
        target = self.usage_target(await self.usage_row("clips", item["name"]))
        body = {**target, "roles": []}
        self.assertEqual((await self.client.put("/api/resource-usages", json=body)).status, 200)
        claimed = self.usage_target(await self.usage_row("clips", item["name"]))
        self.assertEqual((await self.client.delete("/api/resource-usages", json=claimed)).status, 200)
        self.assertEqual((await self.client.put("/api/resource-usages", json=body)).status, 400)
        self.comfy.inventory["clips"].append(item["name"].upper())
        ambiguous = await self.usage_row("clips", item["name"])
        self.assertFalse(ambiguous["can_assign"])
        self.assertEqual(ambiguous["status"], "ambiguous")
        self.assertEqual((await self.client.put("/api/resource-usages", json=body)).status, 400)
        self.assertEqual((await (await self.client.get("/api/resource-usages")).json())["items"], [])

    async def test_manual_usage_requires_current_fingerprint_and_rejects_unconfirmed_conflicts(self):
        unknown = self.comfy.item("clips", "unknown.safetensors", [])
        self.comfy.inventory["clips"] = [unknown["name"]]
        self.comfy.probes.append(unknown)
        body = {key: unknown[key] for key in ("kind", "name", "fingerprint")}
        body["roles"] = ["anima.clip"]
        stale = await self.client.put("/api/resource-usages", json={**body, "fingerprint": "stale"})
        self.assertEqual(stale.status, 400)
        saved = await self.client.put("/api/resource-usages", json=body)
        self.assertEqual(saved.status, 200, await saved.text())
        self.assertTrue((await self.resolve(self.settings()))["ready"])
        self.comfy.probes[-1]["fingerprint"] = "changed"
        self.assertFalse((await self.resolve(self.settings()))["ready"])
        recognized = self.comfy.probes[0]
        forbidden = await self.client.put("/api/resource-usages", json={
            "kind": "models", "name": recognized["name"], "fingerprint": recognized["fingerprint"], "roles": ["krea2.model"]})
        self.assertEqual(forbidden.status, 400)

    async def test_recognized_shared_vae_can_be_restricted_excluded_and_restored(self):
        vae = self.comfy.probes[3]
        profile_vae = DEFAULT_SETTINGS["vae_name"]
        self.comfy.inventory["vaes"][0] = profile_vae
        vae["name"] = profile_vae
        vae.update(architecture="wan21_vae", evidence=["decoder.middle.0.residual.0.gamma"])
        identity = {key: vae[key] for key in ("kind", "name", "fingerprint")}
        async def row():
            payload = await (await self.client.get("/api/resources?refresh=1")).json()
            return next(item for item in payload["resource_catalog"] if item["name"] == vae["name"])
        for roles in (["krea2.vae"], []):
            response = await self.client.put("/api/resource-usages", json={**identity, "roles": roles})
            self.assertEqual(response.status, 200, await response.text())
            item = await row()
            self.assertEqual(item["architecture"], "wan21_vae")
            self.assertEqual(item["automatic_roles"], ["anima.vae", "krea2.vae"])
            self.assertEqual(item["manual_roles"], roles)
            profiles = (await (await self.client.get("/api/resources")).json())["model_profiles"]
            self.assertFalse(profiles["anima"]["available"]["vae"])
            self.assertEqual(profiles["krea2"]["available"]["vae"], bool(roles))
            self.assertFalse((await self.resolve(self.settings()))["ready"])
        restored = await self.client.delete("/api/resource-usages", json={"kind": "vaes", "name": vae["name"]})
        self.assertEqual(restored.status, 200)
        self.assertIsNone((await row())["manual_roles"])
        self.assertTrue((await self.resolve(self.settings()))["ready"])
        await self.client.put("/api/resource-usages", json={**identity, "roles": []})
        vae["fingerprint"] = "v2:replacement"
        self.assertIsNone((await row())["manual_roles"])
        stale = await self.client.put("/api/resource-usages", json={**identity, "roles": []})
        self.assertEqual(stale.status, 400)
        vae["status"] = "invalid"
        rejected = await self.client.put("/api/resource-usages",
                                         json={**identity, "fingerprint": vae["fingerprint"], "roles": ["anima.vae"]})
        self.assertEqual(rejected.status, 400)

    async def test_indexed_model_label_can_be_corrected_without_rewriting_auto_detection(self):
        model = self.comfy.probes[0]
        model.update(roles=[], status="unknown")
        self.comfy.base_models[model["name"]] = "Krea 2 Turbo"
        identity = {key: model[key] for key in ("kind", "name", "fingerprint")}
        response = await self.client.put("/api/resource-usages", json={**identity, "roles": ["anima.model"]})
        self.assertEqual(response.status, 200, await response.text())
        ownership = await (await self.client.get("/api/resource-ownership?kind=models")).json()
        row = next(item for item in ownership["items"] if item["name"] == model["name"])
        self.assertEqual((row["model_profile"], row["automatic_roles"], row["manual_roles"]),
                         ("anima", ["krea2.model"], ["anima.model"]))
        self.assertTrue((await self.resolve(self.settings()))["ready"])
        stale = await self.client.delete("/api/resource-usages", json={**identity, "fingerprint": "old-file"})
        self.assertEqual(stale.status, 400)
        restored = await self.client.delete("/api/resource-usages", json=identity)
        self.assertEqual(restored.status, 200)
        self.assertFalse((await self.resolve(self.settings()))["ready"])

    async def test_preflight_requires_only_the_submitted_templates_lora_node(self):
        loader = self.manager.templates.lora_loader_class
        self.comfy.inventory["node_types"].remove(loader)
        for workbench in ("random", "single"):
            with self.subTest(workbench=workbench):
                settings = self.settings(workbench=workbench, loras=[])
                graph = self.manager.templates.submission(settings, 1, 2, "test-graph", "client", 1)["prompt"]
                self.assertIn(loader, {node["class_type"] for node in graph.values()})
                result = await self.resolve(settings)
                self.assertTrue(any(loader in issue["message"] for issue in result["issues"]))
                native = await self.resolve({"workbench": workbench, "model_profile": "moss_image",
                                            "pipeline_version": 5, "spectrum_enabled": False})
                self.assertFalse(any(loader in issue["message"] for issue in native["issues"]))

    async def test_healthy_inspector_supplies_model_inventory_when_manager_is_offline(self):
        from anima_webui.comfy import ComfyError
        async def offline(kind, *, refresh=False):
            raise ComfyError("Manager 离线")
        self.comfy.resource_classifications = offline
        payload = await (await self.client.get("/api/resources?model_profile=anima")).json()
        self.assertEqual(payload["source"], "local-inspection")
        self.assertIn("custom-anima.safetensors", payload["models"])
        self.assertIn("离线", payload["manager_warning"])
        self.assertNotIn("classification_error", payload)

    async def test_all_history_modes_reject_missing_evidence_without_rewriting_original(self):
        settings = self.settings(random_background=True)
        settings["pools"]["background"] = {"mode": "all", "ids": [], "excluded_ids": []}
        await self.manager.history.create_batch("old", 1, settings)
        record = await self.manager.history.add_image(batch_id="old", sequence=1, prompt_id="old-prompt",
            image={"filename": "original.png", "type": "output"}, positive_prompt="original prompt",
            negative_prompt="original negative", sample_seed=123, prompt_seed=456, settings=settings,
            resolved_selection={}, resolved_prompt="original prompt")
        url = f"/api/history/{record['id']}"
        options = await (await self.client.get(url + "/regeneration-options")).json()
        for mode, option in options["modes"].items():
            with self.subTest(mode=mode):
                self.assertFalse(option["available"], option)
                self.assertIn("original_model_unverifiable", [e["code"] for e in option["resourceIssues"]])
                body = {"mode": mode}
                if mode != "replay":
                    body["count"] = 1
                if mode == "content_redraw":
                    body["sections"] = ["background"]
                response = await self.client.post(url + "/regenerate", json=body)
                self.assertEqual(response.status, 400, await response.text())
                self.assertIn("无法核实原主模型", (await response.json())["error"])
        self.assertFalse(self.comfy.submissions)
        self.assertEqual(self.manager.history.connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 1)
        original = await self.manager.history.get_image(record["id"])
        self.assertEqual(original["settings"]["model_name"], settings["model_name"])
        self.assertEqual((original["sample_seed"], original["prompt_seed"]), (123, 456))
        self.assertEqual((original["positive_prompt"], original["negative_prompt"]), ("original prompt", "original negative"))

    async def test_missing_active_lora_blocks_even_when_base_models_can_be_replaced(self):
        result = await self.resolve(self.settings(loras=[{"filename": "deleted.safetensors", "enabled": True, "strength": 1}]))
        self.assertFalse(result["ready"])
        self.assertTrue(any(item["module"] == "loras" for item in result["issues"]))
        self.assertFalse(any(item["module"] == "loras" for item in result["replacements"]))

    async def test_queued_model_identity_change_fails_without_substituting(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original_wait = self.comfy.wait_for_history

        async def gated_wait(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original_wait(*args, **kwargs)

        self.comfy.wait_for_history = gated_wait
        first = await self.client.post("/api/batches", json=self.settings())
        self.assertEqual(first.status, 201, await first.text())
        await asyncio.wait_for(entered.wait(), 5)
        second = await self.client.post("/api/batches", json=self.settings())
        self.assertEqual(second.status, 201, await second.text())
        self.assertEqual((await second.json())["status"], "queued")
        self.comfy.probes[0]["fingerprint"] = "same-path-replaced-file"
        release.set()
        await self.manager.wait()
        # Queue draining schedules the second task at the end of the first.
        if self.manager.task is not None and not self.manager.task.done():
            await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual(self.manager.snapshot()["status"], "error")
        self.assertIn("资源已变化", self.manager.snapshot()["error"])

    async def test_queued_single_lora_identity_change_blocks_both_profiles(self):
        lora_name = "selected.safetensors"
        self.comfy.preview_items = [{"filename": lora_name}]
        async def lora_filenames():
            return [lora_name]
        self.comfy.lora_filenames = lora_filenames
        original_wait = self.comfy.wait_for_history
        for profile, family in (("anima", "Anima"), ("krea2", "Krea 2 Turbo")):
            with self.subTest(profile=profile):
                self.comfy.probes[0]["roles"] = [profile + ".model"]
                self.comfy.probes[2]["roles"] = [profile + ".clip"]
                self.comfy.base_models[lora_name] = family
                self.comfy.lora_files = [{"name": lora_name, "fingerprint": "lora-before", "status": "available"}]
                settings = self.settings(model_profile=profile, model_name=self.comfy.probes[0]["name"], workbench="single",
                    single={"positive_prompt": "a cat"},
                    loras=[{"filename": lora_name, "enabled": True, "strength": 1}])
                entered, release = asyncio.Event(), asyncio.Event()

                async def gated_wait(*args, **kwargs):
                    entered.set()
                    await release.wait()
                    return await original_wait(*args, **kwargs)

                self.comfy.wait_for_history = gated_wait
                before_submissions = len(self.comfy.submissions)
                try:
                    first = await self.client.post("/api/batches", json=settings)
                    self.assertEqual(first.status, 201, await first.text())
                    await asyncio.wait_for(entered.wait(), 5)
                    second = await self.client.post("/api/batches", json=settings)
                    self.assertEqual(second.status, 201, await second.text())
                    queued = await second.json()
                    self.assertEqual(queued["status"], "queued")
                    frozen = [item for item in queued["resource_resolution"]["resources"] if item["kind"] == "loras"]
                    self.assertEqual(frozen, [{"field": "loras.0.filename", "kind": "loras", "name": lora_name,
                                              "fingerprint": "lora-before"}])
                    self.comfy.lora_files[0]["fingerprint"] = "lora-replaced-same-name"
                finally:
                    release.set()
                await self.manager.wait()
                if self.manager.task is not None and not self.manager.task.done():
                    await self.manager.wait()
                self.assertEqual(len(self.comfy.submissions), before_submissions + 1)
                self.assertEqual(self.manager.snapshot()["status"], "error")
                self.assertIn("资源已变化", self.manager.snapshot()["error"])

    async def test_pre_upscale_filename_decoded_by_face_node_never_dispatches(self):
        literal = "sky%20blue.pth"
        spaced = "sky blue.pth"
        self.comfy.inventory["upscale_models"] = [literal, spaced]
        self.comfy.inventory["node_inputs"] = {"ForbiddenVisionFaceProcessorIntegrated": {
            "upscaler_model": [[literal, spaced]]}}
        settings = self.settings()
        face = settings["upscalers"]["face_refine"]
        face.update(enabled=True, enable_pre_upscale=True, upscaler_model=literal, enable_segmentation=False)
        result = await self.resolve(settings)
        self.assertFalse(result["ready"], result["issues"])
        self.assertTrue(any(issue["field"] == "upscalers.face_refine.upscaler_model"
                            and "%20" in issue["message"] for issue in result["issues"]), result["issues"])
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 400, await response.text())
        self.assertIn("%20", await response.text())
        self.assertFalse(self.comfy.submissions)
        face["upscaler_model"] = spaced
        result = await self.resolve(settings)
        self.assertTrue(result["ready"], result["issues"])
        self.assertIn(spaced, [item["name"] for item in result["resources"]])
        face.update(upscaler_model=literal, enable_pre_upscale=False)
        settings["upscalers"]["pixel_hires"].update(enabled=True, model_name=literal)
        result = await self.resolve(settings)
        self.assertTrue(result["ready"], result["issues"])
        self.assertIn(literal, [item["name"] for item in result["resources"]])

    async def test_face_uses_its_own_sampler_choices_and_builtin_upscale(self):
        self.comfy.inventory["node_inputs"] = {"ForbiddenVisionFaceProcessorIntegrated": {
            "sampler": [["face-only"]], "scheduler": [["face-schedule"]], "upscaler_model": [["Fast 4x (Lanczos)"]]}}
        settings = self.settings()
        settings["upscalers"]["face_refine"].update(enabled=True, sampler="face-only", scheduler="face-schedule",
            enable_pre_upscale=True, upscaler_model="Fast 4x (Lanczos)", enable_segmentation=False)
        self.comfy.inventory["upscale_models"] = []
        result = await self.resolve(settings)
        self.assertTrue(result["ready"], result["issues"])
        settings["upscalers"]["face_refine"].update(sampler="not-installed", scheduler="not-installed-schedule")
        result = await self.resolve(settings)
        sampler_issues = [issue for issue in result["issues"] if "not-installed" in issue["message"]]
        self.assertEqual(len(sampler_issues), 2, result["issues"])
        self.assertTrue(all(issue["module"] == "face_refine" for issue in sampler_issues))
