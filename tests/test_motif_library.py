"""Real loopback HTTP, temporary paired application storage and original user bytes."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.krea_motifs import DEFAULTS_DIR, _read_defaults
from anima_webui.server import CREATIVE_KEY, KREA_MOTIFS_KEY, create_app
from test_server import APP_DIR, FakeComfy
from tests.test_history_migrations import _create_legacy_history

ROOT = "/api/krea-motifs"


class MotifLibraryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        self.path = self.root / "krea_motifs.json"
        self.enterContext(patch("anima_webui.krea_motifs._read_defaults", return_value={}))
        self.client = None

    async def open(self):
        if self.client:
            await self.client.close()
        app = create_app(app_dir=APP_DIR, data_dir=self.root, comfy=FakeComfy())
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.store = app[KREA_MOTIFS_KEY]
        self.creative = app[CREATIVE_KEY]

    async def call(self, method, path="", body=None, status=200):
        response = await self.client.request(method, ROOT + path, json=body)
        data = await response.json()
        self.assertEqual(response.status, status, data)
        return data

    async def stored(self):
        return await self.creative.read(lambda db: tuple(db.execute(
            "SELECT version,content,sha256 FROM pool_documents WHERE name='krea_motifs'").fetchone()))

    async def test_database_ingestion_never_modifies_or_reimports_the_old_json(self):
        _create_legacy_history(self.root / "history.sqlite3")
        original = {"version": 1, "groups": [{"id": "lake", "name": "Lake"}], "items": [
            {"id": "legacy", "text": "  winters\n  at the lake  ", "title": "Lake",
             "favorite": True, "weight": 17, "group_ids": ["lake"]}]}
        self.path.write_bytes(json.dumps(original, indent=2).encode())
        before = self.path.read_bytes()
        await self.open()
        item = (await self.call("GET"))["items"][0]
        self.assertEqual(item["text"], original["items"][0]["text"])
        self.assertEqual((item["weight"], item["group_ids"], item["favorite"]), (17, ["lake"], True))
        self.assertEqual(self.path.read_bytes(), before)
        first = await self.stored()
        changed = await self.call("PATCH", "/items/legacy", {"title": "Lake 2", "entry_revision": item["entry_revision"]})
        self.assertNotEqual(changed["entry_revision"], item["entry_revision"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertGreater((await self.stored())[0], first[0])
        current = await self.stored()
        self.path.write_bytes(b'{"version":999}')
        await self.open()
        self.assertEqual(await self.stored(), current)
        self.assertEqual((await self.call("GET"))["items"], [changed])
        self.assertEqual(self.path.read_bytes(), b'{"version":999}')
        self.assertEqual(self.store.get("legacy"), changed)
        self.assertEqual(self.store.cover_targets(), [{"id": "legacy", "title": "Lake 2",
                                                       "entry_revision": changed["entry_revision"]}])
        self.store.cover_lookup = lambda item_id: "/api/local/" + item_id
        self.assertEqual(self.store.get("legacy")["cover_url"], "/api/local/legacy")
        self.assertEqual(self.store.get("legacy")["entry_revision"], changed["entry_revision"])

    async def test_invalid_legacy_file_remains_in_place_and_cannot_be_seeded_as_empty(self):
        _create_legacy_history(self.root / "history.sqlite3")
        self.path.write_bytes(b'{broken')
        await self.open()
        self.assertTrue(self.store.read_only_reason)
        await self.call("POST", "/items", {"title": "No", "text": "No."}, 503)
        self.assertEqual(self.path.read_bytes(), b'{broken')
        self.path.write_text(json.dumps({"version": 1, "groups": [], "items": [
            {"id": "recovered", "text": "saved", "title": "original"}]}), encoding="utf8")
        await self.open()
        self.assertEqual((await self.call("GET"))["items"][0]["id"], "recovered")

    async def test_folders_have_separate_membership_and_do_not_take_over_original_groups(self):
        await self.open()
        group = await self.call("POST", "/groups", {"name": "Light"}, 201)
        folders = [await self.call("POST", "/folders", {"name": name}, 201) for name in ("Light", "Air")]
        item = await self.call("POST", "/items", {"title": "Wind", "text": "Blue wind.", "weight": 8,
                                                  "group_ids": [group["id"]]}, 201)
        url = "/items/" + item["id"]
        for index in (0, 1, 0):
            favorite = await self.call("POST", "/favorite-text", {"title": "different", "text": " blue WIND. ",
                                                                   "folder_ids": [folders[index]["id"]]})
        self.assertEqual(favorite["id"], item["id"])
        self.assertEqual(favorite["folder_ids"], [f["id"] for f in folders])
        self.assertEqual([favorite[k] for k in ("title", "text", "weight", "group_ids")],
                         ["Wind", "Blue wind.", 8, [group["id"]]])
        await self.open()
        self.assertEqual((await self.call("GET"))["folders"], folders)
        await self.call("PATCH", url, {"folder_ids": [group["id"]]}, 400)
        partial = await self.call("PATCH", url, {"folder_ids": [folders[0]["id"]]})
        self.assertEqual(partial["folder_ids"], [folders[0]["id"]])
        await self.call("DELETE", "/folders/" + folders[0]["id"])
        self.assertTrue(self.store.get(item["id"])["favorite"])
        self.assertEqual(self.store.get(item["id"])["folder_ids"], [])
        await self.call("PATCH", url, {"folder_ids": [folders[1]["id"]]})
        unstarred = await self.call("PATCH", url, {"favorite": False})
        self.assertEqual(unstarred["folder_ids"], [])
        self.assertEqual(unstarred["group_ids"], [group["id"]])
        self.assertFalse(unstarred["favorite"])
        await self.call("PATCH", url, {"title": "stale", "entry_revision": partial["entry_revision"]}, 409)
        await self.open()
        self.assertEqual((await self.call("GET"))["items"], [unstarred])

    async def test_selective_update_uses_exact_ids_keeps_personal_fields_and_skips_unselected_rows(self):
        await self.open()
        group = await self.call("POST", "/groups", {"name": "Group"}, 201)
        folder = await self.call("POST", "/folders", {"name": "Mine"}, 201)
        first = await self.call("POST", "/items", {"title": "Twilight", "text": "  First  ",
                                                   "composition_text": "  {{cast}} beside a lake.\n",
                                                   "weight": 8, "group_ids": [group["id"]],
                                                   "favorite": True, "folder_ids": [folder["id"]]}, 201)
        second = await self.call("POST", "/items", {"title": "Twilight", "text": "Second",
                                                    "author": "Original"}, 201)
        third = await self.call("POST", "/items", {"title": "Twilight", "text": "Third"}, 201)
        payload = {"format": "json", "mode": "update", "content": json.dumps([
            {"id": first["id"], "text": "  New\nFirst  ", "weight": 1, "groups": ["Ignored"], "favorite": False},
            {"text": "Second", "title": "Other", "author": ""},
        ])}
        before = await self.stored()
        preview = await self.call("POST", "/import/preview", payload)
        self.assertTrue(preview["valid"], preview)
        self.assertEqual([c["id"] for c in preview["changes"]], [first["id"], second["id"]])
        self.assertEqual(preview["changes"][0]["fields"], [
            {"key": "text", "before": "  First  ", "after": "  New\nFirst  ", "action": "change"}])
        self.assertIn({"key": "author", "before": "Original", "after": "", "action": "clear"},
                      preview["changes"][1]["fields"])
        confirmed = {**payload, "preview_id": preview["preview_id"]}
        await self.call("POST", "/import", payload, 400)
        self.assertEqual((await self.call("POST", "/import", confirmed))["items"], [first, second, third])
        for ids in (None, [first["id"], first["id"]], [third["id"]], [first["id"], 123]):
            await self.call("POST", "/import", {**confirmed, "selected_ids": ids}, 400)
        self.assertEqual(await self.stored(), before)
        changed = await self.call("POST", "/import", {**confirmed, "selected_ids": [first["id"]]})
        self.assertEqual(changed["updated_ids"], [first["id"]])
        updated = changed["items"][0]
        self.assertNotEqual(first["entry_revision"], updated["entry_revision"])
        self.assertEqual(updated, {**first, "text": "  New\nFirst  ", "entry_revision": updated["entry_revision"]})
        self.assertEqual(changed["items"], [updated, second, third])
        self.assertEqual(changed["folders"], [folder])
        self.assertEqual(changed["groups"], [group])
        await self.open()
        self.assertEqual((await self.call("GET"))["items"], [updated, second, third])

    async def test_stale_file_target_and_delete_recreate_aba_never_authorize_an_old_preview(self):
        await self.open()
        fields = {"title": "Blue", "text": "Sea"}
        item = await self.call("POST", "/items", fields, 201)
        url = "/items/" + item["id"]
        payload = {"format": "json", "mode": "update", "content": json.dumps([
            {**fields, "title": "Clouds"}, {"title": "Added", "text": "New"}])}
        preview = await self.call("POST", "/import/preview", payload)
        commit = {**payload, "preview_id": preview["preview_id"], "selected_ids": [item["id"]]}

        async def unchanged(body):
            before = await self.stored()
            await self.call("POST", "/import", body, 409)
            self.assertEqual(await self.stored(), before)

        await unchanged({**commit, "content": payload["content"] + " "})
        await self.call("PATCH", url, {"title": "Changed"})
        await self.call("PATCH", url, fields)
        await unchanged(commit)
        preview = await self.call("POST", "/import/preview", payload)
        await self.call("DELETE", url)
        replacement = await self.call("POST", "/items", fields, 201)
        self.assertNotEqual(item["id"], replacement["id"])
        await unchanged({**commit, "preview_id": preview["preview_id"]})
        await self.open()
        self.assertEqual((await self.call("GET"))["items"], [replacement])
        self.assertIn(item["id"], json.loads((await self.stored())[1])["library"]["deleted"])
        stale = {**payload, "content": json.dumps([{"id": item["id"], **fields}])}
        self.assertFalse((await self.call("POST", "/import/preview", stale))["valid"])

    async def test_batch_update_rejects_invalid_rows_and_collisions_then_adopts_only_selected_fields(self):
        await self.open()
        first, second = [await self.call("POST", "/items", {"title": "Sea", "text": text}, 201)
                         for text in ("A", "B")]
        payload = {"format": "json", "mode": "update"}
        rows = [{"id": first["id"], "text": "Changed"}, {"id": second["id"], "title": "B"},
                {"title": "Sea", "text": "C"}]
        before = await self.stored()
        for bad in ({"title": "Error", "text": "{{unknown}}"}, {"id": first["id"], "text": "Other"},
                    {"id": "missing", "text": "B"}, {"id": [], "title": "error"}):
            batch = {**payload, "content": json.dumps([*rows, bad])}
            self.assertFalse((await self.call("POST", "/import/preview", batch))["valid"])
            await self.call("POST", "/import", batch, 400)
        for collision in ("B", "C"):
            batch = {**payload, "content": json.dumps([{**rows[0], "text": collision}, *rows[1:]])}
            self.assertFalse((await self.call("POST", "/import/preview", batch))["valid"])
        self.assertEqual(await self.stored(), before)
        batch = {**payload, "content": json.dumps(rows)}
        preview = await self.call("POST", "/import/preview", batch)
        ids = [first["id"], second["id"]]
        result = await self.call("POST", "/import", {**batch, "preview_id": preview["preview_id"], "selected_ids": ids})
        self.assertEqual(result["updated_ids"], ids)
        self.assertEqual([i["text"] for i in result["items"]], ["Changed", "B", "C"])
        self.assertEqual([i["title"] for i in result["items"]], ["Sea", "B", "Sea"])
        self.assertEqual(result["imported_ids"], [result["items"][2]["id"]])
        self.assertNotIn(result["items"][2]["id"], ids)

    async def test_csv_omitted_columns_preserved_and_append_preview_binds_group_identity(self):
        await self.open()
        item = await self.call("POST", "/items", {"title": "Sea", "text": "A", "author": "Author",
                                                  "composition_text": "{{cast}} by sea."}, 201)
        payload = {"format": "csv", "mode": "update",
                   "content": f"id,title,author,composition_text\n{item['id']},Wave\n"}
        preview = await self.call("POST", "/import/preview", payload)
        self.assertTrue(preview["valid"], preview)
        result = await self.call("POST", "/import", {**payload, "preview_id": preview["preview_id"],
                                                    "selected_ids": [item["id"]]})
        changed = result["items"][0]
        self.assertEqual(changed, {**item, "title": "Wave", "entry_revision": changed["entry_revision"]})
        group = await self.call("POST", "/groups", {"name": "Sea"}, 201)
        append = {"format": "csv", "mode": "append", "content": "title,text,groups\nWave,B,Sea\n"}
        preview = await self.call("POST", "/import/preview", append)
        await self.call("DELETE", "/groups/" + group["id"])
        await self.call("POST", "/groups", {"name": "Sea"}, 201)
        before = await self.stored()
        await self.call("POST", "/import", {**append, "preview_id": preview["preview_id"]}, 409)
        self.assertEqual(await self.stored(), before)

    async def test_failed_sqlite_transaction_rolls_back_additions_updates_and_folder_assignments(self):
        await self.open()
        item = await self.call("POST", "/items", {"title": "Sea", "text": "Old"}, 201)
        payload = {"format": "json", "mode": "update", "content": json.dumps([
            {"id": item["id"], "text": "Changed"}, {"title": "Shore", "text": "New", "groups": ["Water"]}])}
        preview = await self.call("POST", "/import/preview", payload)
        confirmed = {**payload, "preview_id": preview["preview_id"], "selected_ids": [item["id"]]}
        before = await self.stored()
        await self.creative.write(lambda db: db.execute("""
            CREATE TRIGGER stop_motif_update AFTER UPDATE ON pool_documents
            WHEN NEW.name='krea_motifs' BEGIN SELECT RAISE(ABORT,'simulated write failure'); END
        """))
        await self.call("POST", "/import", confirmed, 503)
        await self.call("POST", "/folders", {"name": "Temp"}, 503)
        self.assertEqual(await self.stored(), before)
        self.assertEqual(self.store.list(), {"count": 1, "items": [item], "groups": [], "folders": []})
        await self.creative.write(lambda db: db.execute("DROP TRIGGER stop_motif_update"))
        result = await self.call("POST", "/import", confirmed)
        self.assertEqual([r["text"] for r in result["items"]], ["Changed", "New"])
        await self.open()
        self.assertEqual(self.store.list()["items"], result["items"])

    async def test_old_personalized_retired_entries_survive_ingestion_and_deleted_defaults_stay_deleted(self):
        _create_legacy_history(self.root / "history.sqlite3")
        retired = "cisnow_chalk_ceramic_archive"
        defaults = _read_defaults(DEFAULTS_DIR)
        previously_applied = [retired, *defaults]
        previous = {"id": retired, "title": "Personal", "text": "  My version  ", "favorite": True, "weight": 9}
        self.path.write_text(json.dumps({"version": 2, "items": [previous], "groups": [],
                                         "applied_defaults": previously_applied}), encoding="utf8")
        original = self.path.read_bytes()
        with patch("anima_webui.krea_motifs._read_defaults", return_value=defaults):
            first = None
            for _ in range(2):
                await self.open()
                result = await self.call("GET")
                self.assertEqual(len(result["items"]), 1)
                self.assertEqual({k: result["items"][0][k] for k in previous}, previous)
                self.assertEqual(self.path.read_bytes(), original)
                current = await self.stored()
                self.assertEqual(json.loads(current[1])["library"]["applied_defaults"], previously_applied)
                if first:
                    self.assertEqual(first, current)
                first = current
