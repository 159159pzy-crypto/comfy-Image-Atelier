"""End-to-end protection applies to the chosen work even when no UI is used."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from unittest.mock import AsyncMock

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from anima_webui.comfy import ComfyError
from anima_webui.comfy_extension.atelier_resources.model_protocol import CHECK, ModelTarget
from anima_webui.server import ARTWORK_PREVIEWS_KEY, HISTORY_KEY, MANAGER_KEY, create_app
from anima_webui.workflow import DEFAULT_SETTINGS
from test_batch_admission import BatchFixture
from test_submission_proof import ProofComfy
from test_single_backend import png


MODEL = DEFAULT_SETTINGS["model_name"]
VAE = DEFAULT_SETTINGS["vae_name"]


class HistoryComfy(ProofComfy):
    protected = True

    def __init__(self):
        super().__init__()
        self.files = {MODEL: (self.fingerprint, self.sha256)}
        self.vae = (VAE, "v2:" + "9" * 64)
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.release.set()

    async def resource_inventory(self):
        return {**await super().resource_inventory(), "models": list(self.files), "vaes": [self.vae[0]]}

    async def resource_inspection(self, **kwargs):
        return {"version": 1, "supported": True, "items": [
            *({"kind": "models", "name": name, "roles": ["anima.model"], "source": "header",
               "status": "recognized", "fingerprint": value[0]} for name, value in self.files.items()),
            {"kind": "vaes", "name": self.vae[0], "roles": ["anima.vae"], "source": "header",
             "status": "recognized", "fingerprint": self.vae[1]},
        ]}

    async def resource_file_sha256(self, kind, name, fingerprint):
        assert kind == "models" and self.files[name][0] == fingerprint
        return self.files[name][1]

    async def prepare_model_load(self, unet_name, fingerprint, *, original=None):
        fp, sha = self.files[unet_name]
        if fp != fingerprint or original and original.attempt.target.sha256 != sha:
            raise ComfyError("当前文件与原主模型的内容摘要不同")
        return ModelTarget(unet_name, fp, sha)

    async def wait_for_history(self, prompt_id, **kwargs):
        self.entered.set()
        await self.release.wait()
        return await super().wait_for_history(prompt_id, **kwargs)


class HistoryFixture(BatchFixture):
    async def start(self):
        self.comfy = HistoryComfy()
        app = create_app(data_dir=self.data, comfy=self.comfy, anima_tools_dir=self.tools)
        self.manager = app[MANAGER_KEY]
        self.history = app[HISTORY_KEY]
        self.previews = app[ARTWORK_PREVIEWS_KEY]
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def original(self, single=False):
        args = {"workbench": "single", "single": {"positive_prompt": "blue teapot"}} if single else {}
        await self.submit("original", seeds={"sample_seed": 0, "prompt_seed": 0}, **args)
        self.assertEqual((await self.manager.wait())["status"], "completed")
        first, second = (await self.history.list_images())["items"]
        self.item, self.other = first, second
        self.assertEqual(first["model_load"]["status"], "verified")
        self.base = f"/api/history/{first['id']}"
        self.ref = first["artwork_ref"]

    async def options(self):
        response = await self.client.get(self.base + "/regeneration-options", params={"artwork": self.ref})
        info = await response.json()
        self.assertEqual(response.status, 200, str(info)[:450])
        self.assertEqual(info["artwork_ref"], self.ref)
        return info["modes"]

    async def action(self, mode="replay", **values):
        return await self.client.post(self.base + "/regenerate", json={
            "mode": mode, "artwork": self.ref, **values,
        })

    async def rejected(self, mode, code, **values):
        options = (await self.options())[mode]
        self.assertFalse(options["available"])
        self.assertIn(code, [issue["code"] for issue in options["resourceIssues"]], str(options)[:500])
        before = len(self.records()), len(self.comfy.submissions)
        response = await self.action(mode, **values)
        self.assertEqual(response.status, 400, (await response.text())[:450])
        message = (await response.json())["error"]
        self.assertTrue(any(reason in message for reason in options["reasons"]), message)
        self.assertEqual((len(self.records()), len(self.comfy.submissions)), before)


class HistoryProtectionTests(HistoryFixture):
    async def test_missing_or_wrong_work_reference_never_activates_a_neighboring_output(self):
        await self.original()
        legacy = await self.client.get(self.base + "/regeneration-options")
        self.assertEqual(legacy.status, 200)
        self.assertEqual((await legacy.json())["artwork_ref"], self.ref)
        neighbor = {"artwork": self.other["artwork_ref"]}
        for reply in (await self.client.get(self.base + "/regeneration-options", params=neighbor),
                      await self.client.post(self.base + "/regenerate", json={"mode": "replay"}),
                      await self.client.post(self.base + "/regenerate", json={"mode": "replay", **neighbor})):
            self.assertEqual(reply.status, 409, (await reply.text())[:350])
            self.assertEqual((await reply.json())["code"], "artwork_changed")
        self.assertEqual(len(self.records()), 1)

    async def test_known_change_missing_and_unprovable_are_distinct_and_not_confirmable(self):
        await self.original()
        files = self.comfy.files
        self.comfy.files = {}
        await self.rejected("replay", "original_model_missing")
        self.comfy.files = {MODEL: ("v2:" + "2" * 64, "d" * 64)}
        await self.rejected("replay", "original_model_changed")
        await self.rejected("prompt_variant", "original_model_changed", count=3)
        await self.rejected("settings_reroll", "original_model_changed", count=2)
        self.comfy.files = files
        self.comfy.protected = False
        await self.rejected("replay", "original_model_unverifiable")
        self.comfy.protected = True
        with self.history.connection as db:
            db.execute("DELETE FROM attempt_model_load")
        await self.rejected("prompt_variant", "original_model_unverifiable", count=1)

    async def test_automatic_lora_identity_follows_actual_character_even_after_replay(self):
        self.comfy.preview_items = [{
            "filename": "hero.safetensors", "display_name": "Hero", "base_model": "Anima",
            "file_path": str(self.root / "fixture" / "hero.safetensors"), "sha256": "a" * 64,
            "trigger_words": ["Hero1"], "trigger_metadata_available": True,
        }]
        self.comfy.lora_filenames = AsyncMock(return_value=["hero.safetensors"])
        files = [{"name": "hero.safetensors", "fingerprint": "v2:" + "7" * 64, "status": "recognized"}]
        inspect = self.comfy.resource_inspection

        async def details(**kwargs):
            return {**await inspect(**kwargs), "lora_files": deepcopy(files)}

        self.comfy.resource_inspection = details
        person = (await (await self.client.get("/api/pools/character")).json())["items"][0]
        lora = (await (await self.client.get("/api/lora-library?limit=10")).json())["items"][0]
        response = await self.client.put("/api/character-lora-bindings/" + person["id"], json={
            "loras": [{"id": lora["id"], "strength": 0.65}]})
        self.assertEqual(response.status, 200, await response.text())
        await self.submit("character", random_character=True, random_pose=True, female_count=0, male_count=0,
                          pools={"character": {"mode": "include", "ids": [person["id"]]}, "pose": {"mode": "all"}})
        self.assertEqual((await self.manager.wait())["status"], "completed")
        for mode in ("replay", "content_redraw", "settings_reroll"):
            item = (await self.history.list_images())["items"][0]
            self.ref = item["artwork_ref"]
            self.base = f"/api/history/{item['id']}"
            recorded = item["bound_resources"]["resource_resolution"]["resources"]
            self.assertEqual([r["fingerprint"] for r in recorded if r["kind"] == "loras"], [files[0]["fingerprint"]])
            self.assertEqual(item["lora_runtime"]["manual_loras"], [])
            self.assertEqual(item["settings"]["loras"][0]["strength"], 0.65)
            self.assertIn("Hero1", item["positive_prompt"])
            options = await self.options()
            self.assertTrue(all(r["available"] for r in options.values()), options)
            args = {} if mode == "replay" else {"count": 1}
            if mode == "content_redraw":
                args["sections"] = ["pose"]
            reply = await self.action(mode, **args)
            self.assertEqual(reply.status, 201, await reply.text())
            self.assertEqual((await self.manager.wait())["status"], "completed")
        files[0]["fingerprint"] = "v2:" + "6" * 64
        await self.rejected("replay", "historical_resource_changed")
        unchanged = await self.action("content_redraw", count=1, sections=["pose"])
        self.assertEqual(unchanged.status, 400, await unchanged.text())
        self.assertEqual(len(self.comfy.submissions), 4)

    async def test_a_corrupted_reference_explains_both_modes_and_blocks_dispatch(self):
        uploads = []

        async def upload(content, name):
            uploads.append((name, content))
            return "AnimaStudio/" + name

        self.comfy.upload_image = upload
        form = FormData()
        form.add_field("image", png(32, 32), filename="reference.png", content_type="image/png")
        response = await self.client.post("/api/input-images", data=form)
        self.assertEqual(response.status, 201, await response.text())
        asset = (await response.json())["id"]
        await self.submit("img", workbench="single", generation_mode="img2img", width=512, height=512,
                          single={"positive_prompt": "teapot", "input_image_id": asset})
        self.assertEqual((await self.manager.wait())["status"], "completed")
        item = (await self.history.list_images())["items"][0]
        self.base = f"/api/history/{item['id']}"
        self.ref = item["artwork_ref"]
        self.assertEqual((await self.action("prompt_variant", count=2)).status, 201)
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertEqual(len(self.comfy.submissions), 3)
        self.assertEqual(len(uploads), 2)  # Each batch prepares the source once.
        self.assertEqual(uploads[0], uploads[1])
        for payload in self.comfy.submissions:
            references = [node["inputs"]["image"] for node in payload["prompt"].values() if node["class_type"] == "LoadImage"]
            self.assertEqual(references, ["AnimaStudio/" + uploads[0][0]])
        path = self.manager.input_images.image_path(asset).resolve()
        self.assertTrue(path.is_relative_to(self.data.resolve()))
        backup = path.read_bytes()
        path.write_bytes(backup[::-1])
        for mode in ("replay", "prompt_variant"):
            with self.subTest(mode=mode):
                await self.rejected(mode, "input_image")
        path.write_bytes(backup)
        self.comfy.entered.clear()
        self.comfy.release.clear()
        await self.submit("reference-blocker")
        await asyncio.wait_for(self.comfy.entered.wait(), timeout=5)
        try:
            response = await self.action()
            self.assertEqual(response.status, 201, await response.text())
            queued = await response.json()
            path.write_bytes(backup[::-1])
        finally:
            self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.history.get_batch(queued["id"]))["status"], "error")
        self.assertEqual((len(uploads), len(self.comfy.submissions)), (2, 4))

    async def test_each_run_input_is_bound_to_its_output_and_a_damaged_row_stays_readable(self):
        await self.original(single=True)
        await self.previews.idle()
        item = self.item
        variants = {
            "settings_json": {**item["settings"], "workbench": "random", "steps": 9},
            "single_runtime_json": {**item["single_runtime"], "effective_positive": {"primary": "ship"}},
            "prompt_assembly_json": {"version": 1, "encoder_inputs": [{"slot": "negative", "text": "ship"}]},
            "execution_context_json": {"moss_sampling": {"spectrum": {"forecast_gain": 0.7}}},
            "resolved_selection_json": {"character": [{"id": "custom:other"}]},
            "lora_runtime_json": {"version": 1, "manual_loras": [], "manual_managed_triggers": []},
            "bound_resources_json": deepcopy(item["bound_resources"]),
            "resolved_prompt": "different text",
        }
        variants["bound_resources_json"]["resource_resolution"]["resources"] = []

        def overwrite(field, value):
            with self.history.connection as db:
                old, = db.execute(f"SELECT {field} FROM images WHERE id=?", (item["id"],)).fetchone()
                db.execute(f"UPDATE images SET {field}=? WHERE id=?", (value, item["id"]))
                return old

        for field, changed in variants.items():
            with self.subTest(field=field):
                value = json.dumps(changed) if field.endswith("_json") else changed
                previous = await self.history._call(overwrite, field, value)
                try:
                    self.assertNotEqual(value, previous)
                    read = await self.history.get_image(item["id"])
                    self.assertEqual(read["positive_prompt"], item["positive_prompt"])
                    self.assertNotEqual(read["model_load"]["status"], "verified")
                    await self.rejected("replay", "original_model_unverifiable")
                    other = await self.history.get_image(self.other["id"])
                    self.assertEqual(other["model_load"]["status"], "verified")
                finally:
                    await self.history._call(overwrite, field, previous)
        self.assertTrue((await self.options())["replay"]["available"])

    async def test_single_support_is_identical_at_options_and_submission(self):
        await self.original(single=True)
        options = await self.options()
        self.assertEqual(set(options), {"replay", "prompt_variant"})
        self.assertTrue(all(choice["available"] for choice in options.values()))
        for mode in ("content_redraw", "settings_reroll"):
            response = await self.action(mode)
            self.assertEqual(response.status, 400)
            self.assertIn("单图", (await response.json())["error"])
        self.assertEqual(len(self.records()), 1)

    async def test_replay_and_variant_use_new_checked_loads_and_never_rewrite_the_source(self):
        await self.original()
        await asyncio.wait_for(self.previews.idle(), timeout=15)
        old = deepcopy(await self.history.get_image(self.item["id"]))
        for mode, count in (("replay", 1), ("prompt_variant", 2)):
            self.assertTrue((await self.options())[mode]["available"])
            args = {} if mode == "replay" else {"count": count}
            response = await self.action(mode, request_id=mode, **args)
            self.assertEqual(response.status, 201, (await response.text())[:400])
            data = await response.json()
            self.assertEqual((await self.manager.wait())["status"], "completed")
            saved = [r for r in (await self.history.list_images())["items"] if r["batch_id"] == data["id"]]
            self.assertEqual(len(saved), count * 2)
            for row in saved:
                self.assertEqual(row["prompt_seed"], 0)
                self.assertEqual(row["sample_seed"] == 0, mode == "replay")
                for key in ("positive_prompt", "negative_prompt"):
                    self.assertEqual(row[key], old[key])
                self.assertEqual(row["model_load"]["status"], "verified")
                self.assertNotEqual(row["output"]["attempt_id"], old["output"]["attempt_id"])
        self.assertEqual(await self.history.get_image(old["id"]), old)
        self.assertEqual(len(self.comfy.submissions), 4)
        self.assertEqual(len({node["inputs"]["attempt_id"] for payload in self.comfy.submissions
                              for node in payload["prompt"].values() if node["class_type"] == CHECK}), 4)
        self.comfy.files.clear()
        retry = await self.action(request_id="replay")
        self.assertEqual(retry.status, 201)
        self.assertTrue((await retry.json())["recalled"])
        self.assertEqual(len(self.comfy.submissions), 4)

    async def test_only_one_verified_new_name_can_stand_for_the_missing_model(self):
        await self.original()
        new_name = "moved/renamed.safetensors"
        self.comfy.files = {new_name: ("v2:" + "3" * 64, self.comfy.sha256),
                            "other.safetensors": ("v2:" + "4" * 64, self.comfy.sha256)}
        await self.rejected("replay", "original_model_ambiguous")
        self.comfy.files["other.safetensors"] = ("v2:" + "4" * 64, "f" * 64)
        options = (await self.options())["replay"]
        self.assertTrue(options["available"], options)
        self.assertTrue(any(change["from"] == MODEL and change["to"] == new_name
                            for change in options["replacements"]))
        reply = await self.action()
        self.assertEqual(reply.status, 201, (await reply.text())[:450])
        self.assertEqual((await self.manager.wait())["status"], "completed")
        gate, = (n for n in self.comfy.submissions[-1]["prompt"].values() if n["class_type"] == CHECK)
        self.assertEqual(gate["inputs"]["unet_name"], new_name)
        self.assertEqual(gate["inputs"]["sha256"], self.comfy.sha256)

    async def test_auxiliary_replacement_is_not_a_frozen_replay_even_on_anima(self):
        await self.original()
        self.comfy.vae = (VAE, "v2:" + "5" * 64)
        await self.rejected("replay", "historical_resource_changed")
        await self.rejected("prompt_variant", "historical_resource_changed", count=1)

    async def test_source_evidence_lost_after_admission_must_not_grant_a_replay(self):
        await self.original()
        self.comfy.entered.clear()
        self.comfy.release.clear()
        await self.submit("before-damage")
        await asyncio.wait_for(self.comfy.entered.wait(), timeout=5)

        def drop_source_proof():
            with self.history.connection as db:
                db.execute("DELETE FROM attempt_model_load WHERE attempt_id=?", (self.item["output"]["attempt_id"],))

        try:
            response = await self.action(request_id="accepted")
            self.assertEqual(response.status, 201, await response.text())
            queued = await response.json()
            await self.history._call(drop_source_proof)
        finally:
            self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 2)
        row = await self.history.get_batch(queued["id"])
        self.assertEqual((row["status"], row["completed"]), ("error", 0))
        self.assertIn("原作品", row["error"])
        retry = await self.action(request_id="accepted")
        self.assertEqual(retry.status, 201)
        self.assertEqual((await retry.json())["id"], queued["id"])
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_queued_replay_rechecks_the_target_even_if_the_index_identity_did_not_change(self):
        await self.original()
        self.comfy.entered.clear()
        self.comfy.release.clear()
        await self.submit("before-swap")
        await asyncio.wait_for(self.comfy.entered.wait(), timeout=5)
        try:
            response = await self.action()
            self.assertEqual(response.status, 201, (await response.text())[:450])
            queued = await response.json()
            # Simulate a stale index. The protected target service sees a different object.
            self.comfy.files = {MODEL: (self.comfy.fingerprint, "e" * 64)}
        finally:
            self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 2)
        stopped = await self.history.get_batch(queued["id"])
        self.assertEqual(stopped["status"], "error")
        self.assertIn("主模型", stopped["error"])

    async def test_queued_replay_cannot_reuse_preflight_after_model_changed(self):
        await self.original()
        self.comfy.entered.clear()
        self.comfy.release.clear()
        await self.submit("blocker")
        await asyncio.wait_for(self.comfy.entered.wait(), timeout=5)
        response = await self.action()
        self.assertEqual(response.status, 201, (await response.text())[:450])
        queued = await response.json()
        self.comfy.files = {MODEL: ("v2:" + "6" * 64, "c" * 64)}
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 2)
        self.assertEqual((await self.history.get_batch(queued["id"]))["status"], "error")
