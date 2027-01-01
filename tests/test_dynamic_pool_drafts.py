"""Pool directory and draft mutations share the same creative transaction."""
from copy import deepcopy
import sqlite3
import unittest

import pytest

from anima_webui import draft_pools, single_drafts
from anima_webui.pool_definitions import BUILTINS, definitions, validate_custom_pools
from anima_webui.prompt_rules import PromptRuleStore
from tests.test_random_drafts import random_draft
from tests import test_single_drafts as single

LIGHT = "pool-" + "d" * 32


def choice(mode):
    return {"mode": mode, "fixed": "text", "count": 1, "numericEdits": {"count": ""},
            "pool": {"mode": "include", "ids": ["old"], "excluded_ids": ["hidden"]}}


@pytest.mark.parametrize("mode", ["pool", "fixed", "off"])
def test_upgrade_detaches_ownership_checksums_and_pending_branches(mode):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    single_drafts._initialize(db)
    head = random_draft()
    head["settings"]["five"]["expression"] = choice(mode)
    text = single.draft("happy, forest")
    text["poolText"] = {"singlePositive": [{"section": "expression", "id": "old", "text": "happy", "start": 0},
                                             {"start": 5, "text": ", "},
                                             {"section": "background", "id": "kept", "text": "forest", "start": 7}]}
    for profile, draft in (("@random", head), ("anima", text)):
        old = single_drafts._encode({"draft": draft, "clocks": {"五池 · 表情 · 档位": [2, "first"]}})
        db.execute("INSERT INTO single_drafts VALUES(?,2,'first:1',?,?)", (profile, old, single_drafts._digest(old)))
        db.execute("INSERT INTO single_draft_branches VALUES(?,'a',?,?)", (profile, old, single_drafts._digest(old)))
    db.commit()
    with pytest.raises(RuntimeError), db:
        draft_pools.cleanup_drafts(db, {"expression"})
        raise RuntimeError("interrupted")
    assert single_drafts._read(db, "@random")["draft"] == head
    assert not draft_pools.has_notice(db)
    for _ in range(2):
        with db:
            draft_pools.cleanup_drafts(db, {"expression"})
        after = single_drafts._read(db, "@random")
        assert after["revision"] == 3
        assert after["draft"] == after["candidates"][0]["draft"] == random_draft()
        assert after["clocks"] == {}
        after = single_drafts._read(db, "anima")
        assert after["draft"]["settings"] == text["settings"]
        assert after["draft"] == after["candidates"][0]["draft"]
        kept = after["draft"]["poolText"]["singlePositive"]
        assert kept[-1]["id"] == "kept" and kept[0]["nextToEditedText"]
    assert draft_pools.consume_notice(db) is (mode != "off")
    assert not draft_pools.consume_notice(db)
    db.close()


def test_directory_capabilities_and_fixed_fields_are_not_limited_to_five(tmp_path):
    pools = validate_custom_pools([{"id": f"pool-{i:032x}", "name": f"光影 {i}"} for i in range(40)])
    rows = definitions(pools, {})
    assert tuple(row["id"] for row in rows[:4]) == BUILTINS
    assert "character_lora" in rows[0]["capabilities"]
    assert all("character_lora" not in row["capabilities"] for row in rows[4:])
    for name in ("角色", "衣\n服", "", "光影 １", "a" * 65):
        with pytest.raises(ValueError):
            validate_custom_pools([*pools, {"id": LIGHT, "name": name}])
    rules = PromptRuleStore(tmp_path / "rules.json")
    fields = {"fixed_" + pool["id"]: "soft light, soft light" for pool in pools}
    assert set(rules.normalize_fields(fields)["fields"]) == set(fields)
    assert rules.normalize_settings(fields)[0]["fixed_" + pools[0]["id"]] == "soft light"


