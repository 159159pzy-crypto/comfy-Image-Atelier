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


def encoded_detail(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def legacy_settings_envelope(evidence):
    """Serialize a v2 fixture independently. Reads and late receipts use the real decoder."""
    details = evidence["details"]
    raw = encoded_detail(details["settings"])
    box = {"bytes": len(raw), "zlib_b64": base64.b64encode(zlib.compress(raw, 1)).decode("ascii")}
    assert 4096 <= len(raw) <= 2 * 1024 * 1024 and len(encoded_detail(box)) + 1024 <= len(raw)
    return encoded_detail({**evidence, "version": 2, "details": {**details, "settings": box}}).decode()


def complete_details():
    sentence = "雾 ✨\r\n\t  a {red|blue} teapot // ink  " * 170
    return {"positive_prompt": sentence, "negative_prompt": "无文字", "resolved_prompt": sentence,
            "settings": {"negative_prompt": "无文字", "values": [True, False, 0, None, 1.0, -0.0]},
            "bound_resources": {"model": {"name": "pot", "path": "a/b"}},
            "resolved_selection": {"pose": ["a", "b"]},
            "prompt_assembly": {"encoder_inputs": [{"slot": "positive", "text": sentence}]}}


def test_complete_dispatch_details_share_one_bounded_stream_and_keep_their_exact_bytes():
    original = complete_details()
    raw = encoded_detail(original)
    with patch.object(zlib, "compress", wraps=zlib.compress) as encode:
        stored = prepare(original)
    assert stored["version"] == 3
    assert encode.call_count == 1
    box = stored["details"]
    assert set(box) == {"bytes", "zlib_b64"}
    assert box["bytes"] == len(raw)
    assert len(encoded_detail(box)) <= len(raw) - 1024
    assert zlib.decompress(base64.b64decode(box["zlib_b64"], validate=True)) == raw
    assert encoded_detail(original) == raw
    for field in ("input_digest", "graph_digest", "environment_id", "output_prefix", "resources", "attempt_id"):
        assert field in stored


def test_full_dispatch_compression_bounds_use_actual_utf8_bytes():
    details = complete_details()
    details["positive_prompt"] = "墨"
    details["resolved_prompt"] = ""
    details["prompt_assembly"] = {}
    for size, version in ((4095, 1), (4096, 3), (2 * 1024 * 1024, 3), (2 * 1024 * 1024 + 1, 1)):
        details["resolved_prompt"] = ""
        details["resolved_prompt"] = "x" * (size - len(encoded_detail(details)))
        assert len(encoded_detail(details)) == size
        assert prepare(details)["version"] == version
    details["resolved_prompt"] = base64.b64encode(random.Random(8).randbytes(10000)).decode()
    assert prepare(details)["version"] == 1


class FullEvidenceTests(RecoveryFixture):
    async def test_retry_legacy_v2_dispatch_after_reopen_preserves_both_attempts(self):
        self.missing = {1}
        with patch("anima_webui.batch_attempts._encode_evidence", new=legacy_settings_envelope):
            batch = await self.cut(count=2)
        old = self.sent[0]["extra_data"]["atelier_attempt_id"]
        before = await self.manager.attempts.read(old)
        self.assertEqual(before["evidence"]["version"], 2)
        await self.close()
        await self.start()
        item = await self.recovery(batch)
        self.assertEqual(self.positions(), [1])
        await self.post(batch, "replace", 201, revision=item["revision"], attempt_id=old)
        await self.manager.wait()
        self.assertEqual(self.positions(), [1, 1])
        new = self.sent[1]["extra_data"]["atelier_attempt_id"]
        self.assertNotEqual(old, new)
        retried = await self.manager.attempts.read(new)
        self.assertEqual(retried["evidence"]["version"], 3)
        for field in ("sequence", "sample_seed", "prompt_seed"):
            self.assertEqual(retried[field], before[field])
        for field in ("positive_prompt", "negative_prompt", "resolved_selection"):
            self.assertEqual(retried["evidence"]["details"][field], before["evidence"]["details"][field])
        self.remote["remote-1"] = self.result("remote-1", count=2)
        await self.post(batch, "check")
        item = await self.recovery(batch)
        self.assertEqual((item["completed"], item["output_count"], item["unknown_count"]), (1, 3, 0))
        self.assertEqual((await self.manager.attempts.read(old))["evidence_digest"], before["evidence_digest"])
        await self.post(batch, "resume", 201, revision=item["revision"])
        await self.manager.wait()
        self.assertEqual(self.positions(), [1, 1, 2])
        final = await self.history.get_batch(batch)
        self.assertEqual((final["status"], final["completed"], final["output_count"]), ("completed", 2, 4))

    async def test_partial_legacy_attempt_can_accept_a_receipt_but_cannot_redraw_a_missing_selection(self):
        self.missing = {1}

        def partial(evidence):
            details = dict(evidence["details"])
            del details["resolved_selection"], details["resolved_prompt"]
            return legacy_settings_envelope({**evidence, "details": details})

        with patch("anima_webui.batch_attempts._encode_evidence", new=partial):
            batch = await self.cut(count=1)
        await self.close()
        await self.start()
        item = await self.recovery(batch)
        old = self.sent[0]["extra_data"]["atelier_attempt_id"]
        await self.post(batch, "replace", 409, revision=item["revision"], attempt_id=old)
        self.assertEqual(self.positions(), [1])
        self.assertEqual((await self.manager.attempts.read(old))["status"], "unknown")
        self.remote["remote-1"] = self.result("remote-1")
        await self.post(batch, "check")
        self.assertEqual((await self.history.get_batch(batch))["completed"], 1)
        self.assertEqual(self.positions(), [1])

    async def test_corrupt_dispatch_metadata_cannot_choose_prompts_or_prove_model_loading(self):
        self.missing = {1}
        batch = await self.cut(count=1)
        key = self.sent[0]["extra_data"]["atelier_attempt_id"]
        with closing(sqlite3.connect(self.history.path)) as db:
            stored, = db.execute("SELECT evidence_json FROM batch_attempts WHERE attempt_id=?", (key,)).fetchone()
            original = json.loads(stored)
            details = json.loads(zlib.decompress(base64.b64decode(original["details"]["zlib_b64"])))

            def change(value):
                text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                with db:
                    db.execute("UPDATE batch_attempts SET evidence_json=?, evidence_digest=? WHERE attempt_id=?",
                               (text, hashlib.sha256(text.encode()).hexdigest(), key))

            for field, value in (("use_history_positive", "false"), ("use_history_positive", float("nan")),
                                 ("version", 1), ("graph_digest", "missing"), ("checked_graph_digest", False)):
                with self.subTest(field=field), self.assertRaises(BatchConflict):
                    change({**original, field: value})
                    await self.manager.attempts.read(key)
            for field in ("graph_digest", "use_history_positive", "details"):
                with self.subTest(missing=field), self.assertRaises(BatchConflict):
                    change({k: v for k, v in original.items() if k != field})
                    await self.manager.attempts.read(key)
            self.remote["remote-1"] = self.result("remote-1")
            for invalid in ("bad", {"model_load": {"status": "unknown"}}, {"model_load": ["bad"]},
                            {"model_load": {"status": "required", "selection": {}}}):
                with self.subTest(malformed=invalid):
                    details["bound_resources"]["resource_resolution"] = invalid
                    raw = encoded_detail(details)
                    box = {"bytes": len(raw), "zlib_b64": base64.b64encode(zlib.compress(raw)).decode()}
                    change({**original, "details": box})
                    await self.post(batch, "check", status=409)
                    self.assertEqual(db.execute("SELECT count(*) FROM images").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM batch_attempts WHERE attempt_id=?", (key,)).fetchone()[0],
                             "unknown")
        self.assertEqual(self.positions(), [1])

    async def test_v3_corruption_cannot_reach_output_or_replace_the_draw(self):
        self.missing = {1}
        batch = await self.cut(count=1)
        key = self.sent[0]["extra_data"]["atelier_attempt_id"]
        row = await self.manager.attempts.read(key)
        self.assertEqual(row["evidence"]["version"], 3)
        details = row["evidence"]["details"]
        raw = encoded_detail(details)
        with closing(sqlite3.connect(self.history.path)) as db:
            stored, = db.execute("SELECT evidence_json FROM batch_attempts WHERE attempt_id=?", (key,)).fetchone()
            original = json.loads(stored)
            box = original["details"]
            stream = base64.b64decode(box["zlib_b64"])
            self.assertEqual(zlib.decompress(stream), raw)

            def replace(**parts):
                data = encoded_detail({**original, **parts})
                with db:
                    db.execute("UPDATE batch_attempts SET evidence_json=?,evidence_digest=? WHERE attempt_id=?",
                               (data.decode(), hashlib.sha256(data).hexdigest(), key))

            def packed(data):
                return {"bytes": len(data), "zlib_b64": base64.b64encode(zlib.compress(data)).decode()}

            for name in ("sample_seed", "prompt_seed", "sequence"):
                with self.subTest(name=name), self.assertRaises(BatchConflict):
                    replace(**{name: float(original[name])})
                    await self.manager.attempts.read(key)
            for item in ({"sequence": True}, {"version": 3.0}, {"version": 4}, {"version": False}):
                with self.subTest(item=item), self.assertRaises(BatchConflict):
                    replace(**item)
                    await self.manager.attempts.read(key)
            for name in ("resolved_selection", "bound_resources", "settings", "positive_prompt", "negative_prompt",
                         "resolved_prompt", "prompt_assembly", "single_runtime", "lora_runtime", "execution_context"):
                with self.subTest(field=name), self.assertRaises(BatchConflict):
                    replace(details=packed(encoded_detail({**details, name: []})))
                    await self.manager.attempts.read(key)
            for name in ("image", "original", "sample_seed", "batch_id", "sequence", "prompt_id"):
                with self.subTest(extra=name), self.assertRaises(BatchConflict):
                    replace(details=packed(encoded_detail({**details, name: {}})))
                    await self.manager.attempts.read(key)
            with patch.object(zlib, "decompressobj", side_effect=AssertionError("read oversized stream")):
                replace(details={**box, "bytes": 2 * 1024 * 1024 + 1})
                with self.assertRaises(BatchConflict):
                    await self.manager.attempts.read(key)
            for name, value in {
                "missing prompts": packed(encoded_detail(details["settings"])),
                "invalid box": {**box, "bytes": True},
                "duplicate selection": packed(b'{"resolved_selection":{},' + raw[1:]),
                "duplicate resources": packed(b'{"bound_resources":{},' + raw[1:]),
                "second stream": {**box, "zlib_b64": base64.b64encode(stream + stream).decode()},
                "overflow": {**box, "bytes": len(raw) - 1},
                "truncated": {**box, "zlib_b64": base64.b64encode(stream[:-1]).decode()},
            }.items():
                with self.subTest(label=name), self.assertRaises(BatchConflict):
                    replace(details=value)
                    await self.manager.attempts.read(key)
            duplicate = stored.replace('"details":', '"details":{},"details":', 1)
            self.assertNotEqual(stored, duplicate)
            with db:
                db.execute("UPDATE batch_attempts SET evidence_json=?,evidence_digest=? WHERE attempt_id=?",
                           (duplicate, hashlib.sha256(duplicate.encode()).hexdigest(), key))
            with self.assertRaises(BatchConflict):
                await self.manager.attempts.read(key)
            # A late receipt must remain unarchived even with a matching outer checksum.
            self.remote["remote-1"] = self.result("remote-1")
            await self.post(batch, "check", status=409)
            self.assertEqual(db.execute("SELECT count(*) FROM images").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM batch_attempts WHERE attempt_id=?", (key,)).fetchone()[0],
                             "unknown")
        self.assertEqual(self.positions(), [1])
        self.assertEqual(len(self.sent), 1)


class AttemptEvidenceTests(RecoveryFixture):
    @patch("anima_webui.batch_attempts._encode_evidence", new=legacy_settings_envelope)
    async def test_legacy_pair_conversion_keeps_each_draw_and_its_settings(self):
        await self.check_pair_conversion(2)

    async def test_pair_conversion_keeps_each_draw_and_its_settings(self):
        await self.check_pair_conversion(3)

    async def check_pair_conversion(self, version):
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
            self.assertEqual(stored["version"], version)
            if version == 3:
                # Decode the persisted bytes independently of BatchAttempts.read.
                details = json.loads(zlib.decompress(base64.b64decode(stored["details"]["zlib_b64"], validate=True)))
            else:
                details = stored["details"]
            record = await self.manager.attempts.read(key)
            expanded = record["evidence"]
            if version == 3:
                self.assertEqual(encoded_detail(details), encoded_detail(expanded["details"]))
            self.assertEqual(expanded["details"]["settings"], image["settings"])
            self.assertIn("🫧", expanded["details"]["settings"]["negative_prompt"])
            self.assertEqual(details["resolved_selection"], image["resolved_selection"])
            self.assertEqual(details["resolved_selection"], metadata["resolved_selection"])
            self.assertTrue(details["resolved_selection"]["pose"])
            self.assertEqual(details["positive_prompt"], image["positive_prompt"])
            self.assertEqual(details["bound_resources"], metadata["bound_resources"])
            original = json.dumps(expanded, ensure_ascii=False, separators=(",", ":"))
            self.assertGreaterEqual(len(original.encode()) - len(raw.encode()), 1024)

    @patch("anima_webui.batch_attempts._encode_evidence", new=legacy_settings_envelope)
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

    @patch("anima_webui.batch_attempts._encode_evidence", new=legacy_settings_envelope)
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
@pytest.mark.parametrize("version", [2, 3])
def test_utf16_proof_listing_and_duplicate_after_deletion(tmp_path, encoding, version, monkeypatch):
    if version == 2:
        monkeypatch.setattr("anima_webui.batch_attempts._encode_evidence", legacy_settings_envelope)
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
            assert saved["evidence"]["version"] == version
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
