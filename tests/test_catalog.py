import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR))

from anima_webui.batch_inputs import BatchCatalog  # noqa: E402
from anima_webui.catalog import CatalogError, PromptCatalog, compose_people_tags, resolve_history_selection  # noqa: E402
from anima_webui.catalog import EXPRESSION_DATA  # noqa: E402
from anima_webui.custom_prompts import CUSTOM_DATA_VERSION, MAX_GROUPS_PER_SECTION, CustomPromptStore  # noqa: E402
from anima_webui.draw import DrawSession  # noqa: E402
from anima_webui.history import HistoryStore  # noqa: E402
from anima_webui.runner import BatchManager  # noqa: E402
from anima_webui.workflow import DEFAULT_SETTINGS, WorkflowError, validate_settings  # noqa: E402
from test_runner import FakeComfy, FakeTemplates  # noqa: E402


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        tools = root / "tools"
        js = tools / "js"
        js.mkdir(parents=True)
        datasets = {
            "character_data.js": [
                {"name": "hatsune miku", "copyright": "vocaloid", "gender": "1girl", "hair": "blue", "eye": "blue", "post_count": 99},
                {"name": "alpha", "copyright": "series", "gender": "1girl", "hair": "blue", "eye": "red", "post_count": 20},
                {"name": "beta", "copyright": "series", "gender": "1boy", "hair": "black", "eye": "blue", "post_count": 10},
                {"name": "mystery", "copyright": "other", "post_count": 1},
            ],
            "clothing_data.js": [
                {"id": "coat", "name": "Coat", "name_zh": "外套", "tags": "red coat, long sleeves", "categories": ["日常/休闲 (Casual & Daily)"], "traits": ["red", "long sleeves"]},
                {"id": "dress", "name": "Dress", "name_zh": "礼服", "tags": "blue dress", "categories": ["礼服/裙装 (Dress & Gown)"], "traits": ["blue"]},
            ],
            "pose_data.js": [
                {"id": "stand", "name": "Standing", "name_zh": "站立", "tags": "standing", "categories": ["站立与动态 (Standing & Dynamic)"], "traits": ["standing"]},
                {"id": "sit", "name": "Sitting", "name_zh": "坐姿", "tags": "sitting", "categories": ["坐姿 (Sitting Poses)"], "traits": ["sitting"]},
                {"id": "point", "name": "Pointing", "name_zh": "指向", "tags": "pointing", "categories": ["手势与手臂 (Gestures & Arms)"], "traits": ["hand", "pointing"]},
                {"id": "fist", "name": "Fist", "name_zh": "握拳", "tags": "fist", "categories": ["手势与手臂 (Gestures & Arms)"], "traits": ["hand", "fist"]},
            ],
            "background_data.js": [
                {"id": "room", "name": "Room", "name_zh": "房间", "tags": "indoors", "categories": ["都市与日常 (Urban & Daily)"], "traits": ["indoor", "home"]},
                {"id": "forest", "name": "Forest", "name_zh": "森林", "tags": "forest", "categories": ["Nature & Outdoors"], "traits": ["outdoor", "greenery"]},
            ],
        }
        for filename, values in datasets.items():
            (js / filename).write_text(f"const data = {json.dumps(values)};\n", encoding="utf-8")
        official = {
            "alpha||series": {"trigger": "alpha, series", "tags": ["1girl", "blue eyes"]},
            "beta||series": {"trigger": "beta, series", "tags": ["1boy", "black hair"]},
        }
        (js / "character_official_data.json").write_text(json.dumps(official), encoding="utf-8")
        self.root = root
        self.catalog = PromptCatalog(root, tools)

    def tearDown(self):
        self.temp.cleanup()

    def test_character_snapshot_records_effective_trigger_and_redraw_preserves_it(self):
        from anima_webui.runner import BatchManager
        settings = validate_settings({
            **DEFAULT_SETTINGS, "character_detail": "trigger", "random_character": True,
            "random_pose": True, "quality_prompt": "", "manual_artist": "",
            "pools": {**DEFAULT_SETTINGS["pools"],
                      "character": {"mode": "include", "ids": ["character:alpha||series"], "excluded_ids": []},
                      "pose": {"mode": "include", "ids": ["pose:stand", "pose:sit"], "excluded_ids": []}},
        })
        original = self.catalog.resolve_prompt(settings, 1)
        character = original["selected"]["character"][0]
        self.assertEqual(character["snapshot_version"], 2)
        self.assertEqual(character["trigger"], ["alpha", "series"])
        self.assertEqual(character["prompt"], "alpha, series")
        manager = BatchManager.__new__(BatchManager)
        manager.catalog = self.catalog
        redraw = manager._resolve_regeneration(settings, 0, {
            "mode": "content_redraw", "fixed_selection": {"character": [character]},
            "original_selection": original["selected"], "redraw_sections": ["pose"],
        })
        self.assertNotEqual(redraw["selected"]["pose"][0]["id"], original["selected"]["pose"][0]["id"])
        self.assertIn("alpha, series", redraw["full_prompt"])
        expected_pose = "sitting" if original["selected"]["pose"][0]["id"] == "pose:stand" else "standing"
        self.assertIn(expected_pose, redraw["full_prompt"])
        self.assertNotIn("blue eyes", redraw["full_prompt"])

    def test_legacy_character_snapshot_uses_history_before_current_catalog(self):
        entry = {"id": "character:deleted||old", "builtin": True,
                 "prompt": "old identity, old series, 1girl, old clothes",
                 "tags": ["1girl", "old clothes"]}
        selected = {"character": [entry]}
        restored, issues = resolve_history_selection(selected, {"character_detail": "trigger", "female_count": 1}, self.catalog)
        self.assertEqual(issues, {})
        self.assertEqual(restored["character"][0]["prompt"], "old identity, old series")
        self.assertNotIn("trigger", entry)
        full, _ = resolve_history_selection(selected, {"character_detail": "trigger_tags", "female_count": 1})
        self.assertEqual(full["character"][0]["prompt"], "old identity, old series, old clothes")

    def test_unrecoverable_or_mismatched_history_requires_character_redraw(self):
        settings = {"random_character": True, "character_detail": "trigger"}
        broken = {"character": [{"id": "character:deleted", "prompt": "blue eyes", "tags": ["blue eyes"]}]}
        restored, issues = resolve_history_selection(broken, settings, self.catalog)
        self.assertEqual(restored, {})
        self.assertIn("无法可靠保留角色", issues["character"])
        legacy = {"character": [{"prompt": "alpha, series, blue eyes", "tags": ["blue eyes"]}]}
        _, issues = resolve_history_selection(legacy, settings, self.catalog, "mystery, other")
        self.assertIn("不一致", issues["character"])

    def test_new_and_custom_snapshots_work_without_catalog(self):
        for entry in (
            {"snapshot_version": 2, "prompt": "identity", "tags": ["unwanted clothes"]},
            {"id": "custom:123", "prompt": "custom identity, custom clothes", "tags": ["custom identity", "custom clothes"]},
        ):
            restored, issues = resolve_history_selection({"character": [entry]}, {"character_detail": "trigger"})
            self.assertEqual(issues, {})
            self.assertEqual(restored["character"][0]["prompt"], entry["prompt"])

    def test_effective_empty_snapshot_does_not_restore_excluded_person_tags(self):
        from anima_webui.runner import BatchManager
        entry = {"id": "custom:counts", "builtin": False, "snapshot_version": 2,
                 "prompt": "", "tags": ["1girl", "solo"]}
        settings = validate_settings({
            **DEFAULT_SETTINGS, "random_character": True, "random_pose": True,
            "female_count": 2, "quality_prompt": "", "manual_artist": "",
            "pools": {**DEFAULT_SETTINGS["pools"],
                      "pose": {"mode": "include", "ids": ["pose:stand"], "excluded_ids": []}},
        })
        restored, issues = resolve_history_selection({"character": [entry]}, settings, self.catalog, "2girls, sitting")
        self.assertNotIn("character", issues)
        self.assertEqual(restored["character"][0]["prompt"], "")
        manager = BatchManager.__new__(BatchManager)
        manager.catalog = self.catalog
        resolved = manager._resolve_regeneration(settings, 0, {
            "mode": "content_redraw", "fixed_selection": restored,
            "original_selection": {"pose": [{"id": "pose:sit"}]}, "redraw_sections": ["pose"],
        })
        self.assertEqual(resolved["full_prompt"], "2girls, standing")
        self.assertEqual(resolved["selected"]["character"][0]["prompt"], "")

    def test_effective_and_custom_role_snapshots_check_final_identity(self):
        for entry in (
            {"id": "character:alpha||series", "builtin": True, "snapshot_version": 2,
             "prompt": "alpha, series", "trigger": ["alpha", "series"], "tags": ["blue eyes"]},
            {"id": "custom:identity", "builtin": False, "snapshot_version": 2,
             "prompt": "alpha, series", "tags": ["alpha", "series"]},
            {"id": "custom:identity", "builtin": False,
             "prompt": "alpha, series", "tags": ["alpha", "series"]},
        ):
            with self.subTest(entry=entry):
                restored, issues = resolve_history_selection({"character": [entry]}, {}, self.catalog, "beta, series")
                self.assertEqual(restored, {})
                self.assertIn("历史角色与最终提示词不一致", issues["character"])
                restored, issues = resolve_history_selection({"character": [entry]}, {}, self.catalog, "alpha, series")
                self.assertEqual(issues, {})
                self.assertEqual(restored["character"][0]["prompt"], "alpha, series")

    def test_search_and_stable_ids(self):
        result = self.catalog.search("clothing", "外套")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["id"], "clothing:coat")
        self.assertEqual(self.catalog.count("character"), 4)

    def test_ids_query_shares_combined_filters_and_sorting(self):
        cases = [
            ("character", {"gender": "1girl", "hair": "blue", "eye": "red", "series": "series"}),
            ("character", {"sort": "favorite-first", "favorite_keys": {"beta"}}),
            ("pose", {"query": "point", "categories": ["Gestures & Arms"], "traits": ["hand", "pointing"],
                      "favorite_keys": {"point"}, "favorites_only": True}),
            ("pose", {"selection": {"mode": "all", "excluded_ids": ["pose:stand"]}}),
            ("pose", {"selection": {"mode": "include", "ids": []}}),
        ]
        for section, query in cases:
            with self.subTest(section=section, query=query):
                page = self.catalog.search(section, **query)
                ids = self.catalog.search(section, **query, ids_only=True)
                self.assertEqual(ids["ids"], [item["id"] for item in page["items"]])
                self.assertEqual(ids["total"], page["total"])
                self.assertEqual(ids["pool_total"], self.catalog.count(section))
                self.assertNotIn("items", ids)
                self.assertNotIn("facets", ids)

    def test_selection_totals_are_valid_unique_and_independent_of_filters(self):
        states = [
            ({"mode": "include", "ids": ["pose:stand", "pose:sit", "pose:sit", "missing", "clothing:coat"]}, 2),
            ({"mode": "all", "excluded_ids": ["pose:stand", "pose:stand", "missing", "clothing:coat"]}, 3),
            ({"mode": "include", "ids": []}, 0),
        ]
        for state, expected in states:
            for ids_only in (False, True):
                with self.subTest(state=state, ids_only=ids_only):
                    result = self.catalog.search("pose", query="no matching result", selection_state=state, ids_only=ids_only)
                    self.assertEqual(result["selected_total"], expected)
                    self.assertEqual(result["matched_selected_total"], 0)
                    self.assertEqual(result["total"], 0)
                    self.assertEqual(result["pool_total"], 4)

    def test_matched_selected_total_includes_other_pages_and_excludes_unselected_matches(self):
        states = [
            {"mode": "include", "ids": ["pose:stand", "pose:point", "pose:point", "pose:fist", "missing"],
             "excluded_ids": ["pose:point"]},
            {"mode": "all", "excluded_ids": ["pose:point", "pose:sit", "pose:point", "clothing:coat", "missing"]},
        ]
        for state in states:
            with self.subTest(state=state):
                query = {"traits": ["hand"], "limit": 1, "selection_state": state}
                page = self.catalog.search("pose", **query)
                self.assertEqual(page["items"][0]["id"], "pose:point")
                self.assertEqual((page["total"], page["matched_selected_total"], page["selected_total"]), (2, 1, 2))
                selected_matches = self.catalog.search("pose", **query, selection=state, ids_only=True)
                self.assertEqual(selected_matches["ids"], ["pose:fist"])
                self.assertEqual(selected_matches["matched_selected_total"], page["matched_selected_total"])

    def test_exclusions_override_included_ids_in_the_picker_and_draw(self):
        selection = {"mode": "include", "ids": ["pose:stand", "pose:sit"], "excluded_ids": ["pose:stand"]}
        visible = self.catalog.search("pose", selection=selection, selection_state=selection, ids_only=True)
        self.assertEqual(visible["ids"], ["pose:sit"])
        self.assertEqual(visible["selected_total"], 1)
        session = DrawSession(session_seed=0)
        for _ in range(3):
            chosen = self.catalog.resolve_selection("pose", selection, 1, draw_session=session)
            self.assertEqual([item["id"] for item in chosen], ["pose:sit"])
        self.assertEqual(session.recent_updates(), {})

    def test_anima_character_facets_and_combined_filters(self):
        result = self.catalog.search("character", gender="1girl", hair="blue", eye="red", series="series")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["favorite_key"], "alpha")
        self.assertEqual(result["items"][0]["post_count"], 20)
        self.assertEqual(self.catalog.search("character", gender="1girl")["total"], 2)
        genders = {item["value"]: item["count"] for item in result["facets"]["gender"]}
        self.assertEqual(genders, {"1boy": 1, "1girl": 2, "unknown": 1})
        self.assertEqual(self.catalog.search("character", gender="unknown")["items"][0]["title"], "mystery")

    def test_character_page_reuses_filter_but_keeps_live_selection_and_favorites(self):
        import anima_webui.catalog as module
        query = {"eye": "blue eyes", "limit": 1}
        with patch.object(module, "facet_value", wraps=module.facet_value) as normalize:
            first = self.catalog.search("character", **query)
            normalize.reset_mock()
            selected = {"mode": "all", "excluded_ids": [first["items"][0]["id"]]}
            second = self.catalog.search("character", page=2, **query, selection_state=selected,
                                         facets_version=first["facets_version"])
            self.assertLess(normalize.call_count, self.catalog.count("character"))
        self.assertNotIn("facets", second)
        self.assertNotIn("categories", second)
        self.assertEqual(second["facets_version"], first["facets_version"])
        self.assertEqual((second["selected_total"], second["matched_selected_total"]), (3, 1))
        self.assertEqual(second["items"][0]["title"], "beta")
        for overrides in ({"selection": selected}, {"favorites_only": True, "favorite_keys": {"beta"}}):
            bulk = self.catalog.search("character", **query, **overrides, ids_only=True)
            self.assertEqual(bulk["ids"], [second["items"][0]["id"]])
        self.assertEqual(self.catalog.search("character", **query), first)
        for key in ("beta", "hatsune miku"):
            favorites = self.catalog.search("character", **query, sort="favorite-first", favorite_keys={key})
            self.assertEqual(favorites["items"][0]["favorite_key"], key)
        self.assertEqual(self.catalog.search("character", **query), first)
        self.assertEqual(self.catalog.search("character", eye="red")["items"][0]["title"], "alpha")

    def test_character_page_invalidation_on_replacement_and_local_edits(self):
        first = self.catalog.search("character")
        token = first["facets_version"]
        old = self.catalog.snapshot_for_selection()
        first_id = first["items"][0]["id"]
        self.catalog.apply_natural_overrides({first_id: "new wording"})
        fresh = self.catalog.search("character", facets_version=token)
        self.assertEqual(fresh["items"][0]["natural_text"], "new wording")
        self.assertEqual(old.search("character"), first)
        self.catalog.set_custom_items([{"section": "character", "id": "custom:added",
                                        "title": "Local", "prompt": "1girl, blue eyes", "groupIds": ["group"]}])
        local = self.catalog.search("character", custom_group="group", facets_version=fresh["facets_version"])
        self.assertIn("facets", local)
        self.assertEqual([item["title"] for item in local["items"]], ["Local"])
        self.catalog.reload()
        restored = self.catalog.search("character", facets_version=token)
        self.assertNotEqual(restored["facets_version"], token)
        self.assertEqual(restored["facets"], first["facets"])

    def test_character_view_uses_current_directory_if_it_changes_during_cast_scan(self):
        replacement = self.catalog.search("character", query="alpha")["items"][0]
        switched = False

        def visible(item):
            nonlocal switched
            if not switched:
                switched = True
                self.catalog.use_animadex_characters([replacement])
            return True

        view = self.catalog.character_view(visible)
        page = view.search("character", query="alpha", selection_state={"mode": "all"})
        self.assertEqual((page["selected_total"], page["pool_total"], page["total"]), (1, 1, 1))
        self.assertEqual(page["items"][0]["id"], replacement["id"])

    def test_builtin_expression_ids_are_indexed_with_plugin_catalog(self):
        # 有插件时表情曾能列出却无法按 ID 查询；统一建索引后两者必须一致。
        for item in EXPRESSION_DATA:
            self.assertIsNotNone(self.catalog.get(f"expression:{item['id']}"))
        self.assertEqual(self.catalog.search("expression")["pool_total"], len(EXPRESSION_DATA))
        self.assertEqual(self.catalog.search("expression", categories=["愉悦"])["total"], 3)

    def test_pose_tier_facet_is_absent_without_packaged_pools(self):
        facets = self.catalog.facets("pose")
        self.assertEqual(facets["tiers"], [])
        self.assertEqual(self.catalog.search("pose", tier="1级 全年齢")["total"], 0)
        self.assertEqual(self.catalog.search("pose", tier="")["total"], 4)

    def test_anima_pose_facets_traits_and_conflicts(self):
        filtered = self.catalog.search("pose", categories=["手势与手臂 (Gestures & Arms)"], traits=["hand", "pointing"])
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(filtered["items"][0]["conflict_slots"], ["hand_action"])
        same_slot = {"mode": "include", "ids": ["pose:point", "pose:fist"], "excluded_ids": []}
        with self.assertRaisesRegex(CatalogError, "手部动作"):
            self.catalog.resolve_selection("pose", same_slot, 2, draw_session=DrawSession(session_seed=4))
        compatible = {"mode": "include", "ids": ["pose:point", "pose:stand"], "excluded_ids": []}
        first = self.catalog.resolve_selection("pose", compatible, 2, draw_session=DrawSession(session_seed=9))
        second = self.catalog.resolve_selection("pose", compatible, 2, draw_session=DrawSession(session_seed=9))
        self.assertEqual([item["id"] for item in first], [item["id"] for item in second])

    def test_builtin_zh_names_apply_to_characters(self):
        # 热门角色/系列的内置译名:标题、系列、facet 标签与中文搜索。
        result = self.catalog.search("character", "初音")
        self.assertEqual(result["total"], 1)
        entry = result["items"][0]
        self.assertEqual(entry["title"], "hatsune miku")
        self.assertEqual(entry["title_zh"], "初音未来")
        self.assertEqual(entry["subtitle_zh"], "VOCALOID")

    def clothing_bag_settings(self, **overrides):
        clothes = [{"id": f"custom:c{i}", "section": "clothing", "title": f"C{i}", "prompt": f"color {i}"}
                   for i in range(3)]
        self.catalog.set_custom_items(clothes)
        return validate_settings({"random_clothing": True, "pools": {"clothing": {"mode": "all"}},
                                  **overrides})

    def test_anima_bag_avoids_cross_image_repeats(self):
        settings = self.clothing_bag_settings()
        session = DrawSession(session_seed=25)
        ids = [self.catalog.resolve_prompt(settings, seed, draw_session=session)["selected"]["clothing"][0]["id"]
               for seed in range(10)]
        self.assertEqual(len(set(ids[:5])), 5)
        self.assertEqual(set(ids[:5]), set(ids[5:]))
        self.assertNotEqual(ids[4], ids[5])
        self.assertNotIn("draw", settings["pools"]["expression"])
        with self.assertRaisesRegex(WorkflowError, "pools.clothing.draw"):
            validate_settings({"pools": {"clothing": {"draw": {"avoid_recent": True}}}})

    def test_old_uniform_settings_draw_with_the_same_bag_as_new_settings(self):
        settings = self.clothing_bag_settings()
        legacy = validate_settings({**settings, "pools": {**settings["pools"], "clothing": {
            "mode": "all", "draw": {"mode": "uniform", "avoid_recent": 500},
        }}})
        self.assertEqual(settings, legacy)
        def draw_clothes(value):
            session = DrawSession(session_seed=42)
            return [self.catalog.resolve_prompt(value, 42, draw_session=session)["selected"]["clothing"][0]["id"]
                    for _ in range(5)]
        self.assertEqual(draw_clothes(settings), draw_clothes(legacy))
        self.assertEqual(len(set(draw_clothes(legacy))), 5)

    def test_anima_settings_reroll_keeps_one_bag_for_the_batch(self):
        settings = self.clothing_bag_settings()
        manager = BatchManager(FakeTemplates(), object(), FakeComfy(), catalog=self.catalog)
        regen = {"mode": "settings_reroll"}
        session = manager._new_draw_session(settings, seeds=None, regeneration=regen)
        self.assertIsNotNone(session)
        ids = [manager._resolve_regeneration(settings, 0, regen, draw_session=session)["selected"]["clothing"][0]["id"]
               for _ in range(5)]
        self.assertEqual(len(set(ids)), 5)

    def test_anima_pose_bag_respects_conflict_slots(self):
        settings = validate_settings({"random_pose": True, "random_pose_count": 2,
                                      "pools": {"pose": {"mode": "all"}}})
        session = DrawSession(session_seed=3)
        for seed in range(15):
            first, second = self.catalog.resolve_prompt(settings, seed, draw_session=session)["selected"]["pose"]
            self.assertNotEqual(first["id"], second["id"])
            self.assertTrue(set(first["conflict_slots"]).isdisjoint(second["conflict_slots"]))
        settings["pools"]["pose"].update({"mode": "include", "ids": ["pose:point", "pose:fist"]})
        with self.assertRaisesRegex(CatalogError, "姿势池无法抽取 2 个互不冲突的姿势.*手部动作"):
            self.catalog.resolve_prompt(settings, 42, draw_session=session)

    def test_anima_fixed_prompt_seed_reproduces_progressing_batch(self):
        settings = self.clothing_bag_settings(random_clothing_count=3)
        settings["random_pose"] = True
        settings["random_pose_count"] = 2
        settings["pools"]["pose"] = {"mode": "all"}
        def sequence():
            session = DrawSession(session_seed=12)
            return [self.catalog.resolve_prompt(settings, 12, draw_session=session)["selected"] for _ in range(9)]
        first = sequence()
        self.assertEqual(sequence(), first)
        across_images = [item["id"] for selected in first[:2] for item in selected["clothing"]]
        self.assertEqual(len(set(across_images[:5])), 5)

    def test_fixed_seed_revalidates_pose_slots_after_a_pool_edit(self):
        poses = [{"id": f"custom:p{i}", "section": "pose", "title": f"P{i}", "prompt": f"pose {i}"}
                 for i in range(3)]
        self.catalog.set_custom_items(poses)
        settings = validate_settings({"random_pose": True, "random_pose_count": 2, "pools": {
            "pose": {"mode": "include", "ids": [pose["id"] for pose in poses]},
        }})
        session = DrawSession(session_seed=4)
        before = self.catalog.resolve_prompt(settings, 4, draw_session=session)["selected"]["pose"]
        chosen_ids = {entry["id"] for entry in before}
        for pose in poses:
            if pose["id"] in chosen_ids:
                pose["categories"] = ["Gestures & Arms"]
        self.catalog.set_custom_items(poses)
        after = self.catalog.resolve_prompt(settings, 4, draw_session=session)["selected"]["pose"]
        self.assertNotEqual({entry["id"] for entry in after}, chosen_ids)
        self.assertTrue(set(after[0]["conflict_slots"]).isdisjoint(after[1]["conflict_slots"]))

    def test_pose_redraw_can_reorder_the_only_compatible_group(self):
        settings = validate_settings({"random_pose": True, "random_pose_count": 2, "pools": {
            "pose": {"mode": "include", "ids": ["pose:point", "pose:stand"]},
        }})
        original = self.catalog.resolve_prompt(settings, 0)["selected"]["pose"]
        order = [entry["id"] for entry in original]
        session = DrawSession(session_seed=0)
        replaced = self.catalog.resolve_prompt(settings, 0, draw_session=session, previous_orders={"pose": order})
        self.assertEqual([entry["id"] for entry in replaced["selected"]["pose"]], order[::-1])
        recent, = session.recent_updates().values()
        self.assertEqual(recent, [order[0]])

    def test_invalid_later_redraw_dimension_does_not_record_earlier_draws(self):
        settings = validate_settings({"random_clothing": True, "random_pose": True, "random_pose_count": 2, "pools": {
            "clothing": {"mode": "all"}, "pose": {"mode": "include", "ids": ["pose:point", "pose:fist"]},
        }})
        session = DrawSession(session_seed=0)
        with self.assertRaisesRegex(CatalogError, "互不冲突"):
            self.catalog.resolve_prompt(settings, 0, draw_session=session, previous_orders={"clothing": [], "pose": []})
        self.assertEqual(session.recent_updates(), {})

    async def test_content_redraw_draws_one_bag_entry_per_image_and_preserves_fixed_sections(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        comfy = FakeComfy()
        history = HistoryStore(Path(directory.name) / "history.sqlite3")
        self.addAsyncCleanup(history.close)
        manager = BatchManager(FakeTemplates(), history, comfy, catalog=self.catalog)
        settings = self.clothing_bag_settings(count=5)
        comfy.available_samplers.append(settings["sampler_name"])
        comfy.available_schedulers.append(settings["scheduler"])
        settings["random_background"] = True
        settings["pools"]["background"]["mode"] = "all"
        fixed = {"background": self.catalog.resolve_prompt(settings, 2)["selected"]["background"]}
        # Count the five real draws on the frozen catalog. A fresh lookup against
        # editable sources during execution would make this batch nondeterministic.
        with (patch.object(self.catalog, "resolve_prompt", side_effect=AssertionError("live catalog")),
              patch.object(BatchCatalog, "resolve_prompt", autospec=True, side_effect=BatchCatalog.resolve_prompt) as resolve):
            await manager.start(settings, regeneration={"mode": "content_redraw", "redraw_sections": ["clothing"],
                                                        "original_selection": {"clothing": [{"id": "deleted"}]}, "fixed_selection": fixed})
            result = await manager.wait()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(resolve.call_count, 5)
        selected = [item["resolved_selection"] for item in comfy.submissions]
        self.assertEqual(len({item["clothing"][0]["id"] for item in selected}), 5)
        self.assertTrue(all(item["background"] == fixed["background"] for item in selected))
        unmapped = self.catalog.search("character", "alpha")["items"][0]
        self.assertEqual(unmapped["title_zh"], "")
        series = {item["value"]: item["label_zh"] for item in self.catalog.facets("character")["series"]}
        self.assertEqual(series["vocaloid"], "VOCALOID")

    def test_facets_carry_chinese_labels(self):
        # 双语分类「中文 (English)」的中文半边随 facet 返回;性别值给出中文标签。
        clothing = self.catalog.facets("clothing")["categories"]
        labels = {entry["value"]: entry["label_zh"] for entry in clothing}
        self.assertEqual(labels["Casual & Daily"], "日常/休闲")
        self.assertEqual(labels["Dress & Gown"], "礼服/裙装")
        expression = self.catalog.facets("expression")["categories"]
        self.assertTrue(all(entry["label_zh"] == entry["value"] for entry in expression))
        gender = {entry["value"]: entry["label_zh"] for entry in self.catalog.facets("character")["gender"]}
        self.assertEqual(gender["1girl"], "女性")
        self.assertEqual(gender["1boy"], "男性")

    def test_anima_clothing_and_background_native_categories(self):
        clothing = self.catalog.search("clothing", categories=["Casual & Daily"], traits=["red", "long sleeves"])
        self.assertEqual([item["id"] for item in clothing["items"]], ["clothing:coat"])
        self.assertEqual(
            [item["value"] for item in clothing["facets"]["categories"]],
            ["Dress & Gown", "Casual & Daily"],
        )
        background = self.catalog.search("background", categories=["都市与日常 (Urban & Daily)"], traits=["indoor", "home"])
        self.assertEqual([item["id"] for item in background["items"]], ["background:room"])
        self.assertEqual(
            [item["value"] for item in background["facets"]["categories"]],
            ["Nature & Outdoors", "Urban & Daily"],
        )

    async def test_custom_prompt_crud_updates_catalog(self):
        store = CustomPromptStore(self.root / "custom.json", self.catalog)
        item = await store.create({"section": "pose", "title": "挥手", "prompt": "waving hand", "categories": ["Gestures & Arms"], "traits": ["hand"]})
        self.assertTrue(item["id"].startswith("custom:"))
        self.assertEqual(self.catalog.search("pose", "挥手")["total"], 1)
        updated = await store.update(item["id"], {"title": "招手"})
        self.assertEqual(updated["prompt"], "waving hand")
        self.assertTrue(await store.delete(item["id"]))
        self.assertEqual(self.catalog.search("pose", "招手")["total"], 0)

    def test_resolution_is_deterministic_and_strips_person_count_tags(self):
        settings = validate_settings({**DEFAULT_SETTINGS, "random_character": True, "random_character_count": 1, "pools": {**DEFAULT_SETTINGS["pools"], "character": {"mode": "all", "ids": [], "excluded_ids": []}}})
        self.catalog.validate_settings(settings)
        first = self.catalog.resolve_prompt(settings, 22)
        second = self.catalog.resolve_prompt(settings, 22)
        self.assertEqual(first, second)
        self.assertIn("1girl", first["composer_prompt"])
        self.assertNotIn("1boy", first["composer_prompt"])
        self.assertEqual(len(first["selected"]["character"]), 1)

    def test_include_selection_keeps_selection_order(self):
        # 回归:include 候选曾经过 set 去重,迭代顺序随进程哈希种子漂移,
        # 固定 prompt_seed 的"复现"在 WebUI 重启后会抽出不同条目。
        customs = [
            {"id": f"custom:c{i:02d}", "section": "clothing", "title": f"C{i}", "prompt": f"c{i}"}
            for i in range(16)
        ]
        self.catalog.set_custom_items(customs)
        ids = [f"custom:c{i:02d}" for i in (9, 2, 14, 0, 7, 11, 4, 15, 1, 8)] + ["clothing:dress", "clothing:coat"]
        selection = {"mode": "include", "ids": ids, "excluded_ids": []}
        candidates = self.catalog._selection_candidates("clothing", selection)
        self.assertEqual([item["id"] for item in candidates], ids)
        # 重复 id 去重后保持首次出现的顺序
        dup = {"mode": "include", "ids": ["clothing:dress", "custom:c03", "clothing:dress"], "excluded_ids": []}
        self.assertEqual(
            [item["id"] for item in self.catalog._selection_candidates("clothing", dup)],
            ["clothing:dress", "custom:c03"],
        )
        first = self.catalog.resolve_selection("clothing", selection, 3, draw_session=DrawSession(session_seed=42))
        second = self.catalog.resolve_selection("clothing", selection, 3, draw_session=DrawSession(session_seed=42))
        self.assertEqual([item["id"] for item in first], [item["id"] for item in second])

    def test_expression_pool_is_builtin_and_adds_one_expression(self):
        self.assertGreater(self.catalog.count("expression"), 10)
        self.assertGreater(self.catalog.search("expression", categories=["愉悦"])["total"], 0)
        settings = validate_settings({
            **DEFAULT_SETTINGS,
            "random_expression": True,
            "random_expression_count": 1,
            "pools": {
                **DEFAULT_SETTINGS["pools"],
                "expression": {"mode": "all", "ids": [], "excluded_ids": []},
            },
        })
        resolved = self.catalog.resolve_prompt(settings, 44)
        self.assertEqual(len(resolved["selected"]["expression"]), 1)
        self.assertIn(resolved["selected"]["expression"][0]["tags"][0], resolved["full_prompt"])

        fixed = self.catalog.resolve_prompt(validate_settings({
            **DEFAULT_SETTINGS,
            "fixed_expression": "gentle smile, relaxed expression",
        }), 45)
        self.assertIn("gentle smile, relaxed expression", fixed["full_prompt"])
        self.assertEqual(fixed["selected"]["expression"], [])

    def test_reload_with_legacy_item_id_preserves_source_and_protects_store(self):
        # 回归:不带 custom: 前缀的 id 能通过 _normalize,却在 try 块之外的
        # set_custom_items 处抛 CatalogError——服务器无法启动且不产生备份,
        # 目录还被留在"内置项已剥离、_by_id 过期"的半修改状态。
        path = self.root / "custom.json"
        path.write_text(json.dumps({
            "items": [{"id": "legacy-001", "section": "pose", "title": "旧条目", "prompt": "standing"}],
        }), encoding="utf-8")
        store = CustomPromptStore(path, self.catalog)
        self.assertEqual(store.items, [])
        self.assertEqual(len(store.load_warnings), 1)
        self.assertTrue(store.read_only_reason)
        self.assertFalse(store.load_trusted)
        self.assertEqual(path.with_name(f"custom.json.v{CUSTOM_DATA_VERSION}.bak").read_bytes(), path.read_bytes())
        # 目录回到一致状态:自定义项清空,内置项完好可检索
        self.assertEqual(self.catalog.count("pose"), 4)
        self.assertTrue(all(item["builtin"] for item in self.catalog.all_items("pose")))
        self.assertEqual(self.catalog.search("pose", "站立")["total"], 1)

    def test_reload_with_malformed_shapes_preserves_file_and_protects_store(self):
        # 回归:groups/items 为 null/错误类型的手改文件曾以 AttributeError/TypeError
        # 炸掉启动(不在保护的异常列表里,也不产生备份)。
        # null 和错误类型均不能作为可信空库，保留原文件并只读启动。
        path = self.root / "custom.json"
        for payload in ('{"groups": null, "items": null}', '{"groups": [], "items": 123}',
                        '{"groups": "x", "items": []}', '[1, 2, 3]'):
            with self.subTest(payload=payload):
                path.write_text(payload, encoding="utf-8")
                store = CustomPromptStore(path, self.catalog)
                self.assertEqual(store.items, [])
                self.assertEqual(len(store.load_warnings), 1)
                self.assertTrue(store.read_only_reason)
                self.assertFalse(store.load_trusted)
                self.assertEqual(path.read_text(encoding="utf-8"), payload)
                self.assertEqual(self.catalog.count("pose"), 4)

    async def test_custom_groups_and_import_preserve_overwritten_id(self):
        path = self.root / "custom.json"
        path.write_text(json.dumps({
            "version": 2,
            "items": [{"id": "custom:legacy", "section": "pose", "title": "Wave", "prompt": "waving"}],
        }), encoding="utf-8")
        store = CustomPromptStore(path, self.catalog)
        migrated = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(migrated["version"], CUSTOM_DATA_VERSION)
        self.assertTrue(path.with_name("custom.json.pre-v4.bak").is_file())
        history = next(group for group in store.list_groups("pose")["groups"] if group["kind"] == "legacy")
        history_children = [
            group for group in store.list_groups("pose")["groups"] if group.get("parentId") == history["id"]
        ]
        self.assertEqual([group["name"] for group in history_children], ["未分组"])
        self.assertEqual(history["count"], 1)
        legacy_group = (await store.create_group("pose", {"name": "Legacy"}))["group"]
        target_group = (await store.create_group("pose", {"name": "Batch"}))["group"]
        await store.update("custom:legacy", {"groupIds": [legacy_group["id"]]})
        counts = {value["id"]: value["count"] for value in store.list_groups("pose")["groups"]}
        self.assertEqual(counts[legacy_group["id"]], 1)
        self.assertEqual(counts[target_group["id"]], 0)
        preview = store.preview_import("json", json.dumps({"items": [
            {"section": "pose", "title": "Wave", "prompt": "waving hand", "groups": ["Hands", "Daily"]},
        ]}), "pose", "Pose Pack")
        self.assertEqual(preview["summary"], {"new": 0, "conflict": 1, "error": 0})
        preview["rows"][0]["action"] = "overwrite"
        result = await store.commit_import(preview["rows"], "pose", [target_group["id"]], "Pose Pack")
        self.assertEqual(result["updated"], 1)
        self.assertEqual(store.list("pose")[0]["id"], "custom:legacy")
        self.assertEqual(store.list("pose")[0]["prompt"], "waving hand")
        groups = store.list_groups("pose")["groups"]
        bundle = next(value for value in groups if value["kind"] == "import" and value["name"] == "Pose Pack")
        children = [value for value in groups if value.get("parentId") == bundle["id"]]
        self.assertEqual({value["name"] for value in children}, {"Hands", "Daily"})
        self.assertEqual(bundle["count"], 1)
        group_names = {value["id"]: value["name"] for value in groups}
        self.assertEqual({group_names[value] for value in store.list("pose")[0]["groupIds"]},
                         {"Hands", "Batch", "Daily", "Legacy"})
        self.assertEqual(next(value for value in groups if value["name"] == "Legacy")["count"], 1)

        second = store.preview_import("json", json.dumps({"items": [
            {"section": "pose", "title": "Step", "prompt": "one step", "groups": ["Hands"]},
            {"section": "pose", "title": "Plain", "prompt": "plain pose"},
        ]}), "pose", " pose pack ")
        committed = await store.commit_import(second["rows"], "pose", [], " pose pack ")
        self.assertEqual(committed["bundleId"], bundle["id"])
        groups = store.list_groups("pose")["groups"]
        children = [value for value in groups if value.get("parentId") == bundle["id"]]
        self.assertEqual({value["name"] for value in children}, {"Hands", "Daily", "未分组"})
        self.assertEqual(next(value for value in groups if value["id"] == bundle["id"])["count"], 3)
        self.assertEqual(len(store.list("pose", bundle["id"])), 3)

    async def test_import_bundle_subtree_delete_preserves_shared_items(self):
        store = CustomPromptStore(self.root / "custom.json", self.catalog)
        manual = (await store.create_group("expression", {"name": "Keep"}))["group"]
        preview = store.preview_import("json", json.dumps({"items": [
            {"section": "expression", "title": "Exclusive", "prompt": "exclusive face", "groups": ["Mood"]},
            {"section": "expression", "title": "Shared", "prompt": "shared face"},
        ]}), "expression", "Faces")
        committed = await store.commit_import(preview["rows"], "expression", [manual["id"]], "Faces")
        bundle_id = committed["bundleId"]
        bundle = next(group for group in store.list_groups("expression")["groups"] if group["id"] == bundle_id)
        self.assertEqual(bundle["count"], 2)
        self.assertEqual(bundle["exclusiveCount"], 0)

        # 让 Exclusive 只属于导入子树,Shared 同时属于手动分组。
        values = {item["title"]: item for item in store.list("expression")}
        await store.update(
            values["Exclusive"]["id"],
            {"groupIds": [value for value in values["Exclusive"]["groupIds"] if value != manual["id"]]},
        )
        deleted = await store.delete_group("expression", bundle_id, delete_items=True)
        self.assertEqual(deleted["deletedGroupCount"], 3)
        self.assertEqual(deleted["deletedItemCount"], 1)
        self.assertEqual([item["title"] for item in store.list("expression")], ["Shared"])
        self.assertEqual(store.list("expression")[0]["groupIds"], [manual["id"]])

    async def test_import_bundle_subtree_delete_all_removes_shared_items(self):
        store = CustomPromptStore(self.root / "custom-all.json", self.catalog)
        manual = (await store.create_group("expression", {"name": "Keep"}))["group"]
        preview = store.preview_import("json", json.dumps({"items": [
            {"section": "expression", "title": "Exclusive", "prompt": "exclusive face", "groups": ["Mood"]},
            {"section": "expression", "title": "Shared", "prompt": "shared face"},
        ]}), "expression", "Faces")
        committed = await store.commit_import(preview["rows"], "expression", [manual["id"]], "Faces")
        bundle_id = committed["bundleId"]

        deleted = await store.delete_group("expression", bundle_id, delete_mode="all")

        self.assertEqual(deleted["deleteMode"], "all")
        self.assertEqual(deleted["deletedGroupCount"], 3)
        self.assertEqual(deleted["deletedItemCount"], 2)
        self.assertEqual(store.list("expression"), [])
        self.assertEqual(
            [group["name"] for group in store.list_groups("expression")["groups"]],
            ["Keep"],
        )

    def test_import_preview_rejects_group_tree_overflow(self):
        store = CustomPromptStore(self.root / "custom.json", self.catalog)
        store.groups["expression"] = [
            {"id": f"custom_group_{index}", "name": f"Group {index}", "parentId": None, "kind": "group"}
            for index in range(MAX_GROUPS_PER_SECTION)
        ]
        with self.assertRaisesRegex(CatalogError, "数量已达到上限"):
            store.preview_import("json", json.dumps({"items": [
                {"section": "expression", "title": "Overflow", "prompt": "overflow"},
            ]}), "expression", "Overflow Pack")
        self.assertFalse((self.root / "custom.json").exists())

    def test_templates_are_specific_to_each_section_and_format(self):
        store = CustomPromptStore(self.root / "custom.json", self.catalog)
        expected_titles = {
            "character": "示例角色",
            "clothing": "休闲连帽衫",
            "pose": "站立挥手",
            "background": "樱花街道",
            "expression": "期待",
        }
        for section, title in expected_titles.items():
            with self.subTest(section=section, format="json"):
                filename, content_type, body = store.template(section, "json")
                item = json.loads(body)["items"][0]
                self.assertEqual(filename, f"custom-prompts-{section}-template.json")
                self.assertEqual(content_type, "application/json")
                self.assertEqual(item["section"], section)
                self.assertEqual(item["title"], title)
            with self.subTest(section=section, format="csv"):
                filename, content_type, body = store.template(section, "csv")
                text = body.decode("utf-8-sig")
                self.assertEqual(filename, f"custom-prompts-{section}-template.csv")
                self.assertEqual(content_type, "text/csv")
                self.assertIn(f"{section},{title},", text)

    async def test_import_rejects_duplicate_rows_and_tampered_builtin_overwrite(self):
        store = CustomPromptStore(self.root / "custom.json", self.catalog)
        preview = store.preview_import("json", json.dumps({"items": [
            {"section": "expression", "title": "My Mood", "prompt": "soft smile"},
            {"section": "expression", "title": "My Mood", "prompt": "angry face"},
        ]}), "expression", "Mood Pack")
        self.assertEqual(preview["summary"], {"new": 1, "conflict": 0, "error": 1})
        self.assertIn("重名", preview["rows"][1]["error"])

        cross_section = store.preview_import("json", json.dumps({"items": [
            {"section": "background", "title": "Wrong Pool", "prompt": "street"},
        ]}), "expression", "Mood Pack")
        self.assertEqual(cross_section["summary"], {"new": 0, "conflict": 0, "error": 1})
        self.assertIn("当前池", cross_section["rows"][0]["error"])

        with self.assertRaisesRegex(CatalogError, "不存在的分组"):
            await store.commit_import([{
                "action": "create",
                "item": {"section": "expression", "title": "New Mood", "prompt": "soft face"},
            }], "expression", ["custom_group_missing"], "Mood Pack")
        self.assertEqual(store.list("expression"), [])

        pose_group = (await store.create_group("pose", {"name": "Pose Only"}))["group"]
        with self.assertRaisesRegex(CatalogError, "不存在的分组"):
            await store.commit_import([{
                "action": "create",
                "item": {"section": "expression", "title": "Cross Group", "prompt": "soft face"},
            }], "expression", [pose_group["id"]], "Mood Pack")
        with self.assertRaisesRegex(CatalogError, "当前池"):
            await store.commit_import([{
                "action": "create",
                "item": {"section": "pose", "title": "Tampered", "prompt": "waving"},
            }], "expression", [], "Mood Pack")
        self.assertEqual(store.list("expression"), [])

        with self.assertRaisesRegex(CatalogError, "内置条目不可覆盖"):
            await store.commit_import([{
                "action": "create",
                "item": {"section": "expression", "title": "温柔微笑", "prompt": "tampered"},
            }], "expression", [], "Mood Pack")
        with self.assertRaisesRegex(CatalogError, "没有可覆盖"):
            await store.commit_import([{
                "action": "overwrite",
                "item": {"section": "expression", "title": "Missing", "prompt": "missing"},
            }], "expression", [], "Mood Pack")

        valid = store.preview_import("json", json.dumps({"items": [
            {"section": "expression", "title": "Valid", "prompt": "valid face"},
        ]}), "expression", "Valid Pack")
        created = await store.commit_import(valid["rows"], "expression", [], "Valid Pack")
        with self.assertRaisesRegex(CatalogError, "叶子分组"):
            await store.commit_import([{
                "action": "create",
                "item": {"section": "expression", "title": "Folder Target", "prompt": "invalid target"},
            }], "expression", [created["bundleId"]], "Other Pack")
        self.assertEqual(self.catalog.search("expression", "Folder Target")["total"], 0)

    def test_empty_pool_and_excess_count_are_rejected(self):
        settings = validate_settings({**DEFAULT_SETTINGS, "random_pose": True})
        with self.assertRaises(CatalogError):
            self.catalog.validate_settings(settings)
        settings["pools"]["pose"] = {"mode": "all", "ids": [], "excluded_ids": []}
        settings["random_pose_count"] = 5
        with self.assertRaises(CatalogError):
            self.catalog.validate_settings(settings)

    def test_people_tags_and_people_validation(self):
        self.assertEqual(compose_people_tags(2, 1), ["2girls", "1boy"])
        with self.assertRaisesRegex(ValueError, "总人数"):
            validate_settings({**DEFAULT_SETTINGS, "female_count": 4, "male_count": 2})


if __name__ == "__main__":
    unittest.main()
