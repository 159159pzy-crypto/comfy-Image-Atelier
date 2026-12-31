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

    async def test_numeric_edits_keep_their_field_clocks_and_reject_malformed_metadata(self):
        for invalid in [{"steps": 0}, {"unknown": "1"}, {"width": "bad"}, []]:
            await self.apply("one", 1, 0, before=draft(), draft={**draft(), "numericEdits": invalid}, status=400)
        left = {**draft(), "numericEdits": {"width": ""}}
        right = {**draft(), "numericEdits": {"seed": "-1"}}
        await self.apply("one", 1, 0, before=draft(), draft=left, edited_at=10)
        merged = await self.apply("two", 1, 0, before=draft(), draft=right, edited_at=20)
        self.assertEqual(merged["draft"]["numericEdits"], {"width": "", "seed": "-1"})
        repaired = await self.apply("two", 2, 2, before=merged["draft"], draft=left, edited_at=30)
        self.assertEqual(repaired["draft"], left)

    async def test_numeric_rules_are_for_drafts_and_do_not_relax_generation(self):
        rules = (await self.read("/api/config"))["numeric_rules"]
        self.assertEqual(rules["fields"]["upscalers.pixel_hires.percent"], {"min": 1, "max": 100, "integer": True})
        self.assertFalse(rules["fields"]["cfg"]["integer"])
        self.assertEqual(rules["alignment"], {"anima": 8, "krea2": 8, "moss_image": 16})
        for profile in ("anima", "krea2"):
            result = await self.client.post("/api/settings/normalize", json={
                "settings": {"model_profile": profile, "pipeline_version": 4},
            })
            self.assertEqual(result.status, 200)
            normalized = (await result.json())["settings"]
            legacy = rules["defaults"][profile + ":legacy"]
            self.assertEqual(legacy["upscalers.post_sampler.cfg"], normalized["upscalers"]["post_sampler"]["cfg"])
        for invalid in ({"count": 0}, {"upscalers": {"pixel_hires": {"percent": 37.5}}},
                        {"model_profile": "moss_image", "width": 840}, {"numericEdits": {"steps": ""}}):
            response = await self.client.post("/api/batches", json=invalid)
            self.assertEqual(response.status, 400, await response.text())
        self.assertEqual((await self.read("/api/batches/current"))["queue"], [])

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

    async def test_author_time_orders_overlapping_edits_even_after_restart_and_a_delayed_delivery(self):
        await self.apply("a", 1, 0, before=draft(), draft=draft("left"), edited_at=1000)
        result = await self.apply("b", 1, 0, before=draft(), draft=draft("right"), edited_at=3000)
        self.assertEqual(result["draft"], draft("right"))
        self.assertEqual(result["candidates"], [])
        await self.stop()
        await self.start()
        # The old prompt was delayed by a connection loss. Other fields still merge.
        result = await self.apply("a", 2, 0, before=draft("left"),
                                  draft=draft("center", negative="clouds"), edited_at=2000)
        self.assertEqual(result["draft"], draft("right", negative="clouds"))
        self.assertEqual(result["candidates"], [])
        result = await self.apply("a", 3, 0, before=draft("center", negative="clouds"),
                                  draft=draft("latest", negative="clouds"), edited_at=4000)
        self.assertEqual(result["draft"], draft("latest", negative="clouds"))
        await self.apply("a", 4, 0, before=draft(), draft=draft("bad"), edited_at=True, status=400)

    async def test_late_legacy_import_is_archived_once_without_restore_or_dismiss_actions(self):
        origin = {"key": "anima-studio:workbenches:v1", "version": 1, "savedAt": "2024-01-07"}
        old = draft("legacy", image="a" * 64)
        head = draft("now", image="b" * 64)
        await self.apply("a", 1, 0, before=draft(), draft=head)
        result = await self.apply("old", 1, 0, action="import", origin=origin, draft=old)
        self.assertEqual(result["draft"], head)
        candidate, = result["candidates"]
        self.assertEqual(candidate["reason"], "legacy")
        self.assertEqual(candidate["origin"], origin)
        for seq, action in enumerate(("restore", "dismiss"), start=2):
            await self.apply("old", seq, result["revision"], action=action, candidate=candidate["operation"], status=400)
        again = await self.apply("other", 1, 0, action="import", origin=origin, draft=old)
        self.assertEqual(again["candidates"], [candidate])
        self.assertEqual(again["revision"], result["revision"])
        self.assertEqual(again["draft"], head)

    async def test_history_import_keeps_settings_with_seed_and_preserves_newer_edits(self):
        original = draft("first", seed="8")
        await self.apply("a", 1, 0, before=draft(), draft=original, edited_at=40)
        history = draft("from history", negative="replace all", seed="43")
        late = await self.apply("b", 1, 0, action="replace", before=draft(), draft=history, edited_at=30)
        self.assertEqual(late["draft"], original)
        self.assertEqual(late["candidates"], [])
        result = await self.apply("b", 2, 0, action="replace", before=draft(), draft=history, edited_at=50)
        self.assertEqual(result["draft"], history)
        self.assertEqual(result["candidates"], [])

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
                               for c in result["candidates"]], ["very old"])
        result = await self.apply("fresh", 1, result["revision"], before=draft(), draft=draft("fresh"))
        self.assertEqual(result["draft"], draft("fresh"))

        stale = await self.apply("stale", 3, 1, before=draft(), draft=draft(negative="before clear"), edited_at=200)
        self.assertEqual(stale["draft"], draft("fresh"))

    async def test_missing_references_change_in_the_same_transaction_as_autosave(self):
        head, other = draft("head", image="a" * 64), draft("alt", image="b" * 64)
        self.app[HISTORY_KEY]._protect_storage("isolated read-only history")
        capabilities = (await self.read("/api/status"))["capabilities"]
        self.assertFalse(capabilities["local_write"])
        self.assertFalse(capabilities["generate"])
        self.assertTrue(capabilities["creative_read"] and capabilities["creative_write"])
        await self.apply("a", 1, 0, before=draft(), draft=head)
        result = await self.read()
        path = self.app[CREATIVE_KEY].path
        with closing(sqlite3.connect(path)) as db:
            def owners():
                return sorted(db.execute("SELECT owner_kind,kind,asset_id FROM asset_references"))
            self.assertEqual(owners(), [("draft", "input", "a"*64)])
            db.execute("""CREATE TRIGGER cannot_save BEFORE INSERT ON asset_references
                WHEN NEW.owner_kind='draft' BEGIN SELECT RAISE(ABORT, 'fixture disk failure'); END""")
            await self.apply("b", 1, 0, before=draft(), draft=other, status=503)
            current = await self.read()
            self.assertEqual(current["revision"], result["revision"])
            self.assertEqual(current["draft"], head)
            self.assertEqual(current["candidates"], result["candidates"])
            self.assertEqual(owners(), [("draft", "input", "a"*64)])
            db.execute("DROP TRIGGER cannot_save")
            await self.apply("b", 1, 0, before=draft(), draft=other)
            self.assertEqual(owners(), [("draft", "input", "b"*64)])

    async def test_missing_draft_table_does_not_regenerate_an_empty_head(self):
        await self.apply("a", 1, 0, before=draft(), draft=draft("head"))
        await self.apply("b", 1, 0, action="import", draft=draft("unresolved"),
                         origin={"key": "anima-studio:workbenches:v1", "version": 1})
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
        await self.apply("b", 1, 0, action="import", draft=draft("unresolved"),
                         origin={"key": "anima-studio:workbenches:v1", "version": 1})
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
        self.assertEqual(result["draft"]["layoutFrame"], alternative["layoutFrame"])
        self.assertEqual(result["draft"]["previousLayout"], alternative["previousLayout"])
        self.assertEqual(result["draft"]["settings"]["single"]["input_image_id"], "c" * 64)
        self.assertEqual(result["draft"], alternative)
        malformed = {**current, "previousLayout": {"caption": "bad", "layout": {"items": [{"bbox": []}]}}}
        await self.apply("b", 2, result["revision"], before=alternative, draft=malformed, status=400)
        self.assertEqual((await self.read())["draft"], alternative)

    async def test_moss_undo_is_one_validated_snapshot_and_survives_reopening_the_draft(self):
        self.location = "/api/drafts/single/moss_image"
        before = draft("left", profile="moss_image")
        old = {"caption": "legacy", "layout": {"items": []}}
        undo = {"caption": "left", "action": "append", "pieces": [{"text": "left"}],
                "layout": {"items": [{"label": "object", "caption": "tree", "bbox": [0, 0, 1, .3]}]},
                "frame": {"width": 512, "height": 512}}
        current = {**draft("left\n\nright", profile="moss_image"), "previousLayout": old, "layoutUndo": undo}
        await self.apply("a", 1, 0, before=before, draft=current)
        await self.stop()
        await self.start()
        self.location = "/api/drafts/single/moss_image"
        self.assertEqual((await self.read())["draft"], current)
        for index, patch in enumerate(({"action": "swap"}, {"layoutUndo": undo}, {"layout": {"items": [{}]}},
                                       {"frame": {"width": 0, "height": 512}}), 2):
            bad = {**current, "layoutUndo": {**undo, **patch}}
            await self.apply("a", index, 1, before=current, draft=bad, status=400)
        self.assertEqual((await self.read())["draft"], current)
        self.location = "/api/drafts/single/anima"
        await self.apply("a", 1, 0, before=draft(), draft={**draft(), "layoutUndo": undo}, status=400)
