"""Import review protects targets, authorship, personal metadata and independent triggers."""
import csv
import io
import json
import copy
from unittest.mock import AsyncMock

from history_peer import verified_peer
from anima_webui.server import CATALOG_KEY, HISTORY_KEY, MANAGER_KEY
from generation_client import ConfirmingClient
from test_catalog_identity import CatalogCase
from test_moss_workbench_integration import moss_inventory


class ImportUpdateTests(CatalogCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start()
        self.endpoint = "/api/custom-prompts/import"

    @staticmethod
    def outfit(**change):
        return {"section": "clothing", "title": "海蓝外套", "prompt": "blue jacket", **change}

    async def preview(self, *rows, csv_format=False):
        if csv_format:
            stream = io.StringIO(newline="")
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
            content = stream.getvalue()
        else:
            content = json.dumps({"items": list(rows)})
        return await self.request("POST", self.endpoint + "/preview", json={
            "format": "csv" if csv_format else "json", "content": content, "section": "clothing", "bundleName": "常用"})

    async def commit(self, preview, status=200):
        return await self.request("POST", self.endpoint, status, json={
            "section": "clothing", "bundleName": "常用", "rows": preview["rows"]})

    async def values(self):
        return (await self.request("GET", "/api/custom-prompts?section=clothing"))["items"]

    async def test_clothing_trigger_is_independent_of_tags_and_survives_both_formats_and_restart(self):
        for csv_format in (True, False):
            text = 'Blue, "sailor"\nwith pockets.'
            trigger = "Sailor_Style-v2"
            source = self.outfit(title=f"Outfit {csv_format}", trigger=trigger if csv_format else [trigger],
                                 natural_text=text)
            preview = await self.preview(source, csv_format=csv_format)
            self.assertEqual(preview["rows"][0]["item"]["trigger"], [trigger])
            self.assertEqual((await self.commit(preview))["imported"], 1)
            await self.stop()
            await self.start()
            item = (await self.values())[-1]
            self.assertEqual((item["trigger"], item["natural_text"]), ([trigger], text))
            visible = next(x for x in await self.get_pool("clothing", "moss_image") if x["id"] == item["id"])
            self.assertEqual(visible["trigger"], [trigger])
            self.assertEqual(visible["prompt"], "blue jacket")

    async def test_community_export_round_trips_csv_and_json_without_private_ids(self):
        source = self.outfit(prompt="=an authored prompt, not a cell", natural_text='Jacket, "blue".\nCoat.',
                             trigger=["Blue|Coat", "Tailored"], groups=["Outerwear"])
        await self.commit(await self.preview(source))
        for fmt in ("json", "csv"):
            response = await self.client.get("/api/custom-prompts/export/clothing/" + fmt)
            self.assertEqual(response.status, 200)
            self.assertIn("attachment", response.headers["Content-Disposition"])
            text = (await response.read()).decode("utf-8-sig")
            self.assertNotIn("custom:", text)
            self.assertNotIn("_entry_epoch", text)
            if fmt == "csv":
                exported = next(csv.DictReader(io.StringIO(text, newline="")))
                self.assertFalse(exported["prompt"].startswith("="))
            result = await self.request("POST", self.endpoint + "/preview", json={
                "section": "clothing", "bundleName": "新文件", "format": fmt, "content": text})
            row = result["rows"][0]
            self.assertEqual(row["action"], "skip")
            self.assertEqual(row["changes"], {})
            for key in ("prompt", "trigger", "natural_text"):
                self.assertEqual(row["item"][key], source[key])
            self.assertEqual(row["groups"], source["groups"])

    async def test_manual_classification_can_add_analysis_results_but_not_change_the_text(self):
        raw = {"section": "character", "title": "Role", "prompt": "RiverLook, blue eyes"}
        result = await self.request("POST", self.endpoint + "/preview", json={
            "format": "json", "section": "character", "bundleName": "角色", "content": json.dumps(raw)})
        row = result["rows"][0]
        parts = row["item"]["character_parts"]
        parts[0].update(role="trigger", source="manual")
        parts[1].update(role="feature", source="manual")
        analysis = await self.request("POST", "/api/custom-prompts/character-analysis",
                                      json={**raw, "character_parts": parts})
        self.assertIn("previews", analysis)
        row["item"].update(analysis)
        row["action"] = "create"
        body = {"section": "character", "bundleName": "角色", "rows": [row]}
        bad = copy.deepcopy(body)
        bad["rows"][0]["item"]["prompt"] = "other"
        await self.request("POST", self.endpoint, 409, json=bad)
        self.assertEqual((await self.request("POST", self.endpoint, json=body))["imported"], 1)

    async def test_previews_preserve_memberships_and_omitted_fields_but_apply_explicit_clear(self):
        first = self.outfit(natural_text="Blue coat.", trigger=["coat_token"], traits=["pocket"],
                            groups=["旧组"], subtitle="保留", categories=["coat"])
        await self.commit(await self.preview(first, self.outfit(title="另一件", prompt="other")))
        original, other = await self.values()
        await self.request("PUT", "/api/favorites/clothing/item", json={
            "id": original["id"], "groupIds": ["default"], "nickname": "常穿"})
        review = await self.preview(self.outfit(prompt="new coat", subtitle="", groups=["新组"]),
                                    self.outfit(title="另一件", prompt="alternate"))
        a, b = review["rows"]
        self.assertEqual((a["action"], b["action"]), ("skip", "skip"))
        self.assertEqual(a["existingId"], original["id"])
        self.assertEqual(a["existingRevision"], original["entry_revision"])
        self.assertTrue(a["adaptationWarning"])
        self.assertEqual(a["clears"], ["subtitle"])
        self.assertEqual(a["changes"]["prompt"], {"before": "blue jacket", "after": "new coat"})
        a["action"] = "overwrite"
        self.assertEqual((await self.commit(review))["updated"], 1)
        saved, unchanged = await self.values()
        self.assertEqual(unchanged, other)
        for key in ("id", "natural_text", "categories", "traits", "trigger"):
            self.assertEqual(saved[key], original[key])
        self.assertEqual(saved["subtitle"], "")
        self.assertGreater(set(saved["groupIds"]), set(original["groupIds"]))
        self.assertEqual((await self.request("GET", "/api/favorites/clothing"))["items"][0]["nickname"], "常穿")
        clear = await self.preview(self.outfit(prompt="new coat", trigger="", natural_text=""), csv_format=True)
        self.assertCountEqual(clear["rows"][0]["clears"], ["trigger", "natural_text"])
        clear["rows"][0]["action"] = "overwrite"
        await self.commit(clear)
        current = (await self.values())[0]
        self.assertFalse(current.get("trigger"))
        self.assertFalse(current.get("natural_text"))
        self.assertEqual(current["groupIds"], saved["groupIds"])

    async def test_target_replacement_changed_content_or_review_tampering_is_rejected(self):
        source = self.outfit()
        old = await self.request("POST", "/api/custom-prompts", 201, json=source)
        initial = await self.preview(self.outfit(prompt="must not be used"))
        initial["rows"][0]["action"] = "overwrite"
        for key, value in (("existingId", "custom:other"), ("item", self.outfit(prompt="unreviewed")),
                           ("groups", ["wrong"]), ("existingRevision", "")):
            changed = copy.deepcopy(initial)
            changed["rows"][0][key] = value
            await self.commit(changed, 409)
        url = "/api/custom-prompts/" + old["id"]
        edit = await self.request("PUT", url, json={"entry_revision": old["entry_revision"], "subtitle": "B"})
        await self.commit(initial, 409)
        await self.request("DELETE", url, headers={"If-Match": edit["entry_revision"]})
        new = await self.request("POST", "/api/custom-prompts", 201, json=source)
        await self.commit(initial, 409)
        self.assertEqual((await self.values())[0]["id"], new["id"])
        self.assertEqual((await self.values())[0]["prompt"], "blue jacket")

    async def test_invalid_or_ambiguous_rows_cannot_be_silently_skipped_in_a_mixed_file(self):
        source = self.outfit()
        for prompt in ("one", "two"):
            await self.request("POST", "/api/custom-prompts", 201, json=self.outfit(prompt=prompt))
        before = await self.values()
        fresh = self.outfit(title="Should not appear")
        for invalid in (source, {"section": "clothing", "title": "No prompt"}, self.outfit(title="bad", trigger=[1])):
            review = await self.preview(fresh, invalid)
            self.assertEqual(review["rows"][1]["status"], "error")
            await self.commit(review, 400)
            self.assertEqual(await self.values(), before)
        review = await self.preview(fresh, self.outfit(title="Next"))
        review["rows"].pop()
        await self.commit(review, 409)
        self.assertEqual(await self.values(), before)

    async def test_imported_words_reach_both_encoders_after_reopen_and_survive_frozen_replay(self):
        ids = []
        for csv_format, trigger in [(True, "Coat_CSV"), (False, "Coat_JSON")]:
            row = self.outfit(title=trigger, trigger=trigger if csv_format else [trigger],
                              natural_text="a warm navy jacket and black boots")
            preview = await self.preview(row, csv_format=csv_format)
            self.assertEqual(preview["rows"][0]["item"]["trigger"], [trigger])
            await self.commit(preview)
            ids.append(((await self.values())[-1]["id"], trigger))
        await self.stop()
        await self.start(client_type=ConfirmingClient)
        verified_peer(self.comfy)

        async def run(path, body):
            await self.request("POST", path, 201, json=body)
            state = await self.app[MANAGER_KEY].wait()
            self.assertEqual(state["status"], "completed", state)
            return (await self.app[HISTORY_KEY].list_images())["items"][0]

        inventory = await self.comfy.resource_inventory()
        inventory["models"].append("krea2_turbo_int8_convrot.safetensors")
        inventory["samplers"].append("er_sde")
        for profile in ("krea2", "moss_image"):
            if profile == "moss_image":
                inventory.update(moss_inventory())
            self.comfy.resource_inventory = AsyncMock(return_value=inventory)
            encoder = "moss:primary:positive" if profile == "moss_image" else "1010:995"
            for key, word in ids:
                with self.subTest(profile=profile, trigger=word):
                    settings = {"model_profile": profile, "count": 1, "prompt_source": "krea_cards",
                                "extra_prompt": "Handwritten note.", "krea_cast": {
                                    "version": 2, "wardrobe_mode": "partial", "character_mode": "fixed",
                                    "character_fixed": "Ari, red coat, long trousers", "clothing_mode": "pool",
                                    "clothing_pool": {"mode": "include", "ids": [key]}, "motif_mode": "fixed",
                                    "motif_composition_fixed": "{{character}} {{outfit:upper}}"}}
                    first = await run("/api/batches", settings)
                    for record in (first, await run(f"/api/history/{first['id']}/regenerate", {"mode": "replay"})):
                        self.assertEqual(first["positive_prompt"], record["positive_prompt"])
                        self.assertEqual(first["resolved_selection"], record["resolved_selection"])
                    for submission in self.comfy.submissions[-2:]:
                        graph = submission["prompt"]
                        text = graph[encoder]["inputs"]["text"]
                        self.assertEqual(text.count(word), 1)
                        self.assertIn("a warm navy jacket", text)
                        self.assertNotIn("black boots", text)
                        self.assertNotIn("long trousers", text)
                        self.assertTrue(text.endswith("Handwritten note."))
                        self.assertEqual(first["positive_prompt"], text)
                        metadata = submission["extra_data"]["extra_pnginfo"]["anima_random_webui"]
                        rows = metadata["prompt_assembly"]["trigger_sources"]
                        self.assertEqual(rows, first["prompt_assembly"]["trigger_sources"])
                        source = next(row for row in rows if row["source"] == "clothing")
                        self.assertEqual(text[source["start"]:source["end"]], word)
                        self.assertEqual(source["entry_id"], key)

    async def test_native_clothing_trigger_survives_plugin_projection_and_catalog_reopen(self):
        await self.stop()
        file = self.tools / "js" / "clothing_data.js"
        file.write_text('const data = [{"id":"outer","name":"Outer","trigger":["Plugin_Coat"],'
                        '"tags":"navy jacket"}];', encoding="utf-8")
        for _ in range(2):
            await self.start()
            entry = (await self.get_pool("clothing"))[0]
            self.assertEqual(entry["trigger"], ["Plugin_Coat"])
            self.assertEqual(entry["tags"], ["navy jacket"])
            self.assertEqual(entry["prompt"], "navy jacket")
            await self.stop()

    async def test_malformed_native_trigger_does_not_hide_the_plugin_garment_or_invent_a_word(self):
        await self.stop()
        file = self.tools / "js" / "clothing_data.js"
        file.write_text('const data = [{"id":"outer","name":"Outer","trigger":[42],'
                        '"tags":"navy jacket"}];', encoding="utf-8")
        await self.start()
        entry = (await self.get_pool("clothing"))[0]
        self.assertFalse(entry.get("trigger"))
        self.assertEqual(entry["prompt"], "navy jacket")
        self.assertTrue(any("触发词未载入" in warning for warning in self.app[CATALOG_KEY].load_warnings))
