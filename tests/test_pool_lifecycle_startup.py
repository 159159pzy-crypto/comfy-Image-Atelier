"""Old journals are recovered into an explicit local import, never replayed to the plugin."""
import asyncio
import copy
import hashlib
import json
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from anima_webui.catalog import PromptCatalog
from anima_webui.comfy import ComfyError
from anima_webui.custom_prompts import CHARACTER_FIELDS, CUSTOM_DATA_VERSION, CustomPromptStore
from anima_webui.favorites import FavoritesExtensionStore, FavoritesService, favorite_key
from anima_webui.pool_lifecycle import PoolLifecycleService
from anima_webui.history import HistoryStore
from anima_webui.server import CUSTOM_PROMPTS_KEY, FAVORITES_KEY, create_app
from test_server import APP_DIR, FakeComfy, _write_fake_tools


class SwitchableComfy(FakeComfy):
    offline = False

    async def verify_environment(self, expected=None):
        if self.offline:
            raise ComfyError("temporarily offline")
        if not self.environment_id or self.environment_id != expected:
            raise ComfyError("无法核实原环境")
        return self.environment_id

    async def favorites(self):
        if self.offline:
            raise ComfyError("temporarily offline")
        return await super().favorites()

    async def save_favorites(self, payload):
        if self.offline:
            raise ComfyError("temporarily offline")
        return await super().save_favorites(payload)


def prepare(root: Path):
    HistoryStore(root / "history.sqlite3", recover=False).close_unstarted()
    tools = _write_fake_tools(root)
    catalog = PromptCatalog(APP_DIR, tools)
    custom = CustomPromptStore(root / "custom_prompts.json", catalog)
    extension = FavoritesExtensionStore(root / "favorite_extensions.json")
    comfy = SwitchableComfy()
    favorites = {"anima": FavoritesService(comfy, catalog, extension)}
    lifecycle = PoolLifecycleService(root, custom, favorites)
    return SimpleNamespace(root=root, tools=tools, custom=custom,
                           extension=extension, comfy=comfy, lifecycle=lifecycle)


async def leave_pending(world, section="pose"):
    profile = "anima"
    saved = await world.lifecycle.save_text(profile, section, {"title": "Old", "text": "old text"})
    before = (await world.lifecycle._read_favorites(profile, [section]))[section]
    after = copy.deepcopy(before)
    after["items"][0]["customContent"] = "uncommitted new text"
    if section == "expression":
        await world.extension.save(after, profile, section)
    else:
        await world.comfy.save_favorites({section: after})
    source = world.custom
    source_bytes = source.path.read_bytes()
    journal = world.lifecycle._journal(profile)
    journal.write_text(json.dumps({
        "version": 1, "id": f"pending-{profile}", "profile": profile,
        "environment_id": world.comfy.environment_id,
        "before_hash": hashlib.sha256(source_bytes).hexdigest(),
        "after_hash": hashlib.sha256(b"source write never happened").hexdigest(),
        "commit_decided": False,
        "favorites": {section: [{"key": favorite_key(section, before["items"][0]),
                                  "before": before["items"][0], "after": after["items"][0]}]},
    }), encoding="utf-8")
    return SimpleNamespace(saved=saved, before=before, source=source, source_bytes=source_bytes, journal=journal)


async def import_snapshot(client, section, status=200):
    url = f"/api/favorites/{section}/legacy-import"
    response = await client.post(url, json={"action": "preview"})
    data = await response.json()
    assert response.status == status, data
    if status == 200:
        response = await client.post(url, json={"action": "apply", "token": data["token"]})
        assert response.status == 200, await response.text()
        return (await (await client.get(f"/api/favorites/{section}")).json())["items"]
    return data


@pytest.mark.parametrize("section", ["pose", "expression"])
def test_old_journal_is_reconciled_only_inside_the_confirmed_import(tmp_path, section):
    async def run():
        world = prepare(tmp_path)
        pending = await leave_pending(world, section)
        original = pending.journal.read_bytes()
        plugin = copy.deepcopy(world.comfy.favorites_data)
        app = create_app(app_dir=APP_DIR, comfy=world.comfy, data_dir=tmp_path, anima_tools_dir=world.tools)
        with patch.object(world.comfy, "save_favorites", wraps=world.comfy.save_favorites) as write:
            async with TestClient(TestServer(app)) as client:
                assert not app[FAVORITES_KEY].expression_store.get("anima", section)["items"]
                assert await import_snapshot(client, section) == pending.before["items"]
                assert await import_snapshot(client, section) == pending.before["items"]
                assert pending.journal.read_bytes() == original
                assert pending.source.path.read_bytes() == pending.source_bytes
                assert world.comfy.favorites_data == plugin
                write.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("source", [None, "different-install"])
