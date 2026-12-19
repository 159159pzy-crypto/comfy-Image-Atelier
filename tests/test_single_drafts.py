"""Cross-window editing through the real HTTP server and an isolated creative library."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.server import CREATIVE_KEY, HISTORY_KEY, create_app
from test_server import FakeComfy, _write_fake_tools


def draft(text="", *, negative="", image="", seed="0", profile="anima"):
    return {"settings": {"model_profile": profile, "workbench": "single",
                         "negative_prompt": negative, "generation_mode": "img2img" if image else "txt2img",
                         "single": {"positive_prompt": text, "input_image_id": image}},
            "seed": seed, "seedMode": "fixed", "promptSeed": 0}


class SingleDraftTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tools = _write_fake_tools(self.root)
        self.addAsyncCleanup(self.stop)
        await self.start()

    async def start(self):
        self.app = create_app(data_dir=self.root / "data", comfy=FakeComfy(), anima_tools_dir=self.tools)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.location = "/api/drafts/single/anima"
        self.library = (await self.read())["database_id"]

    async def stop(self):
        await self.client.close()

    async def read(self, path=None, status=200):
        response = await self.client.get(path or self.location)
        payload = await response.json()
        self.assertEqual(response.status, status, payload)
        return payload

    async def apply(self, window, sequence, base, *, action="edit", status=200, **values):
        response = await self.client.post(self.location, json={
            "database_id": self.library, "window": window, "sequence": sequence,
            "operation": f"{window}:{sequence}", "base": base, "action": action, **values})
        payload = await response.json()
        self.assertEqual(response.status, status, payload)
        return payload

    async def test_config_pins_the_database_even_before_the_first_draft_read(self):
        config = await self.read("/api/config")
        self.assertEqual(config["storage_status"]["creative"]["database_id"], self.library)
        self.assertEqual((await self.read("/api/drafts/random"))["database_id"], self.library)

    async def test_edit_survives_restart_with_verbatim_text_missing_image_and_zero_seeds(self):
        edited = draft("  同一个  词\n两次, 两次  ", image="a" * 64)
        edited["poolText"] = {"single_positive_prompt": [
            {"source": "anima", "section": "pose", "id": "2", "text": "同一个", "start": 2}]}
        result = await self.apply("alice", 1, 0, before=draft(), draft=edited)
        self.assertEqual(result["revision"], 1)
        self.assertEqual(result["operation"], "alice:1")
        await self.stop()
        await self.start()
        self.assertEqual((await self.read())["draft"], edited)

    async def test_disjoint_changes_merge_and_old_requests_cannot_resurrect_a_clear(self):
        await self.apply("a", 1, 0, before=draft(), draft=draft("A"))
        result = await self.apply("b", 1, 0, before=draft(), draft=draft(negative="B"))
        combined = draft("A", negative="B")
        self.assertEqual(result["draft"], combined)
        self.assertEqual(result["candidates"], [])
        # The later active edit was made in the same window before its first acknowledgement.
        result = await self.apply("a", 3, 0, before=draft("A"), draft=draft(""))
        self.assertEqual(result["draft"], draft(negative="B"))
        for seq, text in [(2, "late"), (3, "")]:
            repeat = await self.apply("a", seq, 0, before=draft("A"), draft=draft(text))
            self.assertEqual(repeat["revision"], result["revision"])
            self.assertEqual(repeat["draft"], draft(negative="B"))
            self.assertEqual(repeat["candidates"], [])
        await self.apply("a", 3, 0, before=draft("A"), draft=draft("different"), status=409)
        await self.apply("a", 4, 50, before=draft(), draft=draft("future"), status=409)
        received = await self.read(self.location + "?window=a")
        self.assertEqual(received["receipt"]["operation"], "a:3")
        self.assertEqual(received["receipt"]["revision"], 3)

    async def test_overlapping_edits_keep_both_and_coalesce_continued_typing(self):
        await self.apply("a", 1, 0, before=draft(), draft=draft("first"))
        for seq, text in [(1, "oth"), (2, "other")]:
            result = await self.apply("b", seq, 0, before=draft(), draft=draft(text))
            self.assertEqual(result["draft"], draft("first"))
            self.assertEqual(len(result["candidates"]), 1)
            copy = result["candidates"][0]
            self.assertEqual(copy["draft"], draft(text))
            self.assertEqual(copy["operation"], f"b:{seq}")
            self.assertEqual(copy["base"], 0)
        await self.stop()
        await self.start()
        self.assertEqual((await self.read())["candidates"], result["candidates"])

    async def test_late_legacy_import_is_recoverable_once_and_restoring_protects_current_text(self):
        origin = {"key": "anima-studio:workbenches:v1", "version": 1, "savedAt": "2024-01-07"}
        old = draft("legacy", image="a" * 64)
        head = draft("now", image="b" * 64)
        await self.apply("a", 1, 0, before=draft(), draft=head)
        result = await self.apply("old", 1, 0, action="import", origin=origin, draft=old)
        self.assertEqual(result["draft"], head)
        candidate, = result["candidates"]
        self.assertEqual(candidate["reason"], "legacy")
        self.assertEqual(candidate["origin"], origin)
        await self.apply("new", 1, result["revision"], action="edit", before=head, draft=draft("now2"))
        await self.apply("old", 2, result["revision"], action="restore", candidate=candidate["operation"], status=409)
        current = await self.read()
        result = await self.apply("old", 3, current["revision"], action="restore", candidate=candidate["operation"])
        self.assertEqual(result["draft"], old)
        previous, = result["candidates"]
        self.assertEqual(previous["draft"], draft("now2"))
        self.assertEqual(previous["reason"], "previous")
        result = await self.apply("old", 4, result["revision"], action="restore", candidate=previous["operation"])
        self.assertEqual(result["draft"], draft("now2"))
        self.assertEqual(len(result["candidates"]), 1)
        result = await self.apply("old", 5, result["revision"], action="dismiss", candidate=result["candidates"][0]["operation"])
        self.assertEqual(result["candidates"], [])
        again = await self.apply("other", 1, 0, action="import", origin=origin, draft=old)
        self.assertEqual(again["candidates"], [])
        self.assertEqual(again["revision"], result["revision"])
        self.assertEqual(again["draft"], draft("now2"))

    async def test_history_import_keeps_settings_with_seed_and_preserves_independent_head_updates(self):
        await self.apply("a", 1, 0, before=draft(), draft=draft("first", seed="8"))
        history = draft("from history", negative="replace all", seed="43")
        result = await self.apply("b", 1, 0, action="replace", before=draft(), draft=history)
        self.assertEqual(result["draft"], draft("first", seed="8"))
        self.assertEqual(result["candidates"][0]["draft"], history)
        # Choosing a regular conflict only changes the overlapping field.
        result = await self.apply("other", 1, 0, before=draft(), draft=draft("typed"))
        head = draft("first", negative="retained", seed="8")
        result = await self.apply("a", 2, result["revision"], before=result["draft"], draft=head)
        result = await self.apply("a", 3, result["revision"], action="restore", candidate="other:1")
        self.assertEqual(result["draft"], draft("typed", negative="retained", seed="8"))
        self.assertCountEqual([x["draft"] for x in result["candidates"]], [head, history])

    async def test_an_explicit_reset_cannot_be_replaced_by_a_late_edit_or_legacy_record(self):
        await self.apply("a", 1, 0, before=draft(), draft=draft("first"))
        result = await self.apply("a", 2, 1, action="clear")
        self.assertIsNone(result["draft"])
        result = await self.apply("stale", 1, 1, before=draft("first"), draft=draft("new in old page"))
        self.assertIsNone(result["draft"])
        # Dropping an optional editor key still counts as one old edit. It
        # must not reintroduce the rest of the stale form into an empty head.
        before = {**draft("first"), "manualUndoField": "single_positive_prompt"}
        result = await self.apply("stale", 2, 1, before=before, draft=draft("new in old page"))
        self.assertIsNone(result["draft"])
        origin = {"key": "anima-studio:workbenches:v1", "version": 1}
        result = await self.apply("legacy", 1, 0, action="import", origin=origin, draft=draft("very old"))
        self.assertIsNone(result["draft"])
        self.assertCountEqual([c["draft"]["settings"]["single"]["positive_prompt"]
                               for c in result["candidates"]], ["new in old page", "very old"])
        result = await self.apply("fresh", 1, result["revision"], before=draft(), draft=draft("fresh"))
        self.assertEqual(result["draft"], draft("fresh"))

    async def test_missing_references_change_in_the_same_transaction_as_recovery(self):
        head, other = draft("head", image="a" * 64), draft("alt", image="b" * 64)
        self.app[HISTORY_KEY]._protect_storage("isolated read-only history")
        capabilities = (await self.read("/api/status"))["capabilities"]
        self.assertFalse(capabilities["local_write"])
        self.assertFalse(capabilities["generate"])
        self.assertTrue(capabilities["creative_read"] and capabilities["creative_write"])
        await self.apply("a", 1, 0, before=draft(), draft=head)
        result = await self.apply("b", 1, 0, before=draft(), draft=other)
        path = self.app[CREATIVE_KEY].path
        with closing(sqlite3.connect(path)) as db:
            def owners():
                return sorted(db.execute("SELECT owner_kind,kind,asset_id FROM asset_references"))
            self.assertEqual(owners(), [("draft", "input", "a"*64), ("draft_branch", "input", "b"*64)])
            db.execute("""CREATE TRIGGER cannot_save BEFORE INSERT ON asset_references
                WHEN NEW.owner_kind='draft' BEGIN SELECT RAISE(ABORT, 'fixture disk failure'); END""")
            await self.apply("a", 2, result["revision"], action="restore", candidate="b:1", status=503)
            current = await self.read()
            self.assertEqual(current["revision"], result["revision"])
            self.assertEqual(current["draft"], head)
            self.assertEqual(current["candidates"], result["candidates"])
            self.assertEqual(owners(), [("draft", "input", "a"*64), ("draft_branch", "input", "b"*64)])
            db.execute("DROP TRIGGER cannot_save")
            result = await self.apply("a", 2, current["revision"], action="restore", candidate="b:1")
            self.assertEqual(owners(), [("draft", "input", "b"*64), ("draft_branch", "input", "a"*64)])
            await self.apply("a", 3, result["revision"], action="dismiss", candidate="a:2")
            self.assertEqual(owners(), [("draft", "input", "b"*64)])

    async def test_missing_draft_table_does_not_regenerate_an_empty_head(self):
        await self.apply("a", 1, 0, before=draft(), draft=draft("head"))
        await self.apply("b", 1, 0, before=draft(), draft=draft("unresolved"))
        path = self.app[CREATIVE_KEY].path
        await self.stop()
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP TABLE single_drafts")
            db.commit()
        self.app = create_app(data_dir=path.parent, comfy=FakeComfy(), anima_tools_dir=self.tools)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        await self.read(status=503)
        await self.apply("c", 1, 0, before=draft(), draft=draft("replacement"), status=503)
        self.assertEqual((await self.client.get("/api/history")).status, 200)
        with closing(sqlite3.connect(path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='single_drafts'").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM single_draft_branches").fetchone()[0], 1)

    async def test_missing_draft_does_not_hide_an_unresolved_branch(self):
        await self.apply("a", 1, 0, before=draft(), draft=draft("head"))
        await self.apply("b", 1, 0, before=draft(), draft=draft("unresolved"))
        with closing(sqlite3.connect(self.app[CREATIVE_KEY].path)) as db:
            db.execute("DELETE FROM single_drafts")
            db.commit()
            await self.read(status=400)
            await self.apply("c", 1, 0, before=draft(), draft=draft("replacement"), status=400)
            self.assertIsNone(db.execute("SELECT 1 FROM single_drafts").fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM single_draft_branches").fetchone()[0], 1)
        self.assertIsNone((await self.read("/api/drafts/single/moss_image"))["draft"])

    async def test_invalid_edits_and_corrupt_slot_are_not_replaced_by_fallbacks(self):
        original = draft("literal")
        await self.apply("a", 1, 0, before=draft(), draft=original)
        for bad in [draft(profile="future"), draft(image="../file"), {"settings": []},
                    {**draft(), "seedMode": "unsupported"}, {**draft(), "seed": False},
                    {**draft(), "promptSeed": -1},
                    {**draft(), "settings": {**draft()["settings"], "loras": "invalid"}}]:
            await self.apply("b", 1, 1, before=original, draft=bad, status=400)
        self.assertEqual((await self.read())["draft"], original)
        await self.apply("b", 1, 1, before=original, draft=draft("wrong"), database_id="unrelated", status=409)
        path = self.app[CREATIVE_KEY].path
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE single_drafts SET contents='bad bytes' WHERE profile='anima'")
            db.commit()
            await self.read(status=400)
            await self.apply("a", 2, 1, before=draft(), draft=draft("must not replace"), status=400)
            self.assertEqual(db.execute("SELECT contents FROM single_drafts").fetchone()[0], "bad bytes")
        self.assertIsNone((await self.read("/api/drafts/single/moss_image"))["draft"])
        self.assertEqual((await self.client.get("/api/history")).status, 200)

    async def test_moss_versions_and_region_frame_travel_with_the_caption_not_the_shared_reference(self):
        self.location = "/api/drafts/single/moss_image"
        before = draft(profile="moss_image")
        version = {"caption": "old", "layout": {"items": [
            {"label": "text", "caption": "light", "text": " A\n ", "bbox": [0, 0, 1, 1]}]}}
        current = {**draft("A", profile="moss_image"), "previousLayout": version,
                   "layoutFrame": {"width": 512, "height": 512}}
        current["settings"]["moss_layout"] = version["layout"]
        await self.apply("a", 1, 0, before=before, draft=current)
        alternative = {**draft("B", image="c" * 64, profile="moss_image"),
                       "previousLayout": {**version, "caption": "other"},
                       "layoutFrame": {"width": 1280, "height": 512}}
        alternative["settings"]["moss_layout"] = version["layout"]
        result = await self.apply("b", 1, 0, before=before, draft=alternative)
        self.assertEqual(result["draft"]["layoutFrame"], current["layoutFrame"])
        self.assertEqual(result["draft"]["previousLayout"], version)
        self.assertEqual(result["draft"]["settings"]["single"]["input_image_id"], "c" * 64)
        result = await self.apply("a", 2, result["revision"], action="restore", candidate="b:1")
        self.assertEqual(result["draft"], alternative)
        malformed = {**current, "previousLayout": {"caption": "bad", "layout": {"items": [{"bbox": []}]}}}
        await self.apply("b", 2, result["revision"], before=alternative, draft=malformed, status=400)
        self.assertEqual((await self.read())["draft"], alternative)
