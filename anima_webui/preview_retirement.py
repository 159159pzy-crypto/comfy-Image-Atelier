"""Conservative retirement for a just-deleted work, never a directory sweep."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING

from .asset_files import AssetRemoval, file_stamp, validate_directory
from .persistence import StorageReadOnlyError
from .preview_files import MAX_BYTES, PreviewError, PreviewFile, read
from .workflow import WorkflowError

if TYPE_CHECKING:
    from .creative import CreativeStore
    from .data_pair import DataPair
    from .history import HistoryStore


logger = logging.getLogger(__name__)


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.sha256(stream.read(MAX_BYTES + 1)).hexdigest()


class PreviewRetirement:
    def __init__(self, directory: Path, history: HistoryStore, creative: CreativeStore, pair: DataPair | None):
        self.directory = directory
        self.history = history
        self.creative = creative
        self.pair = pair
        self._manifest_stamp: tuple[int, ...] | None = None

    def _orphan(self, reference: str) -> PreviewFile | None:
        self.history.check_identity()
        library, work, _version = reference.split(".")
        if library != self.history.library_id or library != self.creative.library_id:
            return None
        db = self.history.connection
        if db.execute("SELECT 1 FROM images WHERE work_id=?", (work,)).fetchone():
            return None
        row = db.execute("""SELECT * FROM artwork_preview_files WHERE artwork_ref=? AND image_id IS NULL
                            ORDER BY rowid DESC LIMIT 1""", (reference,)).fetchone()
        return PreviewFile(*row) if row else None

    def _confirmed_pair(self, *, verify: bool = False) -> bool:
        pair = self.pair
        if pair:
            if (pair.storage != self.directory.parent or pair.library_id != self.history.library_id
                    or pair.creative_id != self.creative.database_id or not pair.confirms_current()):
                return False
            # The original inventory can be large. Hash it once outside both
            # database reservations, then recheck the same file's identity.
            manifest = pair.storage.parent / "verification.json"
            before = file_stamp(manifest)
            if verify and self._manifest_stamp is None:
                with manifest.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != pair.verification:
                        return False
                if before != file_stamp(manifest):
                    return False
                self._manifest_stamp = before
            return self._manifest_stamp == before
        from .data_pair import PAIRS
        for folder in {self.history.path.parent, self.creative.path.parent}:
            try:
                (folder / PAIRS).lstat()
            except FileNotFoundError:
                continue
            return False
        return True

    def _rollback_clear(self, file: PreviewFile) -> bool:
        if not self._confirmed_pair(verify=True):
            return False
        folders = {self.history.path.parent, self.creative.path.parent}
        if self.pair:
            folders.update((self.pair.storage.parent / "source", self.pair.root))
        for folder in folders:
            validate_directory(folder)
            # Unknown database backups may still expect files in the current tree.
            if any(path.name.lower().endswith(".bak") for path in folder.iterdir()):
                return False
            if folder == self.directory.parent:
                continue
            previews = folder / self.directory.name
            try:
                previews.lstat()
                validate_directory(previews)
                (previews / f"{file.asset_id}.webp").lstat()
            except FileNotFoundError:
                continue
            return False
        return True

    def _prepare(self, file: PreviewFile) -> tuple[AssetRemoval, dict] | None:
        if not self._rollback_clear(file):
            return None
        path = file.path(self.directory)
        stamp = file_stamp(path)
        read(self.directory, file)
        return AssetRemoval([(path, file.sha256)]), {path: stamp}

    def _guarded(self, file: PreviewFile, removal: AssetRemoval, stamps: dict | None = None) -> bool:
        # This runs twice on the history worker. Disk reads and hashes happen
        # outside both SQLite reservations. A late reference restores the file.
        with self.history.connection as db:
            db.execute("BEGIN IMMEDIATE")
            if self._orphan(file.artwork_ref) != file or removal.paths != [(file.path(self.directory), file.sha256)]:
                return False
            with self.creative.reserve_references() as creative:
                if creative.execute("""SELECT 1 FROM asset_references WHERE asset_id IN (?,?,?) LIMIT 1""",
                                    (file.asset_id, file.artwork_ref, file.artwork_ref.split(".")[1])).fetchone():
                    return False
                if stamps:
                    removal.stage(stamps)
                else:
                    removal.check()
                self.history.check_identity()
                if not self._confirmed_pair():
                    return False
                if not stamps:
                    db.execute("DELETE FROM artwork_preview_files WHERE token=? AND image_id IS NULL", (file.token,))
                db.commit()
                if not stamps:
                    count, _, warning = removal.discard()
                    if warning:
                        logger.warning("预览清理未完成，保留待核对文件 (%s)", warning)
                    return count == 1
                return True

    async def retire(self, reference: str, session: str) -> bool:
        try:
            file = await self.history._call(self._orphan, reference)
            # A receipt from an earlier run may belong to a rollback set
            # outside the active data pair. Unknown ownership never expires.
            if not file or not file.token.startswith(session + "."):
                return False
            prepared = await asyncio.to_thread(self._prepare, file)
            if not prepared:
                return False
            removal, stamps = prepared
            async with self.creative.exclusive_writer():
                try:
                    if not await self.history._call(self._guarded, file, removal, stamps):
                        return False
                    await asyncio.to_thread(removal.verify, _digest)
                    if not await asyncio.to_thread(self._rollback_clear, file):
                        return False
                    return await self.history._call(self._guarded, file, removal)
                finally:
                    await asyncio.to_thread(removal.restore)
        except (StorageReadOnlyError, sqlite3.Error, WorkflowError, OSError, PreviewError, ValueError) as error:
            logger.warning("无法核实预览归属或引用，已停止清理 (%s)", error)
            return False
