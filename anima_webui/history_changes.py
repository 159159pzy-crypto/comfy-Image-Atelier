"""Review the only permitted historical substitution: a compatible auxiliary file."""
from __future__ import annotations

import hmac
import secrets

from .entry_identity import digest
from .resource_resolution import RESOURCE_FIELDS
from .workflow import WorkflowError

_MODULE = {"clip_name": "base", "vae_name": "base", "clip_type": "base"}
_AUXILIARY = (RESOURCE_FIELDS - {"model_name"}) | {"clip_type"}


def _identity(row):
    if row.get("verified_sha256"):
        return "sha256:" + row["verified_sha256"]
    return row.get("fingerprint") or ""


def _replacement(field, previous, target, substitution):
    if field not in _AUXILIARY:
        return None
    before = previous.get("name") or substitution.get("from")
    after = target.get("name") or substitution.get("to")
    old, new = _identity(previous), _identity(target)
    # The resource resolver only lists compatible, active files. A bare
    # loader name cannot distinguish a second substitution while queued.
    if not before or not after or field != "clip_type" and not new:
        return None
    if before == after and (not old or old == new):
        return None
    return {
        "field": field, "module": _MODULE.get(field) or field.split(".")[1],
        "from": before, "to": after, "from_fingerprint": old, "to_fingerprint": new,
        "reason": "fingerprint_changed" if before == after else substitution.get("reason", "missing_model"),
    }


def describe_changes(item, resolution, issues):
    """Split hard refusals from named differences. Never drop an unhandled issue."""
    recorded = (item.get("bound_resources") or {}).get("resource_resolution") or {}
    old = {row["field"]: row for row in recorded.get("resources", [])}
    current = {row["field"]: row for row in resolution.get("resources", [])}
    replacements = {change["field"]: change for change in resolution["replacements"]}
    blocked, changes = [], []
    for issue in issues:
        field = issue["field"]
        change = _replacement(field, old.get(field, {}), current.get(field, {}), replacements.get(field, {}))
        if change:
            changes.append(change)
            replacements[field] = change
        else:
            blocked.append(issue)
    reviewed = {**resolution, "replacements": list(replacements.values())}
    return reviewed, blocked, changes


class AuxiliaryConsent:
    """A challenge exists only for this server instance and environment epoch."""
    def __init__(self):
        self._key = secrets.token_bytes(32)

    def challenge(self, epoch: int, resolution: dict, changes: list[dict]) -> dict:
        # model_load includes the selected work, receipt, current environment
        # and protected target. Bind every reviewed difference, including old
        # and current file identities. No token is written to batch metadata.
        claim = digest(["settings_reroll", epoch, resolution["model_load"], changes])
        token = hmac.digest(self._key, claim.encode("ascii"), "sha256").hex()
        return {"token": token, "changes": changes}


def require_confirmation(body: dict, expected: dict | None) -> None:
    if expected is None and "resource_confirmation" not in body:
        return
    token = body.get("resource_confirmation")
    if (not expected or body["mode"] != "settings_reroll" or not isinstance(token, str)
            or not hmac.compare_digest(token.encode("utf-8"), expected["token"].encode("ascii"))):
        raise WorkflowError("请刷新作品详情，逐项核对辅助资源的变化并重新确认。")
