"""Opt-in verified-model protocol for history tests. No real weight files or inference."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import hashlib
from uuid import uuid4

from anima_webui.batch_attempts import Attempt
from anima_webui.batch_requests import BatchRequest
from anima_webui.comfy import ComfyError
from anima_webui.comfy_extension.atelier_resources.model_protocol import CHECK, FORMATS, VERSION, ModelTarget
from anima_webui.model_profiles import MODEL_PROFILES
from anima_webui.server import COMFY_KEY, MANAGER_KEY
from anima_webui.workflow import validate_settings


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _result(payload, prompt_id, images, extra=None):
    graph = deepcopy(payload["prompt"])
    key, = (k for k, node in graph.items() if node["class_type"] == CHECK)
    save, = (k for k, node in graph.items() if node["class_type"] == "SaveImage")
    fields = graph[key]["inputs"]
    target = ModelTarget(fields["unet_name"], fields["fingerprint"], fields["sha256"])
    proof = target.for_attempt(fields["attempt_id"]).evidence(fields["weight_dtype"], "a" * 32)
    return {"prompt": [0, prompt_id, graph, extra or payload.get("extra_data", {})],
            "status": {"status_str": "success", "completed": True, "messages": []},
            "outputs": {save: {"images": images}, key: {"atelier_model_load": [proof]}}}


def verified_peer(peer):
    """Add a checked loader to this test peer only, retaining the installed role and editor fixtures."""
    previous = getattr(peer, "resource_inspection", None)
    original_wait = peer.wait_for_history
    files = {}
    # The synthetic index holds the initial contents of the three standard
    # fixtures. A file swap or a stale index must still fail the real check.
    for profile in MODEL_PROFILES.values():
        name = profile["model_name"]
        peer.indexed_model_hashes.setdefault(name, _digest(name))

    async def inspect(**kwargs):
        inventory = await peer.resource_inventory()
        data = deepcopy(await previous(**kwargs) if previous else inventory.get("resource_inspection", {}))
        data.setdefault("version", 1)
        data.setdefault("supported", True)
        rows = data.setdefault("items", [])
        files.clear()
        for name in inventory.get("models", []):
            if not name.lower().endswith(FORMATS):
                continue
            row = next((r for r in rows if r["kind"] == "models" and r["name"] == name), None)
            if row is None:
                row = {"kind": "models", "name": name, "status": "unknown", "roles": [], "source": "inventory"}
                rows.append(row)
            identity = row.get("fingerprint") or name
            fp = "v2:" + _digest("fixture:" + identity)
            row["fingerprint"] = fp
            files[name] = ModelTarget(name, fp, row.get("sha256") or _digest(identity))
        return data

    async def file_digest(kind, name, fingerprint):
        target = files.get(name)
        if kind != "models" or not target or target.fingerprint != fingerprint:
            raise ComfyError("无法确认当前测试文件")
        return target.sha256

    async def capability():
        return {"supported": True}

    async def prepare(name, fingerprint, *, original=None):
        target = files[name]
        if target.fingerprint != fingerprint or original and original.attempt.target.sha256 != target.sha256:
            raise ComfyError("主模型已更换")
        return target

    async def wait(prompt_id, **kwargs):
        payload = peer.submissions[-1]
        history = await original_wait(prompt_id, **kwargs)
        if not any(n.get("class_type") == CHECK for n in payload["prompt"].values()):
            return history
        images = [i for node in history["outputs"].values() for i in node.get("images", [])]
        result = _result(payload, prompt_id, images, history["prompt"][3])
        if "status" in history:
            result["status"] = history["status"]
        return result

    peer.resource_inspection = inspect
    if not hasattr(peer, "resource_file_sha256"):
        peer.resource_file_sha256 = file_digest
    peer.model_load_capability = capability
    peer.prepare_model_load = prepare
    peer.wait_for_history = wait


async def archived_image(app, *, image, prompt_id, sample_seed, prompt_seed, settings, capture=False, spectrum_inputs=None, **facts):
    """A checked attempt whose *editor* snapshot uses an older format.

    Exercise the real evidence, receipt, output and admission writers. Bare legacy
    images in the negative cases continue to use HistoryStore.add_image directly.
    """
    peer, manager = app[COMFY_KEY], app[MANAGER_KEY]
    requests = manager.requests
    render = validate_settings({k: v for k, v in settings.items() if k != "krea_prompt_pool"})
    name = render["model_name"]
    inventory = await peer.resource_inspection(refresh=True)
    row = next(r for r in inventory["items"] if r["kind"] == "models" and r["name"] == name)
    target = await peer.prepare_model_load(name, row["fingerprint"])
    protected = target.for_attempt(uuid4().hex)
    selection = {"environment_id": peer.environment_id, "unet_name": name,
                 "fingerprint": target.fingerprint, "inspected_sha256": ""}
    plan = {"version": VERSION, "status": "required", "selection": selection, "target": asdict(target)}
    resolution = {"version": 1, "resources": [], "replacements": [], "model_load": plan}
    entry = {"kind": "generation", "environment_id": peer.environment_id, "settings": {**render, "count": 1},
             "seeds": {"sample_seed": sample_seed, "prompt_seed": prompt_seed}, "resource_resolution": resolution,
             "rules": None, "regeneration": None, "binding_snapshot": None, "cast_sources": None, "candidates": {}}
    request = BatchRequest.take({"prompt_id": prompt_id}, "fixture")
    batch = await requests.accept(request, entry, queued=False, folder="archive",
                                  encoded=await requests.encode_input(request, entry))
    batch_id = batch["id"]
    payload = manager.templates.submission(render, sample_seed, prompt_seed, "archive/study", "fixture", 1,
                                           frozen_positive_prompt=facts["positive_prompt"],
                                           frozen_negative_prompt=facts["negative_prompt"],
                                           model_load=protected, resolved_resources=True, spectrum_inputs=spectrum_inputs)
    previous = await requests.prepare_draw(batch_id, 0, None)
    await requests.start_draw(batch_id, previous)
    details = {**facts, "settings": {**settings, "model_name": name},
               "bound_resources": {"unet": name, "resource_resolution": resolution}}
    attempt = Attempt.prepare(batch_id=batch_id, sequence=1, environment_id=peer.environment_id,
                              input_digest=batch["input_digest"], sample_seed=sample_seed, prompt_seed=prompt_seed,
                              prefix="archive/study", payload=payload, details=details, use_history_positive=False,
                              resources=[], attempt_id=protected.attempt_id)
    await manager.attempts.grant(attempt, await requests.prepare_draw(batch_id, 1, None), previous)
    await manager.attempts.acknowledge(attempt.attempt_id, prompt_id)
    await manager.outputs.receive(attempt.attempt_id, prompt_id,
                                  _result(payload, prompt_id, [{"type": "output", "subfolder": "", **image}]),
                                  current_client=peer if capture else None)
    await manager.history.update_batch(batch_id, completed=1, status="completed")
    record = (await manager.history.list_images())["items"][0]
    assert record["batch_id"] == batch_id and record["model_load"]["status"] == "verified"
    return record
