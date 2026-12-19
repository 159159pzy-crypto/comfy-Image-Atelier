"""Dispatch evidence is self-contained, including after a restart or a late receipt."""
import asyncio
import base64
import hashlib
import json
import random
import sqlite3
import threading
import zlib
from contextlib import closing
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from anima_webui.batch_attempts import Attempt
from anima_webui.batch_requests import BatchConflict
from anima_webui.data_pair import paired_directory
from anima_webui.history import HistoryStore
from anima_webui.server import ARTWORK_PREVIEWS_KEY, HISTORY_KEY, MANAGER_KEY, create_app
from anima_webui.workbench_directory import directory_writer
from test_batch_recovery import RecoveryFixture
from test_server import _write_fake_tools
from test_submission_proof import ProofComfy


def prepare(details):
    attempt = Attempt.prepare(batch_id="a", sequence=1, environment_id="source", input_digest="b" * 64,
                              sample_seed=1, prompt_seed=2, prefix="sample", payload={}, details=details,
                              use_history_positive=False, resources=[])
    return json.loads(attempt.evidence_json)


def test_small_incompressible_and_oversized_settings_keep_v1():
    noise = base64.b64encode(random.Random(5).randbytes(6000)).decode("ascii")
    for value in ("字" * 1000, noise, noise + "x" * 640, "x" * (2 * 1024 * 1024)):
        details = {"settings": {"prompt": value}}
        stored = prepare(details)
        assert stored["version"] == 1
        assert stored["details"] == details


def test_compact_form_preserves_exact_draw_settings_and_does_not_mutate_the_caller():
    details = {"settings": {"text": "  山水 🌲\r\n\t" * 600, "values": [False, 0, 1.0, -0.0, None]}}
    original = json.dumps(details["settings"], ensure_ascii=False, separators=(",", ":")).encode()
    stored = prepare(details)
    assert stored["version"] == 2
    box = stored["details"]["settings"]
    assert box["bytes"] == len(original)
    assert zlib.decompress(base64.b64decode(box["zlib_b64"], validate=True)) == original
    assert details["settings"] == json.loads(original)


