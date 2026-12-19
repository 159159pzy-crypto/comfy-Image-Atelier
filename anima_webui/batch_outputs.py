"""A formal receipt belongs to one dispatch. Commit all its output slots together."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .artwork_originals import capture_original
from .batch_attempts import BatchAttempts, check_reply, valid_prompt_id
from .batch_requests import BatchConflict, _checksum
from .comfy import extract_positive_prompt
from .entry_identity import digest
from .image_location import ImageLocationError, _record_parts
from .submission_models import execution_evidence, save_load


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
        # Never hash a file found by name long after dispatch and certify it as the old original.
        originals = []
        for output in outputs:
            if current_client is not None and record["status"] == "submitted":
                original = await capture_original(current_client, output.image, record["environment_id"])
            else:
                original = {"status": "unverified", "environment_id": record["environment_id"]}
            originals.append(original)
        details = evidence["details"]
        if actual is not None:
            details.update(positive_prompt=actual, resolved_prompt=actual or details["resolved_prompt"])
        return await self.attempts.requests._call(self._commit, record, outputs, originals, details, load)

    def _commit(self, record, outputs, originals, details, load):
        self.history.ensure_writable()
        attempt_id = record["attempt_id"]
        batch_id = record["batch_id"]
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            current = self.attempts._read(attempt_id)
            columns = ("evidence_digest", "batch_id", "sequence", "environment_id", "input_digest", "prompt_id",
                       "sample_seed", "prompt_seed")
            if (_checksum(current["evidence_json"]) != record["evidence_digest"]
                    or any(current[k] != record[k] for k in columns)):
                raise BatchConflict("输出归属已变化，请重新核对")
            try:
                # Keep dispatch metadata byte-for-byte consistent with the PNG.
                # The post-execution fact belongs to the attempt, linked by each output slot.
                save_load(db, load, repeated=current["status"] == "completed")
            except ValueError as error:
                raise BatchConflict(str(error)) from error
            if current["status"] == "completed":
                stored = {tuple(row) for row in db.execute("""SELECT node_id,position,receipt_digest
                            FROM attempt_outputs WHERE attempt_id=?""", (attempt_id,))}
                if stored != {(o.node_id, o.position, o.receipt_digest) for o in outputs}:
                    raise BatchConflict("重复回执与已保存输出不一致，已保留原记录")
                return counts(db, batch_id)
            if current["status"] not in ("submitted", "unknown"):
                raise BatchConflict("派发状态已变化，请重新核对")

            for output, original in zip(outputs, originals, strict=True):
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
            self.history.check_identity()
        return progress
