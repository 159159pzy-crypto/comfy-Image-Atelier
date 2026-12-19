"""A selection permits a new run. Only a matching execution receipt proves a load."""
from __future__ import annotations

from dataclasses import asdict
import hmac
import json
import secrets

from .comfy import ComfyError
from .comfy_extension.atelier_resources.model_protocol import (
    FORMATS, VERSION, ModelAttempt, ModelReceipt, ModelTarget,
)
from .entry_identity import digest
from .model_load import executable_graph, model_load_receipt
from .workflow import WorkflowError


def initialize(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS model_approvals (
        environment_id TEXT NOT NULL, model_name TEXT NOT NULL, selection_digest TEXT NOT NULL,
        PRIMARY KEY(environment_id, model_name)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS attempt_model_load (
        attempt_id TEXT PRIMARY KEY REFERENCES batch_attempts(attempt_id),
        proof_json TEXT NOT NULL, proof_digest TEXT NOT NULL
    )""")


class ConfirmationRequired(WorkflowError):
    def __init__(self, plan: dict, token: str):
        super().__init__(plan["warning"])
        self.payload = {"code": "model_confirmation_required", "error": str(self), "confirmation": token}


def _selection(resolution: dict, environment_id: str) -> dict:
    name = resolution["effective_settings"]["model_name"]
    rows = [r for r in resolution["resources"] if r["field"] == "model_name"]
    if len(rows) != 1 or rows[0]["kind"] != "models" or rows[0]["name"] != name:
        raise WorkflowError("主模型缺少唯一的加载器选项，请刷新资源")
    return {"environment_id": environment_id, "unet_name": name,
            "fingerprint": rows[0].get("fingerprint", ""),
            "inspected_sha256": rows[0].get("verified_sha256", "")}


async def _supported(client, selection: dict) -> bool:
    negotiate = getattr(client, "model_load_capability", None)
    return bool(negotiate and selection["unet_name"].lower().endswith(FORMATS)
                and (await negotiate()).get("supported") is True)


async def plan_model(client, resolution: dict, environment_id: str, *,
                     original: ModelReceipt | None = None) -> dict:
    selection = _selection(resolution, environment_id)
    name = selection["unet_name"]
    plan = {"version": VERSION, "selection": selection}
    if not await _supported(client, selection):
        if original is not None:
            raise WorkflowError("当前环境不能在采样前核实原主模型，不能直接重生成")
        return {**plan, "status": "unverified", "warning":
                f"当前环境无法核实主模型「{name}」的实际加载来源。这次能生成新作，但作品可能无法直接重生成。"}
    # Once a protected path is advertised, failures are not a compatibility fallback.
    target = await client.prepare_model_load(name, selection["fingerprint"], original=original)
    if (not isinstance(target, ModelTarget) or target.unet_name != name
            or target.fingerprint != selection["fingerprint"]
            or selection["inspected_sha256"] and target.sha256 != selection["inspected_sha256"]
            or original and original.attempt.target.sha256 != target.sha256):
        raise ComfyError("核验的主模型与选定文件不一致")
    return {**plan, "status": "required", "target": asdict(target)}


def model_attempt(plan: dict, attempt_id: str) -> ModelAttempt | None:
    if plan["status"] == "unverified":
        return None
    if plan["status"] != "required" or plan["version"] != VERSION:
        raise WorkflowError("未知的主模型核验要求")
    return ModelTarget(**plan["target"]).for_attempt(attempt_id)


async def recheck_model(client, plan: dict, current: dict, environment_id: str) -> None:
    if _selection(current, environment_id) != plan["selection"]:
        raise WorkflowError("主模型选择或文件身份已变化，请重新提交")
    if plan["status"] == "unverified":
        if not plan.get("confirmed") or await _supported(client, plan["selection"]):
            raise WorkflowError("主模型核验条件已变化，请重新提交")
        return
    # An unchanged inventory fingerprint is not proof of the current target.
    # The extension reuses a protected live object when possible. The graph
    # still enforces the same target after dispatch, immediately before use.
    selected = plan["selection"]
    target = await client.prepare_model_load(selected["unet_name"], selected["fingerprint"])
    if not isinstance(target, ModelTarget) or asdict(target) != plan["target"]:
        raise WorkflowError("主模型核验对象已变化，已停止派发，请刷新资源")


def _approved(db, selection: dict, approval_id: str) -> bool:
    row = db.execute("""SELECT selection_digest FROM model_approvals
        WHERE environment_id=? AND model_name=?""", (selection["environment_id"], selection["unet_name"])).fetchone()
    return row is not None and row[0] == approval_id


class ModelConsent:
    """A challenge is local to the current server, selection and submitted contents."""
    def __init__(self, requests):
        self._requests = requests
        self._key = secrets.token_bytes(32)

    def approval_id(self, selection: dict) -> str:
        identity = digest(selection)
        if selection["fingerprint"] or selection["inspected_sha256"]:
            return identity
        # A native peer may only expose a file name. Do not treat that name
        # alone as recognition of the same object after the writer restarts.
        return hmac.digest(self._key, b"session:" + identity.encode(), "sha256").hex()

    async def check(self, plan: dict, environment_id: str, contents: str, confirmation: str) -> None:
        await self._requests._call(self._check, self._requests.history.connection, plan, environment_id,
                                   contents, confirmation)

    def _check(self, db, plan: dict, environment_id: str, contents: str, confirmation: str) -> None:
        selection = plan["selection"]
        if not environment_id or environment_id != selection["environment_id"]:
            raise ComfyError("核对主模型期间生成环境已变化，请刷新资源")
        if plan["status"] == "required":
            if confirmation:
                raise WorkflowError("主模型核验条件已变化，请刷新后重新提交")
            return
        if plan["status"] != "unverified":
            raise WorkflowError("未知的主模型核验要求")
        token = hmac.digest(self._key, digest([selection, contents]).encode(), "sha256").hex()
        if confirmation:
            allowed = hmac.compare_digest(confirmation.encode(), token.encode())
        else:
            allowed = _approved(db, selection, self.approval_id(selection))
        if not allowed:
            raise ConfirmationRequired(plan, token)
        plan["confirmed"] = True

    def accept_continuation(self, db, entry: dict, revision: str, replacement: str | None, confirmation: str) -> None:
        plan = (entry.get("resource_resolution") or {}).get("model_load")
        if not plan:
            if confirmation:
                raise WorkflowError("原批次没有对应的主模型确认")
            return
        # The old snapshot's confirmed flag described admission in the old
        # session. Only the current selection can authorize another dispatch.
        contents = digest(["continue", entry["id"], entry["input_digest"], revision, replacement])
        self._check(db, plan, entry["environment_id"], contents, confirmation)
        if plan["status"] == "unverified":
            self.accept_selection(db, entry)

    def require_current(self, db, selection: dict) -> None:
        if not _approved(db, selection, self.approval_id(selection)):
            raise WorkflowError("主模型确认已失效，请重新核对后继续")

    def accept_selection(self, db, entry: dict) -> None:
        """Persist consent only in the transaction that actually accepts this batch."""
        plan = (entry.get("resource_resolution") or {}).get("model_load")
        if not plan:
            return
        selection = plan["selection"]
        key = (selection["environment_id"], selection["unet_name"])
        if plan["status"] == "unverified" and plan.get("confirmed") is True:
            db.execute("INSERT OR REPLACE INTO model_approvals VALUES (?,?,?)", (*key, self.approval_id(selection)))
        else:
            db.execute("DELETE FROM model_approvals WHERE environment_id=? AND model_name=?", key)


def validate_attempt_model(evidence: dict) -> None:
    """Validate the stored binding before recovery selects or archives this draw."""
    bound = evidence["details"].get("bound_resources") or {}
    resolution = bound.get("resource_resolution", {})
    protected = "checked_graph_digest" in evidence
    if not isinstance(resolution, dict):
        raise WorkflowError("派发记录中的资源依据不完整")
    if "model_load" not in resolution:
        if protected:
            raise WorkflowError("采样图缺少主模型加载依据")
        return
    plan = resolution["model_load"]
    if not isinstance(plan, dict) or type(plan.get("version")) is not int or plan["version"] != VERSION:
        raise WorkflowError("派发记录中的主模型版本无效")
    selection = plan.get("selection")
    if (not isinstance(selection, dict) or selection.get("environment_id") != evidence["environment_id"]
            or not isinstance(selection.get("unet_name"), str) or not selection["unet_name"]):
        raise WorkflowError("派发记录与主模型选择不符")
    attempt = model_attempt(plan, evidence["attempt_id"])
    if attempt is None:
        if protected or not isinstance(plan.get("warning"), str):
            raise WorkflowError("派发记录中的主模型确认不完整")
    elif (not protected or attempt.target.unet_name != selection["unet_name"]
          or attempt.target.unet_name != bound.get("unet")
          or attempt.target.unet_name != evidence["details"]["settings"].get("model_name")
          or attempt.target.fingerprint != selection.get("fingerprint")
          or selection.get("inspected_sha256") not in ("", None, attempt.target.sha256)):
        raise WorkflowError("派发记录与实际核验目标不符")


def execution_evidence(record: dict, entry: dict) -> dict | None:
    """The immutable attempt digest stands in for the original graph after a restart."""
    evidence = record["evidence"]
    bound = evidence["details"].get("bound_resources") or {}
    plan = (bound.get("resource_resolution") or {}).get("model_load")
    if not plan:
        return None
    identity = {"attempt_id": record["attempt_id"], "prompt_id": record["prompt_id"],
                "environment_id": record["environment_id"], "version": VERSION, "selection": plan["selection"]}
    expected = model_attempt(plan, record["attempt_id"])
    if expected is None:
        return {**identity, "status": "unverified", "warning": plan["warning"]}
    try:
        graph = executable_graph(entry["prompt"][2])
        if digest(graph) != evidence["checked_graph_digest"]:
            raise ValueError("远端图与派发依据不符")
        load = model_load_receipt({"prompt": graph}, entry, record["prompt_id"])
        if load.attempt != expected:
            raise ValueError("主模型核验对象不符")
    except (KeyError, ValueError, TypeError, IndexError, AttributeError) as error:
        raise WorkflowError("无法核对本次实际加载凭据：" + str(error)) from error
    return {**identity, "status": "verified", "receipt": expected.evidence(load.weight_dtype, load.source_id)}


def save_load(db, info: dict | None, *, repeated: bool) -> None:
    if not info:
        return
    key = info["attempt_id"]
    if repeated:
        row = db.execute("SELECT proof_json, proof_digest FROM attempt_model_load WHERE attempt_id=?", (key,)).fetchone()
        if not row or row[1] != digest(info) or digest(json.loads(row[0])) != row[1]:
            raise WorkflowError("重复回执的主模型加载依据与已保存记录不符")
    else:
        db.execute("INSERT INTO attempt_model_load VALUES(?,?,?)",
                   (key, json.dumps(info, ensure_ascii=False, separators=(",", ":")), digest(info)))


def stored_receipt(item: dict, row, proof: dict) -> ModelReceipt | None:
    """Never infer proof from PNG metadata or a matching name in an old image row."""
    try:
        if any(row[field] != item[field] for field in ("batch_id", "sequence", "prompt_id", "sample_seed", "prompt_seed")):
            return None
        bound = item["bound_resources"]
        if (proof.get("status") != "verified" or type(proof["version"]) is not int or proof["version"] != VERSION
                or any(row[key] != proof[key] for key in ("attempt_id", "prompt_id", "environment_id"))):
            return None
        plan = bound["resource_resolution"]["model_load"]
        attempt = model_attempt(plan, row["attempt_id"])
        if (not attempt or proof["selection"] != plan["selection"]
                or proof["selection"]["environment_id"] != row["environment_id"]
                or attempt.target.unet_name != item["settings"]["model_name"]
                or attempt.target.unet_name != bound["unet"]):
            return None
        evidence = proof["receipt"]
        return ModelReceipt.verified(attempt, evidence["weight_dtype"], {"atelier_model_load": [evidence]})
    except (KeyError, ValueError, TypeError, IndexError, AttributeError):
        return None