class AttemptEvidenceTests(RecoveryFixture):
    async def test_pair_conversion_keeps_each_draw_and_its_settings(self):
        await self.submit("unpack", count=2, random_pose=True, pools={"pose": {"mode": "all"}},
                          negative_prompt="无文字，雾\n🫧", seeds={"sample_seed": 0, "prompt_seed": 23})
        self.assertEqual((await self.manager.wait())["status"], "completed")
        await self.close()
        with directory_writer(self.data), paired_directory(self.data, verify=True) as pair:
            active = pair.storage
            self.assertNotEqual(active, self.data)
        await self.start()
        self.assertEqual(self.history.path.parent, active)
        images = (await self.history.list_images())["items"]
        self.assertEqual(len(images), 2)
        for image in images:
            sent = self.sent[image["sequence"] - 1]["extra_data"]
            key = sent["atelier_attempt_id"]
            metadata = sent["extra_pnginfo"]["anima_random_webui"]
            with closing(sqlite3.connect(self.history.path)) as db:
                raw, = db.execute("SELECT evidence_json FROM batch_attempts WHERE attempt_id=?", (key,)).fetchone()
            stored = json.loads(raw)
            self.assertEqual(stored["version"], 2)
            record = await self.manager.attempts.read(key)
            expanded = record["evidence"]
            self.assertEqual(expanded["details"]["settings"], image["settings"])
            self.assertIn("🫧", expanded["details"]["settings"]["negative_prompt"])
            self.assertEqual(stored["details"]["resolved_selection"], image["resolved_selection"])
            self.assertEqual(stored["details"]["resolved_selection"], metadata["resolved_selection"])
            self.assertTrue(stored["details"]["resolved_selection"]["pose"])
            self.assertEqual(stored["details"]["positive_prompt"], image["positive_prompt"])
            self.assertEqual(stored["details"]["bound_resources"], metadata["bound_resources"])
            original = json.dumps(expanded, ensure_ascii=False, separators=(",", ":"))
            self.assertGreaterEqual(len(original.encode()) - len(raw.encode()), 1024)

    async def test_malformed_settings_are_rejected_even_with_a_matching_outer_digest(self):
        self.missing = {1}
        await self.cut(count=1)
        key = self.sent[0]["extra_data"]["atelier_attempt_id"]
        with closing(sqlite3.connect(self.history.path)) as db:
            stored, = db.execute("SELECT evidence_json FROM batch_attempts WHERE attempt_id=?", (key,)).fetchone()
            evidence = json.loads(stored)
            settings = evidence["details"]["settings"]
            compressed = base64.b64decode(settings["zlib_b64"])
            raw = zlib.decompress(compressed)
            with db:
                db.execute("UPDATE batch_attempts SET evidence_digest='stale' WHERE attempt_id=?", (key,))
            with patch.object(zlib, "decompressobj", side_effect=AssertionError("unverified stream")):
                with self.assertRaises(BatchConflict):
                    await self.manager.attempts.read(key)

            def replace(value, version=2):
                evidence["version"] = version
                evidence["details"]["settings"] = value
                changed = json.dumps(evidence, ensure_ascii=False)
                with db:
                    db.execute("UPDATE batch_attempts SET evidence_json=?,evidence_digest=? WHERE attempt_id=?",
                               (changed, hashlib.sha256(changed.encode()).hexdigest(), key))

            def encoded(data, size=len(raw)):
                return {"bytes": size, "zlib_b64": base64.b64encode(data).decode("ascii")}

            def packed(data):
                return encoded(zlib.compress(data), len(data))

            with patch.object(zlib, "decompressobj", side_effect=AssertionError("oversized stream")):
                replace(encoded(compressed, 2 * 1024 * 1024 + 1))
                with self.assertRaises(BatchConflict):
                    await self.manager.attempts.read(key)

            for label, bad in {
                "no fields": {},
                "extra field": {**settings, "settings": {}},
                "bytes as bool": {**settings, "bytes": True},
                "bytes as float": {**settings, "bytes": float(len(raw))},
                "overrun": encoded(compressed, len(raw) - 1),
                "underrun": encoded(compressed, len(raw) + 1),
                "truncated": encoded(compressed[:-1]),
                "trailing": encoded(compressed + b"extra"),
                "concatenated": encoded(compressed * 2),
                "invalid base64": {**settings, "zlib_b64": "\n" + settings["zlib_b64"]},
                "invalid stream": encoded(b"wrong"),
                "invalid utf8": packed(b"\xff" * len(raw)),
                "non-object": packed(b'["' + b"x" * len(raw) + b'"]'),
                "non-finite number": packed(b'{"number":NaN,"prompt":"' + b"x" * len(raw) + b'"}'),
                "duplicate key": packed(b'{"prompt":"lost","prompt":"' + b"x" * len(raw) + b'"}'),
            }.items():
                with self.subTest(label=label), self.assertRaises(BatchConflict):
                    replace(bad)
                    await self.manager.attempts.read(key)
            for version in (True, 2.0, "2", 3):
                with self.subTest(version=version), self.assertRaises(BatchConflict):
                    replace(settings, version)
                    await self.manager.attempts.read(key)

            # A previous release wrote the full dictionary, even for large settings.
            legacy = {**json.loads(raw), "zlib_b64": "literal", "bytes": True}
            replace(legacy, version=1)
            read = await self.manager.attempts.read(key)
            self.assertEqual(read["evidence"]["details"]["settings"], legacy)
            self.assertEqual(read["status"], "unknown")
        self.assertEqual(len(self.sent), 1)

    async def test_ambiguous_outer_evidence_never_archives_a_late_receipt(self):
        self.missing = {1}
        batch = await self.cut(count=1)
        key = self.sent[0]["extra_data"]["atelier_attempt_id"]
        with closing(sqlite3.connect(self.history.path)) as db:
            stored, = db.execute("SELECT evidence_json FROM batch_attempts WHERE attempt_id=?", (key,)).fetchone()
            envelope = json.loads(stored)["details"]["settings"]
            original = json.loads(zlib.decompress(base64.b64decode(envelope["zlib_b64"])))
            original["negative_prompt"] = "replaced on disk"
            data = json.dumps(original, ensure_ascii=False, separators=(",", ":")).encode()
            altered = {"bytes": len(data), "zlib_b64": base64.b64encode(zlib.compress(data, 1)).decode()}
            field = '"settings":' + json.dumps(envelope, separators=(",", ":"))
            self.assertEqual(stored.count(field), 1)
            changed = stored.replace(field, field + ',"settings":' + json.dumps(altered))
            with db:
                db.execute("UPDATE batch_attempts SET evidence_json=?,evidence_digest=? WHERE attempt_id=?",
                           (changed, hashlib.sha256(changed.encode()).hexdigest(), key))
            self.remote["remote-1"] = self.result("remote-1")
            await self.post(batch, "check", status=409)
            self.assertEqual(db.execute("SELECT count(*) FROM images").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM batch_attempts WHERE attempt_id=?", (key,)).fetchone()[0],
                             "unknown")
        self.assertEqual(self.positions(), [1])

    async def test_stop_during_compression_discards_the_uncommitted_draw(self):
        entered, resume = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        compress = zlib.compress

        def wait_for_stop(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not resume.wait(10):
                raise TimeoutError("stop could not enter")
            return compress(*args, **kwargs)

        with patch.object(zlib, "compress", wait_for_stop):
            try:
                batch = await self.submit("early-stop", random_pose=True, pools={"pose": {"mode": "all"}})
                await asyncio.wait_for(entered.wait(), 5)
                await asyncio.wait_for(self.manager.request_stop(batch["id"]), 5)
            finally:
                resume.set()
            self.assertEqual((await self.manager.wait())["status"], "stopped")
        self.assertEqual((await self.manager.requests.progress(batch["id"]))[0], 0)
        self.assertFalse(self.sent)

    async def test_encoding_failure_precedes_grant_and_send(self):
        with patch.object(zlib, "compress", side_effect=zlib.error("cannot encode settings")):
            batch = await self.submit("encode-failed")
            state = await self.manager.wait()
        self.assertEqual(state["status"], "error")
        self.assertIn("cannot encode settings", state["error"])
        self.assertEqual((await self.manager.requests.progress(batch["id"]))[0], 0)
        self.assertFalse(self.sent)


@pytest.mark.parametrize("encoding", ["UTF-16le", "UTF-16be"])
def test_utf16_proof_listing_and_duplicate_after_deletion(tmp_path, encoding):
    path = tmp_path / "history.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        HistoryStore._initialize(db)

    async def check():
        peer = ProofComfy()
        peer.protected = True
        app = create_app(data_dir=tmp_path, comfy=peer, anima_tools_dir=_write_fake_tools(tmp_path))
        history, manager = app[HISTORY_KEY], app[MANAGER_KEY]
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/api/batches", json={"count": 1, "negative_prompt": "模糊，字样"})
            assert response.status == 201, await response.text()
            assert (await manager.wait())["status"] == "completed"
            await app[ARTWORK_PREVIEWS_KEY].idle()
            key = peer.submissions[0]["extra_data"]["atelier_attempt_id"]
            saved = await manager.attempts.read(key)
            assert saved["evidence"]["version"] == 2
            # The editor normalizes punctuation before dispatch. Match the submitted graph's snapshot.
            metadata = peer.submissions[0]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
            assert saved["evidence"]["details"]["settings"]["negative_prompt"] == metadata["settings"]["negative_prompt"]
            assert metadata["settings"]["negative_prompt"] == "模糊, 字样"
            with closing(sqlite3.connect(path)) as db:
                assert db.execute("PRAGMA encoding").fetchone()[0] == encoding
            with patch.object(zlib, "decompressobj", side_effect=AssertionError("list decoded dispatch settings")):
                left, right = (await history.list_images())["items"]
                assert left["model_load"]["status"] == right["model_load"]["status"] == "verified"
            assert await history.delete_image(left["id"])
            result = await manager.outputs.receive(key, "prompt-1", peer.answer)
            assert (result["completed"], result["output_count"]) == (1, 2)
            survivor, = (await history.list_images())["items"]
            assert survivor["id"] == right["id"]
            assert survivor["model_load"]["status"] == "verified"

    asyncio.run(check())