class PoolWindows(unittest.IsolatedAsyncioTestCase):
    stop = single.SingleDraftTests.stop
    read = single.SingleDraftTests.read
    apply = single.SingleDraftTests.apply
    asyncSetUp = single.SingleDraftTests.asyncSetUp

    async def start(self):
        await single.SingleDraftTests.start(self)
        self.location = "/api/drafts/random"

    async def change(self, path="", **fields):
        revision = (await self.read("/api/custom-pools"))["pool_revision"]
        response = await self.client.post("/api/custom-pools" + path, json={"revision": revision, **fields})
        value = await response.json()
        self.assertIn(response.status, (200, 201), value)
        return value["pool_definitions"][-1]["id"]

    async def test_delayed_replace_and_pending_edits_cannot_resurrect_or_drop_a_pool(self):
        key = await self.change(name="光影")
        old, current = random_draft(), random_draft()
        current["settings"]["five"][key] = choice("fixed")
        saved = await self.apply("one", 1, 0, before=old, draft=current)
        self.assertEqual(saved["draft"], current)
        await self.change(f"/{key}/rename", name="新光影")
        impact = await self.read(f"/api/custom-pools/{key}/impact")
        stale = random_draft(extra="changed")
        stale["settings"]["five"]["expression"] = choice("off")
        result = await self.apply("old", 1, 1, before=old, draft=stale, action="replace", target="anima")
        self.assertEqual(result["draft"]["settings"]["five"][key], choice("fixed"))
        self.assertNotIn("expression", result["draft"]["settings"]["five"])
        await self.change(f"/{key}/delete", impact_revision=impact["impact_revision"])
        fresh = await self.change(name="新光影")
        self.assertNotEqual(key, fresh)
        pending = deepcopy(current)
        pending["settings"]["profiles"]["anima"]["settings"]["extra_prompt"] = "work"
        for _ in range(2):
            result = await self.apply("one", 2, 2, before=current, draft=pending)
            self.assertEqual(result["receipt"]["outcome"], "saved")
            self.assertEqual(result["draft"], random_draft(extra="work"))
        await self.stop()
        await self.start()
        self.assertEqual((await self.read())["draft"], result["draft"])

    async def test_old_browser_notice_only_after_adoption_and_once_per_library(self):
        origin = {"key": "anima-studio:workbenches:v1", "version": 1, "retiredExpression": True}
        saved = await self.apply("legacy", 1, 0, draft=random_draft(), action="import", origin=origin)
        self.assertTrue(saved["pool_notice"])
        for show in (True, False):
            response = await self.client.post(self.location + "/pool-notice", json={"database_id": self.library})
            self.assertEqual(await response.json(), {"show": show})
        conflict = await self.apply("other", 1, 0, draft=random_draft(extra="later"), action="import", origin=origin)
        self.assertNotIn("pool_notice", conflict)


@pytest.mark.parametrize("raw, valid_checksum", [("[]", True), ("{}", False), ('{"draft":[]}', True)])
def test_unreadable_draft_is_preserved_without_blocking_other_profiles(raw, valid_checksum):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    single_drafts._initialize(db)
    checksum = single_drafts._digest(raw) if valid_checksum else "bad"
    db.execute("INSERT INTO single_drafts VALUES('anima',2,'first:1',?,?)", (raw, checksum))
    head = random_draft()
    head["settings"]["five"]["expression"] = choice("fixed")
    old = single_drafts._encode({"draft": head, "clocks": {}})
    db.execute("INSERT INTO single_drafts VALUES('@random',2,'first:1',?,?)", (old, single_drafts._digest(old)))
    with db:
        draft_pools.cleanup_drafts(db, {"expression"})
    row = db.execute("SELECT revision,contents,checksum FROM single_drafts WHERE profile='anima'").fetchone()
    assert tuple(row) == (2, raw, checksum)
    assert single_drafts._read(db, "@random")["draft"] == random_draft()
    assert draft_pools.consume_notice(db)
    db.close()
