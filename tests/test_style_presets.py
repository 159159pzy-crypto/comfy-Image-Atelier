import json
import sys
import tempfile
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from anima_webui.style_presets import PRESET_SETTING_KEYS, StylePresetStore, preset_settings  # noqa: E402
from anima_webui.prompt_rules import PromptRuleStore  # noqa: E402
from anima_webui.workflow import DEFAULT_SETTINGS, WorkflowError  # noqa: E402


def snapshot(**overrides):
    values = {key: DEFAULT_SETTINGS[key] for key in PRESET_SETTING_KEYS}
    values.update(overrides)
    return values


class StylePresetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "style_presets.json"
        self.store = StylePresetStore(self.path)

    def tearDown(self):
        self.temp.cleanup()

    async def test_favorites_sort_first_and_updates_replace_the_snapshot(self):
        favorite = await self.store.create(
            {"name": "Favorite", "favorite": True, "settings": snapshot(width=768)}
        )
        regular = await self.store.create(
            {"name": "Regular", "favorite": False, "settings": snapshot(width=832)}
        )
        self.assertEqual([item["id"] for item in self.store.list()["items"]], [favorite["id"], regular["id"]])

        updated = await self.store.update(
            regular["id"],
            {"name": "Renamed", "favorite": True, "include": {"size": True}, "settings": snapshot(width=1024)},
        )
        self.assertEqual(updated["name"], "Renamed")
        self.assertEqual(updated["settings"]["width"], 1024)
        self.assertTrue(await self.store.delete(favorite["id"]))
        self.assertFalse(await self.store.delete("missing"))

    async def test_atomic_save_leaves_valid_json_without_temp_files(self):
        await self.store.create({"name": "Atomic", "settings": snapshot(), "favorite": False})
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 4)
        self.assertEqual(payload["items"][0]["name"], "Atomic")
        for removed in ("hires", "detailers", "cfg_zero_star", "second_sampler"):
            self.assertNotIn(removed, payload["items"][0]["settings"])
        self.assertEqual(list(self.path.parent.glob("style-presets-*.json")), [])

    async def test_capture_reload_and_apply_keep_source_for_a_single_replacement(self):
        rules = PromptRuleStore(self.path.with_name("rules.json"))
        for source, target in [("acorn", "oak"), ("oak", "forest")]:
            await rules.create({"from": source, "to": target, "scopes": ["positive"]})
        store = StylePresetStore(self.path, rules)
        authored = {"extra_prompt": "acorn", "manual_artist": "by Wood, by Wood"}
        item = await store.create({"name": "Oak", "settings": snapshot(**authored)})
        reloaded = StylePresetStore(self.path, rules)
        applied = reloaded.resolve(item["id"], snapshot())["settings"]
        for field, text in authored.items():
            self.assertEqual(applied[field], text)
        self.assertEqual(rules.normalize_fields({"extra_prompt": applied["extra_prompt"]})["fields"]["extra_prompt"], "oak")

    def test_corrupt_file_is_backed_up_and_store_starts_empty(self):
        # 回归 #P2-4:坏文件不再阻断启动,改名备份后以空数据继续并给出警告。
        self.path.write_text("{ not valid json", encoding="utf-8")
        store = StylePresetStore(self.path)
        self.assertEqual(store.items, [])
        self.assertEqual(len(store.load_warnings), 1)
        self.assertIn("style_presets.json.corrupt.bak", store.load_warnings[0])
        self.assertTrue(self.path.with_name("style_presets.json.corrupt.bak").is_file())
        self.assertFalse(self.path.exists())

    def test_legacy_v1_presets_migrate_individually_and_force_anima(self):
        values = [
            {
                "id": "legacy-krea",
                "name": "Old Krea-ish Style",
                "favorite": False,
                "created_at": "2024-01-01T00:00:00+00:00",
                "updated_at": "2024-01-01T00:00:00+00:00",
                "settings": {
                    "model_name": "krea2_turbo_int8_convrot.safetensors",
                    "width": 1024,
                    "hires": {"enabled": True, "percent": 50},
                    "obsolete_export_field": True,
                },
            },
            {
                "id": "broken",
                "name": "Broken Steps",
                "favorite": False,
                "settings": {"steps": "many"},
            },
        ]
        self.path.write_text(
            json.dumps({"version": 1, "items": values}, ensure_ascii=False),
            encoding="utf-8",
        )

        store = StylePresetStore(self.path)

        self.assertEqual(len(store.items), 1)
        self.assertEqual(store.items[0]["model_profile"], "anima")
        self.assertEqual(store.items[0]["settings"]["model_profile"], "anima")
        self.assertTrue(any("Broken Steps" in warning for warning in store.load_warnings))
        self.assertTrue(any("已迁移" in warning for warning in store.load_warnings))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["version"], 4)

    def test_partial_capture_has_core_defaults_without_unselected_groups_or_pipeline(self):
        settings = preset_settings({"width": 1024, "manual_artist": "anmi"})
        self.assertEqual(settings["model_name"], DEFAULT_SETTINGS["model_name"])
        self.assertEqual(settings["model_profile"], "anima")
        self.assertEqual(settings["base_mode"], DEFAULT_SETTINGS["base_mode"])
        self.assertNotIn("pipeline_version", settings)
        self.assertNotIn("upscalers", settings)
        self.assertNotIn("width", settings)
        # A partial persisted preset keeps its historical fallback values.
        self.assertEqual(settings["cfg"], 8)
        self.assertEqual(settings["sampler_name"], "euler")
        self.assertEqual(settings["scheduler"], "simple")
        self.assertEqual(settings["manual_artist"], "@anmi")
        for removed in ("hires", "detailers", "cfg_zero_star", "second_sampler"):
            self.assertNotIn(removed, settings)

    async def test_duplicate_names_are_rejected_case_insensitively(self):
        first = await self.store.create({"name": "Soft Light", "settings": snapshot(), "favorite": False})
        with self.assertRaisesRegex(WorkflowError, "同名"):
            await self.store.create({"name": "soft light", "settings": snapshot(), "favorite": False})

        second = await self.store.create({"name": "Ink", "settings": snapshot(), "favorite": False})
        with self.assertRaisesRegex(WorkflowError, "同名"):
            await self.store.update(second["id"], {"name": "SOFT LIGHT"})
        self.assertEqual((await self.store.update(first["id"], {"name": "Soft Light"}))["name"], "Soft Light")


if __name__ == "__main__":
    unittest.main()
