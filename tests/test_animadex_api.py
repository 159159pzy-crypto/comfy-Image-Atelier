import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from anima_webui import artist_catalog
from anima_webui.server import ANIMADEX_KEY, CATALOG_KEY, create_app
from test_server import APP_DIR, FakeComfy, _write_fake_tools


class AnimaDexApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.comfy = FakeComfy()
        self.app = create_app(app_dir=APP_DIR, data_dir=self.root / "data", comfy=self.comfy,
                              anima_tools_dir=_write_fake_tools(self.root),
                              common_dimensions_path=self.root / "global-sizes.json")
        self.library = self.app[ANIMADEX_KEY]
        self.library.directory.apply_export(
            "character,copyright,trigger,core_tags,count,url,thumbname\nmiku,vocaloid,Miku,1girl,10,,Miku.webp\n",
            "artist,trigger,count,url,score,thumbname\na1,Artist A1,8,,0.8,Artist-A1.webp\na2,Artist A2,4,,0.4,Artist-A2.webp\n",
            {"chars": {"miku": 1}, "artists": {"a1": 2, "a2": 1}}, "fixture-v1",
            prefixes={"char_thumb": "https://blobs.animadex.net/chars",
                      "artist_thumb": "https://blobs.animadex.net/artists"})
        self.library.apply_character_snapshot()
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def test_artist_library_uses_offline_snapshot_and_filters_without_pool_registration(self):
        response = await self.client.get("/api/animadex/artists?q=a1&score=5")
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["slug"], "a1")
        self.assertTrue(payload["items"][0]["preview"].startswith("/api/animadex/thumb/artist/"))
        self.assertIn("?v=", payload["items"][0]["preview"])
        self.library.cache.transport = lambda _url, _timeout: b"RIFF0000WEBP" + b"fixture"
        thumbnail = await self.client.get(payload["items"][0]["preview"])
        self.assertEqual(thumbnail.status, 200, await thumbnail.text())
        self.assertNotIn("artist", self.app[CATALOG_KEY]._items)
        characters = await self.client.get("/api/pools/character?limit=48")
        character_payload = await characters.json()
        self.assertTrue(character_payload["items"][0]["preview"].startswith("/api/animadex/thumb/character/"))
        self.assertEqual(character_payload["items"][0]["image_version"], 1)
        self.assertTrue(character_payload["items"][0]["preview"].endswith("?v=1"))
        character_thumbnail = await self.client.get(character_payload["items"][0]["preview"])
        self.assertEqual(character_thumbnail.status, 200, await character_thumbnail.text())

    async def test_artist_category_facets_and_all_filtered_names_are_available(self):
        rows = ["artist,trigger,count,url,score,category"]
        for index in range(105):
            rows.append(f"bulk_{index},Bulk Artist {index},1,,0.7,Illustration")
        self.library.directory.apply_export(
            "character,copyright,trigger,core_tags,count,url,thumbname\nMiku,vocaloid,Miku,1girl,10,,Miku.webp\n",
            "\n".join(rows) + "\n", {"chars": {"miku": 2}, "artists": {}}, "bulk-v1",
            prefixes={"char_thumb": "https://blobs.animadex.net/chars", "artist_thumb": "https://blobs.animadex.net/artists"},
        )
        self.library.apply_character_snapshot()
        page = await self.client.get("/api/animadex/artists?category=Illustration&limit=36")
        payload = await page.json()
        self.assertEqual(payload["total"], 105)
        self.assertEqual(payload["facets"]["categories"][0]["value"], "Illustration")
        names = await self.client.get("/api/animadex/artists/names?q=Bulk&limit=100")
        result = await names.json()
        self.assertEqual(result["total"], 105)
        self.assertEqual(len(result["items"]), 105)

    async def test_old_artist_favorites_migrate_once_to_workbench_and_never_write_back(self):
        self.comfy.favorites_data["artist"] = {
            "groups": [{"id": "default", "name": "Default Favorites", "isSystem": True},
                       {"id": "old-art", "name": "Old Artists", "parentId": None}],
            "items": [{"name": "@Artist A1", "nickname": "Alias", "groupIds": ["old-art"], "isCustom": False}],
        }

        response = await self.client.get("/api/favorites/artist?migrate=1")
        self.assertEqual(response.status, 200)
        favorites = await response.json()
        self.assertEqual(favorites["items"][0]["name"], "Artist A1")
        self.assertIn("old-art", favorites["items"][0]["groupIds"])
        library_response = await self.client.get("/api/animadex/artists?q=a1")
        self.assertTrue((await library_response.json())["items"][0]["favorite"])
        self.assertEqual(self.comfy.favorites_data["artist"]["items"][0]["name"], "@Artist A1")
        self.assertEqual(self.library.directory.meta("artist_favorites_imported"), "1")

    async def test_old_artist_favorites_keep_nested_groups_when_export_is_child_first(self):
        self.comfy.favorites_data["artist"] = {
            "groups": [{"id": "default", "name": "Default Favorites", "isSystem": True},
                       {"id": "nested", "name": "Nested", "parentId": "parent"},
                       {"id": "parent", "name": "Parent", "parentId": None}],
            "items": [{"name": "Artist A1", "groupIds": ["nested"]}],
        }

        response = await self.client.get("/api/favorites/artist?migrate=1")
        self.assertEqual(response.status, 200)
        favorites = await response.json()
        groups = {group["id"]: group for group in favorites["groups"]}
        self.assertEqual(groups["nested"]["parentId"], "parent")
        self.assertEqual(favorites["items"][0]["groupIds"], ["nested"])

    async def test_artist_favorite_batches_and_groups_are_studio_local(self):
        await self.client.put("/api/favorites/artist/item", json={"name": "Artist A1", "favorite": True})
        await self.client.put("/api/favorites/artist/item", json={"name": "Artist A2", "favorite": True})
        created = await self.client.post("/api/favorites/artist/groups", json={"name": "Illustrators"})
        self.assertEqual(created.status, 201)
        group = (await created.json())["group"]["id"]
        selected = await self.client.post("/api/favorites/artist/selection",
                                          json={"selection": {"mode": "include", "ids": ["Artist A1", "Artist A2"]},
                                                "groupIds": [group]})
        self.assertEqual(selected.status, 200, await selected.text())
        payload = await selected.json()
        self.assertEqual(payload["updatedCount"], 2)
        self.assertEqual({item["name"] for item in payload["items"]}, {"Artist A1", "Artist A2"})
        self.assertEqual(self.comfy.favorites_data["artist"]["items"], [])

    async def test_artist_favorite_selection_rejects_non_string_ids_without_server_error(self):
        await self.client.put("/api/favorites/artist/item", json={"name": "123", "favorite": True})
        selected = await self.client.post("/api/favorites/artist/selection", json={
            "selection": {"mode": "include", "ids": [123]}, "groupIds": ["default"],
        })
        self.assertEqual(selected.status, 400, await selected.text())
        self.assertIn("画师收藏条目", (await selected.json())["error"])

    async def test_artist_favorite_selection_can_add_and_remove_one_group(self):
        await self.client.put("/api/favorites/artist/item", json={"name": "Artist A1", "favorite": True})
        created = await self.client.post("/api/favorites/artist/groups", json={"name": "Sketches"})
        group_id = (await created.json())["group"]["id"]
        added = await self.client.post("/api/animadex/artists/favorite-group-selection", json={
            "names": ["Artist A1", "Artist A2"], "groupId": group_id, "favorite": True,
        })
        self.assertEqual(added.status, 200, await added.text())
        payload = await added.json()
        first = next(item for item in payload["items"] if item["name"] == "Artist A1")
        second = next(item for item in payload["items"] if item["name"] == "Artist A2")
        self.assertEqual(first["groupIds"], ["default", group_id])
        self.assertEqual(second["groupIds"], [group_id])
        removed = await self.client.post("/api/animadex/artists/favorite-group-selection", json={
            "names": ["Artist A1", "Artist A2"], "groupId": group_id, "favorite": False,
        })
        remaining = (await removed.json())["items"]
        self.assertEqual([(item["name"], item["groupIds"]) for item in remaining], [("Artist A1", ["default"])])

    async def test_custom_artist_json_import_and_common_dimensions_are_persistent(self):
        imported = await self.client.post("/api/animadex/artists/import", json={
            "rows": [{"name": "Local One", "nickname": "Alias", "groups": ["Personal"]},
                     {"name": "Local Two"}]
        })
        self.assertEqual(imported.status, 201)
        self.assertEqual((await imported.json())["importedCount"], 2)
        local = await self.client.get("/api/animadex/artists?q=Local")
        self.assertEqual((await local.json())["total"], 2)

        saved = await self.client.post("/api/common-dimensions", json={"name": "My Size", "width": 840, "height": 1288})
        self.assertEqual(saved.status, 201)
        item_id = (await saved.json())["item"]["id"]
        renamed = await self.client.put(f"/api/common-dimensions/{item_id}", json={"name": "Portrait Plus"})
        self.assertEqual((await renamed.json())["item"]["name"], "Portrait Plus")
        listed = await self.client.get("/api/common-dimensions")
        self.assertEqual((await listed.json())["custom"][0]["width"], 840)
        deleted = await self.client.delete(f"/api/common-dimensions/{item_id}")
        self.assertTrue((await deleted.json())["deleted"])


    async def artist_api(self, path, fields=None, *, method="post", status=200):
        options = {"data": fields} if isinstance(fields, FormData) else {"json": fields} if fields is not None else {}
        response = await self.client.request(method, "/api/animadex/artists" + path, **options)
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    async def favorite(self, key, **fields):
        response = await self.client.put("/api/favorites/artist/item", json={"artistId": key, **fields})
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    @staticmethod
    def artist_form(fields, color):
        stream = io.BytesIO()
        Image.new("RGB", (9, 7), color).save(stream, "PNG")
        form = FormData()
        form.add_field("entry", json.dumps(fields))
        form.add_field("image", stream.getvalue(), filename="cover.png", content_type="image/png")
        return form

    async def test_empty_collection_and_cross_page_matching_share_single_query(self):
        group = await self.client.post("/api/favorites/artist/groups", json={"name": "没有画师"})
        group_id = (await group.json())["group"]["id"]
        await self.favorite("animadex:a1", nickname="水彩画家")
        for route in ("", "/names"):
            filtered = await self.artist_api(route + "?favorites_only=1", method="get")
            self.assertEqual([i["id"] for i in filtered["items"]], ["animadex:a1"])
            filtered = await self.artist_api(route + "?collection=" + group_id, method="get")
            self.assertEqual(filtered["total"], 0)
        for field in ({"selected_only": True}, {"ids": []}, {"local_only": True}, {"collection": group_id}):
            self.assertEqual((await self.artist_api("/query", field))["total"], 0)
        selection = {"selected_names": ["Artist A2"], "limit": 1, "page": 2, "selected_only": True}
        page = await self.artist_api("/query", selection)
        self.assertEqual((page["total"], page["page"], page["selected_total"], page["matched_selected_total"]), (1, 1, 1, 1))
        self.assertEqual(page["items"][0]["id"], "animadex:a2")
        self.assertEqual((await self.artist_api("/query", {"q": "水彩"}))["items"][0]["id"], "animadex:a1")
        self.assertEqual((await self.artist_api("/query", {"names_only": True, "limit": 1}))["total"], 2)
        for bad in ({"score": "9"}, {"selected_names": [1]}, {"ids": 8}, {"page": "nan"}, {"favorites_only": "off"}):
            await self.artist_api("/query", bad, status=400)

    async def test_exact_trigger_punctuation_and_encoded_slashes_survive_favorites_and_thumbnails(self):
        self.library.directory.apply_export(
            "character,copyright,trigger,count\nmiku,vocaloid,Miku,10\n",
            "artist,trigger,count,score,category,thumbname\n"
            "aaa,awa,150,0.35,Unique,A.webp\nbbb,awa.,70,0.25,,B.webp\n"
            "xx/slash,@est@,1200,0.51,Anime Coloring,C.webp\n",
            {"chars": {}, "artists": {}}, "special",
            prefixes={"artist_thumb": "https://blobs.animadex.net/artists"})
        page = await self.artist_api("/query", {"sort": "name"})
        self.assertEqual(page["total"], 3)
        self.assertIn("@est@", page["special_triggers"])
        status = await (await self.client.get("/api/animadex/status")).json()
        self.assertIn("@est@", status["special_triggers"])
        self.assertEqual({row["value"]: row["count"] for row in page["facets"]["categories"]},
                         {"Anime Coloring": 1, "Unique": 1, "__uncategorized__": 1})
        self.assertEqual((await self.artist_api("/query", {"categories": ["__uncategorized__"]}))["items"][0]["trigger"], "awa.")
        slash = (await self.artist_api("/query", {"count_bucket": "1000+"}))["items"][0]
        self.assertIn("%2F", slash["preview"])
        self.library.cache.transport = lambda _url, _timeout: b"RIFF0000WEBP" + b"fixture"
        fetched = await self.client.get(slash["preview"])
        self.assertEqual(fetched.status, 200, await fetched.text(errors="ignore"))
        saved = await self.artist_api("/favorite-selection", {"ids": ["animadex:bbb", slash["id"]], "groupIds": ["default"]})
        self.assertEqual({i["name"] for i in saved["items"]}, {"awa.", "@est@"})
        fixed = await self.artist_api("/query", {"selected_names": ["awa", "@est@"], "selected_only": True, "favorites_only": True})
        self.assertEqual([item["id"] for item in fixed["items"]], [slash["id"]])
        await self.artist_api("/favorite-group-selection", {"ids": [slash["id"]], "groupId": "default", "favorite": False})
        kept = await self.artist_api("/query", {"favorites_only": True})
        self.assertEqual([item["trigger"] for item in kept["items"]], ["awa."])

    async def test_new_snapshot_can_share_a_trigger_with_a_local_favorite(self):
        local = await self.artist_api("/custom", {"name": "Soleil"}, status=201)
        await self.favorite(local["id"], favorite=True)
        self.library.directory.apply_export(
            "character,copyright,trigger,core_tags,count,url\nmiku,vocaloid,Miku,1girl,10,\n",
            "artist,trigger,count,url,score\nsoleil,Soleil,11,,0.8\n",
            {"chars": {"miku": 1}, "artists": {"soleil": 1}}, "fixture-v2", prefixes={})
        await self.favorite("animadex:soleil", favorite=True)
        favorites = await self.artist_api("/query", {"favorites_only": True})
        ids = {local["id"], "animadex:soleil"}
        self.assertEqual({item["id"] for item in favorites["items"]}, ids)
        saved = json.loads(self.library.favorites.expression_store.documents.read("favorites"))
        self.assertEqual({item["artistId"] for item in saved["artist"]["items"]}, ids)
        await self.favorite(local["id"], favorite=False)
        kept = await self.artist_api("/query", {"favorites_only": True})
        self.assertEqual([item["id"] for item in kept["items"]], ["animadex:soleil"])

    async def test_unicode_artist_search_and_fixed_list_match_whole_triggers(self):
        item = await self.artist_api("/custom", {"name": "Élodie", "nickname": "Åsa"}, status=201)
        for query in ({"q": "Élodie"}, {"q": "åSA"}, {"selected_names": ["élodie"], "selected_only": True}):
            result = await self.artist_api("/query", query)
            self.assertEqual([x["id"] for x in result["items"]], [item["id"]])
        self.library.directory.apply_export(
            "character,copyright,trigger,core_tags,count,url\nmiku,vocaloid,Miku,1girl,10,\n",
            "artist,trigger,count,url,score\nartist,Ángel,11,,0.8\n",
            {"chars": {"miku": 1}, "artists": {"artist": 1}}, "fixture-v2", prefixes={})
        await self.artist_api("/custom", {"name": "ángel"}, status=400)
        result = await self.artist_api("/query", {"q": "ÁN", "names_only": True})
        self.assertEqual([item["id"] for item in result["items"]], ["animadex:artist"])

    async def test_deleting_parent_cannot_leave_ambiguous_custom_group_paths(self):
        parent = (await self.artist_api("/groups", {"name": "上级"}, status=201))["group"]["id"]
        child = (await self.artist_api("/groups", {"name": "Art", "parentId": parent}, status=201))["group"]["id"]
        await self.artist_api("/groups", {"name": "ART"}, status=201)
        await self.artist_api("/groups/" + parent, method="delete", status=400)
        saved = (await self.artist_api("/query", {}))["customGroups"]
        self.assertEqual(len(saved), 3)
        self.assertEqual(next(g["parentId"] for g in saved if g["id"] == child), parent)

    async def test_custom_and_remote_members_survive_group_moves_and_parent_deletion(self):
        parent = (await self.artist_api("/groups", {"name": "上级"}, status=201))["group"]["id"]
        child = (await self.artist_api("/groups", {"name": "子级", "parentId": parent}, status=201))["group"]["id"]
        custom = await self.artist_api("/custom", {"name": "本地", "customGroupId": child}, status=201)
        await self.artist_api("/group-selection", {"ids": ["animadex:a1"], "customGroupId": parent})
        await self.artist_api("/group-selection", {"ids": ["animadex:a2", "gone"], "customGroupId": child}, status=400)
        await self.artist_api("/groups/" + parent, {"name": "上级", "parentId": child}, method="put", status=400)
        result = await self.artist_api("/query", {"custom_group": parent})
        self.assertEqual({item["id"] for item in result["items"]}, {"animadex:a1", custom["id"]})
        self.assertEqual({g["id"]: g["totalCount"] for g in result["customGroups"]}, {parent: 2, child: 1})
        removed = await self.artist_api("/groups/" + parent, method="delete")
        self.assertIsNone(removed["customGroups"][0]["parentId"])
        self.assertEqual((await self.artist_api("/query", {"custom_group": child}))["total"], 1)
        await self.artist_api("/group-selection", {"ids": [custom["id"]], "customGroupId": ""})
        self.assertEqual((await self.artist_api("/query", {"custom_group": child}))["total"], 0)
        self.assertEqual((await self.artist_api("/query", {}))["pool_total"], 3)

    async def test_custom_cover_rename_and_favorite_changes_rollback_together(self):
        first = await self.artist_api("/custom", self.artist_form({"name": "original", "nickname": "初始"}, "red"), status=201)
        second = await self.artist_api("/custom", {"name": "other", "nickname": "勿改"}, status=201)
        path = "/custom/" + first["id"]
        await self.favorite(first["id"], favorite=True)
        cover = await self.client.get(first["preview"])
        self.assertEqual(cover.content_type, "image/webp")
        original = await cover.read()
        self.assertTrue(original.startswith(b"RIFF"))
        await self.artist_api(path, self.artist_form({"name": "OTHER"}, "green"), method="put", status=400)
        await self.artist_api(path, {"name": "Artist A1"}, method="put", status=400)
        await self.artist_api(path, {"preview_path": "https://example.test/image"}, method="put", status=400)
        self.assertEqual(self.library.directory.get_custom_artist(second["id"])["nickname"], "勿改")
        real_save = artist_catalog.save_custom

        def fail_after_edit(*args, **kwargs):
            real_save(*args, **kwargs)
            raise ValueError("模拟写入中断")

        with patch.object(artist_catalog, "save_custom", fail_after_edit):
            await self.artist_api(path, self.artist_form({"name": "失败编辑"}, "blue"), method="put", status=400)
        store = self.library.favorites.expression_store
        self.assertEqual(json.loads(store.documents.read("favorites"))["artist"]["items"][0]["name"], "original")
        self.assertEqual(self.library.directory.get_custom_artist(first["id"])["name"], "original")
        self.assertEqual(await (await self.client.get(first["preview"])).read(), original)
        changed = await self.artist_api(path, self.artist_form({"name": "@renamed@", "nickname": "改名"}, "blue"), method="put")
        self.assertEqual(changed["id"], first["id"])
        self.assertNotEqual(changed["preview"], first["preview"])
        self.assertNotEqual(await (await self.client.get(changed["preview"])).read(), original)
        changed = await self.artist_api(path, {"removePreview": True}, method="put")
        self.assertEqual(changed["preview"], "")
        self.assertEqual((await self.client.get(first["preview"])).status, 404)
        favorites = await self.artist_api("/query", {"favorites_only": True})
        self.assertEqual([(x["name"], x["nickname"], x["groupIds"]) for x in favorites["items"]], [("@renamed@", "改名", ["default"])])
        await self.artist_api(path, method="delete")
        self.assertEqual((await self.artist_api("/query", {}))["favorite_total"], 0)

    async def test_import_review_rejects_stale_and_invalid_data_and_preserves_omitted_fields(self):
        first = await self.artist_api("/custom", self.artist_form({"name": "local", "nickname": "中文昵称"}, "red"), status=201)
        invalid = {"rows": [{"name": "never"}, {"name": "bad", "groups": [2]}, {"name": "NEVER"}]}
        result = await self.artist_api("/import/preview", invalid)
        self.assertEqual(result["errorCount"], 2)
        await self.artist_api("/import", invalid, status=400)
        self.assertEqual((await self.artist_api("/query", {"q": "never"}))["total"], 0)
        data = {"rows": [{"name": "local", "customGroup": "上级/子级", "groups": ["水彩/精选"]},
                         {"name": "sibling", "groups": ["水彩/精选"]}, {"name": "Artist A1"}]}
        skip = await self.artist_api("/import/preview", data)
        self.assertEqual((skip["skipCount"], skip["createCount"]), (2, 1))
        data["conflict"] = "overwrite"
        preview = await self.artist_api("/import/preview", data)
        self.assertEqual((preview["skipCount"], preview["updateCount"]), (1, 1))
        await self.artist_api("/custom", {"name": "elsewhere"}, status=201)
        await self.artist_api("/import", {**data, "revision": preview["revision"]}, status=409)
        preview = await self.artist_api("/import/preview", data)
        saved = await self.artist_api("/import", {**data, "revision": preview["revision"]}, status=201)
        self.assertEqual(saved["importedCount"], 2)
        local = saved["items"][0]
        self.assertEqual((local["id"], local["nickname"], local["preview"]), (first["id"], first["nickname"], first["preview"]))
        page = await self.artist_api("/query", {"favorites_only": True})
        self.assertEqual(page["total"], 2)
        self.assertEqual(len(page["customGroups"]), 2)
        parent = next(g for g in page["groups"] if g["name"] == "水彩")
        self.assertEqual((await self.artist_api("/query", {"collection": parent["id"]}))["total"], 2)
        for ext in ("csv", "json"):
            response = await self.client.get("/api/animadex/artists/import/template." + ext)
            template = {"csv": await response.text()} if ext == "csv" else {"rows": await response.json()}
            parsed = await self.artist_api("/import/preview", template)
            self.assertEqual((parsed["errorCount"], parsed["createCount"]), (0, 1))

    async def test_legacy_favorites_preserve_literal_at_signs_and_local_nicknames(self):
        self.library.directory.apply_export(
            "character,copyright,trigger,count\nmiku,vocaloid,Miku,10\n",
            "artist,trigger,count\nat,@est@,123\nats,@@@,222\n",
            {"chars": {}, "artists": {}}, "literal", prefixes={})
        self.library.directory.save_custom_artist({"name": "local", "nickname": "已有昵称"})
        self.comfy.favorites_data["artist"] = {
            "groups": [], "items": [{"name": "@est@"}, {"name": "@@@@"}, {"name": "@local", "nickname": "旧昵称"},
                                    {"name": "by unseen", "nickname": "未收录"}]}
        result = await self.artist_api("/query", {"favorites_only": True})
        self.assertEqual({item["name"]: item["nickname"] for item in result["items"]},
                         {"@est@": "", "@@@": "", "local": "已有昵称", "unseen": "未收录"})
        self.assertEqual(result["local_total"], 2)
        response = await self.client.put("/api/favorites/artist/item", json={"name": "@est@", "favorite": False})
        self.assertEqual(response.status, 200)
        result = await self.artist_api("/query", {"favorites_only": True})
        self.assertEqual({x["name"] for x in result["items"]}, {"@@@", "local", "unseen"})
