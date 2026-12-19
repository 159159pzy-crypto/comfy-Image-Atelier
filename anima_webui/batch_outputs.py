"""A formal receipt belongs to one dispatch. Commit all its output slots together."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

from .artwork_originals import attach_artwork_identity, capture_original
from .batch_attempts import BatchAttempts, check_reply, intact_evidence, linked_attempts, valid_prompt_id
from .batch_requests import BatchConflict, _has_columns
from .comfy import extract_positive_prompt
from .entry_identity import digest
from .generation_environment import EnvironmentUnavailable
from .image_location import ImageLocationError, _record_parts
from .submission_models import VERSION, execution_evidence, save_load, stored_receipt


_DISPATCH_FIELDS = ("attempt_id", "batch_id", "sequence", "environment_id", "input_digest", "prompt_id",
                    "sample_seed", "prompt_seed", "evidence_digest")


@dataclass(frozen=True)
class Output:
    node_id: str
    position: int
    image: dict
    receipt_digest: str


def _outputs(entry: dict, actual: str | None) -> list[Output]:
    """Retain the original list offsets, including gaps occupied by previews."""
    outputs = entry.get("outputs")
    if not isinstance(outputs, dict):
        raise BatchConflict("缺少正式输出回执")
    slots = []
    for node, data in outputs.items():
        if not isinstance(node, str) or not node or not isinstance(data, dict):
            raise BatchConflict("输出节点记录不完整")
        images = data.get("images", [])
        if not isinstance(images, list):
            raise BatchConflict("输出图片列表无法核对")
        for position, raw in enumerate(images):
            if not isinstance(raw, dict) or raw.get("type", "output") not in ("temp", "input", "output"):
                raise BatchConflict("图片输出类型无法核对")
            if raw.get("type", "output") != "output":
                continue
            if not isinstance(raw.get("subfolder", ""), str):
                raise BatchConflict("正式输出目录格式错误")
            image = {"filename": raw.get("filename"), "subfolder": raw.get("subfolder", ""), "type": "output"}
            try:
                parts = _record_parts(image)
            except ImageLocationError as error:
                raise BatchConflict("正式输出缺少有效图片位置") from error
            slots.append(Output(node, position, image, digest([parts, actual])))
    if not slots:
        raise BatchConflict("任务完成但未返回保存图片")
    return slots


def counts(db, batch_id: str) -> dict:
    """A manual replacement and a recovered original may share a sequence."""
    return dict(db.execute("""SELECT
        COUNT(DISTINCT CASE WHEN status='completed' THEN sequence END) AS completed,
        COUNT(DISTINCT CASE WHEN status='unknown' THEN sequence END) AS unknown_count,
        (SELECT COUNT(*) FROM attempt_outputs o JOIN batch_attempts t ON t.attempt_id=o.attempt_id
         WHERE t.batch_id=:batch_id) AS output_count
        FROM batch_attempts WHERE batch_id=:batch_id""", {"batch_id": batch_id}).fetchone())


def _dispatch_digest(record) -> str:
    return digest({key: record[key] for key in _DISPATCH_FIELDS})


def _work_digest(slot, image, details) -> str:
    # Match HistoryStore._insert_image defaults. Everything that can influence
    # a direct run belongs to the receipt. Folders, previews and favorites can
    # change independently without invalidating the original work.
    snapshots = {}
    for field in ("settings", "bound_resources", "resolved_selection", "single_runtime",
                  "execution_context", "lora_runtime", "prompt_assembly"):
        value = details.get(field)
        if value is not None and not isinstance(value, dict):
            raise ValueError("作品的生成快照类型错误")
        snapshots[field] = value or {}
    return digest([slot["node_id"], slot["position"], slot["receipt_digest"], _record_parts(image),
                   details["positive_prompt"], details["negative_prompt"], details.get("resolved_prompt") or "",
                   snapshots])


def _bind_outputs(db, record, outputs, details, load, *, repeated):
    """Bind each permanent work ID, including a deleted work's tombstone, to its exact output."""
    verified = load and load["status"] == "verified"
    if repeated or verified:
        slots = db.execute("""SELECT node_id,position,receipt_digest,work_id FROM attempt_outputs
                              WHERE attempt_id=?""", (record["attempt_id"],)).fetchall()
        images = {(o.node_id, o.position, o.receipt_digest): o.image for o in outputs}
        works = {}
        for slot in slots:
            image = images.pop((slot["node_id"], slot["position"], slot["receipt_digest"]), None)
            if image is None:
                raise BatchConflict("回执与已保存输出不一致，已保留原记录")
            if verified:
                works[slot["work_id"]] = _work_digest(slot, image, details)
        if images:
            raise BatchConflict("回执与已保存输出不一致，已保留原记录")
        if verified:
            load = {**load, "dispatch_digest": _dispatch_digest(record), "works": works}
    try:
        save_load(db, load, repeated=repeated)
    except (ValueError, TypeError, RecursionError) as error:
        raise BatchConflict("主模型加载依据不一致，已保留原记录") from error


