import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from anima_webui.favorites import FavoritesExtensionStore
from anima_webui.local_pools import LocalPools
from anima_webui.pool_lifecycle import PoolLifecycleError
from anima_webui.server import CUSTOM_PROMPTS_KEY, create_app
from test_server import APP_DIR, FakeComfy, _write_fake_tools


class ProfileFavoritesApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.comfy = FakeComfy()
        self.app = create_app(
            app_dir=APP_DIR, data_dir=self.root / "data", comfy=self.comfy,
            anima_tools_dir=_write_fake_tools(self.root),
        )
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def test_anima_text_is_retryable_and_merges_groups_without_renaming_source(self):
        groups = []
        for name in ("First", "Second"):
            response = await self.client.post("/api/favorites/pose/groups", json={"name": name})
            groups.append((await response.json())["group"]["id"])
        body = {"title": "Standing memo", "subtitle": "Rainy pose", "text": " Standing in rain ", "groupIds": groups[:1]}
        first = await self.client.post("/api/favorites/pose/text", json=body)
        self.assertEqual(first.status, 200)
        first = await first.json()
        self.assertEqual(first["model_profile"], "anima")
        body.update(title="New favorite name", groupIds=groups[1:], text="standing in rain")
        second = await self.client.post("/api/favorites/pose/text?model_profile=anima", json=body)
        second = await second.json()
        self.assertEqual(second["item_id"], first["item_id"])
        self.assertFalse(second["created"])
        self.assertEqual(len(second["items"]), 1)
        self.assertEqual(second["items"][0]["groupIds"], groups)
        self.assertEqual(second["items"][0]["nickname"], "Standing memo")
        custom = self.app[CUSTOM_PROMPTS_KEY].list("pose")
        self.assertEqual(len(custom), 1)
        self.assertEqual(custom[0]["title"], "Standing memo")
        self.assertEqual(custom[0]["subtitle"], "Rainy pose")
        visible = await (await self.client.get(f"/api/pools/pose?collection={groups[1]}")).json()
        self.assertIn(first["item_id"], [item["id"] for item in visible["items"]])

    async def test_anima_lost_reply_is_confirmed_and_repeated_save_deduplicates(self):
        body = {"title": "Saved word", "text": "standing in rain"}
        original_save = LocalPools.save_text

        async def commit_then_timeout(lifecycle, *args):
            await original_save(lifecycle, *args)
            raise PoolLifecycleError("reply lost", source_committed=True)

        with patch.object(LocalPools, "save_text", commit_then_timeout), \
             patch.object(self.comfy, "save_favorites", side_effect=AssertionError("external write")):
            response = await self.client.post("/api/favorites/pose/text", json=body)
        self.assertEqual(response.status, 503)
        self.assertTrue((await response.json())["source_committed"])
        saved = await (await self.client.get("/api/favorites/pose")).json()
        self.assertEqual(len(saved["items"]), 1)
        response = await self.client.post("/api/favorites/pose/text", json=body)
        confirmed = await response.json()
        self.assertEqual(response.status, 200, confirmed)
        self.assertEqual(confirmed["favoritesSync"]["state"], "complete")
        self.assertEqual(len(self.app[CUSTOM_PROMPTS_KEY].list("pose")), 1)
        self.assertEqual(confirmed["item_id"], saved["items"][0]["id"])
        self.assertEqual(self.comfy.favorites_data["pose"]["items"], [])
        response = await self.client.post("/api/favorites/pose/text", json=body)
        result = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(result["item_id"], confirmed["item_id"])
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(len(self.app[CUSTOM_PROMPTS_KEY].list("pose")), 1)

    async def test_invalid_groups_and_cross_profile_sections_do_not_write(self):
        before = copy.deepcopy(self.comfy.favorites_data)
        for profile in ("anima", "krea2", "moss_image"):
            response = await self.client.post(f"/api/favorites/prompt/text?model_profile={profile}",
                                              json={"title": "Name", "text": "word"})
            self.assertEqual(response.status, 404)
        for path in (
            "/api/favorites/pose/text?model_profile=krea2",
            "/api/favorites/pose/text?model_profile=unknown",
            "/api/favorites/artist/text?model_profile=anima",
        ):
            response = await self.client.post(path, json={"title": "Name", "text": "word"})
            self.assertEqual(response.status, 400, path)
        response = await self.client.post(
            "/api/favorites/pose/text", json={"title": "Name", "text": "word", "groupIds": ["missing"]}
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(self.app[CUSTOM_PROMPTS_KEY].list(), [])
        self.assertEqual(self.comfy.favorites_data, before)
        response = await self.client.get("/api/favorites/artist?model_profile=krea2")
        self.assertEqual(response.status, 400)
        response = await self.client.put(
            "/api/favorites/artist/item?model_profile=krea2", json={"name": "test", "favorite": True}
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(self.comfy.favorites_data, before)

    async def test_duplicate_text_preserves_renamed_favorite(self):
        path = "/api/favorites/pose"
        query = "?model_profile=anima"
        original = await self.client.post(path + "/text" + query, json={"title": "Original", "text": "Same text"})
        item_id = (await original.json())["item_id"]
        updated = await self.client.put(path + "/item" + query, json={"id": item_id, "nickname": "Renamed"})
        self.assertEqual(updated.status, 200)
        repeated = await self.client.post(path + "/text" + query, json={"title": "Accidental title", "text": "SAME TEXT"})
        result = await repeated.json()
        self.assertEqual(result["item_id"], item_id)
        self.assertEqual(result["items"][0]["nickname"], "Renamed")

    async def test_capacity_rejection_happens_before_creating_anima_source(self):
        with patch("anima_webui.favorites.MAX_ITEMS", 1):
            first = await self.client.post("/api/favorites/pose/text", json={"title": "First", "text": "First text"})
            self.assertEqual(first.status, 200)
            second = await self.client.post("/api/favorites/pose/text", json={"title": "Second", "text": "Second text"})
            self.assertEqual(second.status, 400)
            self.assertEqual(len(self.app[CUSTOM_PROMPTS_KEY].list("pose")), 1)
            again = await self.client.post("/api/favorites/pose/text", json={"title": "Alias", "text": "First text"})
            self.assertEqual(again.status, 200)


def test_extension_v1_migrates_with_backup_and_failed_backup_preserves_source(tmp_path):
    original = {"version": 1, "expression": {
        "groups": [{"id": "default", "name": "Default"}],
        "items": [{"id": "custom:one", "nickname": "Keep", "groupIds": ["default"]}],
    }}
    path = tmp_path / "favorites.json"
    path.write_text(json.dumps(original), encoding="utf-8")
    before = path.read_bytes()
    store = FavoritesExtensionStore(path)
    assert store.value["items"][0]["nickname"] == "Keep"
    assert path.with_name(path.name + ".v3.bak").read_bytes() == before
    migrated = json.loads(path.read_text(encoding="utf-8"))
    assert migrated["version"] == 3
    assert migrated["profiles"]["anima"]["expression"]["items"][0]["id"] == "custom:one"

    second = tmp_path / "protected.json"
    second.write_bytes(before)
    with patch("anima_webui.favorites.backup_for_migration", side_effect=PermissionError("locked")):
        protected = FavoritesExtensionStore(second)
    assert protected.value["items"][0]["nickname"] == "Keep"
    assert protected.storage_status()["read_only"]
    assert second.read_bytes() == before


@pytest.mark.parametrize("version", [[], {}, None, "2"])
def test_invalid_extension_version_is_recovered_without_startup_crash(tmp_path, version):
    path = tmp_path / "favorites.json"
    path.write_text(json.dumps({"version": version}), encoding="utf-8")
    before = path.read_bytes()
    store = FavoritesExtensionStore(path)
    assert store.value["items"] == []
    assert store.load_warnings
    assert path.with_name(path.name + ".v3.bak").read_bytes() == before
    assert path.read_bytes() == before
    assert store.storage_status()["read_only"]


def test_source_creation_disk_failure_never_publishes_ghost_item(tmp_path):
    from anima_webui.catalog import PromptCatalog
    from anima_webui.custom_prompts import CustomPromptStore

    catalog = PromptCatalog(APP_DIR, _write_fake_tools(tmp_path))
    path = tmp_path / "custom.json"
    store = CustomPromptStore(path, catalog)
    before = catalog.count("pose")

    async def run():
        with patch.object(store, "_write_text", side_effect=OSError("disk unavailable")):
            with pytest.raises(OSError):
                await store.create_or_reuse({"section": "pose", "title": "Word", "prompt": "new word"})
        assert store.list() == []
        assert catalog.count("pose") == before
        assert not path.exists()
        first, created = await store.create_or_reuse({"section": "pose", "title": "Word", "prompt": "new word"})
        second, repeated = await store.create_or_reuse({"section": "pose", "title": "Alias", "prompt": "NEW WORD"})
        assert created and not repeated
        assert first["id"] == second["id"]

    asyncio.run(run())
