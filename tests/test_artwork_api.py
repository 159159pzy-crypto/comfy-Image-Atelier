from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from anima_webui import image_location
from anima_webui.comfy import ComfyClient
from anima_webui.artwork_originals import original_receipt
from anima_webui.server import (ARTWORK_DELETION_KEY, ARTWORK_PREVIEWS_KEY, COMFY_KEY, CREATIVE_KEY,
                                IMPORTED_IMAGES_KEY, HISTORY_KEY, create_app)
from test_server import APP_DIR, FakeComfy, _write_fake_tools


class ArtworkApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.app = create_app(app_dir=APP_DIR, data_dir=root / "data", comfy=FakeComfy(),
                              anima_tools_dir=_write_fake_tools(root))
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.history = self.app[HISTORY_KEY]
        await self.history.create_batch("artwork", 3, {"model_profile": "anima"})
        self.ids = []
        self.refs = {}
        self.collection = (await self.json("GET", "/api/artwork-folders"))["collection_id"]
        for i, (workbench, profile) in enumerate((("single", "anima"), ("single", "krea2"), ("random", "anima"))):
            item = await self.history.add_image(
                batch_id="artwork", sequence=i + 1, prompt_id=f"p-{i}",
                image={"filename": f"output-{i}.png"}, positive_prompt="test", negative_prompt="",
                sample_seed=1, prompt_seed=2, settings={"workbench": workbench, "model_profile": profile},
            )
            self.ids.append(item["id"])
            self.refs[item["id"]] = item["artwork_ref"]

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def json(self, method, path, body=None, status=200, **kwargs):
        if body is not None:
            kwargs["json"] = body
        response = await self.client.request(method, path, **kwargs)
        payload = await response.json()
        self.assertEqual(response.status, status, payload)
        return payload

    async def test_marker_changed_while_open_stops_original_access_even_with_valid_reference(self):
        peer = self.app[COMFY_KEY]
        image = {"filename": "lake.png"}
        with io.BytesIO() as output, Image.new("RGB", (8, 12), "green") as picture:
            picture.save(output, "PNG")
            payload = output.getvalue()
        row = await self.history.add_image(
            batch_id="artwork", sequence=4, prompt_id="lake", image=image,
            original=original_receipt(image, peer.environment_id, len(payload), hashlib.sha256(payload).hexdigest()),
            positive_prompt="", negative_prompt="", sample_seed=1, prompt_seed=1, settings={},
        )
        path = self.history.path
        await self.app[ARTWORK_PREVIEWS_KEY].idle()
        path.with_name(f".{path.name}.atelier").write_bytes(b"v1:" + b"1" * 32)
        ref = row["artwork_ref"]
        with patch.object(peer, "image_bytes", AsyncMock(return_value=(payload, "image/png"))) as read:
            for suffix in ("/thumbnail", ""):
                failure = await self.json("GET", f"/api/images/{row['id']}{suffix}?artwork={ref}", status=503)
                self.assertEqual(failure["store"], "history")
            await self.json("POST", "/api/input-images/from-history",
                            {"image_id": row["id"], "artwork": ref}, status=503)
            read.assert_not_awaited()
        self.assertEqual((await self.history.list_images())["total"], 4)

    async def collect(self, method, path, body=None, status=200, **kwargs):
        kwargs.setdefault("headers", {"X-Atelier-Collection": self.collection})
        if path == "/api/artwork-folders/members":
            body = {"artworks": {str(i): self.refs.get(i, self.refs[self.ids[0]]) for i in body["image_ids"]}, **body}
        return await self.json(method, path, body, status=status, **kwargs)

    async def test_removed_cleanup_routes_remain_unavailable(self):
        routes = (("GET", "/api/image-cleanup"), ("PUT", "/api/image-cleanup"),
                  ("POST", "/api/image-cleanup/run"), ("POST", "/api/image-cleanup/leases"))
        for method, path in routes:
            with self.subTest(method=method, path=path):
                response = await self.client.request(method, path)
                self.assertEqual(response.status, 404)
        self.assertEqual((await self.history.list_images())["total"], 3)

    async def test_bare_numeric_urls_and_an_unverified_legacy_output_never_read_a_same_named_file(self):
        image_id = self.ids[0]
        client = self.app[COMFY_KEY]
        with patch.object(client, "image_bytes", AsyncMock(return_value=(b"unrelated", "image/png"))) as read:
            stale = await self.client.get(f"/api/images/{image_id}")
            self.assertEqual(stale.status, 409)
            self.assertEqual((await stale.json())["code"], "artwork_changed")
            record = await self.history.get_image(image_id)
            ref = record["artwork_ref"]
            self.assertEqual(record["original"]["status"], "unverified")
            self.assertEqual(record["filename"], "output-0.png")
            for suffix in ("", "/thumbnail"):
                response = await self.client.get(f"/api/images/{image_id}{suffix}?artwork={ref}")
                self.assertEqual(response.status, 409)
                self.assertEqual((await response.json())["code"], "original_unverified")
            read.assert_not_awaited()
            result = await self.client.delete(f"/api/history/{image_id}?mode=record&artwork={ref}")
            self.assertEqual(result.status, 200, await result.text())
            self.assertTrue((await result.json())["deleted"])
            read.assert_not_awaited()

    async def test_history_retains_source_and_cursor_pagination_with_memberships(self):
        first = await self.json("GET", "/api/history?workbench=single&limit=1")
        self.assertEqual(first["total"], 2)
        self.assertEqual(first["items"][0]["id"], self.ids[1])
        self.assertEqual(first["items"][0]["folder_ids"], [])
        second = await self.json("GET", f"/api/history?workbench=single&limit=1&before_id={first['next_before_id']}")
        self.assertEqual(second["items"][0]["id"], self.ids[0])
        self.assertFalse(second["has_more"])
        await self.json("GET", "/api/history?folder_id=missing", status=404)

    async def test_stale_library_reference_and_same_name_replacement_rejected_for_every_original_use(self):
        filename = "verified.png"
        path = Path(self.temp.name).resolve() / "output" / filename
        path.parent.mkdir()
        path.write_bytes(b"replaced")
        peer = self.app[COMFY_KEY]
        row = await self.history.add_image(
            batch_id="artwork", sequence=4, prompt_id="verified", image={"filename": filename},
            original=original_receipt({"filename": filename}, peer.environment_id, 8, hashlib.sha256(b"original").hexdigest()),
            positive_prompt="", negative_prompt="", sample_seed=1, prompt_seed=1, settings={},
        )
        image_id, ref = row["id"], row["artwork_ref"]
        # The independent intake has already tried (and failed) to verify
        # FakeComfy's initial bytes. Measure only requests made by these API calls.
        await self.app[ARTWORK_PREVIEWS_KEY].idle()
        self.assertEqual((await self.history.get_image(image_id))["preview"]["code"], "changed")
        headers = {"Origin": str(self.client.make_url("/")).rstrip("/")}
        with patch.object(peer, "image_bytes", AsyncMock(return_value=(b"replaced", "image/png"))) as read, \
                patch.object(image_location, "IS_WINDOWS", True), patch.object(image_location, "verify_local_comfy"), \
                patch.object(image_location, "comfy_image_directory", return_value=path.parent), \
                patch.object(image_location, "_select_file") as reveal, \
                patch.object(self.app[IMPORTED_IMAGES_KEY], "add", AsyncMock()) as add:
            for reference, code in (("0" * 32 + ref[32:], "artwork_changed"), (ref, "original_changed")):
                for suffix in ("", "/thumbnail"):
                    failed = await self.json("GET", f"/api/images/{image_id}{suffix}?artwork={reference}", status=409)
                    self.assertEqual(failed["code"], code)
                failed = await self.json("POST", "/api/input-images/from-history",
                                         {"image_id": image_id, "artwork": reference}, status=409)
                self.assertEqual(failed["code"], code)
                failed = await self.json("POST", f"/api/history/{image_id}/reveal?artwork={reference}",
                                         {}, headers=headers, status=409)
                self.assertEqual(failed["code"], code)
                failed = await self.json("DELETE", f"/api/history/{image_id}?mode=file&artwork={reference}",
                                         headers=headers, status=409)
                self.assertEqual(failed["results"][0]["code"], code)
                if code == "artwork_changed":
                    read.assert_not_awaited()
            reveal.assert_not_called()
            add.assert_not_awaited()
        self.assertEqual(path.read_bytes(), b"replaced")
        self.assertEqual((await self.history.get_image(image_id))["artwork_ref"], ref)

    async def test_old_and_new_output_paths_support_view_reveal_favorites_and_independent_deletion(self):
        root = Path(self.temp.name).resolve()
        filename = "144530-s1_00001_.png"
        single = "Comfy Image Atelier/Single/2026-12-11"
        cases = [
            ("single", "AnimaSingle/2026-12-10/abcdef012345", filename),
            ("random", "AnimaRandom/2026-12-10/bcdef0123456", filename),
            ("random", "Comfy Image Atelier/Random/2026-12-11/14-45-30-02", filename),
            ("single", single, filename),
            ("single", single, "144530-s1_00002_.png"),
        ]
        originals = {}
        for sequence, (workbench, subfolder, name) in enumerate(cases, 1):
            path = root / "output" / subfolder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with Image.new("RGB", (2, 2), (sequence, 0, 0)) as image:
                image.save(path)
            record = await self.history.add_image(
                batch_id="artwork", sequence=sequence, prompt_id=f"stored-{sequence}",
                image={"filename": name, "subfolder": subfolder, "type": "output"},
                original=original_receipt({"filename": name, "subfolder": subfolder}, self.app[COMFY_KEY].environment_id,
                                          path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest()),
                positive_prompt="test", negative_prompt="", sample_seed=1, prompt_seed=2,
                settings={"workbench": workbench, "model_profile": "anima"},
            )
            originals[record["id"]] = path
            self.refs[record["id"]] = record["artwork_ref"]

        async def view(request):
            query = request.query
            path = (root / query["type"] / query["subfolder"] / query["filename"]).resolve()
            if path not in originals.values():
                raise web.HTTPNotFound()
            return web.FileResponse(path)

        view_app = web.Application()
        view_app.router.add_get("/view", view)
        folder = (await self.collect("POST", "/api/artwork-folders", {"name": "Mixed"}, status=201))["folder"]["id"]
        await self.collect("POST", "/api/artwork-folders/members", {
            "image_ids": list(originals), "folder_ids": [folder], "action": "add"})
        headers = {"Origin": str(self.client.make_url("/")).rstrip("/")}
        async with TestServer(view_app) as view_server:
            comfy = ComfyClient(str(view_server.make_url("/")).rstrip("/"))
            self.addAsyncCleanup(comfy.close)
            with patch.object(self.app[COMFY_KEY], "image_bytes", comfy.image_bytes), \
                 patch.object(image_location, "IS_WINDOWS", True), patch.object(image_location, "verify_local_comfy"), \
                 patch.object(image_location, "comfy_image_directory", side_effect=lambda stats, kind: root / kind), \
                 patch.object(image_location, "_select_file") as select:
                for image_id, path in originals.items():
                    response = await self.client.get(f"/api/images/{image_id}?artwork={self.refs[image_id]}")
                    self.assertEqual(response.status, 200)
                    self.assertEqual(await response.read(), path.read_bytes())
                    await self.json("POST", f"/api/history/{image_id}/reveal?artwork={self.refs[image_id]}", {}, headers=headers)
                    select.assert_called_with(path)
                deleted_id, deleted_path = originals.popitem()
                result = await self.json("DELETE", f"/api/history/{deleted_id}?mode=file&artwork={self.refs[deleted_id]}", headers=headers)
                self.assertEqual(result["file_deleted_count"], 1)
                self.assertFalse(deleted_path.exists())
        self.assertTrue(all(path.is_file() for path in originals.values()))
        favorites = await self.json("GET", f"/api/history?folder_id={folder}")
        self.assertEqual({item["id"] for item in favorites["items"]}, set(originals))

    async def test_collection_crud_order_memberships_and_recent_history_contract(self):
        self.assertRegex(self.collection, rf"^{self.history.library_id}\.[0-9a-f]{{32}}$")
        self.assertEqual(await self.json("GET", "/api/artwork-folders"),
                         {"folders": [], "total": 0, "collection_id": self.collection})
        first = (await self.collect("POST", "/api/artwork-folders", {"name": "First"}, status=201))["folder"]
        second = (await self.collect("POST", "/api/artwork-folders", {"name": "Second"}, status=201))["folder"]
        self.assertFalse(first["is_system"])
        renamed = await self.collect("PATCH", f"/api/artwork-folders/{first['id']}", {"name": "Renamed"})
        self.assertEqual(renamed["folder"]["name"], "Renamed")
        ordered = await self.collect("POST", "/api/artwork-folders/reorder", {"folder_ids": [second["id"], first["id"]]})
        self.assertEqual([item["id"] for item in ordered["folders"]], [second["id"], first["id"]])
        folders = [first["id"], second["id"]]
        await self.collect("POST", "/api/artwork-folders/members", {"image_ids": self.ids[1:], "folder_ids": folders, "action": "add"})
        result = await self.collect("POST", "/api/artwork-folders/members", {"image_ids": self.ids[:1], "folder_ids": folders, "action": "add"})
        self.assertEqual(result["changed_count"], 2)
        self.assertEqual(result["items"], [{"id": self.ids[0], "folder_ids": sorted(folders)}])
        listing = await self.json("GET", f"/api/history?folder_id={first['id']}&limit=2")
        self.assertEqual([item["id"] for item in listing["items"]], [self.ids[0], self.ids[2]])
        self.assertIsNone(listing["next_before_id"])
        self.assertTrue(listing["has_more"])
        last = await self.json("GET", f"/api/history?folder_id={first['id']}&limit=2&page=2")
        self.assertEqual([item["id"] for item in last["items"]], [self.ids[1]])
        filtered = await self.json("GET", f"/api/history?folder_id={first['id']}&workbench=single")
        self.assertEqual([item["id"] for item in filtered["items"]], self.ids[:2])
        await self.json("GET", f"/api/history?folder_id={first['id']}&before_id=3", status=400)
        deleted = await self.collect("DELETE", f"/api/artwork-folders/{first['id']}")
        self.assertEqual(deleted["affected_image_ids"], self.ids)
        self.assertTrue(all(item["folder_ids"] == [second["id"]] for item in deleted["items"]))
        self.assertEqual((await self.json("GET", "/api/history"))["total"], 3)

    async def test_collection_writes_recheck_the_open_library_even_with_current_references(self):
        folders = "/api/artwork-folders"
        folder = (await self.collect("POST", folders, {"name": "Keep"}, status=201))["folder"]["id"]
        before = await self.json("GET", folders)
        db = self.history.path
        db.with_name(f".{db.name}.atelier").write_bytes(b"not the expected library")
        operations = [
            ("POST", folders + "/members", {"image_ids": self.ids, "folder_ids": [folder], "action": "add"}),
            ("POST", folders, {"name": "New"}),
            ("PATCH", f"{folders}/{folder}", {"name": "Renamed"}),
            ("POST", folders + "/reorder", {"folder_ids": [folder]}),
            ("DELETE", f"{folders}/{folder}", None),
        ]
        for method, url, body in operations:
            error = await self.collect(method, url, body, status=503)
            self.assertEqual(error["store"], "history")
        self.assertEqual(before, await self.json("GET", folders))
        self.assertEqual((await self.json("GET", f"/api/history?folder_id={folder}"))["total"], 0)

    async def test_reused_image_ids_cannot_add_or_remove_other_artworks_even_in_a_batch(self):
        folders = "/api/artwork-folders"
        folder = (await self.collect("POST", folders, {"name": "Keep"}, status=201))["folder"]["id"]
        body = {"image_ids": self.ids, "folder_ids": [folder], "action": "add"}
        await self.json("POST", folders + "/members", body, status=409,
                        headers={"X-Atelier-Collection": self.collection})
        result = await self.collect("POST", folders + "/members", body)
        saved = {str(i): self.refs[i] for i in self.ids}
        self.assertEqual(result["artworks"], saved)

        def restored():
            self.history.connection.execute("UPDATE images SET work_id=? WHERE id=?", ("f" * 32, self.ids[1]))
            self.history.connection.commit()

        await self.history._call(restored)
        query = await self.json("POST", folders + "/members/query", {"image_ids": self.ids})
        self.assertNotEqual(query["artworks"][str(self.ids[1])], saved[str(self.ids[1])])
        for action, count in (("remove", 3), ("add", 0)):
            change = {**body, "action": action}
            for supplied in (saved, {}, None):
                failure = await self.collect("POST", folders + "/members",
                                             {**change, "artworks": supplied}, status=409)
                self.assertEqual(failure["code"], "artwork_changed")
                self.assertEqual((await self.json("GET", folders))["total"], count)
            valid = await self.collect("POST", folders + "/members", {**change, "artworks": query["artworks"]})
            self.assertEqual(valid["changed_count"], 3)

    async def test_folders_reject_another_library_or_ambiguous_header_and_recheck_delete_after_restart(self):
        path = "/api/artwork-folders"
        header = "X-Atelier-Collection"
        token = self.collection
        wrong = "f" * 32 + "." + "d" * 32
        for headers in ({}, {header: wrong}, {header: token + " " + token},
                        [(header, token), (header, token)]):
            await self.json("POST", path, {"name": "Stale"}, status=409, headers=headers)
        for extra in ({"Origin": "https://other.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            await self.json("POST", path, {"name": "Foreign"}, status=403, headers={header: token, **extra})
        self.assertEqual((await self.json("GET", path))["folders"], [])
        previous = {header: self.history.library_id + "." + "b" * 32}
        folder = (await self.collect("POST", path, {"name": "Same"}, status=201, headers=previous))["folder"]["id"]
        body = {"image_ids": self.ids, "folder_ids": [folder], "action": "add"}
        await self.collect("POST", path + "/members", body, headers=previous)
        for method, suffix, payload in (
            ("POST", "/reorder", {"folder_ids": [folder]}), ("PATCH", "/" + folder, {"name": "Other"}),
            ("DELETE", "/" + folder, None), ("POST", "/members", {**body, "action": "remove"}),
        ):
            await self.collect(method, path + suffix, payload, headers={header: wrong}, status=409)
        await self.collect("DELETE", path + "/" + folder, headers=previous, status=409)
        current = await self.json("GET", path)
        self.assertEqual((current["total"], current["folders"][0]["name"]), (3, "Same"))
        deleted = await self.collect("DELETE", path + "/" + folder)
        self.assertEqual(deleted["artworks"], {str(i): self.refs[i] for i in self.ids})

    async def test_collection_input_validation_and_atomic_conflicts(self):
        folder = (await self.collect("POST", "/api/artwork-folders", {"name": "Folder"}, status=201))["folder"]["id"]
        for name in ("folder", "", "x" * 81, "bad\nname", None):
            await self.collect("POST", "/api/artwork-folders", {"name": name}, status=400)
        await self.collect("POST", "/api/artwork-folders", {"name": "Extra", "path": "x"}, status=400)
        for body in ({"image_ids": self.ids, "folder_ids": [folder]},
                     {"image_ids": [True], "folder_ids": [folder], "action": "add"},
                     {"image_ids": self.ids, "folder_ids": [], "action": "add"},
                     {"image_ids": self.ids, "folder_ids": [folder], "action": "clear"}):
            await self.collect("POST", "/api/artwork-folders/members", body, status=400)
        failure = await self.collect("POST", "/api/artwork-folders/members", {
            "image_ids": [*self.ids, 9999], "folder_ids": [folder, "gone"], "action": "add"}, status=409)
        self.assertEqual(failure["code"], "artwork_collection_changed")
        self.assertEqual(failure["missing_image_ids"], [9999])
        self.assertEqual(failure["missing_folder_ids"], ["gone"])
        self.assertEqual((await self.json("GET", "/api/artwork-folders"))["total"], 0)
        await self.collect("POST", "/api/artwork-folders/reorder", {"folder_ids": [folder, folder]}, status=400)
        mismatch = await self.collect("POST", "/api/artwork-folders/reorder", {"folder_ids": []}, status=409)
        self.assertEqual(mismatch["current_folder_ids"], [folder])
        await self.collect("DELETE", "/api/artwork-folders/missing", status=404)

    async def test_read_only_collections_keep_reads_and_reject_all_mutations(self):
        folder = (await self.collect("POST", "/api/artwork-folders", {"name": "Folder"}, status=201))["folder"]["id"]
        self.history._protect_storage("test protection")
        await self.json("GET", "/api/artwork-folders")
        await self.json("GET", f"/api/history?folder_id={folder}")
        await self.json("POST", "/api/artwork-folders/members/query", {"image_ids": self.ids})
        for method, path, body in (
            ("POST", "/api/artwork-folders", {"name": "New"}),
            ("PATCH", f"/api/artwork-folders/{folder}", {"name": "Rename"}),
            ("DELETE", f"/api/artwork-folders/{folder}", None),
            ("POST", "/api/artwork-folders/reorder", {"folder_ids": [folder]}),
            ("POST", "/api/artwork-folders/members", {"image_ids": self.ids, "folder_ids": [folder], "action": "add"}),
        ):
            await self.json(method, path, body, status=503)

    async def test_membership_query_is_authoritative_read_only_and_reports_missing_images(self):
        folder = (await self.collect("POST", "/api/artwork-folders", {"name": "Folder"}, status=201))["folder"]["id"]
        await self.collect("POST", "/api/artwork-folders/members", {"image_ids": self.ids[:1], "folder_ids": [folder], "action": "add"})
        before = (await self.history._call(lambda: self.history.connection.total_changes))
        result = await self.json("POST", "/api/artwork-folders/members/query", {"image_ids": [self.ids[1], 9999, self.ids[0], self.ids[0]]})
        self.assertEqual(result["items"], [{"id": self.ids[1], "folder_ids": []}, {"id": self.ids[0], "folder_ids": [folder]}])
        self.assertEqual(result["missing_image_ids"], [9999])
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["folders"][0]["id"], folder)
        empty = await self.json("POST", "/api/artwork-folders/members/query", {"image_ids": []})
        self.assertEqual(empty["items"], [])
        self.assertEqual(empty["missing_image_ids"], [])
        self.assertEqual(await self.history._call(lambda: self.history.connection.total_changes), before)
        for body in ({}, {"image_ids": None}, {"image_ids": [True]}, {"image_ids": [0]},
                     {"image_ids": [2**63]}, {"image_ids": [1.0]}, {"image_ids": ["1"]},
                     {"image_ids": self.ids, "action": "remove"}):
            await self.json("POST", "/api/artwork-folders/members/query", body, status=400)

    async def test_single_record_delete_and_missing_record(self):
        payload = await self.json("DELETE", f"/api/history/{self.ids[0]}?mode=record&artwork={self.refs[self.ids[0]]}")
        self.assertTrue(payload["deleted"])
        self.assertEqual(payload["deleted_count"], 1)
        self.assertEqual(payload["file_deleted_count"], 0)
        self.assertEqual((await self.history.list_images())["total"], 2)
        await self.json("DELETE", f"/api/history/{self.ids[0]}", status=404)

    async def test_batch_record_delete_updates_favorites_and_accepts_missing_ids(self):
        folder = (await self.collect("POST", "/api/artwork-folders", {"name": "Folder"}, status=201))["folder"]["id"]
        await self.collect("POST", "/api/artwork-folders/members", {
            "image_ids": self.ids, "folder_ids": [folder], "action": "add"})
        payload = await self.json("POST", "/api/history/delete", {
            "image_ids": [self.ids[2], 9999, self.ids[0], self.ids[2]], "mode": "record",
            "artworks": {self.ids[0]: self.refs[self.ids[0]], self.ids[2]: self.refs[self.ids[2]], 9999: self.refs[self.ids[1]]}})
        self.assertEqual(payload["mode"], "record")
        self.assertEqual([item["id"] for item in payload["results"]], [self.ids[2], 9999, self.ids[0]])
        self.assertEqual([item["code"] for item in payload["results"]], ["deleted", "already_missing", "deleted"])
        self.assertEqual((payload["deleted_count"], payload["success_count"], payload["failed_count"], payload["file_deleted_count"]),
                         (2, 3, 0, 0))
        self.assertEqual([item["id"] for item in (await self.json("GET", "/api/history"))["items"]], [self.ids[1]])
        favorites = await self.json("GET", "/api/artwork-folders")
        self.assertEqual(favorites["total"], 1)
        self.assertEqual(favorites["folders"][0]["count"], 1)
        repeated = await self.json("POST", "/api/history/delete", {"image_ids": [self.ids[0]], "mode": "record",
                                                                            "artworks": {self.ids[0]: self.refs[self.ids[0]]}})
        self.assertEqual((repeated["deleted_count"], repeated["success_count"], repeated["failed_count"]), (0, 1, 0))

    async def test_batch_delete_rejects_invalid_body_ids_modes_and_paths_before_mutation(self):
        invalid_bodies = [{}, {"image_ids": self.ids}, {"mode": "record"},
                          {"image_ids": self.ids, "mode": "record", "path": "C:/image.png"}]
        invalid_bodies.extend({"image_ids": ids, "mode": "record"} for ids in
                              (None, [], {}, "1", [self.ids[0], True], [self.ids[0], "2"],
                               [self.ids[0], 2.0], [self.ids[0], 0], [self.ids[0], -1], [self.ids[0], 2**63]))
        invalid_bodies.extend({"image_ids": self.ids, "mode": mode} for mode in (None, [], {}, True, "wipe"))
        service, comfy = self.app[ARTWORK_DELETION_KEY], self.app[COMFY_KEY]
        with patch.object(service, "delete_many", new=AsyncMock()) as deletion, \
                patch.object(comfy, "status", new=AsyncMock()) as status:
            for body in invalid_bodies:
                with self.subTest(body=body):
                    await self.json("POST", "/api/history/delete", body, status=400)
            for query in ("path=x", "mode=record"):
                await self.json("POST", f"/api/history/delete?{query}",
                                {"image_ids": self.ids, "mode": "record"}, status=400)
            deletion.assert_not_awaited()
            status.assert_not_awaited()
        self.assertEqual((await self.history.list_images())["total"], 3)

    async def test_batch_file_delete_requires_same_origin_and_reports_partial_result_with_200(self):
        service, comfy = self.app[ARTWORK_DELETION_KEY], self.app[COMFY_KEY]
        payload = {"mode": "file", "results": [
            {"id": self.ids[0], "record_deleted": True, "file_deleted": True,
             "file_missing": False, "code": "deleted", "error": ""},
            {"id": self.ids[1], "record_deleted": False, "file_deleted": False,
             "file_missing": False, "code": "file_shared", "error": "其他作品仍引用原图"}],
            "deleted_count": 1, "success_count": 1, "failed_count": 1, "file_deleted_count": 1}
        body = {"image_ids": [*self.ids[:2], self.ids[0]], "mode": "file",
                "artworks": {i: self.refs[i] for i in self.ids[:2]}}
        origin = str(self.client.make_url("/")).rstrip("/")
        with patch.object(service, "delete_many", new=AsyncMock(return_value=payload)) as deletion, \
                patch.object(comfy, "status", new=AsyncMock(return_value={"system": {}})) as status:
            await self.json("POST", "/api/history/delete", body, status=403)
            await self.json("POST", "/api/history/delete", body,
                            headers={"Origin": origin, "X-Forwarded-For": "127.0.0.1"}, status=403)
            deletion.assert_not_awaited()
            status.assert_not_awaited()
            result = await self.json("POST", "/api/history/delete", body, headers={"Origin": origin})
            self.assertEqual(result, payload)
            status.assert_awaited_once()
            deletion.assert_awaited_once()
            self.assertEqual(deletion.await_args.args[:2], (self.ids[:2], "file"))
            self.assertEqual(deletion.await_args.kwargs["stats"], {"system": {}})

    async def test_batch_storage_protection_during_processing_keeps_completed_response(self):
        service = self.app[ARTWORK_DELETION_KEY]
        original = service._delete
        def protect_after_first(*args):
            result = original(*args)
            self.history._protect_storage("test protection during batch")
            return result
        with patch.object(service, "_delete", side_effect=protect_after_first):
            result = await self.json("POST", "/api/history/delete", {"image_ids": self.ids, "mode": "record",
                                                                        "artworks": self.refs})
        self.assertEqual([item["code"] for item in result["results"]], ["deleted", "storage_read_only", "storage_read_only"])
        self.assertEqual((result["deleted_count"], result["failed_count"]), (1, 2))
        self.assertEqual((await self.history.list_images())["total"], 2)

    async def test_single_delete_rejects_paths_and_invalid_modes(self):
        for query in ("mode=wipe", "path=C:/file.png", "mode=file&path=x"):
            await self.json("DELETE", f"/api/history/{self.ids[0]}?{query}", status=400)
        self.assertEqual((await self.history.list_images())["total"], 3)

    async def test_file_mode_requires_same_origin_direct_local_request(self):
        service = self.app[ARTWORK_DELETION_KEY]
        result = {"results": [{"id": self.ids[0], "record_deleted": False,
                               "file_deleted": False, "file_missing": False, "code": "file_shared",
                               "error": "其他作品仍引用原图"}], "deleted_count": 0, "failed_count": 1}
        path = f"/api/history/{self.ids[0]}?mode=file&artwork={self.refs[self.ids[0]]}"
        with patch.object(service, "delete", new=AsyncMock(return_value=result)) as deletion:
            await self.json("DELETE", path, status=403)
            deletion.assert_not_awaited()
            origin = str(self.client.make_url("/")).rstrip("/")
            await self.json("DELETE", path,
                            headers={"Origin": origin, "X-Forwarded-For": "127.0.0.1"}, status=403)
            deletion.assert_not_awaited()
            returned = await self.json("DELETE", path, headers={"Origin": origin}, status=409)
            self.assertEqual(returned["results"][0]["code"], "file_shared")
            self.assertFalse(returned["deleted"])
            deletion.assert_awaited_once()
            self.assertEqual(deletion.await_args.args[:2], (self.ids[0], "file"))

    async def upload(self, kind):
        buffer = io.BytesIO()
        with Image.new("RGB", (24, 20), "green") as image:
            image.save(buffer, format="PNG")
        form = FormData()
        form.add_field("image", buffer.getvalue(), filename="test.png", content_type="image/png")
        return await self.client.post(f"/api/{kind}-images", data=form)

    async def test_imported_image_upload_and_read_do_not_create_cleanup_tables(self):
        for kind in ("input", "prompt"):
            response = await self.upload(kind)
            self.assertEqual(response.status, 201)
            item = await response.json()
            saved = await self.json("GET", f"/api/{kind}-images/{item['id']}")
            self.assertEqual(saved["id"], item["id"])
            content = await self.client.get(f"/api/{kind}-images/{item['id']}/image")
            self.assertEqual(content.status, 200)
            self.assertTrue((await content.read()).startswith(b"\x89PNG"))
        names = await self.history._call(lambda: {row[0] for row in self.history.connection.execute("SELECT name FROM sqlite_master")})
        self.assertTrue(names.isdisjoint({"managed_image_files", "image_draft_leases", "image_cleanup_settings"}))
        self.assertIsNotNone(self.app[IMPORTED_IMAGES_KEY])

    async def test_read_only_creative_store_blocks_upload_but_keeps_images_and_history_readable(self):
        item = await (await self.upload("input")).json()
        self.app[CREATIVE_KEY]._protect_storage("test protection")
        self.assertEqual((await self.upload("input")).status, 503)
        self.assertEqual((await self.upload("prompt")).status, 503)
        await self.json("GET", f"/api/input-images/{item['id']}")
        self.assertEqual((await self.client.get(f"/api/input-images/{item['id']}/image")).status, 200)
        self.assertEqual((await self.json("GET", "/api/history"))["total"], 3)

    async def test_read_only_history_blocks_delete_and_generation_but_allows_creative_upload(self):
        self.history._protect_storage("test protection")
        uploaded = await self.upload("input")
        self.assertEqual(uploaded.status, 201)
        item = await uploaded.json()
        prompt = await self.upload("prompt")
        self.assertEqual(prompt.status, 201)
        self.assertEqual((await self.client.get((await prompt.json())["image_url"])).status, 200)
        await self.json("POST", "/api/batches", {"count": 1}, status=503)
        await self.json("DELETE", f"/api/history/{self.ids[0]}", status=503)
        with patch.object(self.app[COMFY_KEY], "status", new=AsyncMock()) as status:
            for mode in ("record", "file"):
                await self.json("POST", "/api/history/delete", {"image_ids": self.ids, "mode": mode}, status=503)
            status.assert_not_awaited()
        await self.json("GET", f"/api/input-images/{item['id']}")
        self.assertEqual((await self.client.get(f"/api/input-images/{item['id']}/image")).status, 200)


if __name__ == "__main__":
    unittest.main()
