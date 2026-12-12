import asyncio
import copy
import tempfile
import unittest
from pathlib import Path

import pytest

from anima_webui.catalog import PromptCatalog, SECTIONS
from anima_webui.five_pool import append_loras, recover_legacy, render
from anima_webui.history import HistoryStore
from anima_webui.prompt_lex import artist_tags
from anima_webui.prompt_rules import PromptRuleStore
from anima_webui.runner import BatchManager
from anima_webui.workflow import DEFAULT_SETTINGS, WorkflowTemplates, validate_settings
from test_runner import FakeComfy
from test_server import _write_fake_tools


class FivePoolAssemblyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.catalog = PromptCatalog(root, _write_fake_tools(root))
        self.rules = PromptRuleStore(root / "rules.json")
        self.history = HistoryStore(root / "history.sqlite3")
        self.addAsyncCleanup(self.history.close)
        self.comfy = FakeComfy()
        self.manager = BatchManager(WorkflowTemplates.load(Path(__file__).resolve().parents[1] / "templates"),
                                    self.history, self.comfy, catalog=self.catalog, prompt_rules=self.rules)
        self.base = {**copy.deepcopy(DEFAULT_SETTINGS), **{"random_" + k: False for k in SECTIONS},
                     "quality_prompt": "", "manual_artist": "", "female_count": 0, "male_count": 0,
                     "count": 1, "pipeline_version": 2, "loras": []}

    async def generate(self, **changes):
        await self.manager.start({**self.base, **changes})
        batch = await self.manager.wait()
        self.assertEqual(batch["status"], "completed", batch)
        payload = self.comfy.submissions[-1]
        record = (await self.history.list_images())["items"][0]
        final = payload["prompt"]["1010:995"]["inputs"]["text"]
        self.assertEqual(payload["prompt"]["1026:1011"]["inputs"]["text"], final)
        self.assertEqual(record["positive_prompt"], final)
        self.assertEqual(render(record["prompt_assembly"]), final)
        self.assertEqual(record["prompt_assembly"], payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]["prompt_assembly"])
        return final

    async def test_opaque_weights_repeat_switch_and_rule_order_at_encoders(self):
        self.assertEqual(artist_tags("“Studio @home”, 「海边 @studio」, @one @two"),
                         ["“Studio @home”", "「海边 @studio」", "@one", "@two"])
        await self.rules.update("deduplicate", {"enabled": False})
        for raw, replacement, scope in (("blue_sky", "azure", "positive"), ("azure", "cascade", "positive"),
                                        ("by OLD", "by NEW", "positive"), ("Original_Key", "Model_Key", "lora")):
            await self.rules.create({"from": raw, "to": replacement, "scopes": [scope]})
        body = '(sky, clouds:1.2), (sun, clouds:1.2), "North， East", escaped\\,comma, blue_sky, blue_sky, Original_Key'
        preview = self.rules.normalize_fields({"extra_prompt": body, "manual_artist": "by OLD, by OLD"}, ["Original_Key"])
        final = await self.generate(extra_prompt=body, manual_artist="by OLD, by OLD", lora_managed_triggers=["Original_Key"])
        self.assertEqual(final, preview["fields"]["manual_artist"] + ", " + preview["fields"]["extra_prompt"])
        self.assertEqual(final, '@new, @new, (sky, clouds:1.2), (sun, clouds:1.2), "North， East", escaped\\,comma, azure, azure, Model_Key')

    async def test_queued_and_multi_image_batches_freeze_rules(self):
        first = await self.rules.create({"from": "sky", "to": "dawn", "scopes": ["positive"]})
        self.comfy.block = asyncio.Event()
        settings = {**self.base, "count": 2, "extra_prompt": "sky"}
        await self.manager.start(settings)
        await self.manager.start({**settings, "count": 1})
        await self.rules.update(first["id"], {"to": "night"})
        self.comfy.block.set()
        await self.manager.wait()
        self.assertEqual([p["prompt"]["1010:995"]["inputs"]["text"] for p in self.comfy.submissions], ["dawn"] * 3)
        self.assertEqual(await self.generate(extra_prompt="sky"), "night")

    async def test_moss_orders_known_tags_and_preserves_character_qualifier(self):
        self.catalog.set_custom_items([{
            "id": "custom:pilot", "section": "character", "title": "Pilot", "gender": "1boy", "copyright": "Sky Series",
            "prompt": "Pilot (night), Sky Series, green hat", "trigger": ["Pilot (night)", "Sky Series"],
            "tags": ["green hat"],
        }])
        settings = validate_settings({"model_profile": "moss_image", "workbench": "random", "random_character": True,
            "quality_prompt": "other detail, year 2024, highres, score_9, best quality",
            "manual_artist": "by Painter", "fixed_background": "solo, lighthouse",
            "pools": {"character": {"mode": "include", "ids": ["custom:pilot"]}}})
        resolved = self.catalog.resolve_prompt(settings, 42, rules=self.rules)
        self.assertEqual(resolved["full_prompt"],
                         "best quality, score_9, highres, year 2024, Pilot (night), Sky Series, @Painter, other detail, 1boy, green hat, lighthouse")
        fixed = validate_settings(dict(settings, random_character=False, fixed_character="  Mira, blue coat  \nNoa, blue coat\n"))
        self.assertIn("  Mira, blue coat  \nNoa, blue coat\n", self.catalog.resolve_prompt(fixed, 42, rules=self.rules)["full_prompt"])
        await self.rules.create({"from": "badge", "to": "score_9", "scopes": ["positive"]}, model_profile="moss_image")
        quoted = "「Mira, no humans,   Noa」"
        narrative = "Mira looks at the lamp, then smiles."
        settings.update(quality_prompt="year 2024", fixed_background=f"6+boys, 3others, (2 girls:1.3), {quoted}",
                        extra_prompt=f"no humans\nhighres\n{narrative}", fixed_pose="badge")
        result = self.catalog.resolve_prompt(settings, 42, rules=self.rules)
        append_loras(result, ["no humans", "rating:general", "green hat"], self.rules)
        self.assertEqual(result["full_prompt"],
                         f"score_9, highres, rating:general, year 2024, Pilot (night), Sky Series, @Painter, 1boy, green hat, {quoted}, {narrative}")

    async def test_legacy_attribution_marks_only_ambiguous_sources_and_retains_literals(self):
        settings = {**self.base, "random_pose": True, "random_background": True}
        selected = {"pose": [{"prompt": "standing, window"}], "background": [{"prompt": "window, forest"}],
                    "expression": [{"prompt": "smile"}]}
        old = 'standing ,window,   forest, "NORTH, EAST",smile, '
        assembly, issues = recover_legacy(settings, selected, old)
        self.assertEqual(set(issues), {"pose", "background"})
        self.assertEqual(render(assembly), old)

    @pytest.mark.builtin_pools
    def test_packaged_pose_and_expression_reach_the_rendered_prompt(self):
        pose = self.catalog.get("pose:atelier-pose-L1-001")
        expression = self.catalog.get("expression:atelier-expression-soft-smile")
        self.assertIsNotNone(pose)
        self.assertIsNotNone(expression)
        settings = validate_settings({
            **copy.deepcopy(self.base),
            "random_pose": True, "random_pose_count": 1, "random_expression": True,
            "pools": {
                **copy.deepcopy(self.base["pools"]),
                "pose": {"mode": "include", "ids": [pose["id"]], "excluded_ids": []},
                "expression": {"mode": "include", "ids": [expression["id"]], "excluded_ids": []},
            },
        })
        resolved = self.catalog.resolve_prompt(settings, 11)
        self.assertIn(pose["prompt"], resolved["full_prompt"])
        self.assertIn(expression["prompt"], resolved["full_prompt"])
        self.assertNotIn(pose["title"], resolved["full_prompt"])
        self.assertNotIn(pose["id"], resolved["full_prompt"])
        self.assertNotIn(pose["tier"], resolved["full_prompt"])
        self.assertEqual(render(resolved["assembly"]), resolved["full_prompt"])
