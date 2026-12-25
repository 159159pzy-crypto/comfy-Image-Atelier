"""Cross-check relationships which SQLite cannot express across two databases and files."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from . import batch_requests, single_drafts
from .artwork_originals import attach_artwork_identity
from .creative import DATABASE
from .entry_covers import DOCUMENT, _verify_registry
from .entry_identity import digest
from .preview_files import PreviewFile
from .legacy_preview_source import eligible as legacy_eligible


_SHA = re.compile(r"[a-f0-9]{64}")
_PENDING = {"queued", "running", "stopping", "paused", "interrupted", "unknown"}


def _tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _registered(db, files):
    """Existing missing files stay missing. An existing file must match its registered identity."""
    available = set()
    for kind, key, checksum, metadata in db.execute("SELECT kind,asset_id,sha256,metadata_sha256 FROM assets"):
        if kind not in ("input", "prompt", "cover"):
            continue
        if not _SHA.fullmatch(key) or (kind != "prompt" and key != checksum):
            raise ValueError("文件标识与资产记录不符")
        expected = ({f"entry-covers/{key}.webp": checksum} if kind == "cover" else {
            f"{kind}-images/{key}.png": checksum, f"{kind}-images/{key}.json": metadata})
        if any(name in files and files[name][1] != sha for name, sha in expected.items()):
            raise ValueError("文件摘要与创作库记录不符")
        if expected.keys() <= files.keys():
            available.add((kind, key))
    covers = None
    if "pool_documents" in _tables(db):
        covers = db.execute("SELECT content FROM pool_documents WHERE name=?", (DOCUMENT,)).fetchone()
    _verify_registry(db, json.loads(covers[0]) if covers else {})
    return available


def _drafts(db, report):
    tables = {"single_drafts", "single_draft_branches", "single_draft_receipts", "single_draft_imports"}
    found = tables.intersection(_tables(db))
    if not found:
        return
    if found != tables:
        raise ValueError("创作库草稿数据表不完整")
    for table, owner in (("single_drafts", "draft"), ("single_draft_branches", "draft_branch")):
        for row in db.execute(f"SELECT * FROM {table}"):
            profile = row["profile"]
            key = f"single:{profile}" + (f':{row["source"]}' if owner == "draft_branch" else "")
            try:
                draft = single_drafts._decode(row)["draft"]
                if draft is not None:
                    single_drafts._validate(profile, draft)
            except (ValueError, KeyError, TypeError, RecursionError):
                # Keep a pre-existing bad draft isolated; never seed or clear it.
                report["unreadable_drafts"] += 1
                continue
            expected = set(single_drafts._references(draft))
            actual = {tuple(pair) for pair in db.execute(
                "SELECT kind,asset_id FROM asset_references WHERE owner_kind=? AND owner_id=?", (owner, key))}
            if actual != expected:
                raise ValueError("草稿与参考图保留记录不一致")
            report["drafts"] += 1


def _checked(raw, checksum):
    if not isinstance(raw, str) or batch_requests._checksum(raw) != checksum:
        raise ValueError("批次输入或引用摘要不一致")
    return json.loads(raw)


def _sources(db, row, inputs, detached):
    if row["input_version"] == 2:
        return [inputs["candidates"], inputs["cast_sources"]]
    checksum = inputs.get("source_digest")
    if not isinstance(checksum, str) or not _SHA.fullmatch(checksum):
        raise ValueError("批次候选来源摘要缺失")
    source = db.execute("SELECT body FROM batch_sources WHERE batch_id=?", (row["batch_id"],)).fetchone() if detached else None
    if source:
        body = _checked(source[0], checksum)
        if not isinstance(body, list) or len(body) != 2:
            raise ValueError("批次候选正文格式错误")
        return body
    # Large candidate bodies may be retired only after all sequences have
    # output receipts, with no earlier dispatch left unresolved.
    if (row["status"] != "completed" or row["completed"] != row["total"] or row["sequence"] != row["total"]
            or db.execute("""SELECT 1 FROM batch_attempts WHERE batch_id=?
                    AND status IN ('sending','submitted','unknown') LIMIT 1""", (row["batch_id"],)).fetchone()
            or row["total"] != db.execute("""SELECT COUNT(DISTINCT a.sequence) FROM batch_attempts a
                    JOIN attempt_outputs o USING(attempt_id) WHERE a.batch_id=? AND a.status='completed'""",
                                          (row["batch_id"],)).fetchone()[0]):
        raise ValueError("缺少尚需保留的批次候选正文")
    return None


def _batches(db, report, needed):
    if not batch_requests.supported(db) or db.execute("""SELECT 1 FROM batches b
            LEFT JOIN batch_requests r ON b.id=r.batch_id AND b.request_key=r.request_id
            WHERE b.request_key IS NOT NULL AND r.request_id IS NULL LIMIT 1""").fetchone():
        raise ValueError("批次回执缺失或版本不支持")
    detached = "batch_sources" in _tables(db)
    if detached and db.execute("""SELECT 1 FROM batch_sources s LEFT JOIN batch_requests r USING(batch_id)
            WHERE r.input_version IS NOT 3 LIMIT 1""").fetchone():
        raise ValueError("独立候选正文与批次不符")
    for row in db.execute(f"""SELECT r.*, b.request_key,b.status,b.total,b.completed,
            p.sequence,p.state_json,p.state_digest,({batch_requests._COMPLETE_PROGRESS}) AS complete_progress
            FROM batch_requests r JOIN batches b ON b.id=r.batch_id
            LEFT JOIN batch_progress p ON p.batch_id=r.batch_id"""):
        version = row["input_version"]
        if version not in (1, 2, 3) or row["request_key"] != row["request_id"]:
            raise ValueError("批次回执版本或请求标识不符")
        inputs = _checked(row["input_json"], row["input_digest"])
        refs = _checked(row["asset_refs_json"], row["refs_digest"])
        if version != 1:
            if not row["complete_progress"]:
                raise ValueError("批次抽取进度与派发记录不符")
            if row["sequence"] or row["state_json"] is not None or row["state_digest"] is not None:
                cursor = _checked(row["state_json"], row["state_digest"])
                if not isinstance(cursor, list) or len(cursor) != 3 or cursor[:2] != [row["batch_id"], row["sequence"]]:
                    raise ValueError("批次抽取进度与输入不符")
            sources = _sources(db, row, inputs, detached)
            if sources is None:
                report["released_sources"] += 1
            elif digest(sources) != inputs["input_revision"]["candidates"]:
                raise ValueError("候选正文与入队时的修订不符")
            settings = inputs["settings"]
            expected = []
            if settings.get("workbench") == "single" and settings.get("generation_mode") == "img2img":
                expected = [["input", settings["single"]["input_image_id"]]]
            if refs != expected:
                raise ValueError("批次输入与参考图保留记录不一致")
        if row["status"] in _PENDING:
            report["queued_or_unresolved"] += 1
            for kind, key in refs:
                if kind not in ("input", "prompt") or not _SHA.fullmatch(key):
                    raise ValueError("未决批次引用的图片标识不符")
                needed.add((kind, key))


def _artworks(db, library_id, files, report):
    # A numeric foreign key can still point at another attempt's output.
    # A deletion keeps the work ID but must have no matching live work.
    if db.execute("""SELECT 1 FROM attempt_outputs o
            LEFT JOIN batch_attempts a ON a.attempt_id=o.attempt_id
            LEFT JOIN images i ON i.id=o.image_id
            WHERE a.status IS NOT 'completed'
               OR (o.image_id IS NULL AND EXISTS (SELECT 1 FROM images w WHERE w.work_id=o.work_id))
               OR (o.image_id IS NOT NULL AND (
                    o.work_id IS NOT i.work_id OR i.batch_id IS NOT a.batch_id OR i.sequence IS NOT a.sequence
                    OR i.prompt_id IS NOT a.prompt_id OR i.sample_seed IS NOT a.sample_seed
                    OR i.prompt_seed IS NOT a.prompt_seed))
            LIMIT 1""").fetchone():
        raise ValueError("作品与派发输出、尝试或种子记录不符")
    if db.execute("""SELECT 1 FROM images i LEFT JOIN artwork_previews p ON p.image_id=i.id
                     WHERE p.status IS NULL LIMIT 1""").fetchone():
        raise ValueError("作品预览记录不完整")
    matched = set()
    # A 2.0.x pair can be verified before its first schema upgrade.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_originals'").fetchone():
        for row in db.execute("""SELECT i.id,i.work_id,i.batch_id,i.prompt_id,i.filename,i.subfolder,
                i.file_type,i.original_json,b.request_key,m.artwork_ref,m.sha256,m.size,m.environment_id,m.directory_id
                FROM legacy_originals m LEFT JOIN images i ON i.id=m.image_id LEFT JOIN batches b ON b.id=i.batch_id"""):
            if (row["original_json"] != "{}" or row["request_key"] is not None or not legacy_eligible(dict(row))
                    or row["artwork_ref"] != attach_artwork_identity(dict(row), library_id)["artwork_ref"]
                    or not _SHA.fullmatch(row["sha256"]) or row["size"] <= 0
                    or not all(re.fullmatch("comfy-v1:[0-9a-f]{64}", row[k]) for k in ("environment_id", "directory_id"))):
                raise ValueError("旧作品原图匹配信息与作品身份不符")
            matched.add(row["id"])
    for row in db.execute("""SELECT i.id,i.work_id,i.batch_id,i.prompt_id,i.filename,i.subfolder,
        i.file_type,i.original_json,p.status,f.token,f.artwork_ref,f.sha256,f.size,f.source_width,f.source_height
        FROM images i JOIN artwork_previews p ON i.id=p.image_id
        LEFT JOIN artwork_preview_files f ON f.image_id=i.id"""):
        work = attach_artwork_identity(dict(row), library_id)
        verified = work["original"]["status"] == "verified" or row["id"] in matched
        if not verified:
            report["unverified_originals"] += 1
        if row["status"] != "ready":
            continue
        if not verified or not row["token"] or row["artwork_ref"] != work["artwork_ref"]:
            raise ValueError("离线预览与作品身份不符")
        preview = PreviewFile(row["token"], row["id"], row["artwork_ref"], row["sha256"], row["size"],
                              row["source_width"], row["source_height"])
        name = f"artwork-previews/{preview.asset_id}.webp"
        if files.get(name) != [preview.size, preview.sha256]:
            raise ValueError("离线预览文件与保存凭据不符")
        report["verified_previews"] += 1


def reconcile(directory: Path, library_id: str, files: dict) -> dict:
    """Use only committed local evidence. Never ask a plugin to fill in a missing identity."""
    def open_copy(name):
        db = sqlite3.connect((directory / name).as_uri() + "?mode=ro&immutable=1", uri=True)
        db.row_factory = sqlite3.Row
        return closing(db)

    report = dict(drafts=0, unreadable_drafts=0, verified_previews=0, unverified_originals=0,
                  queued_or_unresolved=0, released_sources=0)
    try:
        with open_copy(DATABASE) as creative, open_copy("history.sqlite3") as history:
            available = _registered(creative, files)
            needed = {tuple(row) for row in creative.execute(
                "SELECT kind,asset_id FROM asset_references WHERE kind IN ('input','prompt','cover')")}
            _drafts(creative, report)
            _batches(history, report, needed)
            _artworks(history, library_id, files, report)
    except (TypeError, IndexError, AttributeError, RecursionError, KeyError) as error:
        raise ValueError("无法核对创作库与历史库的引用") from error
    report["missing_assets"] = len(needed - available)
    return report
