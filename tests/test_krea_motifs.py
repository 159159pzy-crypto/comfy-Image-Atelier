import asyncio
import hashlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from anima_webui.krea_motifs import DEFAULTS_DIR, KreaMotifStore
from anima_webui.persistence import StorageReadOnlyError
from anima_webui.server import CREATIVE_KEY, KREA_MOTIFS_KEY, create_app


APP_DIR = Path(__file__).resolve().parents[1]
ROUTE = "/api/krea-motifs"


def assert_revised(case, original, result, **changes):
    case.assertRegex(result["entry_revision"], "^[a-f0-9]{64}$")
    case.assertNotEqual(result["entry_revision"], original["entry_revision"])
    case.assertEqual(result, {**original, **changes, "entry_revision": result["entry_revision"]})


class KreaMotifApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp.name) / "data"
        self.enterContext(patch("anima_webui.krea_motifs._read_defaults", return_value={}))
        self.client = None
        await self.reopen()

    async def reopen(self):
        if self.client:
            await self.client.close()
        self.app = create_app(app_dir=APP_DIR, data_dir=self.data_dir)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        return self.app[KREA_MOTIFS_KEY]

    async def stored(self):
        self.assertFalse((self.data_dir / "krea_motifs.json").exists())
        return await self.app[CREATIVE_KEY].read(lambda db: tuple(db.execute(
            "SELECT version,content,sha256 FROM pool_documents WHERE name='krea_motifs'").fetchone()))

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def call(self, method, path="", body=None, status=200):
        response = await self.client.request(method, ROUTE + path, json=body)
        data = await response.json()
        self.assertEqual(response.status, status, data)
        return data

    async def test_empty_and_full_library_lifecycle(self):
        empty = {"items": [], "groups": [], "folders": [], "count": 0}
        self.assertEqual(await self.call("GET"), empty)
        self.assertFalse((self.data_dir / "krea_motifs.json").exists())
        group = await self.call("POST", "/groups", {"name": "日常"}, 201)
        text = "{{cast}} enters a conservatory.\n\nLate sun shines through the glass."
        first = await self.call("POST", "/items", {"title": "花房", "text": text, "group_ids": [group["id"]]}, 201)
        second = await self.call("POST", "/items", {"title": "夜色", "text": "A lantern by the river."}, 201)
        first_path = "/items/" + first["id"]
        updates = await self.call("PATCH", first_path, {"favorite": True, "weight": 7})
        assert_revised(self, first, updates, favorite=True, weight=7)
        await self.call("PATCH", first_path, {"text": text + "\nSoft light."})
        await self.call("PATCH", "/groups/" + group["id"], {"name": "夏季"})
        self.assertEqual([r["id"] for r in (await self.call("GET", "?q=CONSERVATORY"))["items"]], [first["id"]])
        self.assertEqual((await self.call("GET"))["groups"], [{**group, "name": "夏季"}])
        await self.call("DELETE", "/groups/" + group["id"])
        records = (await self.reopen()).resolve_records()
        self.assertEqual([r["id"] for r in records], [first["id"], second["id"]])
        self.assertTrue(records[0]["favorite"])
        self.assertEqual(records[0]["group_ids"], [])
        await self.call("DELETE", first_path)
        await self.call("DELETE", first_path, status=404)
        self.assertEqual((await self.call("GET"))["count"], 1)

    async def test_bad_import_returns_each_error_without_committing_even_valid_rows(self):
        created = await self.call("POST", "/items", {"title": "更早的记录", "text": "Keep my original."}, 201)
        payload = {"format": "json", "mode": "append", "content": json.dumps([
            {"title": "有效", "text": "Window light."},
            {"title": "错槽位", "text": "{{unknown}}"},
            {"title": "重复", "text": "{{cast}} with {{cast}}"},
            {"title": "互斥", "text": "{{cast}} meets {{character}}"},
            {"title": "权重", "text": "Evening.", "weight": False},
        ])}
        preview = await self.call("POST", "/import/preview", payload)
        self.assertFalse(preview["valid"])
        self.assertEqual([r["row"] for r in preview["errors"]], [2, 3, 4, 5])
        self.assertIn("错槽位", preview["errors"][0]["message"])
        before = await self.stored()
        rejected = await self.call("POST", "/import", payload, 400)
        self.assertEqual(rejected["errors"], preview["errors"])
        self.assertEqual(await self.stored(), before)
        self.assertEqual((await self.call("GET"))["items"], [created])
        await self.call("PATCH", "/items/" + created["id"], {"text": "{{not_known}}"}, 400)

    async def test_dual_text_and_compatibility_across_edit_search_and_selective_import(self):
        fields = {"title": "塔楼", "text": "A clockmaker in the tower.", "composition_text": "At the bell, {{cast}}.",
                  "people_min": 2, "people_max": 3, "aspects": ["horizontal", "square"], "required_zones": ["upper"]}
        item = await self.call("POST", "/items", fields, 201)
        self.assertEqual(item["composition_version"], 2)
        self.assertEqual((await self.call("GET", "?q=bell"))["items"], [item])
        saved = await self.call("PATCH", "/items/" + item["id"], {"favorite": True})
        assert_revised(self, item, saved, favorite=True)
        # An old application omits the new fields. Updating the title must not erase any of them.
        body = {"format": "csv", "mode": "update", "content": "title,text\n钟楼,A clockmaker in the tower.\n"}
        preview = await self.call("POST", "/import/preview", body)
        changed = await self.call("POST", "/import", {**body, "preview_id": preview["preview_id"],
                                                     "selected_ids": [item["id"]]})
        assert_revised(self, saved, changed["items"][0], title="钟楼")
        # Constraints left out of a newer import still participate in validation.
        invalid = {**body, "content": "title,text,people_max\n塔楼,A clockmaker in the tower.,1\n"}
        before = await self.stored()
        self.assertFalse((await self.call("POST", "/import/preview", invalid))["valid"])
        await self.call("POST", "/import", invalid, 400)
        self.assertEqual(before, await self.stored())
        update = {**body,
            "content": "title,text,composition_text,people_max,aspects,required_zones\n塔楼,A clockmaker in the tower.,,4,vertical|square,upper|shoes\n"}
        preview = await self.call("POST", "/import/preview", update)
        changed = await self.call("POST", "/import", {**update, "preview_id": preview["preview_id"],
                                                     "selected_ids": [item["id"]]})
        row = changed["items"][0]
        self.assertEqual([row[k] for k in ("id", "composition_text", "people_min", "people_max", "aspects", "required_zones")],
                         [item["id"], "", 2, 4, ["vertical", "square"], ["upper", "shoes"]])
        self.assertEqual((await self.reopen()).list()["items"], [row])

    async def test_legacy_template_and_validation_of_explicit_new_fields(self):
        legacy = await self.call("POST", "/items", {"title": "Legacy", "text": "{{character}} in a garden."}, 201)
        self.assertEqual((legacy["composition_text"], legacy["composition_version"]), (legacy["text"], 1))
        path = "/items/" + legacy["id"]
        self.assertEqual((await self.call("PATCH", path, {"title": "Renamed"}))["composition_version"], 1)
        for fields in ({"composition_text": "{{missing}}"}, {"composition_text": 7}, {"composition_version": True},
                       {"people_min": 0}, {"people_max": 1, "people_min": 2}, {"aspects": "square"},
                       {"aspects": ["wide"]}, {"required_zones": [{}]}, {"required_zones": ["unknown"]}):
            await self.call("PATCH", path, fields, 400)
        revised = await self.call("PATCH", path, {"composition_text": "{{cast}} by the gate."})
        self.assertEqual((revised["text"], revised["composition_version"]), (legacy["text"], 2))
        cleared = await self.call("PATCH", path, {"composition_text": ""})
        self.assertEqual((await self.reopen()).resolve_records()[0], cleared)
        self.assertEqual(cleared["composition_text"], "")

    async def test_nested_folders_move_sibling_validation_and_recursive_delete_preserves_items(self):
        async def folder(name, parent=None):
            return (await self.call("POST", "/groups", {"name": name, "parentId": parent}, 201))["id"]
        first, second = await folder("晨曦光"), await folder("白垩光")
        lake = await folder("自然", first)
        other = await folder("自然", second)
        leaf = await folder("湖泊", lake)
        await self.call("POST", "/groups", {"name": "自然", "parentId": first}, 400)
        await self.call("POST", "/groups", {"name": "陌生", "parentId": "missing"}, 400)
        await self.call("PATCH", "/groups/" + first, {"parentId": leaf}, 400)
        await self.call("PATCH", "/groups/" + first, {"parentId": first}, 400)
        await self.call("PATCH", "/groups/" + other, {"parentId": first}, 400)
        made = await self.call("POST", "/items", {"title": "湖", "text": "A lake.", "group_ids": [leaf, second]}, 201)
        moved = await self.call("PATCH", "/groups/" + other, {"name": "另一个湖", "parentId": lake})
        self.assertEqual(moved["parentId"], lake)
        saved = await self.call("PATCH", "/groups/" + leaf, {"name": "原野"})
        self.assertEqual(saved["parentId"], lake)
        result = await self.call("DELETE", "/groups/" + first)
        self.assertEqual(set(result["deletedGroupIds"]), {first, lake, leaf, other})
        library = await self.call("GET")
        self.assertEqual(library["groups"], [{"id": second, "name": "白垩光", "parentId": None}])
        self.assertEqual(len(library["items"]), 1)
        assert_revised(self, made, library["items"][0], group_ids=[second])
        self.assertEqual((await self.reopen()).list(), library)

    async def test_flat_import_resolves_only_root_names_and_counts_all_folders(self):
        parent = (await self.call("POST", "/groups", {"name": "系列"}, 201))["id"]
        child = await self.call("POST", "/groups", {"name": "自然", "parentId": parent}, 201)
        body = {"format": "csv", "content": "title,text,groups\n湖泊,A lake.,自然\n"}
        with patch("anima_webui.krea_motifs.MAX_GROUPS", 2):
            preview = await self.call("POST", "/import/preview", body)
            self.assertFalse(preview["valid"])
        result = await self.call("POST", "/import", body)
        assigned = result["items"][0]["group_ids"][0]
        self.assertNotEqual(assigned, child["id"])
        self.assertIn({"id": assigned, "name": "自然", "parentId": None}, result["groups"])

    async def test_quoted_csv_and_rejected_replace_keep_ids_and_other_groups(self):
        csv_content = 'title,text,weight,groups,favorite,author,adapted\r\n图书馆,"Window light, warm.\n{{cast}} reads.",8,夜景|镜头,true,辞雪沐春,true\r\n'
        body = {"format": "csv", "mode": "append", "content": csv_content}
        preview = await self.call("POST", "/import/preview", body)
        self.assertTrue(preview["valid"], preview)
        self.assertEqual(preview["items"][0]["text"], "Window light, warm.\n{{cast}} reads.")
        self.assertEqual((await self.call("GET"))["groups"], [])
        saved = await self.call("POST", "/import", body)
        self.assertEqual(len(saved["groups"]), 2)
        first = saved["items"][0]
        self.assertEqual(first["group_ids"], [r["id"] for r in saved["groups"]])
        self.assertEqual(first["weight"], 8)
        self.assertTrue(first["favorite"])
        self.assertEqual(first["author"], "辞雪沐春")
        self.assertTrue(first["adapted"])
        self.assertEqual((await self.call("GET", "?q=辞雪沐春"))["items"], [first])
        self.assertEqual((await self.call("POST", "/import", body))["imported_ids"], [])
        second = await self.call("POST", "/items", {"title": "其他", "text": "The city park."}, 201)
        old_format = json.dumps([{"title": first["title"], "text": first["text"]}])
        before = await self.stored()
        for payload in (body, {"format": "json", "content": old_format}):
            for endpoint in ("/import/preview", "/import"):
                rejected = await self.call("POST", endpoint, {**payload, "mode": "replace"}, 400)
                self.assertIn("整库替换", rejected["error"])
        self.assertEqual(await self.stored(), before)
        reopened = (await self.reopen()).list()
        self.assertEqual(reopened["groups"], saved["groups"])
        self.assertEqual(reopened["items"], [first, second])
        self.assertEqual(await self.stored(), before)
        legacy = await self.call("POST", "/import", {"format": "json", "mode": "append", "content": old_format})
        self.assertEqual(legacy["items"], [first, second])
        self.assertEqual(legacy["items"][0]["id"], first["id"])
        self.assertEqual(legacy["items"][0]["author"], "辞雪沐春")
        self.assertTrue(legacy["items"][0]["adapted"])

    async def test_template_files_are_valid_without_the_retired_prompt_pool(self):
        retired = await self.client.post("/api/prompt-pools/items", json={"text": "Legacy prompt"})
        self.assertEqual(retired.status, 404)
        for file_format in ["json", "csv"]:
            response = await self.client.get(ROUTE + "/template?format=" + file_format)
            self.assertEqual(response.status, 200)
            self.assertIn("attachment", response.headers["Content-Disposition"])
            body = {"format": file_format, "content": await response.text()}
            preview = await self.call("POST", "/import/preview", body)
            self.assertTrue(preview["valid"], preview)
            self.assertEqual(preview["summary"]["total"], 1)
            await self.call("POST", "/import", body)
        self.assertEqual((await self.client.get("/api/prompt-pools?model_profile=krea2")).status, 404)
        self.assertEqual((await self.call("GET"))["count"], 1)

    async def test_favorite_text_reuses_the_original_record_and_only_updates_its_star(self):
        group = await self.call("POST", "/groups", {"name": "Saved"}, 201)
        self.assertEqual(await self.call("GET", "/groups"), {"groups": [group]})
        original = await self.call("POST", "/items", {
            "title": "Original", "text": "Evening light.", "weight": 7, "author": "Painter",
            "adapted": True, "group_ids": [group["id"]],
        }, 201)
        body = {"title": "From the editor", "text": "  evening LIGHT. "}
        first, second = await asyncio.gather(*(self.call("POST", "/favorite-text", body) for _ in range(2)))
        assert_revised(self, original, first, favorite=True)
        self.assertEqual(first, second)
        new = {"title": "Sea", "text": "Waves on the rocks.", "group_ids": [group["id"]]}
        results = await asyncio.gather(*(self.call("POST", "/favorite-text", new) for _ in range(3)))
        self.assertEqual(len({row["id"] for row in results}), 1)
        self.assertTrue(results[0]["favorite"])
        self.assertEqual(results[0]["group_ids"], [group["id"]])
        await self.call("POST", "/favorite-text", {**new, "text": "{{unknown}}"}, 400)
        await self.call("POST", "/favorite-text", {**new, "group_ids": ["missing"]}, 400)
        self.assertEqual((await self.call("GET"))["count"], 2)


class KreaMotifStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_favorite_write_failure_leaves_no_partial_star_or_duplicate_and_can_retry(self):
        with tempfile.TemporaryDirectory() as temp, patch("anima_webui.krea_motifs._read_defaults", return_value={}):
            path = Path(temp) / "motifs.json"
            store = KreaMotifStore(path)
            existing = await store.save_item({"title": "Keep", "text": "Scene."})
            before = path.read_bytes()
            with patch.object(store, "_write", side_effect=OSError("disk full")):
                for text in ["Scene.", "New scene."]:
                    with self.assertRaises(OSError):
                        await store.favorite_text({"title": "Typed", "text": text})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(store.list()["items"], [existing])
            with patch("anima_webui.krea_motifs.MAX_PROMPTS", 1):
                saved = await store.favorite_text({"title": "Typed", "text": "Scene."})
            assert_revised(self, existing, saved, favorite=True)
            with patch.object(store, "_write", side_effect=AssertionError("duplicate write")):
                self.assertEqual(await store.favorite_text({"title": "Retry", "text": "Scene."}), saved)

    async def test_concurrent_and_failed_writes_preserve_memory_disk_and_ids(self):
        with tempfile.TemporaryDirectory() as temp, patch("anima_webui.krea_motifs._read_defaults", return_value={}):
            path = Path(temp) / "motifs.json"
            store = KreaMotifStore(path)
            await asyncio.gather(*(store.save_item({"title": str(i), "text": f"Scene {i}"}) for i in range(10)))
            first = store.resolve_records()[0]
            await asyncio.gather(store.save_item({"favorite": True}, first["id"]),
                                 store.save_item({"weight": 4}, first["id"]))
            records = store.resolve_records()
            self.assertEqual(len(records), 10)
            self.assertTrue(records[0]["favorite"])
            self.assertEqual(records[0]["weight"], 4)
            records[0]["title"] = "mutated snapshot"
            self.assertEqual(store.resolve_records(), KreaMotifStore(path).resolve_records())
            before = path.read_bytes()
            with patch("anima_webui.krea_motifs.os.replace", side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    await store.delete_item(first["id"])
            self.assertEqual(before, path.read_bytes())
            self.assertEqual(store.list(), KreaMotifStore(path).list())
            self.assertEqual(list(Path(temp).glob("*.tmp")), [])

    async def test_future_schema_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "motifs.json"
            data = b'{"version":99,"items":[],"groups":[]}'
            path.write_bytes(data)
            store = KreaMotifStore(path)
            self.assertTrue(store.load_warnings)
            with self.assertRaises(StorageReadOnlyError):
                await store.save_group({"name": "new"})
            self.assertEqual(path.read_bytes(), data)


class BundledMotifTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "krea_motifs.json"
        self.bundle = root / "bundle"
        (self.bundle / "covers").mkdir(parents=True)
        self.enterContext(patch("anima_webui.krea_motifs.DEFAULTS_DIR", self.bundle))
        self.rows = [
            {"id": "study_one", "title": "清晨", "text": "Early sunlight on a quiet river.", "author": "辞雪沐春",
             "adapted": False, "groups": ["晨曦光", "河岸"], "sources": ["001.png"], "cover": "study_one.webp"},
            {"id": "study_two", "title": "傍晚", "text": "Evening mist over a quiet river.", "author": "辞雪沐春",
             "adapted": True, "groups": ["白垩光", "河岸"], "sources": ["002.png", "003.png"], "cover": "study_two.webp",
             "source_note": "原文件只保存了预设名。"},
        ]
        self.manifest = self.bundle / "motifs.json"
        self.manifest.write_text(json.dumps({"version": 1, "items": self.rows}), encoding="utf-8")
        for row in self.rows:
            Image.new("RGB", (4, 3), "blue").save(self.bundle / "covers" / row["cover"])

    async def test_old_library_merges_once_preserving_ids_edits_favorites_and_deletions(self):
        legacy = {"version": 1, "groups": [{"id": "user_group", "name": "河岸"}], "items": [
            {"id": "user_entry", "title": "旧作", "text": "An original landscape.", "group_ids": ["user_group"], "favorite": True},
        ]}
        self.path.write_text(json.dumps(legacy), encoding="utf-8")
        store = KreaMotifStore(self.path)
        items = store.list()["items"]
        self.assertEqual([r["id"] for r in items], ["user_entry", "study_one", "study_two"])
        self.assertTrue(items[0]["favorite"])
        self.assertIn("user_group", items[1]["group_ids"])
        self.assertEqual(json.loads(self.path.with_suffix(".json.v1.bak").read_text()), legacy)
        await store.save_item({"author": "编辑者", "text": "Edited scene.", "favorite": True}, "study_one")
        await store.delete_item("study_two")
        before = self.path.read_bytes()
        restored = KreaMotifStore(self.path)
        self.assertEqual(restored.list(), store.list())
        self.assertEqual(restored.list("编辑者")["items"][0]["text"], "Edited scene.")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([r["id"] for r in restored.list()["items"]], ["user_entry", "study_one"])

    async def test_cover_and_read_only_provenance_through_http(self):
        async with TestClient(TestServer(create_app(app_dir=APP_DIR, data_dir=self.path.parent))) as client:
            response = await client.get(ROUTE, params={"q": "辞雪沐春"})
            library = await response.json()
            self.assertEqual(library["count"], 2)
            item = library["items"][1]
            self.assertEqual(item["sources"], self.rows[1]["sources"])
            self.assertTrue(item["adapted"])
            self.assertEqual(item["source_note"], self.rows[1]["source_note"])
            cover = await client.get(item["cover_url"])
            self.assertEqual(cover.status, 200)
            self.assertEqual(cover.content_type, "image/webp")
            self.assertEqual(await cover.read(), (self.bundle / "covers/study_two.webp").read_bytes())
            (self.bundle / "covers/unlisted.webp").write_bytes(b"not public")
            for filename in ("unlisted.webp", "study_two.png", "motifs.json"):
                self.assertEqual((await client.get(ROUTE + "/covers/" + filename)).status, 404)
            for changes in ({"sources": ["injected.png"]}, {"cover_url": "local.json"}, {"author": "x" * 101},
                            {"author": "two\nlines"}, {"adapted": "false"}):
                response = await client.patch(ROUTE + "/items/study_two", json=changes)
                self.assertEqual(response.status, 400, await response.text())
            response = await client.patch(ROUTE + "/items/study_two", json={"favorite": True})
            assert_revised(self, item, await response.json(), favorite=True)

    async def test_v2_upgrade_retires_only_listed_ids_and_respects_edits_and_folder_choices(self):
        first_id, second_id = "cisnow_dawn_1abe52e57e27", "cisnow_dawn_88e951eff604"
        retired = ("cisnow_chalk_ceramic_archive", "cisnow_chalk_pearl_stage", "cisnow_chalk_glass_score")
        defaults = []
        for key, title, base in [(first_id, "展墙上化作纸鸟的影子", self.rows[0]),
                                 (second_id, "闭馆天文馆的穹顶星图", self.rows[1])]:
            entry = {**base, "id": key, "title": title, "cover": key + ".webp",
                     "group_paths": [["晨曦光", "河岸"], ["晨曦光", "建筑"], ["晨曦光", "森林"]]}
            entry.pop("groups")
            Image.new("RGB", (4, 3), "blue").save(self.bundle / "covers" / entry["cover"])
            defaults.append(entry)
        self.manifest.write_text(json.dumps({"version": 2, "items": defaults}), encoding="utf-8")
        def legacy_id(name):
            return f"motif_group_{uuid.uuid5(uuid.NAMESPACE_URL, 'krea-default-group:' + name.casefold()).hex}"
        series, river, buildings, forest = map(legacy_id, ("晨曦光", "河岸", "建筑", "森林"))
        groups = [{"id": key, "name": name} for key, name in [
            (series, "我的系列"), (river, "河岸"), (buildings, "建筑"), (forest, "我的林地"), ("user_group", "手动"),
        ]]
        first = {"id": first_id, "title": "豆包与展墙上的影子", "text": "Edited text.", "favorite": True,
                 "weight": 8, "author": "编辑", "group_ids": [series, river, buildings, forest, "user_group"]}
        second = {"id": second_id, "title": "个人新标题", "text": "Personal scene.", "group_ids": [series, buildings]}
        custom = {"id": "user_adapted", "adapted": True, "title": "个人改编", "text": "A bridge.",
                  "group_ids": [river]}
        old = {"version": 2, "items": [first, second, custom, *[
            {"id": key, "title": key, "text": "Old scene " + key} for key in retired]],
               "groups": groups, "applied_defaults": [*retired, first_id, second_id, "previously_deleted"]}
        original = json.dumps(old).encode()
        self.path.write_bytes(original)
        store = KreaMotifStore(self.path)
        self.assertFalse(store.load_warnings, store.load_warnings)
        self.assertEqual(self.path.with_suffix(".json.v2.bak").read_bytes(), original)
        items = {r["id"]: r for r in store.resolve_records()}
        self.assertEqual(set(items), {first_id, second_id, "user_adapted"})
        self.assertEqual(items[first_id]["title"], defaults[0]["title"])
        self.assertEqual([items[first_id][k] for k in ("text", "favorite", "weight", "author")],
                         [first[k] for k in ("text", "favorite", "weight", "author")])
        self.assertEqual(items[second_id]["title"], second["title"])
        by_name = {(g["parentId"], g["name"]): g["id"] for g in store.list()["groups"]}
        river_leaf, building_leaf = by_name[(series, "河岸")], by_name[(series, "建筑")]
        self.assertEqual(set(items[first_id]["group_ids"]), {"user_group", forest, river_leaf, building_leaf})
        self.assertEqual(items[second_id]["group_ids"], [building_leaf])
        self.assertEqual(items["user_adapted"]["group_ids"], [river])
        self.assertEqual(by_name[(None, "我的系列")], series)
        self.assertEqual(by_name[(None, "河岸")], river)
        self.assertNotIn((None, "建筑"), by_name)
        self.assertNotIn((series, "森林"), by_name)
        saved = self.path.read_bytes()
        self.assertFalse(set(json.loads(saved)["applied_defaults"]).intersection(retired))
        self.assertEqual(KreaMotifStore(self.path).list(), store.list())
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertTrue(all(store.cover_path(key + ".webp") is None for key in retired))

    async def test_bad_bundle_and_capacity_limits_leave_existing_library_intact(self):
        legacy = {"version": 1, "groups": [], "items": [
            {"id": "user_entry", "title": "旧作", "text": "A single bridge."}
        ]}
        original = json.dumps(legacy).encode()
        self.path.write_bytes(original)
        with patch("anima_webui.krea_motifs.MAX_PROMPTS", 2):
            store = KreaMotifStore(self.path)
        self.assertTrue(store.load_warnings)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(store.list()["count"], 1)
        self.rows[1]["sources"] = ["../private.png"]
        self.manifest.write_text(json.dumps({"version": 1, "items": self.rows}), encoding="utf-8")
        store = KreaMotifStore(self.path)
        self.assertTrue(store.load_warnings)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(store.list()["count"], 1)

    async def test_v2_folders_preowned_by_user_keep_direct_memberships(self):
        row = {**self.rows[0], "group_paths": [["晨曦光", "河岸"]]}
        row.pop("groups")
        self.manifest.write_text(json.dumps({"version": 2, "items": [row]}), encoding="utf-8")
        groups = [{"id": "my-series", "name": "晨曦光"}, {"id": "my-river", "name": "河岸"}]
        old = {"version": 2, "applied_defaults": [row["id"]], "groups": groups,
               "items": [{"id": row["id"], "title": row["title"], "text": row["text"],
                          "group_ids": ["my-series", "my-river"]}]}
        self.path.write_text(json.dumps(old), encoding="utf-8")
        store = KreaMotifStore(self.path)
        listing = store.list()
        leaf = next(g for g in listing["groups"] if g["parentId"] == "my-series")["id"]
        self.assertEqual(listing["items"][0]["group_ids"], ["my-series", "my-river", leaf])

    async def test_failed_migration_write_preserves_original_and_retries(self):
        original = b'{"version":1,"items":[],"groups":[]}'
        self.path.write_bytes(original)
        with patch.object(KreaMotifStore, "_write", side_effect=OSError("full disk")):
            store = KreaMotifStore(self.path)
        self.assertTrue(store.load_warnings)
        self.assertEqual(store.list()["count"], 0)
        self.assertEqual(self.path.read_bytes(), original)
        await store.save_item({"title": "我的母题", "text": "A new scene."})
        self.assertLess(json.loads(self.path.read_bytes())["version"], 3)
        self.assertEqual(KreaMotifStore(self.path).list()["count"], 3)

    async def test_v3_migration_enriches_matching_defaults_preserving_custom_text_and_deletions(self):
        defaults = []
        for row in self.rows:
            updated = {**row, "composition_text": "{{cast}} in reflected light.", "people_min": 2,
                       "group_paths": [[name] for name in row["groups"]]}
            del updated["groups"]
            defaults.append(updated)
        self.manifest.write_text(json.dumps({"version": 3, "items": defaults}), encoding="utf-8")
        old = {"version": 3, "groups": [], "applied_defaults": ["study_one", "study_two"],
               "items": [{"id": "study_one", "title": "Renamed", "text": self.rows[0]["text"], "favorite": True, "weight": 8},
                         {"id": "custom", "title": "Personal", "text": "{{outfit}} under a tree."},
                         {"id": "plain", "title": "Lake", "text": "A blue lake."}]}
        self.path.write_text(json.dumps(old), encoding="utf-8")
        original = self.path.read_bytes()
        store = KreaMotifStore(self.path)
        first, legacy, plain = store.resolve_records()
        self.assertEqual(self.path.with_suffix(".json.v3.bak").read_bytes(), original)
        self.assertEqual([first[k] for k in ("id", "title", "text", "favorite", "weight")],
                         ["study_one", "Renamed", self.rows[0]["text"], True, 8])
        self.assertEqual((first["composition_text"], first["composition_version"], first["people_min"]),
                         (defaults[0]["composition_text"], 2, 2))
        self.assertEqual((legacy["composition_text"], legacy["composition_version"]), (legacy["text"], 1))
        self.assertEqual(plain["composition_text"], "")
        await store.save_item({"composition_text": ""}, first["id"])
        self.assertEqual(KreaMotifStore(self.path).resolve_records()[0]["composition_text"], "")
        old["items"][0]["text"] = "A personal landscape."
        self.path.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(KreaMotifStore(self.path).resolve_records()[0]["composition_text"], "")

    async def test_real_package_covers_and_author_search(self):
        with patch("anima_webui.krea_motifs.DEFAULTS_DIR", DEFAULTS_DIR):
            store = KreaMotifStore(self.path)
        self.assertFalse(store.load_warnings, store.load_warnings)
        items = store.list("辞雪沐春")["items"]
        self.assertEqual(len(items), 114)
        self.assertEqual({i["author"] for i in items}, {"辞雪沐春"})
        groups = {g["id"]: g for g in store.list()["groups"]}
        self.assertEqual({g["name"] for g in groups.values() if g["parentId"] is None}, {"晨曦光", "白垩光"})
        self.assertEqual(len(groups), 16)
        self.assertEqual(sum(len(item["sources"]) for item in items), 120)
        originals = json.dumps({item["id"]: item["text"] for item in items}, sort_keys=True, ensure_ascii=False)
        self.assertEqual(hashlib.sha256(originals.encode("utf-8")).hexdigest(),
                         "6c0f509e9377a9c9f084c3a1652b18cfb5453bf801e113102c6f84e2d9b82c99")
        self.assertEqual(len({item["composition_text"] for item in items}), len(items))
        for item in items:
            self.assertTrue(item["composition_text"].strip(), item["id"])
            self.assertEqual(item["composition_version"], 2)
            self.assertTrue(item["group_ids"])
            self.assertTrue(all(groups[g]["parentId"] is not None for g in item["group_ids"]))
            self.assertTrue(item["sources"])
            with Image.open(store.cover_path(item["cover_url"].rsplit("/", 1)[-1])) as cover:
                self.assertEqual(cover.format, "WEBP")
                cover.verify()
