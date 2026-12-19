import copy
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.launcher import configure_resources
from anima_webui.server import create_app
from anima_webui.workflow import DEFAULT_SETTINGS, WorkflowError, WorkflowTemplates, validate_settings

ROOT = Path(__file__).resolve().parents[1]


class ResourceMappingTests(unittest.TestCase):
    def test_subfolders_remap_templates_and_defaults_without_global_mutation(self):
        templates = WorkflowTemplates.load(ROOT / "templates")
        original = copy.deepcopy(DEFAULT_SETTINGS)
        defaults = configure_resources(templates, {
            "miaomiaoHarem_anima14.safetensors": "Anima/miaomiaoHarem_anima14.safetensors",
            "qwen_3_06b_base.safetensors": "Anima/qwen_3_06b_base.safetensors",
        })
        self.assertEqual(defaults["model_name"], "Anima/miaomiaoHarem_anima14.safetensors")
        self.assertEqual(templates.api["167:57"]["inputs"]["clip_name"], "Anima/qwen_3_06b_base.safetensors")
        self.assertFalse(defaults["upscalers"]["latent"]["enabled"])
        for removed in ("hires", "detailers", "cfg_zero_star", "second_sampler"):
            self.assertNotIn(removed, defaults)
        self.assertEqual(DEFAULT_SETTINGS, original)

    def test_launch_without_a_mapping_uses_fresh_random_draft_defaults(self):
        templates = WorkflowTemplates.load(ROOT / "templates")
        defaults = configure_resources(templates, None)
        expected = copy.deepcopy(DEFAULT_SETTINGS)
        expected.update(count=4, female_count=0)
        for removed in ("hires", "detailers", "cfg_zero_star", "second_sampler"):
            expected.pop(removed)
        self.assertEqual(defaults, expected)

    def test_launch_with_or_without_mapping_does_not_change_saved_random_counts(self):
        for mapping in (None, {"model.safetensors": "Anima/model.safetensors"}):
            defaults = configure_resources(WorkflowTemplates.load(ROOT / "templates"), mapping)
            self.assertEqual((defaults["count"], defaults["female_count"]), (4, 0))
            for saved in ({}, {"count": 10}, {"count": 7, "female_count": 2}):
                with self.subTest(mapping=mapping, saved=saved):
                    actual = validate_settings({"workbench": "random", **saved})
                    self.assertEqual(actual["count"], saved.get("count", 10))
                    self.assertEqual(actual["female_count"], saved.get("female_count", 1))

    def test_mapping_rejects_unsafe_paths(self):
        templates = WorkflowTemplates.load(ROOT / "templates")
        with self.assertRaises(WorkflowError):
            configure_resources(templates, {"model.safetensors": "../outside.safetensors"})


class LauncherStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_identifies_application_and_separate_data_directory(self):
        with TemporaryDirectory() as temp:
            app = create_app(data_dir=temp)
            async with TestClient(TestServer(app)) as client:
                response = await client.get("/api/launcher-health")
                health = await response.json()
                self.assertEqual(health["app"], "anima-random-studio")
                self.assertEqual(Path(health["data_dir"]), Path(temp).resolve())
                self.assertTrue((Path(temp) / "history.sqlite3").is_file())
                self.assertEqual(Path(health["app_dir"]), ROOT)
                self.assertEqual(health["python_executable"], sys.executable)
                self.assertFalse(health["idle_shutdown_supported"])

    async def test_health_advertises_idle_shutdown_only_with_launcher_token(self):
        with TemporaryDirectory() as temp:
            app = create_app(data_dir=temp, shutdown_token="launcher-owned-fixture")
            async with TestClient(TestServer(app)) as client:
                response = await client.get("/api/launcher-health")
                self.assertTrue((await response.json())["idle_shutdown_supported"])