def attach_loads(db, slots_by_attempt) -> None:
    """Read each selected attempt once. Check the raw evidence without decoding frozen inputs."""
    if not slots_by_attempt or not _has_columns(db, "attempt_model_load", "attempt_id proof_json proof_digest"):
        return
    for row in linked_attempts(db, slots_by_attempt, with_load=True):
        try:
            proof = json.loads(row["proof_json"])
            if (proof.get("status") != "verified" or digest(proof) != row["proof_digest"]
                    or not intact_evidence(row) or _dispatch_digest(row) != proof.get("dispatch_digest")):
                continue
        except (ValueError, AttributeError, TypeError, RecursionError):
            continue
        for slot, item in slots_by_attempt[row["attempt_id"]]:
            try:
                if (item["file_type"] != "output"
                        or _work_digest(slot, item, item) != proof["works"][item["work_id"]]):
                    continue
            except (ImageLocationError, KeyError, ValueError, TypeError, RecursionError):
                continue
            if receipt := stored_receipt(item, row, proof):
                item["model_load"] = {"status": "verified", "version": VERSION,
                                      "sha256": receipt.attempt.target.sha256, "prompt_id": row["prompt_id"],
                                      "environment_id": row["environment_id"],
                                      "receipt": receipt.attempt.evidence(receipt.weight_dtype, receipt.source_id)}


def _check_peer(client, expected: str) -> None:
    """Check the pinned owner locally. Never probe a replacement listener."""
    if getattr(client, "environment_id", None) != expected:
        raise BatchConflict("接收回执时生成环境已变化，结果待核对")
    binding = getattr(client, "environment", None)
    if binding is not None:
        try:
            binding.check_request(probe=False)
        except EnvironmentUnavailable as error:
            raise BatchConflict("接收回执时无法确认原生成环境，结果待核对") from error