def test_unproven_journal_is_isolated_even_at_same_comfy_address(tmp_path, source):
    async def run():
        world = prepare(tmp_path)
        pending = await leave_pending(world)
        value = json.loads(pending.journal.read_bytes())
        value.pop("environment_id", None)
        if source:
            value["environment_id"] = source
        raw = json.dumps(value).encode()
        pending.journal.write_bytes(raw)
        with patch.object(world.comfy, "favorites", wraps=world.comfy.favorites) as read, \
                patch.object(world.comfy, "save_favorites", wraps=world.comfy.save_favorites) as write:
            app = create_app(app_dir=APP_DIR, comfy=world.comfy, data_dir=tmp_path, anima_tools_dir=world.tools)
            async with TestClient(TestServer(app)) as client:
                assert (await client.get("/api/config")).status == 200
                assert (await client.get("/api/custom-prompts?section=pose")).status == 200
                payload = await import_snapshot(client, "pose", status=503)
                assert payload["recovery_required"] and "环境" in payload["error"]
                assert (await (await client.get("/api/favorites/pose")).json())["items"] == []
                assert pending.journal.read_bytes() == raw
                assert pending.source.path.read_bytes() == pending.source_bytes
                read.assert_not_awaited()
                write.assert_not_awaited()
    asyncio.run(run())


def test_recovery_requires_live_proof_even_when_the_cached_identity_matches(tmp_path):
    async def run():
        world = prepare(tmp_path)
        pending = await leave_pending(world)
        with patch.object(world.comfy, "verify_environment", side_effect=ComfyError("身份已变化")) as verify, \
                patch.object(world.comfy, "favorites", wraps=world.comfy.favorites) as read:
            result = await world.lifecycle.recover_pending()
            verify.assert_awaited_once_with(world.comfy.environment_id)
            read.assert_not_awaited()
            assert result["anima"]["recovery_required"] and pending.journal.exists()
    asyncio.run(run())


def test_recovery_never_compensates_a_replacement_environment(tmp_path):
    async def run():
        world = prepare(tmp_path)
        pending = await leave_pending(world)
        original = pending.journal.read_bytes()
        favorites = world.comfy.favorites

        async def switch_during_read():
            result = await favorites()
            world.comfy.environment_id = "replacement"
            return result

        with patch.object(world.comfy, "favorites", side_effect=switch_during_read), \
                patch.object(world.comfy, "save_favorites", wraps=world.comfy.save_favorites) as write:
            result = await world.lifecycle.recover_pending()
            write.assert_not_awaited()
            assert result["anima"]["recovery_required"] and "环境" in result["anima"]["error"]
            assert pending.journal.read_bytes() == original
    asyncio.run(run())


def test_offline_recovery_does_not_block_motifs_or_config(tmp_path, caplog):
    async def run():
        world = prepare(tmp_path)
        anima = await leave_pending(world)
        world.comfy.offline = True
        app = create_app(app_dir=APP_DIR, comfy=world.comfy, data_dir=tmp_path, anima_tools_dir=world.tools)
        async with TestClient(TestServer(app)) as client:
            assert anima.journal.exists()
            assert "anima" in caplog.text and "隔离" in caplog.text
            config = await (await client.get("/api/config")).json()
            assert any("隔离" in warning for warning in config["warnings"])
            assert (await client.get("/api/krea-motifs")).status == 200
            for endpoint in ("/api/favorites/pose", "/api/pools/pose?collection=__all__",
                             "/api/custom-prompts?section=pose", "/api/custom-groups/pose"):
                assert (await client.get(endpoint)).status == 200
            assert "temporarily offline" in (await import_snapshot(client, "pose", status=503))["error"]
            assert anima.source.path.read_bytes() == anima.source_bytes
            world.comfy.offline = False
            assert await import_snapshot(client, "pose") == anima.before["items"]
            assert anima.journal.exists()
            assert world.comfy.favorites_data["pose"] != anima.before
    asyncio.run(run())


@pytest.mark.parametrize("legacy_source", [False, True])
def test_startup_leaves_retired_sources_and_favorites_untouched(tmp_path, legacy_source):
    async def run():
        world = prepare(tmp_path)
        legacy = {"groups": [{"id": "default", "name": "Default"}], "items": [
            {"id": "legacy-favorite", "title": "Legacy", "text": "old prose", "groupIds": ["default"]},
        ]}
        world.extension.path.write_text(json.dumps({"version": 3, "profiles": {"krea2": {"prompt": legacy}}}), encoding="utf-8")
        favorite_bytes = world.extension.path.read_bytes()
        source = tmp_path / "prompt_pools.json"
        journal = tmp_path / "favorites-lifecycle-krea2.json"
        if legacy_source:
            source.write_bytes(b"retired pool bytes")
            journal.write_bytes(b"retired journal bytes")
        app = create_app(app_dir=APP_DIR, comfy=world.comfy, data_dir=tmp_path, anima_tools_dir=world.tools)
        async with TestClient(TestServer(app)) as client:
            assert (await client.get("/api/prompt-pools")).status == 404
            assert world.extension.path.read_bytes() == favorite_bytes
            if legacy_source:
                assert source.read_bytes() == b"retired pool bytes"
                assert journal.read_bytes() == b"retired journal bytes"
            else:
                assert not source.exists() and not journal.exists()
    asyncio.run(run())


