"""Integration coverage for the packaged built-in pose resources.

These tests opt out of the small-fixture isolation used by the legacy catalog
tests (see ``tests/conftest.py``) and load the real resources that ship with the
application.
"""

import copy
import json
import tempfile
import unittest
from pathlib import Path

import pytest

from test_server import FakeComfy, _write_fake_tools

from anima_webui import builtin_pool_loader
from anima_webui.builtin_pool_loader import (
    POOL_ID_PREFIXES,
    POSE_TIERS,
    default_pool_defaults_dir,
    load_pool_default,
    validate_pool_payload,
)
from anima_webui.catalog import CatalogError, PromptCatalog
from anima_webui.custom_prompts import CustomPromptStore
from anima_webui.draw import DrawSession
from anima_webui.favorites import FavoritesExtensionStore, FavoritesService
from anima_webui.server import create_app
from anima_webui.workflow import DEFAULT_SETTINGS, validate_settings

pytestmark = pytest.mark.builtin_pools

APP_DIR = Path(__file__).resolve().parents[1]
RESOURCE_DIR = default_pool_defaults_dir()
POSE_ID = "pose:atelier-pose-L1-001"
EXPRESSION_ID = "expression:atelier-expression-soft-smile"
FAKE_POSE_COUNT = 2  # test_server pose fixture: stand, sit
PACKAGED_POSE_COUNT = 634


def _catalog(root: Path, *, tools: bool = True) -> PromptCatalog:
    return PromptCatalog(root, _write_fake_tools(root) if tools else None)


class PackagedResourceTests(unittest.TestCase):
    def test_packaged_resources_are_reproducible_from_reviewed_sources(self):
        from scripts.build_pool_defaults import build_all, _render

        pose = build_all()
        self.assertEqual((RESOURCE_DIR / "pose.json").read_bytes(), _render(pose))
        self.assertFalse((RESOURCE_DIR / "expression.json").exists())
        self.assertEqual(pose["source"]["items"], PACKAGED_POSE_COUNT)
        self.assertEqual(len(pose["items"]), PACKAGED_POSE_COUNT)

    def test_packaged_entries_have_stable_dimension_safe_ids(self):
        pose, warning = load_pool_default("pose")
        self.assertEqual(warning, "")
        pose_ids = [item["id"] for item in pose]
        self.assertEqual(len(set(pose_ids)), PACKAGED_POSE_COUNT)
        self.assertTrue(all(item.startswith(POOL_ID_PREFIXES["pose"]) for item in pose_ids))
        with self.assertRaises(ValueError):
            load_pool_default("expression")
        self.assertFalse({value for value in pose_ids if value.startswith("pose_")})

    def test_loader_rejects_corrupt_resources_without_partial_merge(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "pose.json").write_text("{broken", encoding="utf-8")
            entries, warning = load_pool_default("pose", directory=base)
            self.assertEqual(entries, [])
            self.assertIn("无法读取", warning)
            (base / "pose.json").write_text(json.dumps({"schema_version": 1, "section": "expression", "items": []}), encoding="utf-8")
            entries, warning = load_pool_default("pose", directory=base)
            self.assertEqual(entries, [])
            self.assertIn("分池错误", warning)
            (base / "pose.json").write_text(json.dumps({"schema_version": 1, "section": "pose", "items": []}), encoding="utf-8")
            entries, warning = load_pool_default("pose", directory=base)
            self.assertEqual(entries, [])
            self.assertIn("items 必须是非空数组", warning)

    def test_loader_rejects_duplicate_ids_and_unprefixed_ids(self):
        row = {"id": "shared-id", "name_zh": "名称", "tags": "tag", "categories": ["分类"], "traits": ["trait"], "tier": POSE_TIERS[0]}
        with self.assertRaises(builtin_pool_loader.BuiltinPoolError):
            validate_pool_payload("pose", {"schema_version": 1, "section": "pose", "items": [row]})
        row = {**row, "id": "atelier-pose-L1-999"}
        with self.assertRaises(builtin_pool_loader.BuiltinPoolError):
            validate_pool_payload("pose", {"schema_version": 1, "section": "pose", "items": [row, dict(row)]})
        with self.assertRaises(builtin_pool_loader.BuiltinPoolError):
            validate_pool_payload("pose", {"schema_version": 1, "section": "pose", "items": [{**row, "tier": "unknown"}]})


class PackagedCatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_catalog_merges_packaged_pools_after_plugin_entries(self):
        catalog = _catalog(self.root)
        self.assertEqual(catalog.count("pose"), FAKE_POSE_COUNT + PACKAGED_POSE_COUNT)
        pose_ids = [item["id"] for item in catalog.all_items("pose")]
        # Plugin entries first, packaged additions after ("旧内置在前、项目新增在后").
        self.assertEqual(pose_ids[:FAKE_POSE_COUNT], ["pose:stand", "pose:sit"])
        self.assertEqual(pose_ids[FAKE_POSE_COUNT], POSE_ID)
        self.assertNotIn("expression", catalog.sections)
        self.assertIsNone(catalog.get("expression:gentle-smile"))
        self.assertIsNone(catalog.get(EXPRESSION_ID))
        self.assertIsNotNone(catalog.get(POSE_ID))

    def test_packaged_pools_load_without_plugin(self):
        catalog = _catalog(self.root, tools=False)
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.count("pose"), PACKAGED_POSE_COUNT)
        self.assertEqual([warning for warning in catalog.load_warnings if "内置" in warning], [])
        self.assertIsNotNone(catalog.get(POSE_ID))
        self.assertIsNone(catalog.get(EXPRESSION_ID))

    def test_packaged_pose_tiers_drive_facets_and_filters(self):
        catalog = _catalog(self.root)
        facets = catalog.facets("pose")
        self.assertEqual([entry["value"] for entry in facets["tiers"]], list(POSE_TIERS))
        self.assertEqual([entry["count"] for entry in facets["tiers"]], [131, 124, 123, 130, 126])
        categories = {entry["value"]: entry for entry in facets["categories"]}
        # 站姿/动态/坐姿/卧姿 reuse the plugin category values so Chinese labels
        # never appear twice in the sidebar. The fake plugin fixture has one
        # Standing & Dynamic entry (stand) and one Sitting Poses entry (sit).
        self.assertEqual(categories["Standing & Dynamic"]["count"], 1 + 79)
        self.assertEqual(categories["Standing & Dynamic"]["label_zh"], "站立与动态")
        self.assertEqual(categories["Sitting Poses"]["count"], 1 + 49)
        self.assertEqual(categories["Lying & Prone"]["count"], 46)
        self.assertEqual(catalog.search("pose", tier=POSE_TIERS[0])["total"], 131)
        self.assertEqual(catalog.search("pose", tier="不存在的分级")["total"], 0)
        self.assertEqual(catalog.search("pose", categories=["standing & dynamic"])["total"], 1 + 79)
        self.assertEqual(
            catalog.search("pose", tier=POSE_TIERS[0], categories=["standing & dynamic"])["total"],
            34,
        )
        self.assertEqual(catalog.search("pose", traits=["tier1"])["total"], 0)
        self.assertEqual(catalog.search("pose", traits=["contrapposto"])["total"], 4)

    def test_packaged_poses_declare_conflict_slots(self):
        catalog = _catalog(self.root)
        standing = catalog.get(POSE_ID)
        arms = catalog.get("pose:atelier-pose-L1-105")
        threesome = catalog.get("pose:atelier-pose-L5-001")
        oral = catalog.get("pose:atelier-pose-L4-089")
        self.assertEqual(standing["conflict_slots"], ["body_pose"])
        self.assertEqual(set(arms["conflict_slots"]), {"body_pose", "hand_action"})
        self.assertEqual(set(threesome["conflict_slots"]), {"body_pose", "interaction"})
        self.assertEqual(set(oral["conflict_slots"]), {"body_pose", "interaction", "hand_action"})
        for item in catalog.all_items("pose"):
            if item["id"].startswith("pose:atelier-"):
                self.assertIn("body_pose", item["conflict_slots"])

    def test_packaged_poses_raise_clear_conflict_errors_for_multi_draw(self):
        catalog = _catalog(self.root)
        settings = validate_settings({
            "random_pose": True, "random_pose_count": 2,
            "pools": {"pose": {"mode": "include", "ids": [POSE_ID, "pose:atelier-pose-L1-002"]}},
        })
        with self.assertRaisesRegex(CatalogError, "姿势池无法抽取 2 个互不冲突的姿势"):
            catalog.resolve_prompt(settings, 5)
        # A hand-only custom pose can still combine with a packaged full pose.
        catalog.set_custom_items([{
            "id": "custom:hand", "section": "pose", "title": "挥手", "prompt": "waving hand",
            "categories": ["Gestures & Arms"],
        }])
        settings = validate_settings({
            "random_pose": True, "random_pose_count": 2,
            "pools": {"pose": {"mode": "include", "ids": [POSE_ID, "custom:hand"]}},
        })
        selected = catalog.resolve_prompt(settings, 5, draw_session=DrawSession(session_seed=5))["selected"]["pose"]
        self.assertEqual({entry["id"] for entry in selected}, {POSE_ID, "custom:hand"})
        self.assertTrue(set(selected[0]["conflict_slots"]).isdisjoint(selected[1]["conflict_slots"]))

    def test_packaged_prompts_reach_final_prompt_without_metadata(self):
        catalog = _catalog(self.root)
        pose = catalog.get(POSE_ID)
        settings = validate_settings({
            **copy.deepcopy(DEFAULT_SETTINGS),
            "random_pose": True, "random_pose_count": 1,
            "pools": {**copy.deepcopy(DEFAULT_SETTINGS["pools"]), "pose": {"mode": "include", "ids": [POSE_ID]}},
        })
        resolved = catalog.resolve_prompt(settings, 7)
        self.assertIn(pose["prompt"], resolved["full_prompt"])
        self.assertNotIn(pose["title"], resolved["full_prompt"])
        self.assertNotIn(pose["id"], resolved["full_prompt"])
        self.assertNotIn(pose["tier"], resolved["full_prompt"])

    def test_every_packaged_entry_renders_its_prompt_verbatim(self):
        catalog = _catalog(self.root)
        for section in builtin_pool_loader.POOL_DEFAULT_FILES:
            packaged = [item for item in catalog.all_items(section)
                        if item["id"].startswith(f"{section}:atelier-")]
            self.assertTrue(packaged)
            for item in packaged:
                settings = validate_settings({
                    **copy.deepcopy(DEFAULT_SETTINGS),
                    f"random_{section}": True,
                    f"random_{section}_count": 1,
                    "pools": {
                        **copy.deepcopy(DEFAULT_SETTINGS["pools"]),
                        section: {"mode": "include", "ids": [item["id"]]},
                    },
                })
                resolved = catalog.resolve_prompt(settings, 3)
                self.assertIn(item["prompt"], resolved["full_prompt"], item["id"])
                self.assertNotIn(item["title"], resolved["full_prompt"], item["id"])
                self.assertNotIn(item["id"], resolved["full_prompt"], item["id"])
                if item.get("tier"):
                    self.assertNotIn(item["tier"], resolved["full_prompt"], item["id"])

    def test_reload_is_idempotent_and_keeps_custom_items_separate(self):
        catalog = _catalog(self.root)
        before = catalog.count("pose")
        catalog.reload()
        catalog.reload()
        self.assertEqual(catalog.count("pose"), before)

    async def test_custom_store_reload_keeps_packaged_pools_and_custom_items(self):
        catalog = _catalog(self.root)
        store = CustomPromptStore(self.root / "custom_prompts.json", catalog)
        await store.create({"section": "pose", "title": "自定义扩展姿势", "prompt": "custom extended pose"})
        self.assertEqual(catalog.count("pose"), FAKE_POSE_COUNT + PACKAGED_POSE_COUNT + 1)
        store.reload()
        custom = [item for item in catalog.all_items("pose") if not item["builtin"]]
        self.assertEqual(len(custom), 1)
        self.assertEqual(catalog.count("pose"), FAKE_POSE_COUNT + PACKAGED_POSE_COUNT + 1)
        self.assertIsNone(catalog.get(EXPRESSION_ID))

    def test_duplicate_packaged_id_keeps_the_first_definition_and_warns(self):
        catalog = _catalog(self.root)
        duplicate = {"id": "atelier-pose-L1-001", "name_zh": "冲突条目", "tags": "conflict",
                     "categories": ["站姿 (standing)"], "traits": ["conflict"], "tier": POSE_TIERS[0]}
        merged = catalog._merge_packaged_entries(
            "pose", catalog.all_items("pose"), [duplicate],
        )
        self.assertIn("ID 冲突", catalog.load_warnings[-1])
        self.assertEqual(len(merged), catalog.count("pose"))
        self.assertEqual(merged[FAKE_POSE_COUNT]["id"], POSE_ID)
        self.assertEqual(merged[FAKE_POSE_COUNT]["title"], "L1-001 单手叉腰侧身站定")

    def test_corrupt_packaged_pool_is_skipped_without_affecting_plugins(self):
        def broken(section, *, directory=None):
            self.assertEqual(section, "pose")
            return [], "内置姿势池资源格式无效，已跳过: test"

        original = builtin_pool_loader.load_pool_default
        builtin_pool_loader.load_pool_default = broken
        try:
            catalog = _catalog(self.root)
        finally:
            builtin_pool_loader.load_pool_default = original
        self.assertEqual(catalog.count("pose"), FAKE_POSE_COUNT)
        self.assertTrue(any("内置姿势池资源格式无效" in warning for warning in catalog.load_warnings))
        self.assertIsNone(catalog.get(EXPRESSION_ID))


class PackagedFavoritesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.catalog = _catalog(self.root)

    async def test_packaged_pose_favorite_roundtrip_uses_raw_id(self):
        comfy = FakeComfy()
        service = FavoritesService(comfy, self.catalog)
        result = await service.update_item("pose", {"id": POSE_ID, "groupIds": ["default"], "nickname": "新姿势"})
        self.assertIn(POSE_ID.removeprefix("pose:"), result["favorite_keys"])
        stored = (await service.get("pose"))["items"][0]
        self.assertEqual(stored["id"], POSE_ID.removeprefix("pose:"))
        self.assertEqual(stored["nickname"], "新姿势")
        restarted = FavoritesService(comfy, self.catalog)
        self.assertIn(POSE_ID.removeprefix("pose:"), (await restarted.get("pose"))["favorite_keys"])
        await restarted.update_item("pose", {"id": POSE_ID, "favorite": False})
        self.assertEqual((await restarted.get("pose"))["items"], [])

    async def test_retired_expression_cannot_be_favorited(self):
        service = FavoritesService(FakeComfy(), self.catalog, FavoritesExtensionStore(self.root / "favorites.json"))
        with self.assertRaises(CatalogError):
            await service.update_item("expression", {"id": EXPRESSION_ID, "groupIds": ["default"]})

    async def test_unknown_and_cross_section_ids_are_rejected(self):
        service = FavoritesService(FakeComfy(), self.catalog)
        with self.assertRaises(CatalogError):
            await service.update_item("pose", {"id": "pose:atelier-pose-missing"})
        with self.assertRaises(CatalogError):
            await service.update_item("expression", {"id": POSE_ID})


class PackagedPoolApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from aiohttp.test_utils import TestClient, TestServer

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.comfy = FakeComfy()
        app = create_app(
            app_dir=APP_DIR,
            data_dir=root / "data",
            comfy=self.comfy,
            anima_tools_dir=_write_fake_tools(root),
        )
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_config_reports_combined_pool_counts(self):
        config = await (await self.client.get("/api/config")).json()
        self.assertEqual(config["catalog"]["counts"]["pose"], FAKE_POSE_COUNT + PACKAGED_POSE_COUNT)
        self.assertNotIn("expression", config["catalog"]["counts"])
        self.assertEqual(config["warnings"], [])

    async def test_pose_query_exposes_tier_facet_and_tier_filter(self):
        pool = await (await self.client.get("/api/pools/pose?limit=1")).json()
        self.assertEqual(pool["pool_total"], FAKE_POSE_COUNT + PACKAGED_POSE_COUNT)
        self.assertEqual([entry["value"] for entry in pool["facets"]["tiers"]], list(POSE_TIERS))
        body = {"page": 1, "limit": 48, "tier": POSE_TIERS[0], "categories": [], "traits": []}
        result = await (await self.client.post("/api/pools/pose/query", json=body)).json()
        self.assertEqual(result["total"], 131)
        ids = await (await self.client.post("/api/pools/pose/ids", json=body)).json()
        self.assertEqual(len(ids["ids"]), 131)
        self.assertTrue(all(item_id.startswith("pose:atelier-pose-") for item_id in ids["ids"]))
        body["tier"] = "未知分级"
        result = await (await self.client.post("/api/pools/pose/query", json=body)).json()
        self.assertEqual(result["total"], 0)

    async def test_pose_query_helpers_keep_title_and_id_out_of_prompt_search(self):
        for query, expected in (("单手叉腰", 1), ("atelier-pose-L1-001", 0)):
            result = await (await self.client.get("/api/pools/pose", params={"q": query, "limit": 5})).json()
            self.assertEqual(result["total"], expected, query)

    async def test_retired_pool_cannot_be_queried(self):
        self.assertEqual((await self.client.get("/api/pools/expression")).status, 400)
        self.assertEqual((await self.client.post("/api/pools/expression/query", json={})).status, 400)


if __name__ == "__main__":
    unittest.main()
