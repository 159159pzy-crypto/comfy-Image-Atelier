"""Resolve an original from a verified work, independently of profile recommendations."""
from __future__ import annotations

from dataclasses import dataclass

from .comfy import ComfyError
from .comfy_extension.atelier_resources.model_protocol import FORMATS, VERSION, ModelReceipt
from .submission_models import model_attempt, plan_model
from .workflow import WorkflowError


class OriginalModelError(WorkflowError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.issue = {"module": "原主模型", "field": "model_name", "code": "original_model_" + code,
                      "message": message}


def _unknown(detail: str) -> OriginalModelError:
    return OriginalModelError("unverifiable", "无法核实原主模型。" + detail)


@dataclass(frozen=True)
class HistoryOrigin:
    """Construct only from the server's storage projection, never from a request body."""
    image_id: int
    artwork: str
    receipt: ModelReceipt | None

    @classmethod
    def from_image(cls, item: dict) -> HistoryOrigin:
        proof = item.get("model_load") or {}
        receipt = None
        try:
            if (proof.get("status") == "verified" and proof.get("version") == VERSION
                    and proof["prompt_id"] == item["prompt_id"]):
                plan = item["bound_resources"]["resource_resolution"]["model_load"]
                attempt = model_attempt(plan, item["output"]["attempt_id"])
                if (attempt and attempt.target.sha256 == proof["sha256"]
                        and proof["environment_id"] == plan["selection"]["environment_id"]):
                    evidence = proof["receipt"]
                    receipt = ModelReceipt.verified(attempt, evidence["weight_dtype"], {"atelier_model_load": [evidence]})
        except (KeyError, ValueError, WorkflowError, TypeError, AttributeError):
            pass
        return cls(item["id"], item["artwork_ref"], receipt)

    def reference(self) -> dict:
        if not self.receipt:
            raise _unknown("作品缺少可验证的实际加载凭据")
        return {"image_id": self.image_id, "artwork": self.artwork,
                "attempt_id": self.receipt.attempt.attempt_id, "sha256": self.receipt.attempt.target.sha256}

    async def select(self, client, inventory: dict, settings: dict) -> str:
        """Never fall back to a recommended model or trust a same-name index hit."""
        if not self.receipt:
            raise _unknown("作品缺少可验证的实际加载凭据")
        original = self.receipt.attempt.target
        rows = [r for r in inventory["resource_catalog"] if r["kind"] == "models"]
        exact = [r for r in rows if r["name"].replace("\\", "/") == original.unet_name.replace("\\", "/")]
        if not rows:
            raise OriginalModelError("missing", f"原主模型缺失：{original.unet_name}")
        if len(exact) > 1 or any(r["status"] == "invalid" for r in exact):
            raise OriginalModelError("ambiguous", "原主模型的加载目标不唯一或不可用，请核对文件。")
        negotiate = getattr(client, "model_load_capability", None)
        if not negotiate or not (await negotiate()).get("supported"):
            raise _unknown("当前环境缺少采样前的主模型核验能力。")
        if exact:
            return exact[0]["name"]

        # Only a missing original path justifies looking up content elsewhere.
        # The digest lookup narrows the candidates. A protected load must still
        # independently prove the selected target, including the actual path.
        lookup = getattr(client, "resource_file_sha256", None)
        matches = []
        unresolved = False
        for row in rows:
            if (not row["name"].lower().endswith(FORMATS)
                    or not any(role.startswith(settings["model_profile"] + ".") for role in row.get("roles", ()))):
                continue
            sha = row.get("verified_sha256")
            if not sha and lookup and row.get("fingerprint", "").startswith("v2:"):
                sha = await lookup("models", row["name"], row["fingerprint"])
            if not sha:
                unresolved = True
            elif sha == original.sha256:
                matches.append(row["name"])
        if len(matches) > 1:
            raise OriginalModelError("ambiguous", "发现多个与原主模型内容相同的候选，无法确认唯一目标。")
        if unresolved:
            raise _unknown("原路径已失效，候选文件缺少可核对的内容摘要。")
        if not matches:
            raise OriginalModelError("missing", f"原主模型缺失：{original.unet_name}")
        return matches[0]

    async def plan(self, client, resolution: dict, environment_id: str) -> dict:
        if not self.receipt:
            raise _unknown("作品没有已核验的主模型凭据。")
        try:
            current = await plan_model(client, resolution, environment_id)
        except (WorkflowError, ComfyError, ValueError) as error:
            raise _unknown(str(error)) from error
        if current["status"] != "required":
            raise _unknown("当前工作流无法在采样前验证原件。")
        if current["target"]["sha256"] != self.receipt.attempt.target.sha256:
            raise OriginalModelError("changed", "主模型已换件，当前文件的内容摘要与原主模型不同。")
        return {**current, "original": self.reference()}


def require_original(history, plan: dict) -> None:
    """A late change of identity cannot turn a reviewed record into another run."""
    ref = plan["original"]
    try:
        current = HistoryOrigin.from_image(history._get_image(ref["image_id"]))
        if current.reference() == ref and plan["target"]["sha256"] == ref["sha256"]:
            return
    except (KeyError, OriginalModelError):
        pass
    raise WorkflowError("原作品或主模型凭据已变化，请重新打开作品后核对")
