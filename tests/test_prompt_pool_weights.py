import asyncio
import hashlib
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from anima_webui.persistence import StorageReadOnlyError
from anima_webui.pool_entries import normalize_krea_entry
from anima_webui.prompt_pools import PromptPoolStore, parse_prompt_records
from anima_webui.server import PROMPT_POOLS_KEY, create_app
from test_server import APP_DIR


@pytest.mark.parametrize("value", [None, True, False, 0, -1, 101, 1.5, 3.0, "3", [], {}])
def test_weight_rejects_invalid_json(value):
    with pytest.raises(ValueError, match="1-100"):
        normalize_krea_entry({"text": "test", "weight": value})


def test_import_templates_weight_and_atomic_overwrite(tmp_path):
    async def run():
        store = PromptPoolStore(tmp_path / "pools.json")
        for fmt in ("csv", "json"):
            _, _, template = store.template(fmt)
            assert "weight" in template.decode("utf-8")
            assert parse_prompt_records(template.decode("utf-8"), fmt)[0]["weight"] == 1
        preview = store.preview_structured_import(
            "krea2", "prompt,weight\none,100\ntwo,\nthree,invalid", "csv", bundle_name="weights",
        )
        rows = preview["rows"]
        assert [row["item"]["weight"] for row in rows[:2]] == [100, 1]
        assert rows[2]["status"] == "error" and "1-100" in rows[2]["error"]
        await store.commit_structured_import("krea2", rows, bundle_name="weights")
        source, other = store.all_items("krea2")
        assert (source["weight"], other["weight"]) == (100, 1)
        source_id = source["id"]
        assert (await store.ensure_items("krea2", [{"text": "ONE", "weight": 4}]))["items"][0]["weight"] == 100
        preview = store.preview_structured_import("krea2", [{"text": "ONE", "weight": 7}], "json", bundle_name="weights")
        row = {**preview["rows"][0], "action": "overwrite"}
        before = store.path.read_bytes()
        with pytest.raises(ValueError, match="1-100"):
            await store.commit_structured_import("krea2", [row, {"action": "create", "item": {"text": "bad", "weight": 0}}],
                                                 bundle_name="weights")
        assert store.path.read_bytes() == before
        await store.commit_structured_import("krea2", [row], bundle_name="weights")
        assert PromptPoolStore(store.path).resolve_records("krea2", [source_id])[0]["weight"] == 7
    asyncio.run(run())


def test_crud_and_favorite_route_share_authoritative_weight(tmp_path):
    async def run():
        app = create_app(app_dir=APP_DIR, data_dir=tmp_path)
        async with TestClient(TestServer(app)) as client:
            create = await client.post("/api/prompt-pools/items", json={"text": "scene", "weight": 7})
            assert create.status == 201, await create.text()
            item = await create.json()
            assert item["weight"] == 7
            fav_url = "/api/favorites/prompt/text?model_profile=krea2"
            saved = await client.post(fav_url, json={"text": "scene", "title": "Alias", "weight": 3})
            assert saved.status == 200, await saved.text()
            assert (await saved.json())["items"][0]["weight"] == 7
            update = {"id": item["id"], "text": "updated", "title": "Revised"}
            assert (await (await client.put("/api/prompt-pools/items", json=update)).json())["weight"] == 7
            invalid = await client.put("/api/prompt-pools/items", json={**update, "weight": None})
            assert invalid.status == 400
            changed = await client.put("/api/prompt-pools/items", json={**update, "weight": 4})
            assert (await changed.json())["weight"] == 4
            favorites = await (await client.get("/api/favorites/prompt?model_profile=krea2")).json()
            assert [(row["title"], row["weight"]) for row in favorites["items"]] == [("Alias", 4)]
            new_favorite = await client.post(fav_url, json={"text": "another", "title": "New", "weight": 8})
            assert new_favorite.status == 200
            assert app[PROMPT_POOLS_KEY].all_items("krea2")[-1]["weight"] == 8
    asyncio.run(run())


@pytest.mark.parametrize("committed", [False, True])
def test_v4_upgrade_waits_for_favorite_transaction_recovery(tmp_path, committed):
    async def run():
        path = tmp_path / "prompt_pools.json"
        old = {"items": [{"id": "prompt_stable", "text": "Old", "groupIds": ["g"]}],
               "groups": [{"id": "g", "name": "Group", "parentId": None, "kind": "group"}]}
        source = json.dumps({"version": 4, "profiles": {"krea2": old}}).encode()
        path.write_bytes(source)
        source_hash = hashlib.sha256(source).hexdigest()
        other_hash = hashlib.sha256(b"other").hexdigest()
        journal = tmp_path / "favorites-lifecycle-krea2.json"
        journal.write_text(json.dumps({
            "version": 1, "profile": "krea2", "id": "interrupted-v4",
            "before_hash": other_hash if committed else source_hash,
            "after_hash": source_hash if committed else other_hash,
            "commit_decided": committed, "favorites": {},
        }))
        app = create_app(app_dir=APP_DIR, data_dir=tmp_path)
        store = app[PROMPT_POOLS_KEY]
        assert store.migration_pending and store.storage_status()["read_only"]
        with pytest.raises(StorageReadOnlyError):
            await store.create_item("krea2", "wait")
        assert path.read_bytes() == source
        async with TestClient(TestServer(app)):
            assert not journal.exists() and not store.migration_pending
            assert path.with_name(path.name + ".v5.bak").read_bytes() == source
            saved = json.loads(path.read_bytes())
            assert saved["version"] == 5
            assert store.all_items("krea2")[0] == {"id": "prompt_stable", "text": "Old", "title": "Old",
                                                   "subtitle": "", "groupIds": ["g"], "prompt": "Old", "weight": 1}
    asyncio.run(run())
