"""Personal membership is kept independently of the remote plugin."""
import copy
import json
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock

from test_catalog_identity import CatalogCase
from test_server import _write_fake_tools


class FavoriteImportTests(CatalogCase):
    async def preview(self, section="pose", status=200):
        return await self.request("POST", f"/api/favorites/{section}/legacy-import", status, json={"action": "preview"})

    async def apply(self, preview, section="pose", status=200):
        return await self.request("POST", f"/api/favorites/{section}/legacy-import", status,
                                  json={"action": "apply", "token": preview["token"]})

    async def test_explicit_one_way_import_reopen_and_cancellation(self):
        await self.start()
        remote = self.comfy.favorites_data["pose"]
        remote["groups"].append({"id": "personal", "name": "动作"})
        remote["items"].append({"id": "stand", "groupIds": ["personal"], "nickname": "直立"})
        initial = copy.deepcopy(remote)
        url = "/api/favorites/pose"
        self.assertEqual((await self.request("GET", url))["items"], [])
        preview = await self.preview()
        self.assertEqual(preview["add_count"], 1)
        self.assertEqual((await self.request("GET", url))["items"], [])
        await self.apply(preview)
        self.assertEqual((await self.preview())["add_count"], 0)
        self.assertEqual(initial, remote)
        saved = await self.request("GET", url)
        self.assertEqual(saved["items"][0]["nickname"], "直立")
        self.assertEqual(saved["items"][0]["groupIds"], [next(g["id"] for g in saved["groups"] if g["name"] == "动作")])
        await self.request("PUT", url + "/item", json={"id": "pose:stand", "favorite": False})
        self.assertEqual((await self.preview())["add_count"], 0)
        self.assertEqual((await self.request("GET", url))["items"], [])
        self.assertEqual(initial, remote)
        await self.stop()
        await self.start(_write_fake_tools(self.root / "replacement"))
        pools = await self.get_pool("pose")
        kept = [item for item in pools if item.get("retained")]
        self.assertEqual([(x["id"], x["prompt"]) for x in kept], [("pose:stand", "standing")])
        self.assertNotIn("pose:sit", {x["id"] for x in pools})
        await self.stop()
        await self.start()
        current = [x for x in await self.get_pool("pose") if x["id"] == "pose:stand"]
        self.assertEqual(len(current), 1)
        self.assertFalse(current[0]["retained"])

    async def test_stale_remote_local_or_environment_never_commit(self):
        await self.start()
        row = {"id": "stand", "groupIds": ["default"]}
        self.comfy.favorites_data["pose"]["items"] = [row]
        first = await self.preview()
        row["nickname"] = "新名字"
        await self.apply(first, status=409)
        changed = await self.preview()
        self.comfy.environment_id = "different"
        await self.apply(changed, status=409)
        latest = await self.preview()
        await self.request("POST", "/api/favorites/pose/groups", 201, json={"name": "保留"})
        await self.apply(latest, status=409)
        self.assertEqual((await self.request("GET", "/api/favorites/pose"))["items"], [])

    async def test_name_only_or_ambiguous_match_never_becomes_membership(self):
        await self.start()
        self.comfy.favorites_data["character"]["items"] = [{"name": "alpha", "groupIds": ["default"]}]
        preview = await self.preview("character")
        self.assertEqual(preview["add_count"], 0)
        self.assertEqual(preview["unresolved"][0]["key"], "alpha")
        await self.apply(preview, "character")
        self.assertEqual((await self.request("GET", "/api/favorites/character"))["items"], [])

    async def test_only_adapted_plugin_entry_follows_switch_and_original_source_updates(self):
        await self.start()
        old = (await self.get_pool("clothing"))[0]
        await self.request("PUT", "/api/catalog/natural-text", json={
            "id": old["id"], "entry_revision": old["entry_revision"], "natural_text": "A coat."})
        await self.stop()
        rows = [{"id": "coat", "name": "Coat", "tags": "blue coat"}]
        (self.tools / "js/clothing_data.js").write_text("const data = " + json.dumps(rows) + ";")
        await self.start()
        self.assertEqual((await self.get_pool("clothing"))[0]["prompt"], "blue coat")
        await self.stop()
        await self.start(_write_fake_tools(self.root / "other"))
        entries = await self.get_pool("clothing")
        self.assertEqual(len(entries), 2)
        kept = next(x for x in entries if x["retained"])
        self.assertEqual((kept["prompt"], kept["natural_text"]), ("blue coat", "A coat."))
        self.assertFalse(next(x for x in entries if not x["retained"])["natural_text"])

    async def test_failure_or_change_mid_read_prevents_import(self):
        await self.start()
        remote = self.comfy.favorites_data["pose"]
        remote["items"] = [{"id": "sit", "groupIds": ["default"]}]
        preview = await self.preview()
        with closing(sqlite3.connect(self.data / "creative.sqlite3")) as db:
            db.execute("""CREATE TRIGGER fail BEFORE INSERT ON pool_documents WHEN NEW.name='favorite_imports'
                       BEGIN SELECT RAISE(ABORT, 'disk full'); END""")
            await self.apply(preview, status=503)
            self.assertEqual(db.execute("SELECT count(*) FROM personal_entries").fetchone()[0], 0)
            self.assertEqual((await self.request("GET", "/api/favorites/pose"))["items"], [])
            db.execute("DROP TRIGGER fail")
        async def change():
            self.comfy.environment_id = "other"
            return {"pose": remote}
        self.comfy.favorites = change
        self.comfy.save_favorites = AsyncMock()
        await self.apply(preview, status=503)
        self.comfy.save_favorites.assert_not_awaited()
        self.assertEqual((await self.request("GET", "/api/favorites/pose"))["items"], [])
