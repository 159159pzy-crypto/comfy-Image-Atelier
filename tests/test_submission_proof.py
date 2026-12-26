"""Generation consent and proof must survive the full HTTP / attempt / artwork path."""
from __future__ import annotations

import copy
from contextlib import asynccontextmanager
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.comfy import ComfyError, ComfyResultUnavailable
from anima_webui.comfy_extension.atelier_resources.model_protocol import CHECK, LOADER, ModelTarget
from anima_webui.batch_requests import BatchConflict
from anima_webui.entry_identity import digest
from anima_webui.server import HISTORY_KEY, MANAGER_KEY, create_app
from anima_webui.submission_models import validate_attempt_model
from anima_webui.workflow import DEFAULT_SETTINGS
from test_server import FakeComfy, _write_fake_tools


class ProofComfy(FakeComfy):
    """A real graph round trip with a controllable execution result. No GPU."""
    protected = False
    fingerprint = "v2:" + "1" * 64
    sha256 = "a" * 64
    tamper = None
    refuse_pin = False

    async def resource_inspection(self, **kwargs):
        return {"version": 1, "supported": True, "items": [
            {"kind": "models", "name": DEFAULT_SETTINGS["model_name"], "roles": ["anima.model"],
             "source": "header", "status": "recognized", "fingerprint": self.fingerprint}
        ]}

    async def model_load_capability(self):
        return {"supported": self.protected}

    async def prepare_model_load(self, unet_name, fingerprint, *, original=None):
        if self.refuse_pin or fingerprint != self.fingerprint:
            raise ComfyError("主模型在核验时被替换")
        return ModelTarget(unet_name, fingerprint, self.sha256)

    async def submit(self, payload):
        await super().submit(payload)
        return "prompt-" + str(len(self.submissions))

    async def wait_for_history(self, prompt_id, **kwargs):
        payload = self.submissions[-1]
        graph = copy.deepcopy(payload["prompt"])
        saves = [key for key, node in graph.items() if node["class_type"] == "SaveImage"]
        answer = {"prompt": [1, prompt_id, graph, copy.deepcopy(payload["extra_data"])],
                  "status": {"completed": True, "status_str": "success", "messages": []},
                  "outputs": {saves[0]: {"images": [
                      {"filename": f"{prompt_id}-{i}.png", "subfolder": "", "type": "output"} for i in range(2)
                  ]}}}
        for key, node in graph.items():
            if node["class_type"] != CHECK:
                continue
            v = node["inputs"]
            target = ModelTarget(v["unet_name"], v["fingerprint"], v["sha256"])
            record = target.for_attempt(v["attempt_id"]).evidence(v["weight_dtype"], "b" * 32)
            answer["outputs"][key] = {"atelier_model_load": [record]}
            if self.tamper:
                self.tamper(answer, key, record)
        self.answer = copy.deepcopy(answer)
        return answer


class SubmissionProofTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tools = _write_fake_tools(self.root)
        self.comfy = ProofComfy()
        self.addAsyncCleanup(self.close)
        await self.open()

    async def open(self):
        app = create_app(data_dir=self.root / "data", comfy=self.comfy, anima_tools_dir=self.tools)
        self.manager = app[MANAGER_KEY]
        self.history = app[HISTORY_KEY]
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def close(self):
        await self.manager.wait()
        await self.client.close()

    async def submit(self, key, status, *, single=False, token="", **data):
        settings = {"count": 1, "request_id": key, **data}
        if single:
            settings.update(workbench="single", single={"positive_prompt": "green apple"})
        headers = {"X-Atelier-Confirm-Model": token} if token else {}
        response = await self.client.post("/api/batches", json=settings, headers=headers)
        result = await response.json()
        self.assertEqual(response.status, status, str(result)[:600])
        return result

    async def challenge(self, key, **kwargs):
        before = len(self.comfy.submissions)
        result = await self.submit(key, 409, **kwargs)
        self.assertEqual(result["code"], "model_confirmation_required")
        self.assertIn(DEFAULT_SETTINGS["model_name"], result["error"])
        self.assertTrue(result["confirmation"])
        self.assertEqual(before, len(self.comfy.submissions))
        self.assertIsNone(self.history.connection.execute(
            "SELECT 1 FROM batch_requests WHERE request_id=?", (key,)).fetchone())
        return result["confirmation"]

    def images(self):
        return [dict(row) for row in self.history.connection.execute("SELECT * FROM images ORDER BY id")]

    def use_lora_manager(self):
        self.comfy.protected = True
        self.comfy.preview_items = [{"filename": "ink.safetensors", "trigger_words": []}]
        self.comfy.lora_filenames = AsyncMock(return_value=["ink.safetensors"])

        def unwrap(answer, key, receipt):
            for node in answer["prompt"][2].values():
                if node["class_type"] == "Lora Loader (LoraManager)":
                    inputs = node["inputs"]
                    inputs["loras"] = inputs["loras"]["__value__"]
            for output in answer["outputs"].values():
                if "images" in output:
                    output["images"] = output["images"][:1]

        self.comfy.tamper = unwrap
        return [{"filename": "ink.safetensors", "enabled": True, "strength": 0.6}]

    async def test_unwrapped_lora_history_completes_all_draws_with_verified_outputs(self):
        loras = self.use_lora_manager()
        await self.submit("lora-manager", 201, count=3, loras=loras)
        state = await self.manager.wait()
        self.assertEqual(state["status"], "completed", state.get("error"))
        self.assertEqual(len(self.comfy.submissions), 3)
        self.assertEqual([row["sequence"] for row in self.images()], [1, 2, 3])
        for row in self.images():
            item = await self.history.get_image(row["id"])
            self.assertEqual(item["model_load"]["status"], "verified")

    async def test_late_lora_history_matches_original_digest_and_resumes_only_remaining_draws(self):
        loras = self.use_lora_manager()
        wait = self.comfy.wait_for_history
        self.comfy.wait_for_history = AsyncMock(side_effect=ComfyResultUnavailable("prompt-1"))
        batch = await self.submit("late-lora", 201, count=2, loras=loras)
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        self.comfy.wait_for_history = wait
        answer = await wait("prompt-1")
        payload, = self.comfy.submissions
        attempt = payload["extra_data"]["atelier_attempt_id"]
        original = await self.manager.attempts.read(attempt)
        # 2.0.1 stored the submitted widgets verbatim, excluding metadata.
        submitted = {key: {"class_type": node["class_type"], "inputs": node["inputs"]}
                     for key, node in payload["prompt"].items()}
        self.assertEqual(original["evidence"]["checked_graph_digest"], digest(submitted))
        await self.close()
        self.comfy.history_receipt = AsyncMock(return_value=None)
        await self.open()
        path = "/api/batches/" + batch["id"] + "/"
        missing = await self.client.post(path + "check", json={})
        self.assertEqual(missing.status, 200)
        self.assertEqual((await missing.json())["recovery"][0]["unknown_count"], 1)
        self.assertFalse(self.images())

        changed = copy.deepcopy(answer)
        stack = next(node["inputs"]["loras"] for node in changed["prompt"][2].values()
                     if node["class_type"] == "Lora Loader (LoraManager)" and node["inputs"]["loras"])
        stack[0]["strength"] += 0.1
        self.comfy.history_receipt.return_value = changed
        self.assertEqual((await self.client.post(path + "check", json={})).status, 409)
        self.assertFalse(self.images())

        self.comfy.history_receipt.return_value = answer
        for _ in range(2):
            response = await self.client.post(path + "check", json={})
            self.assertEqual(response.status, 200)
            pending, = (await response.json())["recovery"]
            self.assertEqual(pending["next_sequence"], 2)
            self.assertEqual([row["sequence"] for row in self.images()], [1])
        self.assertEqual(len(self.comfy.submissions), 1)
        self.assertEqual((await self.manager.attempts.read(attempt))["evidence"], original["evidence"])
        self.assertTrue(self.manager.requests.witness.matches(self.history.connection, batch["id"]))
        response = await self.client.post(path + "resume", json={"revision": pending["revision"]})
        self.assertEqual(response.status, 201)
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertEqual([row["sequence"] for row in self.images()], [1, 2])
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_no_proof_consent_is_scoped_reusable_and_durable_across_both_editors(self):
        token = await self.challenge("one")
        await self.challenge("one", token="wrong")
        accepted = await self.submit("one", 201, token=token)
        await self.manager.wait()
        plan = accepted["resource_resolution"]["model_load"]
        self.assertEqual(plan["status"], "unverified")
        self.assertTrue(plan["warning"])
        self.assertEqual(1, len(self.comfy.submissions))
        self.assertEqual(accepted["id"], (await self.submit("one", 201))["id"])
        for row in self.images():
            item = await self.history.get_image(row["id"])
            evidence = item["bound_resources"]["resource_resolution"]["model_load"]
            self.assertEqual(evidence["status"], "unverified")
            self.assertEqual(item["model_load"], {"status": "unverified"})
            self.assertNotIn("receipt", evidence)
            self.assertNotIn(token, str(item))
        await self.close()
        await self.open()
        again = await self.submit("two", 201, single=True)
        self.assertTrue(again["resource_resolution"]["model_load"]["warning"])
        await self.manager.wait()
        self.assertEqual(2, len(self.comfy.submissions))
        self.comfy.fingerprint = "v2:" + "2" * 64
        replacement = await self.challenge("changed", single=True, token=token)
        self.comfy.environment_id = "new-environment"
        await self.challenge("changed", single=True, token=replacement)

    async def test_name_only_approval_expires_when_the_workbench_reopens(self):
        self.comfy.fingerprint = ""
        token = await self.challenge("unidentified")
        response = await self.client.post("/api/batches", json={"count": 1, "request_id": "unidentified"},
                                          headers=[("X-Atelier-Confirm-Model", token)] * 2)
        self.assertEqual(response.status, 400)
        self.assertFalse(self.comfy.submissions)
        await self.submit("unidentified", 201, token=token)
        await self.manager.wait()
        await self.submit("same-session", 201, single=True)
        await self.close()
        self.comfy.sha256 = "d" * 64
        await self.open()
        await self.challenge("new-session")
        self.assertEqual(2, len(self.comfy.submissions))

    async def _reopen_name_only_batch(self):
        self.comfy.fingerprint = ""
        token = await self.challenge("interrupted", count=2)
        wait = self.comfy.wait_for_history
        self.comfy.wait_for_history = AsyncMock(side_effect=ComfyResultUnavailable("prompt-1"))
        batch = await self.submit("interrupted", 201, count=2, token=token)
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        await self.close()
        self.comfy.sha256 = "d" * 64
        self.comfy.wait_for_history = wait
        self.comfy.history_receipt = AsyncMock(return_value=None)
        self.comfy.prompt_queued = AsyncMock(return_value=False)
        await self.open()
        path = "/api/batches/" + batch["id"] + "/"
        response = await self.client.post(path + "check", json={})
        self.assertEqual(response.status, 200)
        pending, = (await response.json())["recovery"]
        self.assertEqual(pending["next_sequence"], 2)
        self.assertEqual(len(self.comfy.submissions), 1)
        return path, {"revision": pending["revision"]}, pending["attempts"][0]["attempt_id"]

    async def _confirm_recovery(self, path, body, status, *, token="", copies=1):
        headers = [("X-Atelier-Confirm-Model", token)] * copies if token else []
        response = await self.client.post(path, json=body, headers=headers)
        result = await response.json()
        self.assertEqual(response.status, status, str(result)[:280])
        if status == 409:
            self.assertEqual(result["code"], "model_confirmation_required")
            self.assertIn(DEFAULT_SETTINGS["model_name"], result["error"])
            self.assertEqual(len(self.comfy.submissions), 1)
            self.assertEqual(self.images(), [])
            return result["confirmation"]

    async def test_name_only_resume_needs_current_consent_for_the_original_draw(self):
        path, body, attempt = await self._reopen_name_only_batch()
        token = await self._confirm_recovery(path + "resume", body, 409)
        await self._confirm_recovery(path + "resume", body, 400, token=token, copies=2)
        supplement = await self._confirm_recovery(
            path + "replace", {**body, "attempt_id": attempt}, 409, token=token)
        self.assertNotEqual(supplement, token)
        await self._confirm_recovery(path + "resume", body, 409, token=supplement)
        current, = (await (await self.client.get("/api/batches/current")).json())["recovery"]
        self.assertEqual(current["revision"], body["revision"])
        await self._confirm_recovery(path + "resume", body, 201, token=token)
        await self.manager.wait()
        self.assertEqual([row["sequence"] for row in self.images()], [2, 2])
        self.assertEqual(len(self.comfy.submissions), 2)
        await self.submit("remembered", 201, single=True)

    async def test_name_only_replacement_needs_current_consent_before_a_new_attempt(self):
        path, body, attempt = await self._reopen_name_only_batch()
        body["attempt_id"] = attempt
        token = await self._confirm_recovery(path + "replace", body, 409)
        other = await self.challenge("different-action")
        await self._confirm_recovery(path + "replace", body, 409, token=other)
        await self._confirm_recovery(path + "replace", body, 201, token=token)
        await self.manager.wait()
        self.assertEqual([row["sequence"] for row in self.images()], [1, 1])
        self.assertEqual(len(self.comfy.submissions), 2)
        self.assertEqual(self.history.connection.execute(
            "SELECT status FROM batch_attempts WHERE attempt_id=?", (attempt,)).fetchone()[0], "unknown")

    async def test_invalidated_approval_stops_an_already_prepared_native_draw_before_send(self):
        token = await self.challenge("changed")
        grant = self.manager.attempts.grant

        async def invalidate(*args, **kwargs):
            def retire():
                with self.history.connection as db:
                    db.execute("DELETE FROM model_approvals")
            await self.history._call(retire)
            await grant(*args, **kwargs)

        self.manager.attempts.grant = invalidate
        await self.submit("changed", 201, token=token)
        state = await self.manager.wait()
        self.assertEqual(self.comfy.submissions, [])
        self.assertIn("主模型", state["error"])
        self.assertEqual(self.history.connection.execute("SELECT count(*) FROM batch_attempts").fetchone()[0], 0)

    async def test_supported_loader_binds_dispatch_and_both_outputs_to_unique_checked_attempts(self):
        self.comfy.protected = True
        expected = ModelTarget(DEFAULT_SETTINGS["model_name"], self.comfy.fingerprint, self.comfy.sha256)
        for single in (False, True):
            admitted = await self.submit("protected-" + str(single), 201, single=single)
            await self.manager.wait()
            self.assertEqual(self.manager.state["status"], "completed", self.manager.state.get("error"))
            plan = admitted["resource_resolution"]["model_load"]
            self.assertEqual(plan["target"], asdict(expected))
            self.assertEqual(plan["status"], "required")
            payload = self.comfy.submissions[-1]
            attempt = payload["extra_data"]["atelier_attempt_id"]
            self.assertEqual(1, sum(n["class_type"] == LOADER for n in payload["prompt"].values()))
            gate, = (n for n in payload["prompt"].values() if n["class_type"] == CHECK)
            self.assertEqual(attempt, gate["inputs"]["attempt_id"])
            saved = self.history.connection.execute(
                "SELECT * FROM batch_attempts WHERE attempt_id=?", (attempt,)).fetchone()
            self.assertEqual(saved["status"], "completed")
            proof = (await self.manager.attempts.read(attempt))["evidence"]
            self.assertEqual(proof["attempt_id"], json.loads(saved["evidence_json"])["attempt_id"])
            self.assertNotIn("source_id", proof["details"]["bound_resources"])
            self.assertEqual(proof["details"]["bound_resources"],
                             payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]["bound_resources"])
            for image in self.images()[-2:]:
                item = await self.history.get_image(image["id"])
                self.assertEqual(item["bound_resources"],
                                 payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]["bound_resources"])
                info = item["model_load"]
                self.assertEqual(info["status"], "verified")
                self.assertEqual((info["version"], info["sha256"]), (1, expected.sha256))
                self.assertEqual(info["prompt_id"], saved["prompt_id"])
                self.assertEqual(info["receipt"], expected.for_attempt(attempt).evidence(
                    gate["inputs"]["weight_dtype"], "b" * 32))
        self.assertEqual(4, len(self.images()))
        self.assertEqual(2, len({p["extra_data"]["atelier_attempt_id"] for p in self.comfy.submissions}))

    async def test_protected_dispatch_cannot_be_downgraded_or_redirected_after_submission(self):
        self.comfy.protected = True
        await self.submit("bound", 201)
        await self.manager.wait()
        attempt = self.comfy.submissions[-1]["extra_data"]["atelier_attempt_id"]
        proof = (await self.manager.attempts.read(attempt))["evidence"]
        validate_attempt_model(proof)
        for defect in ("graph", "plan", "status", "owner", "fingerprint", "unet", "model_name"):
            data = copy.deepcopy(proof)
            details = data["details"]
            bound = details["bound_resources"]
            resolution = bound["resource_resolution"]
            plan = resolution["model_load"]
            if defect == "graph":
                del data["checked_graph_digest"]
            elif defect == "plan":
                del resolution["model_load"]
            elif defect == "status":
                plan.update(status="unverified", warning="unverified")
            elif defect == "owner":
                plan["selection"]["environment_id"] = "another"
            elif defect == "fingerprint":
                plan["selection"]["fingerprint"] = "other"
            elif defect == "unet":
                bound["unet"] = "other.safetensors"
            else:
                details["settings"]["model_name"] = "other.safetensors"
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                validate_attempt_model(data)

    async def test_confirmation_never_overrides_known_wrong_selection_or_failed_pin(self):
        token = await self.challenge("stale")
        await self.submit("stale", 400, token=token, model_name="removed.safetensors")
        self.comfy.protected = self.comfy.refuse_pin = True
        failed = await self.submit("stale", 503, token=token)
        self.assertIn("替换", failed["error"])
        self.assertFalse(self.comfy.submissions)
        self.assertFalse(self.images())

    async def test_an_approval_cannot_survive_failed_admission_or_be_applied_to_another_payload(self):
        token = await self.challenge("unchanged")
        await self.challenge("changed-body", single=True, token=token)
        self.history.connection.execute("""CREATE TRIGGER fail_review AFTER INSERT ON model_approvals
            BEGIN SELECT RAISE(ABORT,'write interrupted'); END""")
        await self.submit("unchanged", 503, token=token)
        self.history.connection.execute("DROP TRIGGER fail_review")
        await self.challenge("new")
        self.assertEqual(self.history.connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 0)
        self.assertFalse(self.comfy.submissions)

    async def test_authorization_lapse_and_preflight_replacement_do_not_downgrade_to_native(self):
        self.comfy.protected = True
        original = self.manager.resource_resolver

        async def swapped(settings, **kwargs):
            if kwargs.get("submission"):
                self.comfy.fingerprint = "v2:" + "c" * 64
            return await original(settings, **kwargs)

        self.manager.resource_resolver = swapped
        await self.submit("replaced", 201)
        await self.manager.wait()
        self.assertEqual(self.manager.state["status"], "error")
        self.assertFalse(self.comfy.submissions)
        self.assertEqual(self.history.connection.execute("SELECT COUNT(*) FROM batch_attempts").fetchone()[0], 0)

        async def old_server(settings, **kwargs):
            if kwargs.get("submission"):
                self.comfy.protected = False
            return await original(settings, **kwargs)

        self.manager.resource_resolver = old_server
        await self.submit("lost-loader", 201)
        await self.manager.wait()
        self.assertEqual(self.manager.state["status"], "error")
        self.assertFalse(self.comfy.submissions)
        self.assertFalse(self.images())

    async def test_late_reconciliation_uses_the_same_attempt_and_rejects_changed_duplicate_proof(self):
        self.comfy.protected = True
        self.comfy.tamper = lambda h, k, r: r.update(sha256="0" * 64)
        await self.submit("recover", 201)
        await self.manager.wait()
        self.assertEqual(self.manager.state["status"], "unknown")
        answer = self.comfy.answer
        output = next(o for o in answer["outputs"].values() if "atelier_model_load" in o)
        receipt = output["atelier_model_load"][0]
        receipt["sha256"] = self.comfy.sha256
        for node in answer["prompt"][2].values():
            node["is_changed"] = ["runtime only"]
        await self.close()
        await self.open()
        before = len(self.comfy.submissions)
        for _ in range(2):
            progress = await self.manager.outputs.receive(receipt["attempt_id"], "prompt-1", answer)
            self.assertEqual((progress["completed"], progress["output_count"]), (1, 2))
        receipt["source_id"] = "c" * 32
        with self.assertRaisesRegex(BatchConflict, "模型"):
            await self.manager.outputs.receive(receipt["attempt_id"], "prompt-1", answer)
        self.assertEqual(before, len(self.comfy.submissions))
        self.assertEqual(len(self.images()), 2)

    async def test_history_never_elevates_an_unlinked_or_edited_image_claim(self):
        self.comfy.protected = True
        await self.submit("linked", 201)
        await self.manager.wait()
        one, two = self.images()
        bound = json.loads(one["bound_resources_json"])
        bound["resource_resolution"]["model_load"]["target"]["sha256"] = "0" * 64
        with self.history.connection as db:
            db.execute("UPDATE images SET bound_resources_json=? WHERE id=?", (json.dumps(bound), one["id"]))
        changed = await self.history.get_image(one["id"])
        intact = await self.history.get_image(two["id"])
        self.assertEqual(changed["model_load"]["status"], "unverified")
        self.assertEqual(intact["model_load"]["status"], "verified")
        with self.history.connection as db:
            db.execute("DELETE FROM attempt_model_load")
        self.assertEqual((await self.history.get_image(two["id"]))["model_load"]["status"], "unverified")

    async def test_uncertain_proof_keeps_dispatch_but_does_not_certify_or_count_outputs(self):
        self.comfy.protected = True
        for i, change in enumerate((
            lambda h, k, r: r.update(attempt_id="unrelated"),
            lambda h, k, r: h["outputs"].pop(k),
            lambda h, k, r: h["status"]["messages"].append(["execution_cached", {"nodes": [k]}]),
            lambda h, k, r: h["prompt"][2][k]["inputs"].update(weight_dtype="fp8_e4m3fn"),
        )):
            self.comfy.tamper = change
            await self.submit("untrusted-" + str(i), 201)
            await self.manager.wait()
            self.assertEqual("unknown", self.manager.state["status"], self.manager.state.get("error"))
            self.assertIn("核", self.manager.state["error"])
            self.assertEqual(0, self.manager.state["completed"])
            self.assertEqual(i + 1, len(self.comfy.submissions))
            self.assertFalse(self.images())

    async def verified_pair(self, key="linked"):
        self.comfy.protected = True
        await self.submit(key, 201)
        self.assertEqual((await self.manager.wait())["status"], "completed")
        left, right = self.images()[-2:]
        for image in (left, right):
            item = await self.history.get_image(image["id"])
            self.assertEqual(item["model_load"]["status"], "verified")
        return left["id"], right["id"]

    @asynccontextmanager
    async def damaged(self, table, key, identity, mutation):
        # Finish each injection on the history writer. A savepoint left open
        # across await could be committed or rolled back by the preview worker.
        column = mutation.split("=", 1)[0]
        condition = f"WHERE {key}=?"

        def inject():
            with self.history.connection as db:
                value = db.execute(f"SELECT {column} FROM {table} {condition}", (identity,)).fetchone()[0]
                self.assertEqual(db.execute(f"UPDATE {table} SET {mutation} {condition}", (identity,)).rowcount, 1)
                return value

        def restore(value):
            with self.history.connection as db:
                self.assertEqual(db.execute(f"UPDATE {table} SET {column}=? {condition}", (value, identity)).rowcount, 1)

        value = await self.history._call(inject)
        try:
            yield
        finally:
            await self.history._call(restore, value)

    async def test_a_damaged_attempt_cannot_certify_any_slot_or_break_another_attempt(self):
        await self.verified_pair()
        first = self.comfy.submissions[0]["extra_data"]["atelier_attempt_id"]
        intact = await self.verified_pair("intact")
        for table, mutation in (
            ("batch_attempts", "evidence_json='{}'"),
            ("batch_attempts", "evidence_json=x'80'"),
            ("batch_attempts", "evidence_json=CAST(x'80' AS TEXT)"),
            ("batch_attempts", "evidence_digest='stale'"),
            ("batch_attempts", "input_digest='swapped'"),
            ("batch_attempts", "sample_seed=sample_seed+1"),
            ("attempt_model_load", "proof_json=x'80'"),
            ("attempt_model_load", "proof_json=CAST(x'80' AS TEXT)"),
            ("attempt_model_load", "proof_digest='stale'"),
        ):
            with self.subTest(mutation=mutation):
                async with self.damaged(table, "attempt_id", first, mutation):
                    page = await self.history.list_images()
                    self.assertEqual(len(page["items"]), 4)
                    for item in page["items"]:
                        expected = "verified" if item["id"] in intact else "unverified"
                        self.assertEqual(item["model_load"]["status"], expected)
                    if mutation.startswith("evidence_"):
                        with self.assertRaises(BatchConflict):
                            await self.manager.attempts.read(first)

    async def test_a_legacy_proof_without_a_dispatch_binding_stays_readable_but_uncertified(self):
        await self.verified_pair()
        with self.history.connection as db:
            proof = json.loads(db.execute("SELECT proof_json FROM attempt_model_load").fetchone()[0])
            proof.pop("dispatch_digest")
            proof.pop("works")
            db.execute("UPDATE attempt_model_load SET proof_json=?,proof_digest=?", (json.dumps(proof), digest(proof)))
        for _ in range(2):
            items = (await self.history.list_images())["items"]
            self.assertEqual(len(items), 2)
            for item in items:
                self.assertEqual(item["model_load"], {"status": "unverified"})
                self.assertTrue(item["output"]["attempt_id"])
            with self.history.connection as db:
                db.execute("DROP TABLE IF EXISTS attempt_model_load")

    async def test_a_late_duplicate_after_deletion_keeps_the_other_work_verified(self):
        left, right = await self.verified_pair()
        attempt = self.comfy.submissions[0]["extra_data"]["atelier_attempt_id"]
        self.assertTrue(await self.history.delete_image(left))
        result = await self.manager.outputs.receive(attempt, "prompt-1", self.comfy.answer)
        self.assertEqual((result["completed"], result["output_count"]), (1, 2))
        self.assertEqual([item["id"] for item in self.images()], [right])
        self.assertEqual((await self.history.get_image(right))["model_load"]["status"], "verified")

    async def test_a_genuine_earlier_receipt_cannot_certify_a_later_run_with_the_same_model(self):
        await self.verified_pair()
        old = next(out["atelier_model_load"] for out in self.comfy.answer["outputs"].values()
                   if "atelier_model_load" in out)

        def reuse(answer, key, record):
            answer["outputs"][key]["atelier_model_load"] = old

        self.comfy.tamper = reuse
        await self.submit("replay-old", 201)
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        self.assertEqual(len(self.images()), 2)
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_a_damaged_slot_loses_only_its_own_proof(self):
        left, right = await self.verified_pair()
        for table, mutation in (
            ("attempt_outputs", "receipt_digest='stale'"),
            ("attempt_outputs", "position=position+7"),
            ("attempt_outputs", "node_id='another-node'"),
            ("images", "filename='unrelated.png'"),
            ("images", "file_type='input'"),
            ("images", "subfolder='../another'"),
            ("images", "sample_seed=sample_seed+1"),
            ("images", "prompt_seed=prompt_seed+1"),
            ("images", "positive_prompt='not the generated prompt'"),
        ):
            with self.subTest(mutation=mutation):
                key = "id" if table == "images" else "image_id"
                async with self.damaged(table, key, left, mutation):
                    self.assertEqual((await self.history.get_image(right))["model_load"]["status"], "verified")
                    self.assertEqual((await self.history.get_image(left))["model_load"]["status"], "unverified")

    async def test_same_image_twice_still_has_two_distinct_bound_positions(self):
        def duplicate(answer, key, record):
            images = next(out["images"] for out in answer["outputs"].values() if "images" in out)
            images[1] = images[0].copy()

        self.comfy.tamper = duplicate
        left, right = await self.verified_pair()
        items = (await self.history.list_images())["items"]
        self.assertEqual(items[0]["filename"], items[1]["filename"])
        self.assertNotEqual(items[0]["work_id"], items[1]["work_id"])
        attempt = items[0]["output"]["attempt_id"]
        await self.manager.outputs.receive(attempt, "prompt-1", self.comfy.answer)
        self.assertEqual(len(self.images()), 2)
        # A restored database could swap the two slot links, even if the filenames coincide.
        with self.history.connection as db:
            db.execute("UPDATE attempt_outputs SET position=position+2")
            db.execute("UPDATE attempt_outputs SET position=3-position")
        for image_id in (left, right):
            self.assertEqual((await self.history.get_image(image_id))["model_load"]["status"], "unverified")

    async def test_environment_change_during_receipt_is_not_a_verified_result(self):
        self.comfy.protected = True
        self.comfy.tamper = lambda *args: setattr(self.comfy, "environment_id", "different-peer")
        self.comfy.image_bytes = AsyncMock()
        await self.submit("peer", 201)
        result = await self.manager.wait()
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(self.images())
        self.comfy.image_bytes.assert_not_called()

    async def test_environment_change_during_original_capture_also_quarantines_the_receipt(self):
        self.comfy.protected = True
        read = self.comfy.image_bytes

        async def changed(*args, **kwargs):
            self.comfy.environment_id = "different-peer"
            return await read(*args, **kwargs)

        self.comfy.image_bytes = AsyncMock(side_effect=changed)
        await self.submit("capture", 201)
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        self.assertFalse(self.images())
        self.comfy.image_bytes.assert_awaited_once()

    async def test_late_checked_graph_without_extra_data_must_still_bind_this_exact_attempt(self):
        self.comfy.protected = True
        wait = self.comfy.wait_for_history

        async def lost(prompt_id, **kwargs):
            await wait(prompt_id, **kwargs)
            raise ComfyResultUnavailable(prompt_id)

        self.comfy.wait_for_history = lost
        receipt = await self.submit("late", 201)
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        old = self.comfy.answer
        old["prompt"][3] = {}
        for node in old["prompt"][2].values():
            node["is_changed"] = ["runtime-metadata"]

        async def check(answer, expected):
            self.comfy.history_receipt = AsyncMock(return_value=answer)
            response = await self.client.post(f"/api/batches/{receipt['id']}/check", json={})
            self.assertEqual(response.status, expected, await response.text())
            self.assertEqual(len(self.comfy.submissions), 1)

        key = next(k for k, node in old["prompt"][2].items() if node["class_type"] == CHECK)
        wrong = copy.deepcopy(old)
        wrong["prompt"][2][key]["inputs"]["attempt_id"] = "0" * 32
        await check(wrong, 409)
        wrong = copy.deepcopy(old)
        wrong["prompt"][3]["atelier_attempt_id"] = "0" * 32
        await check(wrong, 409)
        wrong = copy.deepcopy(old)
        wrong["prompt"][3] = self.comfy.submissions[0]["extra_data"]
        wrong["status"] = {"status_str": "error"}
        save = next(n for n in wrong["prompt"][2].values() if n["class_type"] == "SaveImage")
        save["inputs"]["filename_prefix"] = "someone else"
        await check(wrong, 409)
        self.assertFalse(self.images())
        await check(old, 200)
        self.assertEqual(len(self.images()), 2)
        for item in (await self.history.list_images())["items"]:
            self.assertEqual(item["model_load"]["status"], "verified")
            self.assertEqual(item["original"]["status"], "unverified")
