"""Generation consent and proof must survive the full HTTP / attempt / artwork path."""
from __future__ import annotations

import copy
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.comfy import ComfyError
from anima_webui.comfy_extension.atelier_resources.model_protocol import CHECK, LOADER, ModelTarget
from anima_webui.batch_requests import BatchConflict
from anima_webui.server import HISTORY_KEY, MANAGER_KEY, create_app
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
            self.assertNotIn("source_id", json.loads(saved["evidence_json"])["details"]["bound_resources"])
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
