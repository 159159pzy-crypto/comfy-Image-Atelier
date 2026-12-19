"""A preview binds the exact files and the exact entries, never their order."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from contextlib import closing

from aiohttp import FormData
from PIL import Image

from anima_webui.server import IMPORTED_IMAGES_KEY
from test_catalog_identity import CatalogCase
from test_server import _write_fake_tools


def photo(color="red"):
    output = io.BytesIO()
    with Image.new("RGB", (24, 20), color) as image:
        image.save(output, format="PNG")
    return output.getvalue()


class EntryCoverCase(CatalogCase):
    async def save_form(self, method, path, fields, image, *, previous="", status=200):
        data = FormData(quote_fields=False)
        data.add_field("entry", json.dumps({"fields": fields, "previous_cover": previous}))
        data.add_field("image", image, filename="preview.png", content_type="image/png")
        return await self.request(method, path, status, data=data)

    async def covers(self, files, section="background", *, entry=None, token=None, status=200):
        review = {}
        if entry:
            review["target"] = {k: entry[k] for k in ("id", "entry_revision")}
        if token is not None:
            review["token"] = token
        data = FormData(quote_fields=False)
        data.add_field("review", json.dumps(review))
        for name, raw in files:
            data.add_field("image", raw, filename=name, content_type="image/png")
        path = "/api/entry-covers/" + section + ("/preview" if token is None else "/apply")
        return await self.request("POST", path, status, data=data)

    async def replace(self, entry, color="red", section="background"):
        files = [("unrelated.png", photo(color))]
        plan = await self.covers(files, section, entry=entry)
        self.assertEqual(plan["matches"], 1)
        result = await self.covers(files, section, entry=entry, token=plan["token"])
        self.assertEqual(result["updated"], 1)
        return result["items"][0]["cover_url"]

    async def check_file(self, url):
        response = await self.client.get(url)
        self.assertEqual(response.status, 200)
        data = await response.read()
        self.assertEqual(response.content_type, "image/webp")
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.size, (768, 576))
        self.assertIn(hashlib.sha256(data).hexdigest(), url)
        return data


class EntryCoverTests(EntryCoverCase):
    async def test_custom_editor_saves_text_and_cover_together_and_rejects_stale_replacements(self):
        await self.start()
        root = "/api/custom-prompts"
        fields = {"section": "background", "title": "Moon", "prompt": "night"}
        await self.save_form("POST", root, fields, b"invalid", status=400)
        self.assertFalse(any(i["origin"] == "custom" for i in await self.get_pool()))
        item = await self.save_form("POST", root, fields, photo(), status=201)
        original = item["cover_url"]
        await self.check_file(original)
        url = root + "/" + item["id"]
        edit = {"entry_revision": item["entry_revision"], "prompt": "day"}
        replacement = await self.replace(item, "blue")
        await self.save_form("PUT", url, edit, photo("green"), previous=original, status=409)
        current = next(i for i in await self.get_pool() if i["id"] == item["id"])
        self.assertEqual((current["prompt"], current["cover_url"]), ("night", replacement))
        result = await self.save_form("PUT", url, edit, photo("green"), previous=replacement)
        self.assertNotEqual(result["cover_url"], replacement)
        await self.stop()
        await self.start()
        saved = next(i for i in await self.get_pool() if i["id"] == item["id"])
        self.assertEqual((saved["prompt"], saved["cover_url"]), ("day", result["cover_url"]))
        await self.check_file(saved["cover_url"])

    async def test_protected_entries_cannot_be_targeted_or_conflict_with_custom_entries(self):
        await self.start()
        plugin, = await self.get_pool()
        builtin = (await self.get_pool("expression"))[0]
        for section, item in (("background", plugin), ("expression", builtin)):
            files = [(item["title"] + ".png", photo())]
            plan = await self.covers(files, section)
            self.assertEqual((plan["matches"], plan["missing"]), (0, []))
            await self.covers(files, section, entry=item, status=409)
            await self.covers(files, section, entry=item, token=plan["token"], status=409)
        same = await self.create(plugin["title"])
        files = [(plugin["title"] + ".png", photo())]
        plan = await self.covers(files)
        self.assertEqual(plan["rows"][0]["id"], same["id"])
        result = await self.covers(files, token=plan["token"])
        self.assertEqual([i["id"] for i in result["items"]], [same["id"]])
        self.assertEqual([i["id"] for i in await self.get_pool() if i.get("cover_url")], [same["id"]])

    async def test_renaming_a_packaged_motif_does_not_make_its_cover_editable(self):
        await self.start()
        root = "/api/krea-motifs"
        packaged = (await self.request("GET", root))["items"][0]
        edited = await self.request("PATCH", root + "/items/" + packaged["id"], json={
            "title": "Lake", "text": "A new scene", "entry_revision": packaged["entry_revision"]})
        self.assertTrue(edited["builtin"])
        other = await self.request("POST", root + "/items", 201, json={"title": "Lake", "text": "A spring lake"})
        self.assertFalse(other.get("builtin"))
        files = [("Lake.png", photo())]
        await self.covers(files, "motif", entry=edited, status=409)
        plan = await self.covers(files, "motif")
        self.assertEqual((plan["rows"][0]["id"], plan["missing"]), (other["id"], []))
        await self.covers(files, "motif", token=plan["token"])
        await self.stop()
        await self.start()
        saved = {i["id"]: i for i in (await self.request("GET", root))["items"]}
        self.assertEqual(saved[edited["id"]]["cover_url"], packaged["cover_url"])
        await self.check_file(saved[other["id"]]["cover_url"])

    async def test_motif_editor_saves_new_and_replacement_images_but_never_overwrites_packaged_art(self):
        await self.start()
        root = "/api/krea-motifs"
        packaged = (await self.request("GET", root))["items"][0]
        path = root + "/items"
        await self.save_form("PATCH", path + "/" + packaged["id"], {
            "entry_revision": packaged["entry_revision"], "title": "Modified"},
            photo(), previous=packaged["cover_url"], status=400)
        entry = await self.save_form("POST", path, {"title": "New", "text": "cool day"}, photo(), status=201)
        await self.check_file(entry["cover_url"])
        edit = {"entry_revision": entry["entry_revision"]}
        edited = await self.save_form("PATCH", path + "/" + entry["id"], edit,
                                      photo("green"), previous=entry["cover_url"])
        self.assertNotEqual(edited["cover_url"], entry["cover_url"])
        await self.stop()
        await self.start()
        items = {i["id"]: i for i in (await self.request("GET", root))["items"]}
        self.assertEqual(items[packaged["id"]], packaged)
        self.assertEqual(items[entry["id"]], edited)
        await self.check_file(edited["cover_url"])

    async def test_motif_update_and_unstar_keep_shared_cover_and_cache_cleanup_does_not_own_it(self):
        await self.start()
        root = "/api/krea-motifs"
        item = await self.request("POST", root + "/items", 201, json={
            "title": "Leaves", "text": "yellow leaves", "favorite": True})
        url = await self.replace(item, section="motif")
        before = await self.check_file(url)
        custom = await self.create()
        self.assertEqual(await self.replace(custom), url)
        replacement = {"id": item["id"], "text": "green leaves", "favorite": False}
        payload = {"format": "json", "mode": "update", "content": json.dumps([replacement])}
        foreign = await self.request("POST", root + "/import/preview", json={
            **payload, "content": json.dumps([{**replacement, "cover_url": "fake"}])})
        self.assertFalse(foreign["valid"])
        self.assertIn("cover_url", foreign["errors"][0]["message"])
        preview = await self.request("POST", root + "/import/preview", json=payload)
        self.assertTrue(preview["valid"], preview)
        response = await self.request("POST", root + "/import", json={
            **payload, "preview_id": preview["preview_id"], "selected_ids": [item["id"]]})
        updated, = [i for i in response["items"] if i["id"] == item["id"]]
        self.assertEqual((updated["text"], updated["favorite"], updated["cover_url"]), ("green leaves", True, url))
        changed = await self.request("PATCH", root + "/items/" + item["id"], json={"favorite": False})
        self.assertEqual((changed["favorite"], changed["cover_url"]), (False, url))
        self.assertNotEqual(await self.replace(custom, "yellow"), url)
        cache = self.app[IMPORTED_IMAGES_KEY].prompt_cache
        cache.clock = lambda: 4_200_000_000.0
        cache.max_bytes = 0
        await cache.run()
        await self.stop()
        await self.start()
        saved, = [i for i in (await self.request("GET", root))["items"] if i["id"] == item["id"]]
        self.assertEqual(saved["cover_url"], url)
        self.assertEqual(await self.check_file(url), before)

    async def test_missing_linked_or_altered_file_is_never_used_as_a_valid_cover(self):
        await self.start()
        item = await self.create("Room")
        url = await self.replace(item)
        path = self.data / "entry-covers" / url.split("/")[-1]
        original = path.read_bytes()
        path.unlink()
        self.assertEqual((await self.client.get(url)).status, 404)
        path.write_bytes(b"wrong file")
        self.assertEqual((await self.client.get(url)).status, 404)
        files = [("Room.png", photo())]
        plan = await self.covers(files)
        await self.covers(files, token=plan["token"], status=400)
        self.assertEqual(path.read_bytes(), b"wrong file")
        path.write_bytes(original)
        other = self.root / "unmanaged.webp"
        os.link(path, other)
        self.assertEqual((await self.client.get(url)).status, 404)
        await self.covers(files, token=plan["token"], status=400)
        other.unlink()
        self.assertEqual(await self.check_file(url), original)

    async def test_lost_reference_cannot_be_silently_rebound_or_served_after_restart(self):
        await self.start()
        item = await self.create("Room")
        url = await self.replace(item)
        await self.stop()
        with closing(sqlite3.connect(self.data / "creative.sqlite3")) as db, db:
            db.execute("DELETE FROM asset_references WHERE owner_kind='entry_cover'")
        await self.start()
        self.assertEqual((await self.client.get(url)).status, 404)
        self.assertFalse(any(i.get("cover_url") for i in await self.get_pool()))
        await self.covers([("Room.png", photo("yellow"))], status=503)
        self.assertTrue((self.data / "entry-covers" / url.split("/")[-1]).is_file())

    async def test_old_plugin_cover_survives_reconnection_but_cannot_be_replaced(self):
        await self.start()
        item, = await self.get_pool()
        await self.request("PUT", "/api/favorites/background/item", json={"id": item["id"], "favorite": True})
        donor = await self.request("POST", "/api/custom-prompts", 201, json={
            "section": "expression", "title": "Sunny", "prompt": "smiling"})
        url = await self.replace(donor, section="expression")
        expected = await self.check_file(url)
        await self.stop()
        # Simulate a pre-upgrade library with one personal cover on a plugin entry.
        owner = "background:" + item["id"]
        body = json.dumps({owner: hashlib.sha256(expected).hexdigest()})
        with closing(sqlite3.connect(self.data / "creative.sqlite3")) as db, db:
            db.execute("UPDATE pool_documents SET content=?,sha256=? WHERE name='entry_covers'",
                       (body, hashlib.sha256(body.encode()).hexdigest()))
            db.execute("UPDATE asset_references SET owner_id=? WHERE owner_kind='entry_cover'", (owner,))
        await self.start()
        await self.covers([("replace.png", photo("blue"))], entry=item, status=409)
        for profile in ("anima", "moss_image"):
            saved, = await self.get_pool(profile=profile)
            self.assertEqual(saved["cover_url"], url)
            self.assertEqual(saved["entry_revision"], item["entry_revision"])
        await self.stop()
        other = _write_fake_tools(self.root / "other")
        await self.start(other)
        items = await self.get_pool()
        self.assertEqual(len(items), 2)
        current, = [i for i in items if i["id"] != item["id"]]
        retained, = [i for i in items if i["id"] == item["id"]]
        self.assertFalse(current.get("cover_url"))
        self.assertTrue(retained["retained"])
        self.assertEqual(retained["prompt"], "indoors")
        self.assertEqual(retained["cover_url"], url)
        await self.covers([("replace.png", photo("green"))], entry=retained, status=409)
        self.assertEqual(await self.check_file(url), expected)
        self.assertEqual(len(await self.get_pool("pose")), 2)
        await self.stop()
        await self.start()
        returned, = await self.get_pool()
        self.assertEqual((returned["id"], returned["cover_url"]), (item["id"], url))
        self.assertFalse(returned.get("retained"))
        self.assertEqual(await self.check_file(url), expected)

    async def test_krea_cast_reads_the_same_cover_from_the_shared_pool(self):
        await self.start()
        coat = await self.request("POST", "/api/custom-prompts", 201, json={
            "section": "clothing", "title": "Coat", "prompt": "blue coat", "natural_text": "A bright blue coat"})
        url = await self.replace(coat, section="clothing")
        # Krea2 uses the shared Anima catalog with an eligibility filter. A
        # private Krea catalog must never take over the same numeric ID.
        await self.request("GET", "/api/pools/clothing?model_profile=krea2", 400)
        cast = await self.request("POST", "/api/pools/clothing/query",
                                  json={"model_profile": "anima", "krea_cast": True})
        self.assertEqual([(i["id"], i["cover_url"]) for i in cast["items"] if i.get("cover_url")], [(coat["id"], url)])
        self.assertEqual([i["cover_url"] for i in await self.get_pool("clothing", "moss_image")
                          if i.get("cover_url")], [url])

    async def test_whole_names_aliases_duplicates_invalid_images_and_missing_entries_are_distinct(self):
        await self.start()
        for name in ("Sky", "Sky", "Room", "Sand", "Snow", "Sun", "Long.Name"):
            await self.create(name)
        files = [(name, photo()) for name in ("Sky.png", "Room.png", "Sand.jpg", "SAND.png", "1.png", "Long.png", "Long.Name.png")]
        files.append(("Snow.png", b"not an image"))
        plan = await self.covers(files)
        self.assertEqual([r["status"] for r in plan["rows"]],
                         ["ambiguous", "matched", "multiple", "multiple", "unmatched", "unmatched", "matched", "invalid"])
        self.assertIn("Sun", plan["missing"])
        self.assertEqual(plan["matches"], 2)
        self.assertFalse((self.data / "entry-covers").exists())
        self.assertFalse(any(i.get("cover_url") for i in await self.get_pool()))
        await self.covers(files, token="", status=400)
        await self.covers(files[:-1], token=plan["token"], status=409)
        result = await self.covers(files, token=plan["token"])
        self.assertEqual(result["updated"], 2)
        covered = [i for i in await self.get_pool() if i.get("cover_url")]
        self.assertEqual({i["title"] for i in covered}, {"Long.Name", "Room"})
        await self.check_file(covered[0]["cover_url"])
        await self.covers(files, token=plan["token"], status=409)

    async def test_recreated_or_changed_target_and_different_file_must_be_reviewed_again(self):
        await self.start()
        await self.create("Lake")
        lake, = [i for i in await self.get_pool() if i["title"] == "Lake"]
        files = [("Lake.png", photo())]
        plan = await self.covers(files)
        await self.covers([("Lake.png", photo("yellow"))], token=plan["token"], status=409)
        url = "/api/custom-prompts/" + lake["id"]
        await self.request("PUT", url, json={"section": "background", "title": "Lake",
            "prompt": "mountain lake", "entry_revision": lake["entry_revision"]})
        await self.covers(files, token=plan["token"], status=409)
        await self.covers(files, entry=lake, status=409)
        lake, = [i for i in await self.get_pool() if i["title"] == "Lake"]
        plan = await self.covers(files)
        await self.request("DELETE", url, headers={"If-Match": lake["entry_revision"]})
        await self.create("Lake", "mountain lake")
        await self.covers(files, token=plan["token"], status=409)
        self.assertFalse(any(i.get("cover_url") for i in await self.get_pool()))

    async def test_ordinary_import_preserves_cover_and_only_dedicated_review_may_replace_it(self):
        await self.start()
        await self.create("Dawn")
        dawn, = [i for i in await self.get_pool() if i["title"] == "Dawn"]
        first = await self.replace(dawn)
        before = await self.check_file(first)
        files = [("Dawn.png", photo("blue"))]
        old = await self.covers(files)
        endpoint = "/api/custom-prompts/import"
        params = {"section": "background", "bundleName": "land"}
        review = await self.request("POST", endpoint + "/preview", json={
            **params, "format": "json", "content": json.dumps({"items": [
                {"section": "background", "title": "Dawn", "prompt": "new morning"}]})})
        review["rows"][0]["action"] = "overwrite"
        result = await self.request("POST", endpoint, json={**params, "rows": review["rows"]})
        self.assertEqual(result["updated"], 1)
        await self.covers(files, token=old["token"], status=409)
        self.assertEqual(await self.check_file(first), before)
        updated, = [i for i in await self.get_pool() if i["title"] == "Dawn"]
        self.assertEqual((updated["cover_url"], updated["prompt"]), (first, "new morning"))
        plan = await self.covers(files)
        self.assertTrue(plan["rows"][0]["replaces"])
        rec = await self.covers(files, token=plan["token"])
        second = rec["items"][0]["cover_url"]
        self.assertNotEqual(second, first)
        await self.stop()
        await self.start()
        updated, = [i for i in await self.get_pool() if i["title"] == "Dawn"]
        self.assertEqual(updated["cover_url"], second)
        self.assertNotEqual(await self.check_file(second), before)

    async def test_transaction_failure_keeps_old_file_and_other_entries_and_no_partial_ownership(self):
        await self.start()
        custom = await self.create("Room")
        url = await self.replace(custom)
        await self.create("Sky")
        files = [("Room.png", photo("blue")), ("Sky.png", photo("green"))]
        plan = await self.covers(files)
        self.assertEqual(plan["matches"], 2)
        path = self.data / "creative.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TRIGGER stop_test BEFORE INSERT ON asset_references
                       WHEN NEW.owner_kind='entry_cover' BEGIN SELECT RAISE(ABORT,'disk failure'); END""")
        await self.covers(files, token=plan["token"], status=503)
        await self.save_form("PUT", "/api/custom-prompts/" + custom["id"], {
            "title": "uncommitted", "entry_revision": custom["entry_revision"]},
            photo("blue"), previous=url, status=503)
        await self.save_form("POST", "/api/krea-motifs/items", {
            "title": "uncommitted", "text": "test scene"}, photo("green"), status=503)
        self.assertFalse(any(i["title"] == "uncommitted" for i in await self.get_pool()))
        self.assertFalse((await self.request("GET", "/api/krea-motifs?q=uncommitted"))["items"])
        self.assertEqual([i["cover_url"] for i in await self.get_pool() if i.get("cover_url")], [url])
        await self.check_file(url)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assets WHERE kind='cover'").fetchone(), (1,))
            db.execute("DROP TRIGGER stop_test")
        self.assertEqual((await self.covers(files, token=plan["token"]))["updated"], 2)
        self.assertEqual(len([i for i in await self.get_pool() if i.get("cover_url")]), 2)
