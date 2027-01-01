"""Local covers are immutable files. Only the reference changes on replacement."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import tempfile

from .asset_files import file_stamp, move_exclusive, validate_directory
from .async_utils import serialized_mutation
from .creative import replace_asset_references
from .creative_pools import PoolDocuments, encode
from .entry_cover_review import Upload, review
from .entry_identity import EntryConflict
from .persistence import StorageReadOnlyError
from .style_preset_covers import MAX_COVER_BYTES
from .workflow import WorkflowError

DOCUMENT = "entry_covers"
HASH = re.compile(r"[a-f0-9]{64}")
_LOG = logging.getLogger(__name__)


def _verify_registry(db, covers):
    # The document, owner index and immutable file identity must agree even
    # when several entries use the same content. A missing row is not consent
    # to create a new association on the next import.
    rows = db.execute("""
        SELECT r.owner_id, r.kind, r.asset_id, a.sha256, a.metadata_sha256, a.origin
          FROM asset_references r LEFT JOIN assets a USING(kind, asset_id)
         WHERE r.owner_kind='entry_cover'
    """)
    count = 0
    for key, kind, identity, checksum, metadata, origin in rows:
        if (kind != "cover" or covers.get(key) != identity or checksum != identity
                or metadata != "" or origin != "entry_cover"):
            raise ValueError("词条封面归属不一致")
        count += 1
    if count != len(covers):
        raise ValueError("词条封面引用缺失")


def detach_covers(covers, values, *, sections=(), entries=()):
    """Plan removal of owner links. Files can be shared or needed for rollback."""
    keys = {row["section"] + ":" + row["id"] for row in entries}
    after = {key: identity for key, identity in covers.items()
             if key.partition(":")[0] not in sections and key not in keys}
    removed = covers.keys() - after.keys()
    if removed:
        values[DOCUMENT] = encode(after)

    def detach(db):
        _verify_registry(db, covers)
        for key in removed:
            replace_asset_references(db, "entry_cover", key, [])

    return after, detach


@contextmanager
def _pending(directory: Path):
    pending = tempfile.TemporaryDirectory(prefix=".pending-", dir=directory)
    try:
        yield Path(pending.name)
    finally:
        try:
            pending.cleanup()
        except OSError:
            # Once committed, a leftover staging folder must not turn success
            # into a failed request or leave the in-memory view behind.
            _LOG.warning("未能清理词条封面暂存目录 %s", pending.name, exc_info=True)


def _verified(path: Path, expected: str) -> tuple[bytes, tuple]:
    validate_directory(path.parent)
    stamp = file_stamp(path)
    with path.open("rb") as stream:
        body = stream.read(MAX_COVER_BYTES + 1)
    if hashlib.sha256(body).hexdigest() != expected or stamp != file_stamp(path):
        raise WorkflowError("本地封面已变化，请重新选择图片")
    return body, stamp


def _stage(directory: Path, work: Path, images: dict[str, Upload]) -> dict:
    """Decode and hash outside the transaction. Never replace a foreign object."""
    validate_directory(directory)
    validate_directory(work)
    prepared = {}
    for identity, image in images.items():
        destination = directory / (identity + ".webp")
        temporary = work / destination.name
        if os.path.lexists(destination):
            _, stamp = _verified(destination, identity)
            prepared[identity] = (destination, None, stamp)
        else:
            with temporary.open("xb") as stream:
                stream.write(image.encoded)
                stream.flush()
                os.fsync(stream.fileno())
            _, stamp = _verified(temporary, identity)
            prepared[identity] = (destination, temporary, stamp)
    return prepared


class EntryCovers:
    def __init__(self, directory: Path, documents: PoolDocuments, lifecycle, natural, motifs):
        self.path = directory
        self.documents = documents
        self.lifecycle = lifecycle
        lifecycle.covers = self
        self.natural = natural
        self.motifs = motifs
        self._nonce = secrets.token_hex(32)
        self._lock = asyncio.Lock()
        self._covers: dict[str, str] = {}
        self.reason = ""
        try:
            value = documents.read(DOCUMENT)
            if value is not None:
                covers = json.loads(value)
                if not isinstance(covers, dict) or not all(
                    key and isinstance(identity, str) and HASH.fullmatch(identity) for key, identity in covers.items()
                ):
                    raise ValueError("词条封面资料不完整")
            else:
                covers = {}
            documents.creative.initialize(lambda db: _verify_registry(db, covers))
            self._covers = covers
        except (StorageReadOnlyError, TypeError, ValueError) as error:
            self.reason = f"本地封面关联暂不可用 ({error})"
            documents.creative.load_warnings.append(self.reason)

    @serialized_mutation
    async def save_removal(self, values, *, removed, sections=()):
        if self.reason:
            raise StorageReadOnlyError(self.path, "creative", self.reason)
        after, detach = detach_covers(self._covers, values, sections=sections, entries=removed)

        def cleanup(db):
            try:
                detach(db)
            except ValueError as error:
                raise StorageReadOnlyError(self.path, "creative", str(error)) from error
            if sections:
                from .draft_pools import cleanup_drafts
                cleanup_drafts(db, set(sections))

        await self.documents.save(values, removed=removed, extra=cleanup)
        self._covers = after

    @staticmethod
    def _url(identity: str) -> str:
        return f"/api/entry-covers/{identity}.webp"

    def url(self, section: str, item_id: str) -> str:
        identity = self._covers.get(section + ":" + item_id)
        return self._url(identity) if identity else ""

    async def read(self, identity: str) -> bytes | None:
        if not HASH.fullmatch(identity) or identity not in self._covers.values():
            return None
        try:
            data, _ = await asyncio.to_thread(_verified, self.path / (identity + ".webp"), identity)
        except (OSError, WorkflowError):
            return None
        return data

    @asynccontextmanager
    async def _sources(self, section):
        if self.reason:
            raise StorageReadOnlyError(self.path, "creative", self.reason)
        self.documents.ensure_writable()
        if section == "motif":
            async with self.motifs._lock:
                self.motifs.ensure_writable()
                yield self.motifs.cover_targets()
        else:
            async with self.lifecycle._lock, self.natural._lock:
                entries = self.documents.catalog.selected_records(section, {"mode": "all"})
                yield [item for item in entries if item.get("origin") == "custom"]

    async def plan(self, section: str, images: list[Upload], target: dict | None):
        async with self._sources(section) as entries:
            values = (section, entries, images, target, self._covers, self.documents.versions.get(DOCUMENT), self._nonce)
        plan, _ = await asyncio.to_thread(review, *values)
        return plan

    async def apply(self, section: str, images: list[Upload], target: dict | None, token: str):
        # Keep the same lock order as the editor: source, then cover registry.
        async with self._sources(section) as entries:
            return await self._apply(section, entries, images, target, token)

    @serialized_mutation
    async def _apply(self, section, entries, images, target, token):
        plan, matched = await asyncio.to_thread(
            review, section, entries, images, target, self._covers, self.documents.versions.get(DOCUMENT), self._nonce)
        if plan["token"] != token:
            raise EntryConflict("图片、词条或已有封面已变化，请重新核对配对结果")
        if not matched:
            raise WorkflowError("没有可更换的唯一匹配项")
        await self._publish(section, matched, {})
        return {"updated": len(matched), "items": [
            {"id": item["id"], "cover_url": self.url(section, item["id"])} for item, _ in matched]}

    @serialized_mutation
    async def save_with_cover(self, image: Upload, previous: str, section: str, item_id: str,
                              values: dict, **options):
        """Called only after an editor has validated its item under its source lock."""
        if self.reason:
            raise StorageReadOnlyError(self.path, "creative", self.reason)
        if previous != self.url(section, item_id):
            raise EntryConflict("封面已变化，请重新打开词条后核对")
        await self._publish(section, [({"id": item_id}, image)], values, **options)

    async def _publish(self, section, matched, values, **options):
        try:
            await self._commit(section, matched, values, **options)
        except OSError as error:
            raise StorageReadOnlyError(self.path, "creative", f"封面未能保存 ({error})") from error

    async def _commit(self, section: str, matched: list[tuple[dict, Upload]], values: dict, **options):
        changes = {section + ":" + item["id"]: image.identity for item, image in matched}
        after = {**self._covers, **changes}
        files = {image.identity: image for _, image in matched}
        self.path.mkdir(exist_ok=True)
        validate_directory(self.path)
        with _pending(self.path) as temporary:
            prepared = await asyncio.to_thread(_stage, self.path, temporary, files)

            def register(db):
                try:
                    _verify_registry(db, self._covers)
                except ValueError as error:
                    raise StorageReadOnlyError(self.path, "creative", str(error)) from error
                for identity in files:
                    db.execute("""INSERT OR IGNORE INTO assets VALUES ('cover', ?, ?, '', 'entry_cover')""",
                               (identity, identity))
                    row = db.execute("SELECT sha256,metadata_sha256,origin FROM assets WHERE kind='cover' AND asset_id=?",
                                     (identity,)).fetchone()
                    if not row or tuple(row) != (identity, "", "entry_cover"):
                        raise WorkflowError("本地封面归属无法核对")
                for key, identity in changes.items():
                    replace_asset_references(db, "entry_cover", key, [("cover", identity)])
                # Only verified no-clobber moves remain in the transaction. A crash
                # may leave an unreferenced content file but never overwrites an old one.
                validate_directory(self.path)
                for destination, staged, stamp in prepared.values():
                    if stamp != file_stamp(staged or destination):
                        raise WorkflowError("封面文件已变化，请重新核对")
                    if staged is not None:
                        move_exclusive(staged, destination)

            await self.documents.save({**values, DOCUMENT: encode(after)}, extra=register, **options)
            self._covers = after