class BatchOutputs:
    def __init__(self, attempts: BatchAttempts):
        self.attempts = attempts
        self.history = attempts.history

    async def receive(self, attempt_id: str, prompt_id: str, entry: dict, *, current_client=None) -> dict:
        record = await self.attempts.read(attempt_id)
        if (not valid_prompt_id(prompt_id) or record["prompt_id"] != prompt_id
                or record["status"] not in ("submitted", "unknown", "completed")):
            raise BatchConflict("尝试与远端编号或状态不符，无法归档")
        check_reply(entry, prompt_id, attempt_id)
        status = entry.get("status", {})
        if (not isinstance(status, dict) or status.get("completed", True) is not True
                or status.get("status_str", "success") != "success"):
            raise BatchConflict("远端任务未确认成功，无法归档输出")
        evidence = record["evidence"]
        try:
            load = await asyncio.to_thread(execution_evidence, record, entry)
        except ValueError as error:
            raise BatchConflict(str(error)) from error
        actual = extract_positive_prompt(entry) if evidence["use_history_positive"] else None
        outputs = _outputs(entry, actual)
        if current_client is not None:
            await asyncio.to_thread(_check_peer, current_client, record["environment_id"])
        details = evidence["details"]
        if actual is not None:
            details.update(positive_prompt=actual, resolved_prompt=actual or details.get("resolved_prompt", ""))
        # Never hash a file found by name long after dispatch and certify it as the old original.
        originals = []
        sources = self.history.preview_sources
        pending = {}
        try:
            for index, output in enumerate(outputs):
                if current_client is not None and record["status"] == "submitted":
                    source = sources.reserve() if sources and sources is self.history.preview_sources else None
                    if source:
                        pending[index] = source
                    original = await capture_original(current_client, output.image, record["environment_id"],
                                                      retain=source.append if source else None)
                    await asyncio.to_thread(_check_peer, current_client, record["environment_id"])
                    if source:
                        source.seal(original)
                        if not source.body:
                            pending.pop(index)
                else:
                    original = {"status": "unverified", "environment_id": record["environment_id"]}
                originals.append(original)

            # Cancellation can abandon a running SQLite call. Send only active
            # indices, never bytes, and offer nothing until commit is confirmed.
            captured = tuple(i for i, source in pending.items() if source.body)
            misses = sources.misses if sources else 0
            progress, refs = await self.attempts.requests._call(
                self._commit, record, outputs, originals, details, load, captured)
            if sources and sources is self.history.preview_sources:
                for index, reference in refs.items():
                    sources.offer(pending[index], reference, misses)
            return progress
        finally:
            for source in pending.values():
                if source.reference is None:
                    source.release()

    def _commit(self, record, outputs, originals, details, load, captured):
        self.history.ensure_writable()
        attempt_id = record["attempt_id"]
        batch_id = record["batch_id"]
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            current = self.attempts._read(attempt_id)
            if not intact_evidence(current) or any(current[k] != record[k] for k in _DISPATCH_FIELDS):
                raise BatchConflict("输出归属已变化，请重新核对")
            if current["status"] == "completed":
                _bind_outputs(db, record, outputs, details, load, repeated=True)
                return counts(db, batch_id), {}
            if current["status"] not in ("submitted", "unknown"):
                raise BatchConflict("派发状态已变化，请重新核对")

            selected = {}
            for index, (output, original) in enumerate(zip(outputs, originals, strict=True)):
                image_id = self.history._insert_image(
                    batch_id=batch_id, sequence=record["sequence"], prompt_id=record["prompt_id"],
                    sample_seed=record["sample_seed"], prompt_seed=record["prompt_seed"],
                    image=output.image, original=original, **details,
                )
                if not db.execute("""INSERT INTO attempt_outputs(attempt_id,node_id,position,receipt_digest,image_id,work_id)
                        SELECT ?,?,?,?,id,work_id FROM images WHERE id=? AND batch_id=? AND sequence=?""",
                        (attempt_id, output.node_id, output.position, output.receipt_digest,
                         image_id, batch_id, record["sequence"])).rowcount:
                    raise BatchConflict("正式输出关联保存失败，未写入作品")
                if index in captured and current["status"] == "submitted":
                    selected[image_id] = index
            _bind_outputs(db, record, outputs, details, load, repeated=False)
            db.execute("""UPDATE batch_attempts SET status='completed', error='',updated_at=CURRENT_TIMESTAMP
                          WHERE attempt_id=?""", (attempt_id,))
            progress = counts(db, batch_id)
            # A delayed receipt may fill the last gap after the runner has already exited.
            if not db.execute("""UPDATE batches SET completed=:completed, updated_at=CURRENT_TIMESTAMP,
                    status=CASE WHEN status='unknown' AND :completed=total AND :unknown_count=0
                        THEN 'completed' ELSE status END,
                    error=CASE WHEN status='unknown' AND :completed=total AND :unknown_count=0
                        THEN '' ELSE error END
                    WHERE id=:batch_id AND :completed BETWEEN completed AND total""",
                    {**progress, "batch_id": batch_id}).rowcount:
                raise BatchConflict("批次完成进度已变化，未写入作品")
            refs = {}
            if selected:
                placeholders = ",".join("?" for _ in selected)
                for row in db.execute(f"""SELECT id,batch_id,prompt_id,filename,subfolder,file_type,work_id,original_json
                        FROM images WHERE id IN ({placeholders})""", tuple(selected)):
                    work = attach_artwork_identity(dict(row), self.history.library_id)
                    refs[selected[row["id"]]] = work["artwork_ref"]
            self.history.check_identity()
        return progress, refs