async def leave_v4_character_journal(world, committed):
    """Represent either durable side of an interrupted pre-upgrade transaction."""
    await world.lifecycle.save_text("anima", "character", {"title": "Custom Alpha", "text": "alpha, series"})
    before = (await world.lifecycle._read_favorites("anima", ["character"]))["character"]
    after = copy.deepcopy(before)
    after["items"][0]["customContent"] = "series, alpha, white shirt"
    original = json.loads(world.custom.path.read_text(encoding="utf-8"))
    original["version"] = 4
    for item in original["items"]:
        for key in CHARACTER_FIELDS:
            item.pop(key, None)
    changed = copy.deepcopy(original)
    changed["items"][0]["prompt"] = "series, alpha, white shirt"
    before_bytes = json.dumps(original).encode()
    after_bytes = json.dumps(changed).encode()
    source_bytes = after_bytes if committed else before_bytes
    world.custom.path.write_bytes(source_bytes)
    # Force recovery to actually apply the journal, rather than only remove it.
    await world.comfy.save_favorites({"character": before if committed else after})
    journal = world.lifecycle._journal("anima")
    journal.write_text(json.dumps({
        "version": 1, "id": "pending-v4", "profile": "anima",
        "environment_id": world.comfy.environment_id,
        "before_hash": hashlib.sha256(before_bytes).hexdigest(),
        "after_hash": hashlib.sha256(after_bytes).hexdigest(), "commit_decided": committed,
        "favorites": {"character": [{"key": favorite_key("character", before["items"][0]),
                                       "before": before["items"][0], "after": after["items"][0]}]},
    }), encoding="utf-8")
    return SimpleNamespace(source_bytes=source_bytes, journal=journal, before=before, after=after)


@pytest.mark.parametrize("committed", [False, True])
def test_v4_migration_recovers_both_journal_endpoints_without_rewriting_source(tmp_path, committed):
    async def run():
        world = prepare(tmp_path)
        pending = await leave_v4_character_journal(world, committed)
        app = create_app(app_dir=APP_DIR, comfy=world.comfy, data_dir=tmp_path, anima_tools_dir=world.tools)
        store = app[CUSTOM_PROMPTS_KEY]
        raw = pending.journal.read_bytes()
        original = copy.deepcopy(world.comfy.favorites_data)
        async with TestClient(TestServer(app)) as client:
            assert (await import_snapshot(client, "character")) == (pending.after if committed else pending.before)["items"]
            assert pending.journal.read_bytes() == raw and store.path.read_bytes() == pending.source_bytes
            assert world.comfy.favorites_data == original
            assert not store.migration_pending and not store.storage_status()["read_only"]
            migrated = json.loads(store.documents.read("custom"))
            assert migrated["version"] == CUSTOM_DATA_VERSION
            assert migrated["items"][0]["character_status"] == "ready"
            assert migrated["items"][0]["prompt"] == ("series, alpha, white shirt" if committed else "alpha, series")
            assert store.path.read_bytes() == pending.source_bytes
            # A later explicit edit and reload must retain the post-recovery v5
            # classification instead of falling back to journal-era metadata.
            item = store.items[0]
            parts = copy.deepcopy(item["character_parts"])
            for part in parts:
                part["source"] = "manual"
            (view,) = (await (await client.get("/api/custom-prompts?section=character")).json())["items"]
            edited = await client.put("/api/custom-prompts/" + item["id"], json={
                "title": "Reviewed", "character_parts": parts, "entry_revision": view["entry_revision"]})
            assert edited.status == 200, await edited.text()
            store.reload()
            assert store.load_trusted and store.items[0]["title"] == "Reviewed"
            assert all(part["source"] == "manual" for part in store.items[0]["character_parts"])
            assert store.path.read_bytes() == pending.source_bytes
    asyncio.run(run())


def test_failed_v4_import_preserves_source_and_does_not_block_local_reads(tmp_path):
    async def run():
        world = prepare(tmp_path)
        pending = await leave_v4_character_journal(world, False)
        world.comfy.offline = True
        app = create_app(app_dir=APP_DIR, comfy=world.comfy, data_dir=tmp_path, anima_tools_dir=world.tools)
        store = app[CUSTOM_PROMPTS_KEY]
        async with TestClient(TestServer(app)) as client:
            assert pending.journal.exists()
            assert store.path.read_bytes() == pending.source_bytes
            assert not list(tmp_path.glob("custom_prompts.json.pre-v5*.bak"))
            assert (await client.get("/api/custom-prompts?section=character")).status == 200
            await import_snapshot(client, "character", status=503)
            assert store.path.read_bytes() == pending.source_bytes
            assert (await (await client.get("/api/favorites/character")).json())["items"] == []
            world.comfy.offline = False
            assert await import_snapshot(client, "character") == pending.before["items"]
            assert pending.journal.exists() and not store.migration_pending
            assert store.path.read_bytes() == pending.source_bytes
            assert json.loads(store.documents.read("custom"))["version"] == CUSTOM_DATA_VERSION
    asyncio.run(run())
