"""Public and durable contracts for user-owned prompt pools."""
from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import json
import sqlite3

from anima_webui.pool_definitions import BUILTINS, is_custom_id
from anima_webui.server import CATALOG_KEY
from test_entry_covers import EntryCoverCase, photo


class PoolDirectoryTests(EntryCoverCase):
    async def directory(self):
        return await self.request("GET", "/api/custom-pools")

    async def change(self, suffix="", status=200, **data):
        if "revision" not in data:
            data["revision"] = (await self.directory())["pool_revision"]
        return await self.request("POST", "/api/custom-pools" + suffix, status, json=data)

    async def new_pool(self, name="光影"):
        return (await self.change(name=name))["pool_definitions"][-1]["id"]

    async def test_count_all_editor_selections_without_materializing_pages(self):
        await self.start()
        a, b = await self.new_pool("光"), await self.new_pool("影")
        aid = (await self.entry(a))["id"]
        bid = (await self.entry(b))["id"]
        path = "/api/custom-pools/selection-totals"
        result = await self.request("POST", path, json={
            a: {"mode": "include", "ids": [aid, aid, bid, "missing"]},
            b: {"mode": "all", "excluded_ids": [bid]},
        })
        self.assertEqual(result, {a: {"pool_total": 1, "selected_total": 1},
                                  b: {"pool_total": 1, "selected_total": 0}})
        for key, value in ((a, {"mode": "all", "ids": 1}), ("pose", {"mode": "all"})):
            await self.request("POST", path, 400, json={key: value})
        impact = await self.request("GET", f"/api/custom-pools/{a}/impact")
        await self.change(f"/{a}/delete", impact_revision=impact["impact_revision"])
        await self.request("POST", path, 400, json={a: {"mode": "all"}})

    async def entry(self, key, title="灯光", **extra):
        return await self.request("POST", "/api/custom-prompts", 201, json={
            "section": key, "title": title, "prompt": "spotlight", "categories": ["戏剧"],
            "traits": ["light"], "subtitle": "舞台", **extra})

    def database(self):
        return closing(sqlite3.connect(self.data / "creative.sqlite3"))

    def documents(self):
        with self.database() as db:
            return {k: json.loads(v) for k, v in db.execute("SELECT name,content FROM pool_documents")}

    async def test_directory_order_ownership_conflicts_and_restart(self):
        await self.start()
        empty = await self.directory()
        self.assertEqual([p["id"] for p in empty["pool_definitions"]], list(BUILTINS))
        self.assertEqual(empty["pool_revision"], 1)
        for name in ("", 22, "a" * 65, "bad\nname", "姿势"):
            await self.change(name=name, status=400)
        first = await self.new_pool("  Light ")
        self.assertTrue(is_custom_id(first))
        await self.change(status=409, name="任意", revision=1)
        second = await self.new_pool("表情")
        self.assertNotEqual(first, second)
        self.assertEqual(await self.get_pool(second), [])
        await self.change(f"/{second}/rename", 400, name="light")
        await self.change("/pose/delete", 400, impact_revision="0" * 64)
        await self.change("/expression/rename", 400, name="旧表情")
        for ids in ([], [first, first], [first, "pose"], [second], None):
            await self.change("/reorder", 400, ids=ids)
        await self.change("/reorder", ids=[second, first])
        item = await self.entry(first)
        order = (await self.change(f"/{first}/rename", name="光影"))["pool_definitions"]
        self.assertEqual([(p["id"], p["name"], p["count"]) for p in order[4:]],
                         [(second, "表情", 0), (first, "光影", 1)])
        rev = (await self.directory())["pool_revision"]
        responses = await asyncio.gather(*(self.client.post(f"/api/custom-pools/{first}/rename",
            json={"name": name, "revision": rev}) for name in ("雾", "雨")))
        self.assertEqual(sorted(r.status for r in responses), [200, 409])
        saved = await self.directory()
        await self.stop()
        await self.start()
        self.assertEqual(await self.directory(), saved)
        config = await self.request("GET", "/api/config")
        self.assertEqual(config["pool_definitions"], saved["pool_definitions"])
        self.assertEqual(config["catalog"]["counts"][first], 1)
        self.assertEqual((await self.get_pool(first, "moss_image"))[0]["id"], item["id"])
        await self.request("PUT", "/api/custom-prompts/" + item["id"], 400, json={
            "entry_revision": item["entry_revision"], "section": second})
        await self.request("POST", "/api/custom-prompts", 400, json={
            "section": first, "title": "Bad", "prompt": "bad", "trigger": ["private"]})
        await self.request("POST", "/api/prompts/normalize", json={"fields": {"fixed_" + first: "lighting"}})
        await self.request("POST", "/api/prompts/normalize", 400, json={"fields": {"fixed_pool-" + "1"*32: "x"}})

    async def test_owner_deletion_rolls_back_and_keeps_other_owners_and_snapshots(self):
        await self.start()
        key = await self.new_pool()
        group = (await self.request("POST", f"/api/custom-groups/{key}", 201, json={"name": "舞台"}))["group"]
        first = await self.entry(key, groupIds=[group["id"]])
        second = await self.entry(key, title="剪影")
        favorite = (await self.request("POST", f"/api/favorites/{key}/groups", 201, json={"name": "首选"}))["group"]
        await self.request("PUT", f"/api/favorites/{key}/item",
                           json={"id": first["id"], "groupIds": [favorite["id"]]})
        files = [("灯光.png", photo()), ("剪影.png", photo("blue"))]
        plan = await self.covers(files, key)
        applied = await self.covers(files, key, token=plan["token"])
        links = {row["id"]: row["cover_url"] for row in applied["items"]}
        shared = await self.replace(await self.create())
        self.assertEqual(shared, links[first["id"]])
        query = await self.request("POST", f"/api/pools/{key}/query", json={
            "custom_group": group["id"], "traits": ["light"], "categories": ["戏剧"], "q": "舞台"})
        self.assertEqual([x["id"] for x in query["items"]], [first["id"]])
        impact = await self.request("GET", f"/api/custom-pools/{key}/impact")
        expected = impact.pop("impact_revision")
        self.assertEqual(impact,
                         {"name": "光影", "count": 2, "favorites": 1, "covers": 2})
        frozen = self.app[CATALOG_KEY].snapshot_for_selection()
        before = self.documents()
        with self.database() as db, db:
            db.execute("""CREATE TRIGGER reject BEFORE DELETE ON asset_references
                          BEGIN SELECT RAISE(ABORT, 'failure'); END""")
        await self.change(f"/{key}/delete", status=503, impact_revision=expected)
        self.assertEqual(self.documents(), before)
        self.assertEqual(len(await self.get_pool(key)), 2)
        with self.database() as db, db:
            db.execute("DROP TRIGGER reject")
        await self.change(f"/{key}/delete", impact_revision=expected)
        self.assertEqual(frozen.count(key), 2)
        self.assertIsNone(self.app[CATALOG_KEY].get(first["id"]))
        self.assertNotIn(key, json.dumps(self.documents()))
        await self.check_file(shared)
        self.assertEqual((await self.client.get(links[second["id"]])).status, 404)
        with self.database() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM asset_references WHERE owner_kind='entry_cover'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM entry_tombstones").fetchone()[0], 2)
        await self.stop()
        await self.start()
        for endpoint in ("pools", "favorites", "custom-groups"):
            await self.request("GET", f"/api/{endpoint}/{key}", 400)
        self.assertNotEqual(await self.new_pool(), key)
        await self.check_file(shared)

    async def test_delete_preview_tracks_only_this_pool_even_if_totals_stay_the_same(self):
        await self.start()
        key = await self.new_pool()
        other = await self.new_pool("Color")
        url = f"/api/custom-pools/{key}/impact"

        async def review():
            return (await self.request("GET", url))["impact_revision"]

        empty = await review()
        directory, stored = await self.directory(), self.documents()
        await self.change(f"/{key}/delete", status=400)
        for invalid in (None, 1, "", [], "a" * 63, "z" * 64):
            await self.change(f"/{key}/delete", status=400, impact_revision=invalid)
        wrong = await self.request("GET", f"/api/custom-pools/{other}/impact")
        await self.change(f"/{key}/delete", status=409, impact_revision=wrong["impact_revision"])
        self.assertEqual(await self.directory(), directory)
        self.assertEqual(self.documents(), stored)
        self.assertEqual(await review(), empty)

        item = await self.entry(key)
        await self.change(f"/{key}/delete", status=409, impact_revision=empty)
        before_edit = await review()
        await self.request("PUT", "/api/custom-prompts/" + item["id"],
                           json={"entry_revision": item["entry_revision"], "prompt": "new text"})
        await self.change(f"/{key}/delete", status=409, impact_revision=before_edit)
        before_favorite = await review()
        await self.request("PUT", f"/api/favorites/{key}/item",
                           json={"id": item["id"], "groupIds": ["default"]})
        await self.change(f"/{key}/delete", status=409, impact_revision=before_favorite)
        verified = await review()
        await self.entry(other)
        self.assertEqual(await review(), verified)
        await self.change(f"/{key}/delete", impact_revision=verified)
        self.assertEqual(len(await self.get_pool(other)), 1)

    async def test_favorite_text_stays_in_one_pool_and_entry_removal_detaches_its_cover(self):
        await self.start()
        key = await self.new_pool()
        other = await self.new_pool("Color")
        url = f"/api/favorites/{key}"
        payload = {"title": "Sunset", "text": "sunset"}
        saved = await self.request("POST", url + "/text", json=payload)
        repeated = await self.request("POST", url + "/text", json=payload)
        self.assertTrue(saved["created"])
        self.assertFalse(repeated["created"])
        self.assertEqual(saved["item_id"], repeated["item_id"])
        item, = await self.get_pool(key)
        self.assertEqual(item["id"], saved["item_id"])
        self.assertEqual(await self.get_pool(other), [])
        await self.request("PUT", f"/api/favorites/{other}/item", 400, json={"id": item["id"]})
        self.assertEqual((await self.request("GET", f"/api/favorites/{other}"))["items"], [])
        link = await self.replace(item, section=key)
        await self.request("DELETE", "/api/custom-prompts/" + item["id"],
                           headers={"If-Match": '"' + item["entry_revision"] + '"'})
        self.assertEqual((await self.client.get(link)).status, 404)
        self.assertEqual((await self.request("GET", url))["items"], [])
        self.assertEqual(await self.get_pool(key), [])

    async def test_transfer_uses_portable_type_and_requires_explicit_destination(self):
        await self.start()
        source = await self.new_pool("网上分享")
        target = await self.new_pool()
        entry = await self.entry(source)
        for fmt in ("csv", "json"):
            for action in ("templates", "export"):
                file = await self.client.get(f"/api/custom-prompts/{action}/{source}/{fmt}")
                self.assertEqual(file.status, 200)
                text = (await file.read()).decode("utf-8-sig")
                for internal in (source, entry["id"], "_entry_epoch", "groupIds"):
                    self.assertNotIn(internal, text)
                self.assertIn("custom", text)
                spec = {"format": fmt, "content": text, "bundleName": "分享包"}
                await self.request("POST", "/api/custom-prompts/import/preview", 400, json=spec)
                preview = await self.request("POST", "/api/custom-prompts/import/preview",
                                             json={**spec, "section": target})
                self.assertEqual(preview["summary"]["error"], 0)
                row, = preview["rows"]
                self.assertEqual(row["item"]["section"], target)
                if action == "export" and fmt == "csv":
                    await self.request("POST", "/api/custom-prompts/import",
                                       json={**spec, "section": target, "rows": preview["rows"]})
                elif action == "export":
                    self.assertEqual(row["status"], "conflict")
                    self.assertEqual(row["action"], "skip")
        imported, = await self.get_pool(target)
        self.assertNotEqual(imported["id"], entry["id"])
        self.assertEqual(imported["traits"], ["light"])
        self.assertEqual(imported["categories"], ["戏剧"])
        self.assertEqual(imported["subtitle"], "舞台")

    async def test_sql_upgrade_discards_only_retired_entries_and_will_not_read_old_json_again(self):
        await self.start()
        kept = await self.create()
        removed = await self.entry("pose")
        link = await self.replace(removed, section="pose")
        await self.stop()
        docs = self.documents()
        del docs["custom_pools"]
        for row in docs["custom"]["items"]:
            if row["id"] == removed["id"]:
                row["section"] = "expression"
        docs["custom"]["groups"]["expression"] = []
        docs["favorites"]["expression"] = {"groups": [], "items": [{"id": removed["id"]}]}
        old = "pose:" + removed["id"]
        new = "expression:" + removed["id"]
        docs["entry_covers"][new] = docs["entry_covers"].pop(old)
        with self.database() as db, db:
            db.execute("DELETE FROM pool_documents WHERE name='custom_pools'")
            db.execute("UPDATE pool_schema SET documents=?", (json.dumps(sorted(docs)),))
            for name, value in docs.items():
                text = json.dumps(value)
                db.execute("UPDATE pool_documents SET content=?,sha256=? WHERE name=?",
                           (text, hashlib.sha256(text.encode()).hexdigest(), name))
            db.execute("UPDATE asset_references SET owner_id=? WHERE owner_id=?", (new, old))
            db.execute("INSERT INTO entry_bindings VALUES ('legacy','expression:x','atelier','expression:x')")
        (self.data / "custom_prompts.json").write_text(json.dumps(docs["custom"]), encoding="utf8")
        with self.database() as db, db:
            db.execute("""CREATE TRIGGER reject_retirement BEFORE DELETE ON entry_bindings
                          BEGIN SELECT RAISE(ABORT, 'failure'); END""")
        await self.start()
        self.assertEqual(self.documents(), docs)
        with self.database() as db:
            self.assertTrue(db.execute("SELECT 1 FROM asset_references WHERE owner_id=?", (new,)).fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM entry_tombstones").fetchone())
        await self.stop()
        with self.database() as db, db:
            db.execute("DROP TRIGGER reject_retirement")
        await self.start()
        migrated = self.documents()
        self.assertNotIn("expression", migrated["custom"]["groups"])
        self.assertNotIn("expression", migrated["favorites"])
        self.assertNotIn(new, migrated["entry_covers"])
        self.assertFalse(any(row["section"] == "expression" for row in migrated["custom"]["items"]))
        self.assertEqual((await self.client.get(link)).status, 404)
        self.assertEqual([row["id"] for row in (await self.request("GET", "/api/custom-prompts"))["items"]], [kept["id"]])
        self.assertEqual(self.app[CATALOG_KEY].custom_pools, [])
        with self.database() as db:
            self.assertFalse(db.execute("SELECT 1 FROM entry_bindings WHERE legacy_id GLOB 'expression:*'").fetchall())
        after = self.documents()
        await self.stop()
        await self.start()
        self.assertEqual(self.documents(), after)
