import copy
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestServer
from generation_client import ConfirmingClient

from history_peer import archived_image, verified_peer
from test_server import APP_DIR, FAKE_TOOLS_DATASETS, FakeComfy, _write_fake_tools
from anima_webui.server import HISTORY_KEY, MANAGER_KEY, PROMPT_RULES_KEY, create_app
from anima_webui.workflow import DEFAULT_SETTINGS


class RegenerationPreservationApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.comfy = FakeComfy()
        tools = _write_fake_tools(root)
        characters = [*FAKE_TOOLS_DATASETS["character_data.js"], {"name": "beta", "copyright": "series", "gender": "1girl"}]
        (tools / "js" / "character_data.js").write_text("const data = " + json.dumps(characters) + ";", encoding="utf-8")
        app = create_app(
            app_dir=APP_DIR, data_dir=root / "data", comfy=self.comfy,
            anima_tools_dir=tools,
        )
        self.client = ConfirmingClient(TestServer(app))
        await self.client.start_server()
        self.history = app[HISTORY_KEY]
        self.manager = app[MANAGER_KEY]
        self.rules = app[PROMPT_RULES_KEY]

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def create_legacy_image(self, *, positive="1girl, alpha, series, standing", character=None):
        verified_peer(self.comfy)
        settings = copy.deepcopy(DEFAULT_SETTINGS)
        # A historical snapshot predating pipeline v3 must remain versionless;
        # copying today's public defaults must not silently opt it into v3.
        settings.pop("pipeline_version", None)
        settings.update({
            "count": 1, "random_character": True, "random_pose": True,
            "character_detail": "trigger", "quality_prompt": "", "manual_artist": "",
        })
        settings["pools"]["character"] = {
            "mode": "include", "ids": ["character:alpha||series", "character:beta||series"], "excluded_ids": [],
        }
        settings["pools"]["pose"] = {
            "mode": "include", "ids": ["pose:stand", "pose:sit"], "excluded_ids": [],
        }
        selected = {
            "character": [character or {
                "id": "character:alpha||series", "title": "alpha", "builtin": True,
                "prompt": "alpha, series, 1girl, blue eyes", "tags": ["1girl", "blue eyes"],
            }],
            "pose": [{"id": "pose:stand", "title": "Standing", "prompt": "standing", "tags": ["standing"]}],
        }
        return await archived_image(self.client.server.app, prompt_id="legacy-prompt",
            image={"filename": "legacy.png", "subfolder": "AnimaRandom/2026-12-04/legacy", "type": "output"},
            positive_prompt=positive, negative_prompt="historical negative",
            sample_seed=123456, prompt_seed=98765, settings=settings,
            resolved_selection=selected, resolved_prompt=positive,
        )

    async def options(self, image):
        response = await self.client.get(f"/api/history/{image['id']}/regeneration-options")
        self.assertEqual(response.status, 200)
        return await response.json()

    async def test_old_snapshot_is_recovered_without_rewriting_history(self):
        image = await self.create_legacy_image()
        options = await self.options(image)
        self.assertTrue(options["sections"]["character"]["hasSnapshot"])
        self.assertTrue(options["sections"]["character"]["canPreserve"])
        self.assertEqual(options["sections"]["character"]["preserveReason"], "")
        response = await self.client.post(
            f"/api/history/{image['id']}/regenerate",
            json={"mode": "content_redraw", "count": 1, "sections": ["pose"]},
        )
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed")
        submitted = self.comfy.submissions[-1]
        text = submitted["prompt"]["1010:995"]["inputs"]["text"]
        self.assertIn("alpha, series", text)
        self.assertNotIn("blue eyes", text)
        saved = await self.history.get_image(image["id"])
        self.assertEqual(saved["resolved_selection"], image["resolved_selection"])
        self.assertNotIn("pipeline_version", saved["settings"])
        self.assertEqual(submitted["extra_data"]["extra_pnginfo"]["anima_random_webui"]["settings"]["pipeline_version"], 2)

    async def test_clothing_filter_reaches_workflow_history_and_frozen_regeneration(self):
        catalog = self.manager.catalog
        (catalog.tools_dir / "js" / "character_official_data.json").write_text(json.dumps({
            "alpha||series": {"trigger": "alpha, series", "tags": [
                "1girl", "blue eyes", "white shirt", "detached sleeves", "barefoot",
                "hair bow", "bare shoulders", "navel", "cleavage",
            ]},
        }), encoding="utf-8")
        catalog.reload()

        async def captured_history(prompt_id, should_abort=None, missing_timeout=30.0):
            payload = self.comfy.submissions[-1]
            return {
                "outputs": {"12": {"images": [{"filename": "filtered.png", "type": "output"}]}},
                "prompt": [0, prompt_id, payload["prompt"], payload["extra_data"]],
            }

        self.comfy.wait_for_history = captured_history
        verified_peer(self.comfy)
        settings = copy.deepcopy(DEFAULT_SETTINGS)
        settings.update({"count": 1, "random_character": True, "character_detail": "trigger_tags_no_clothing",
                         "quality_prompt": "", "manual_artist": ""})
        settings["pools"]["character"] = {"mode": "include", "ids": ["character:alpha||series"]}
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed")
        expected = "1girl, alpha, series, blue eyes, hair bow, bare shoulders, navel, cleavage"
        submitted = self.comfy.submissions[-1]
        self.assertEqual(submitted["prompt"]["1010:995"]["inputs"]["text"], expected)
        self.assertEqual(submitted["prompt"]["1026:1011"]["inputs"]["text"], expected)
        image = (await self.history.list_images())["items"][0]
        self.assertEqual(image["positive_prompt"], expected)
        self.assertEqual(image["settings"]["pipeline_version"], DEFAULT_SETTINGS["pipeline_version"])
        self.assertEqual(image["settings"]["character_detail"], "trigger_tags_no_clothing")
        role = image["resolved_selection"]["character"][0]
        self.assertEqual(role["prompt"], expected.removeprefix("1girl, "))
        self.assertIn("white shirt", role["tags"])

        # Frozen operations must work even when the original source disappears.
        catalog._items["character"] = []
        catalog._by_id.pop("character:alpha||series")
        for mode in ("replay", "prompt_variant"):
            with self.subTest(mode=mode):
                body = {"mode": mode, **({"count": 1} if mode == "prompt_variant" else {})}
                response = await self.client.post(f"/api/history/{image['id']}/regenerate", json=body)
                self.assertEqual(response.status, 201, await response.text())
                await self.manager.wait()
                self.assertEqual(self.manager.snapshot()["status"], "completed")
                submitted = self.comfy.submissions[-1]
                self.assertEqual(submitted["prompt"]["1010:995"]["inputs"]["text"], expected)
                self.assertEqual(submitted["prompt"]["1026:1011"]["inputs"]["text"], expected)
                metadata = submitted["extra_data"]["extra_pnginfo"]["anima_random_webui"]
                self.assertEqual(metadata["resolved_selection"], image["resolved_selection"])

    async def test_mismatched_role_requires_including_character_in_redraw(self):
        image = await self.create_legacy_image(positive="1girl, mystery, other, standing")
        options = await self.options(image)
        character = options["sections"]["character"]
        self.assertTrue(character["hasSnapshot"])
        self.assertTrue(character["canRedraw"])
        self.assertFalse(character["canPreserve"])
        self.assertIn("不一致", character["preserveReason"])
        self.assertTrue(options["sections"]["pose"]["canPreserve"])
        endpoint = f"/api/history/{image['id']}/regenerate"
        rejected = await self.client.post(endpoint, json={
            "mode": "content_redraw", "count": 1, "sections": ["pose"],
        })
        self.assertEqual(rejected.status, 400)
        error = (await rejected.json())["error"]
        self.assertIn("同时重抽", error)
        self.assertIn("character", error)
        self.assertEqual(self.comfy.submissions, [])
        accepted = await self.client.post(endpoint, json={
            "mode": "content_redraw", "count": 1, "sections": ["character", "pose"],
        })
        self.assertEqual(accepted.status, 201, await accepted.text())
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed")
        self.assertEqual(len(self.comfy.submissions), 1)
        item = (await self.history.list_images())["items"][0]
        self.assertEqual(item["resolved_selection"]["character"][0]["id"], "character:beta||series")

    async def test_preservation_issue_does_not_block_frozen_replay(self):
        positive = "1girl, mystery, other, standing, "
        image = await self.create_legacy_image(positive=positive)
        options = await self.options(image)
        self.assertFalse(options["sections"]["character"]["canPreserve"])
        self.assertTrue(options["modes"]["replay"]["available"])
        response = await self.client.post(
            f"/api/history/{image['id']}/regenerate", json={"mode": "replay"},
        )
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed")
        payload = self.comfy.submissions[-1]
        graph = payload["prompt"]
        self.assertEqual(graph["1010:995"]["inputs"]["text"], positive)
        self.assertEqual(graph["1010:1004"]["inputs"]["text"], "historical negative")
        metadata = payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]
        self.assertEqual(metadata["sample_seed"], image["sample_seed"])
        self.assertEqual(metadata["prompt_seed"], image["prompt_seed"])
        self.assertEqual(metadata["resolved_selection"], image["resolved_selection"])
        [save] = [node for node in graph.values() if node["class_type"] == "SaveImage"]
        self.assertRegex(save["inputs"]["filename_prefix"],
                         rf"^Comfy Image Atelier/Random/\d{{4}}-\d{{2}}-\d{{2}}/\d{{2}}-\d{{2}}-\d{{2}}/\d{{6}}-s{image['sample_seed']}$")
        self.assertNotEqual(self.manager.snapshot()["id"], image["batch_id"])
        self.assertEqual(await self.history.get_image(image["id"]), image)

    async def test_effective_snapshot_conflict_also_rejects_preservation(self):
        image = await self.create_legacy_image(positive="1girl, beta, series, standing", character={
            "id": "character:alpha||series", "builtin": True, "snapshot_version": 2,
            "prompt": "alpha, series", "trigger": ["alpha", "series"], "tags": ["1girl", "blue eyes"],
        })
        options = await self.options(image)
        self.assertFalse(options["sections"]["character"]["canPreserve"])
        self.assertIn("不一致", options["sections"]["character"]["preserveReason"])
        self.assertTrue(options["modes"]["replay"]["available"])
        endpoint = f"/api/history/{image['id']}/regenerate"
        response = await self.client.post(endpoint, json={
            "mode": "content_redraw", "count": 1, "sections": ["pose"],
        })
        self.assertEqual(response.status, 400)
        self.assertIn("同时重抽", (await response.json())["error"])
        response = await self.client.post(endpoint, json={
            "mode": "content_redraw", "count": 1, "sections": ["character", "pose"],
        })
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed")

    async def test_unrecoverable_character_exposes_actionable_reason(self):
        image = await self.create_legacy_image(character={
            "id": "character:deleted||unknown", "builtin": True,
            "prompt": "blue eyes", "tags": ["blue eyes"],
        })
        options = await self.options(image)
        self.assertFalse(options["sections"]["character"]["canPreserve"])
        reason = options["sections"]["character"]["preserveReason"]
        self.assertIn("同时重抽角色", reason)
        self.assertIn("同提示词变体", reason)

    async def test_changed_rule_keeps_verifiable_legacy_dimension(self):
        image = await self.create_legacy_image()
        await self.rules.create({"from": "alpha", "to": "beta", "scopes": ["positive"]})
        options = await self.options(image)
        self.assertTrue(options["sections"]["character"]["canPreserve"])
        response = await self.client.post(f"/api/history/{image['id']}/regenerate", json={
            "mode": "content_redraw", "count": 1, "sections": ["pose"],
        })
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        stored = (await self.history.list_images())["items"][0]
        self.assertEqual(stored["positive_prompt"], "1girl, alpha, series, sitting")
        self.assertTrue(options["modes"]["replay"]["available"])

    async def test_incompatible_record_keeps_each_readable_action_but_never_submits(self):
        """A historical snapshot may be newer, retired, or invalid for today's editor."""
        for index, (changes, modes, detail) in enumerate((
            ({"pipeline_version": 6, "workbench": "single"}, 2, "流程版本 6"),
            ({"model_profile": "krea2", "pipeline_version": 6}, 3, "流程版本 6"),
            ({"retired_sampler_option": True}, 4, "未知参数"),
            ({"female_count": 1, "male_count": 0, "random_character": True,
              "random_character_count": 2}, 4, "手填总人数"),
        )):
            with self.subTest(index=index):
                settings = {"workbench": "random", "model_profile": "anima", **changes}
                batch = f"unsupported-{index}"
                await self.history.create_batch(batch, 1, settings)
                row = await self.history.add_image(
                    batch_id=batch, sequence=1, prompt_id=batch, image={"filename": "clock.png"},
                    positive_prompt="clock\nblue", negative_prompt="", sample_seed=0, prompt_seed=0,
                    settings=settings,
                )
                old = await self.history.get_image(row["id"])
                options = await self.options(old)
                self.assertEqual(options["artwork_ref"], old["artwork_ref"])
                self.assertEqual(len(options["modes"]), modes)
                expected = {"replay", "prompt_variant"}
                if modes >= 3:
                    expected.add("settings_reroll")
                if modes == 4:
                    expected.add("content_redraw")
                self.assertEqual(set(options["modes"]), expected)
                for name, action in options["modes"].items():
                    self.assertFalse(action["available"])
                    self.assertEqual(action["resourceIssues"][0]["code"], "unsupported_history_settings")
                    self.assertIn(detail, action["reasons"][0])
                    self.assertIn("提示词", action["reasons"][0])
                    reply = await self.client.post(f"/api/history/{row['id']}/regenerate", json={
                        "mode": name, "artwork": old["artwork_ref"],
                    })
                    self.assertEqual(reply.status, 400)
                    self.assertIn(action["reasons"][0], (await reply.json())["error"])
                self.assertEqual(await self.history.get_image(row["id"]), old)
        self.assertEqual(self.comfy.submissions, [])
        self.assertIsNone(self.manager.snapshot())
        self.assertEqual((await (await self.client.get("/api/batches/current")).json())["queue"], [])

    async def test_checked_history_still_requires_the_index_role_to_match_file_bytes(self):
        old = await self.create_legacy_image()
        self.assertTrue((await self.options(old))["modes"]["replay"]["available"])
        name = old["settings"]["model_name"]
        index = self.comfy.indexed_model_hashes
        current = index.pop(name)
        for indexed, reason in ((None, "缺少有效"), ("0" * 64, "不符")):
            with self.subTest(indexed=indexed):
                if indexed is not None:
                    index[name] = indexed
                options = await self.options(old)
                for action in options["modes"].values():
                    self.assertFalse(action["available"])
                    self.assertIn("unverified_index", {item["type"] for item in action["resourceIssues"]})
                reply = await self.client.post(f"/api/history/{old['id']}/regenerate", json={"mode": "replay"})
                self.assertEqual(reply.status, 400, await reply.text())
                self.assertIn(reason, (await reply.json())["error"])
                self.assertEqual(self.comfy.submissions, [])
        index[name] = current
        self.assertTrue((await self.options(old))["modes"]["replay"]["available"])

    async def test_legacy_final_negative_retains_empty_and_whitespace_without_assembly(self):
        original = await self.create_legacy_image()
        for n, saved in enumerate(("", "  ", "  old,  ")):
            with self.subTest(saved=saved):
                item = await archived_image(self.client.server.app, prompt_id=f"sparse-{n}", image={"filename": "old.png"},
                                            positive_prompt="  A teapot,  ", negative_prompt=saved, sample_seed=0,
                                            prompt_seed=0, settings={**original["settings"], "negative_prompt": "author text"})
                reply = await self.client.post(f"/api/history/{item['id']}/regenerate", json={"mode": "replay"})
                self.assertEqual(reply.status, 201, await reply.text())
                self.assertEqual((await self.manager.wait())["status"], "completed")
                graph = self.comfy.submissions[-1]["prompt"]
                self.assertEqual(graph["1010:1004"]["inputs"]["text"], saved)
                self.assertEqual(graph["1010:995"]["inputs"]["text"], "  A teapot,  ")

    async def test_empty_recorded_anima_negative_survives_authored_setting_and_replay(self):
        original = await self.create_legacy_image()
        stored = await archived_image(self.client.server.app, prompt_id="exact", image={"filename": "exact.png"},
            positive_prompt=original["positive_prompt"], negative_prompt="", sample_seed=22, prompt_seed=33,
            settings={**original["settings"], "negative_prompt": "older authored input"},
            resolved_selection=original["resolved_selection"],
            prompt_assembly={"version": 1, "kind": "text", "encoder_inputs": [
                {"node": "1010:1004", "slot": "negative", "pipeline": "primary", "text": ""}]})
        response = await self.client.post(f"/api/history/{stored['id']}/regenerate", json={"mode": "replay"})
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.comfy.submissions[-1]["prompt"]["1010:1004"]["inputs"]["text"], "")

    async def test_legacy_effective_text_can_be_preserved_without_item_id(self):
        old = await self.create_legacy_image(character={"snapshot_version": 2, "title": "Alpha", "prompt": "alpha, series"})
        response = await self.client.post(f"/api/history/{old['id']}/regenerate", json={
            "mode": "content_redraw", "sections": ["pose"], "count": 1})
        self.assertEqual(response.status, 201, await response.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        graph = self.comfy.submissions[-1]["prompt"]
        self.assertEqual(graph["1010:995"]["inputs"]["text"], "1girl, alpha, series, sitting")

    async def test_new_snapshots_record_effective_prompt_rules_and_survive_rule_removal(self):
        async def captured_history(prompt_id, should_abort=None, missing_timeout=30.0):
            payload = self.comfy.submissions[-1]
            return {
                "outputs": {"12": {"images": [{"filename": "test.png", "type": "output"}]}},
                "prompt": [0, prompt_id, payload["prompt"], payload["extra_data"]],
            }
        self.comfy.wait_for_history = captured_history
        verified_peer(self.comfy)
        rule = await self.rules.create({"from": "alpha", "to": "beta", "scopes": ["positive"]})
        settings = copy.deepcopy(DEFAULT_SETTINGS)
        settings.update({"count": 1, "random_character": True, "random_pose": True,
                         "character_detail": "trigger", "quality_prompt": "", "manual_artist": ""})
        settings["pools"]["character"] = {"mode": "include", "ids": ["character:alpha||series"], "excluded_ids": []}
        settings["pools"]["pose"] = {"mode": "include", "ids": ["pose:stand", "pose:sit"], "excluded_ids": []}
        response = await self.client.post("/api/batches", json=settings)
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed")
        image = (await self.history.list_images())["items"][0]
        character = image["resolved_selection"]["character"][0]
        self.assertEqual(character["prompt"], "beta")
        self.assertEqual(character["trigger"], ["beta"])
        self.assertIn("beta", image["positive_prompt"])
        self.assertNotIn("alpha", image["positive_prompt"])
        await self.rules.delete(rule["id"])
        self.assertTrue((await self.options(image))["sections"]["character"]["canPreserve"])
        response = await self.client.post(f"/api/history/{image['id']}/regenerate", json={
            "mode": "content_redraw", "count": 1, "sections": ["pose"],
        })
        self.assertEqual(response.status, 201, await response.text())
        await self.manager.wait()
        self.assertEqual(self.manager.snapshot()["status"], "completed")
        metadata = self.comfy.submissions[-1]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
        self.assertEqual(metadata["resolved_selection"]["character"][0]["prompt"], "beta")
        self.assertIn("beta", metadata["resolved_prompt_full"])
        self.assertNotIn("alpha", metadata["resolved_prompt_full"])


if __name__ == "__main__":
    unittest.main()
