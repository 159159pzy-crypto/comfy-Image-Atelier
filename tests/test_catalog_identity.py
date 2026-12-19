"""Catalog contracts exercised through the same public paths as both workbenches."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.history import HistoryStore
from anima_webui.server import CATALOG_KEY, create_app
from test_server import FakeComfy, _write_fake_tools


class CatalogCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.tools = _write_fake_tools(self.root)
        self.client = None
        self.addAsyncCleanup(self.stop)

    async def start(self, tools=None, *, client_type=TestClient):
        self.comfy = FakeComfy()
        self.app = create_app(data_dir=self.data, comfy=self.comfy, anima_tools_dir=tools or self.tools)
        self.client = client_type(TestServer(self.app))
        await self.client.start_server()

    async def stop(self):
        if self.client:
            await self.client.close()
            self.client = None

    async def request(self, method, url, status=200, **kwargs):
        response = await self.client.request(method, url, **kwargs)
        payload = await response.json()
        self.assertEqual(response.status, status, payload)
        return payload

    async def create(self, title="房间", prompt="small study"):
        return await self.request("POST", "/api/custom-prompts", 201, json={
            "title": title, "prompt": prompt, "section": "background", "subtitle": "keep me"})

    async def get_pool(self, section="background", profile="anima"):
        return (await self.request("GET", f"/api/pools/{section}?model_profile={profile}"))["items"]


class CatalogIdentityTests(CatalogCase):
    async def test_opening_pools_reconciles_only_stale_custom_favorites_and_keeps_aliases(self):
        self.data.mkdir()
        HistoryStore(self.data / "history.sqlite3", recover=False).close_unstarted()
        (self.data / "custom_prompts.json").write_text(json.dumps({
            "version": 5, "groups": {}, "items": [
                {"section": "expression", "id": "custom:mood", "title": "Calm", "prompt": "quiet smile"},
                {"section": "background", "id": "custom:room", "title": "Room", "prompt": "study"},
            ]}), encoding="utf-8")
        (self.data / "favorite_extensions.json").write_text(json.dumps({
            "version": 1, "expression": {"groups": [], "items": [
                {"id": "custom:mood", "isCustom": True, "nickname": "My alias",
                 "customContent": "old", "groupIds": ["default"]},
                {"id": "custom:absent", "isCustom": True, "nickname": "Missing",
                 "customContent": "keep", "groupIds": ["default"]},
            ]}}), encoding="utf-8")
        await self.start()
        url = "/api/favorites/expression"
        for section, updated in [("background", 0), ("expression", 1), ("expression", 0)]:
            result = await self.request("POST", f"/api/favorites/{section}/reconcile", json={})
            self.assertEqual(result["favoritesSync"], {"state": "complete", "updatedCount": updated, "deletedCount": 0})
            self.assertEqual((result["updatedItemIds"], result["deletedItemIds"]), ([], []))
        await self.stop()
        await self.start()
        saved = (await self.request("GET", url))["items"]
        self.assertEqual([(x["nickname"], x["customContent"], x["groupIds"]) for x in saved], [
            ("My alias", "quiet smile", ["default"]), ("Missing", "keep", ["default"])])

    async def test_same_title_has_independent_sources_and_survives_reopen(self):
        await self.start()
        one = await self.create()
        two = await self.create(prompt="a reading room")
        original = await self.get_pool()
        self.assertEqual(len(original), 3)
        self.assertEqual({x["origin"] for x in original}, {"custom", "plugin"})
        self.assertEqual(len({x["id"] for x in original}), 3)
        self.assertEqual(len({x["entry_revision"] for x in original}), 3)
        self.assertTrue(all(x["source_id"] for x in original))
        self.assertEqual((await self.get_pool("expression"))[0]["origin"], "builtin")
        updated = await self.request("PUT", "/api/custom-prompts/" + one["id"], json={
            "entry_revision": one["entry_revision"], "title": "书房", "subtitle": ""})
        self.assertNotEqual(updated["entry_revision"], one["entry_revision"])
        self.assertEqual(updated["prompt"], one["prompt"])
        self.assertEqual(updated["subtitle"], "")
        for method in ("PUT", "DELETE"):
            await self.request(method, "/api/custom-prompts/" + one["id"], 409,
                               headers={"If-Match": one["entry_revision"]}, json={"prompt": "stale"})
        await self.stop()
        await self.start()
        after = {item["id"]: item for item in await self.get_pool(profile="moss_image")}
        self.assertEqual(after[one["id"]]["title"], "书房")
        self.assertEqual(after[one["id"]]["entry_revision"], updated["entry_revision"])
        self.assertEqual(after[two["id"]]["prompt"], "a reading room")
        self.assertEqual(after["background:room"]["prompt"], "indoors")

    async def test_deleted_identity_cannot_be_reassigned_or_resurrected_from_json(self):
        await self.start()
        old = await self.create()
        await self.request("DELETE", "/api/custom-prompts/" + old["id"],
                           headers={"If-Match": old["entry_revision"]})
        new = await self.create()
        self.assertNotEqual(old["id"], new["id"])
        await self.stop()
        with closing(sqlite3.connect(self.data / "creative.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT entry_id FROM entry_tombstones").fetchall(), [(old["id"],)])
        await self.start()
        await self.request("PUT", "/api/custom-prompts/" + old["id"], 404, json={
            "entry_revision": old["entry_revision"], "title": "must never apply"})
        current = {item["id"]: item for item in await self.get_pool()}
        self.assertNotIn(old["id"], current)
        self.assertEqual(current[new["id"]]["title"], "房间")

    async def test_edit_then_restore_same_text_does_not_make_an_old_confirmation_current(self):
        await self.start()
        original = await self.create()
        url = "/api/custom-prompts/" + original["id"]
        changed = await self.request("PUT", url, json={"title": "B", "entry_revision": original["entry_revision"]})
        restored = await self.request("PUT", url, json={
            "title": original["title"], "entry_revision": changed["entry_revision"]})
        self.assertNotEqual(original["entry_revision"], restored["entry_revision"])
        await self.request("DELETE", url, 409, headers={"If-Match": original["entry_revision"]})
        await self.request("PUT", url, 409, json={"title": "missing precondition"})
        await self.stop()
        await self.start()
        saved = next(x for x in await self.get_pool() if x["id"] == original["id"])
        self.assertEqual(restored["entry_revision"], saved["entry_revision"])

    async def test_joint_favorite_failure_leaves_original_source_and_membership_intact(self):
        await self.start()
        original = await self.create()
        star = "/api/favorites/background"
        before = await self.request("PUT", star + "/item", json={"id": original["id"], "groupIds": ["default"]})
        self.assertEqual(len(before["items"]), 1)
        with closing(sqlite3.connect(self.data / "creative.sqlite3")) as db, db:
            db.execute("""CREATE TRIGGER injected BEFORE UPDATE ON pool_documents
                       WHEN NEW.name='favorites' BEGIN SELECT RAISE(ABORT, 'disk full'); END""")
        await self.request("DELETE", "/api/custom-prompts/" + original["id"], 503,
                           headers={"If-Match": original["entry_revision"]})
        self.assertEqual((await self.request("GET", star))["items"], before["items"])
        await self.stop()
        await self.start()
        self.assertEqual((await self.request("GET", star))["items"], before["items"])
        self.assertEqual(self.app[CATALOG_KEY].get(original["id"])["prompt"], original["prompt"])
        with closing(sqlite3.connect(self.data / "creative.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM entry_tombstones").fetchone(), (0,))

    async def test_verified_legacy_data_is_imported_once_and_not_used_after_user_deletion(self):
        self.data.mkdir()
        HistoryStore(self.data / "history.sqlite3", recover=False).close_unstarted()
        data = self.data / "custom_prompts.json"
        original = json.dumps({"version": 5, "groups": {}, "items": [
            {"id": "custom:legacy", "section": "pose", "title": "旧姿势", "prompt": "waving", "groupIds": []}
        ]}).encode()
        data.write_bytes(original)
        await self.start()
        (item,) = (await self.request("GET", "/api/custom-prompts"))["items"]
        await self.request("DELETE", "/api/custom-prompts/custom:legacy",
                           headers={"If-Match": item["entry_revision"]})
        for _ in range(2):
            await self.stop()
            await self.start()
            self.assertEqual((await self.request("GET", "/api/custom-prompts"))["items"], [])
        self.assertEqual(data.read_bytes(), original)

    async def test_clearing_an_adaptation_preserves_the_new_revision_across_restart(self):
        await self.start()
        (item,) = await self.get_pool("clothing")
        url = "/api/catalog/natural-text"
        current = item
        for text in ("A jacket.", ""):
            current = (await self.request("PUT", url, json={
                "id": item["id"], "natural_text": text, "entry_revision": current["entry_revision"]}))["item"]
        self.assertNotEqual(item["entry_revision"], current["entry_revision"])
        await self.stop()
        await self.start()
        self.assertEqual((await self.get_pool("clothing"))[0]["entry_revision"], current["entry_revision"])
        await self.request("PUT", url, 409, json={
            "id": item["id"], "natural_text": "Stale.", "entry_revision": item["entry_revision"]})

    async def test_plugin_reuse_of_a_native_id_never_retargets_old_selection(self):
        await self.start()
        first = (await self.get_pool())[0]
        await self.stop()
        other = _write_fake_tools(self.root / "second")
        (other / "js/background_data.js").write_text('const data = [{"id":"room","name":"Room","tags":"other"}];')
        await self.start(other)
        fresh = (await self.get_pool())[0]
        self.assertNotEqual(first["id"], fresh["id"])
        self.assertNotEqual(first["source_id"], fresh["source_id"])
        self.assertFalse(self.app[CATALOG_KEY].selected_records("background", {"ids": [first["id"]]}))
        await self.stop()
        await self.start()
        self.assertEqual((await self.get_pool())[0]["id"], first["id"])

    async def test_ambiguous_plugin_keys_remain_individually_selectable_and_order_independent(self):
        path = self.tools / "js/background_data.js"
        rows = [{"id": "same", "name": "Room", "tags": tag} for tag in ("quiet", "bright")]
        seen = {}
        for data in (rows, rows[::-1]):
            path.write_text("const data = " + json.dumps(data) + ";", encoding="utf8")
            await self.start()
            items = await self.get_pool()
            self.assertEqual(len(items), 2)
            self.assertIsNone(self.app[CATALOG_KEY].get("background:same"))
            self.assertEqual(len({x["id"] for x in items}), 2)
            for item in items:
                selected = self.app[CATALOG_KEY].selected_records("background", {"ids": [item["id"]]})
                self.assertEqual([entry["prompt"] for entry in selected], [item["prompt"]])
                self.assertEqual(item["id"], seen.setdefault(item["prompt"], item["id"]))
            await self.stop()
