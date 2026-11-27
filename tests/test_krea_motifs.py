import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.krea_motifs import KreaMotifStore
from anima_webui.persistence import StorageReadOnlyError
from anima_webui.server import create_app


APP_DIR = Path(__file__).resolve().parents[1]
ROUTE = "/api/krea-motifs"


class KreaMotifApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp.name) / "data"
        self.client = TestClient(TestServer(create_app(app_dir=APP_DIR, data_dir=self.data_dir)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def call(self, method, path="", body=None, status=200):
        response = await self.client.request(method, ROUTE + path, json=body)
        data = await response.json()
        self.assertEqual(response.status, status, data)
        return data

    async def test_empty_and_full_library_lifecycle(self):
        empty = {"items": [], "groups": [], "count": 0}
        self.assertEqual(await self.call("GET"), empty)
        self.assertFalse((self.data_dir / "krea_motifs.json").exists())
        group = await self.call("POST", "/groups", {"name": "日常"}, 201)
        text = "{{cast}} enters a conservatory.\n\nLate sun shines through the glass."
        first = await self.call("POST", "/items", {"title": "花房", "text": text, "group_ids": [group["id"]]}, 201)
        second = await self.call("POST", "/items", {"title": "夜色", "text": "A lantern by the river."}, 201)
        first_path = "/items/" + first["id"]
        updates = await self.call("PATCH", first_path, {"favorite": True, "weight": 7})
        self.assertEqual(updates, {**first, "favorite": True, "weight": 7})
        await self.call("PATCH", first_path, {"text": text + "\nSoft light."})
        await self.call("PATCH", "/groups/" + group["id"], {"name": "夏季"})
        self.assertEqual([r["id"] for r in (await self.call("GET", "?q=CONSERVATORY"))["items"]], [first["id"]])
        self.assertEqual((await self.call("GET"))["groups"], [{**group, "name": "夏季"}])
        await self.call("DELETE", "/groups/" + group["id"])
        records = KreaMotifStore(self.data_dir / "krea_motifs.json").resolve_records()
        self.assertEqual([r["id"] for r in records], [first["id"], second["id"]])
        self.assertTrue(records[0]["favorite"])
        self.assertEqual(records[0]["group_ids"], [])
        await self.call("DELETE", first_path)
        await self.call("DELETE", first_path, status=404)
        self.assertEqual((await self.call("GET"))["count"], 1)

    async def test_bad_import_returns_each_error_without_committing_even_valid_rows(self):
        created = await self.call("POST", "/items", {"title": "更早的记录", "text": "Keep my original."}, 201)
        payload = {"format": "json", "mode": "replace", "content": json.dumps([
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
        before = (self.data_dir / "krea_motifs.json").read_bytes()
        rejected = await self.call("POST", "/import", payload, 400)
        self.assertEqual(rejected["errors"], preview["errors"])
        self.assertEqual((self.data_dir / "krea_motifs.json").read_bytes(), before)
        self.assertEqual((await self.call("GET"))["items"], [created])
        await self.call("PATCH", "/items/" + created["id"], {"text": "{{not_known}}"}, 400)

    async def test_quoted_csv_and_replace_keep_ids_and_other_groups(self):
        csv_content = 'title,text,weight,groups,favorite\r\n图书馆,"Window light, warm.\n{{cast}} reads.",8,夜景|镜头,true\r\n'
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
        self.assertEqual((await self.call("POST", "/import", body))["imported_ids"], [])
        await self.call("POST", "/items", {"title": "其他", "text": "The city park."}, 201)
        replaced = await self.call("POST", "/import", {**body, "mode": "replace"})
        self.assertEqual(replaced["items"], [first])
        self.assertEqual(KreaMotifStore(self.data_dir / "krea_motifs.json").list()["groups"], saved["groups"])

    async def test_template_files_are_valid_and_do_not_change_old_pool(self):
        initial = await self.client.post("/api/prompt-pools/items", json={"model_profile": "krea2", "text": "Legacy prompt"})
        self.assertEqual(initial.status, 201)
        for file_format in ["json", "csv"]:
            response = await self.client.get(ROUTE + "/template?format=" + file_format)
            self.assertEqual(response.status, 200)
            self.assertIn("attachment", response.headers["Content-Disposition"])
            body = {"format": file_format, "content": await response.text()}
            preview = await self.call("POST", "/import/preview", body)
            self.assertTrue(preview["valid"], preview)
            self.assertEqual(preview["summary"]["total"], 1)
            await self.call("POST", "/import", body)
        old = await (await self.client.get("/api/prompt-pools?model_profile=krea2")).json()
        self.assertEqual([r["text"] for r in old["items"]], ["Legacy prompt"])
        self.assertEqual((await self.call("GET"))["count"], 1)


class KreaMotifStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_and_failed_writes_preserve_memory_disk_and_ids(self):
        with tempfile.TemporaryDirectory() as temp:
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
