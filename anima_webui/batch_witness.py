"""A dispatch fence outside the data copied by backup and rollback.

Update this small database before committing a permission to send. If only
one side commits, the saved batch loses permission to resume. It never gains
permission to send an earlier draw again. Only digests leave the workbench.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from .entry_identity import digest

logger = logging.getLogger(__name__)
STATE_DIRECTORY = "ATELIER_BATCH_STATE_DIR"


class Discontinuous(RuntimeError):
    """The saved batch must remain read-only until verified separately."""


def configured_root(*, production: bool = False) -> Path | None:
    if override := os.environ.get(STATE_DIRECTORY):
        return Path(override)
    if not production:
        return None  # Embedded users must opt in to writing outside their data directory.
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        return base / "AnimaRandomStudio/batch-state"
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "anima-random-studio/batch-state"


def _ordinary(path: Path, *, directory: bool = False):
    info = path.lstat()
    ordinary = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not ordinary or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("拒绝使用链接或特殊文件作为派发记录")
    return info


class DispatchWitness:
    def __init__(self, history, root: Path, *, workspace: Path, pair_pointer: Path | None, creative_id: str | None):
        self.history = history
        self.workspace = workspace.resolve()
        self.pointer = pair_pointer
        self.creative_id = creative_id
        self.location = os.path.normcase(str(history.path.resolve()))
        self.directory = root / digest(os.path.normcase(str(self.workspace)))
        self.path = self.directory / "dispatch.sqlite3"
        self.transient: set[str] = set()
        try:
            self.opened = self._generation() if history.available else None
        except OSError:
            self.opened = None

    def _generation(self) -> str:
        file = _ordinary(self.history.path)
        marker = _ordinary(self.history.path.with_name(f".{self.history.path.name}.atelier"))
        pointer = None
        if self.pointer:
            info = _ordinary(self.pointer)
            pointer = (info.st_dev, info.st_ino, info.st_mtime_ns)
        return digest([self.location, self.history.library_id, self.creative_id,
                       file.st_dev, file.st_ino, marker.st_dev, marker.st_ino, pointer])

    def _check_generation(self):
        try:
            if self.opened and self._generation() == self.opened:
                return
        except OSError as exc:
            raise Discontinuous("原资料库已不可用，已停止派发") from exc
        raise Discontinuous("原资料库或生效版本已变化，请重新打开工作台")

    def _mark(self, db, batch_id):
        self._check_generation()
        # Exclude mutable remote results: verification never grants a dispatch.
        # Include every grant, including replacements for an existing sequence.
        request = db.execute("""SELECT b.id,b.total,r.admission_order,r.request_id,r.content_digest,r.origin,
                    r.queue_id,r.environment_id,r.input_version,r.input_digest,r.output_folder,
                    p.sequence,p.state_digest
                FROM batches b JOIN batch_requests r ON r.batch_id=b.id AND r.request_id=b.request_key
                JOIN batch_progress p ON p.batch_id=b.id WHERE b.id=?""", (batch_id,)).fetchone()
        if request is None:
            raise Discontinuous("批次缺少完整派发依据")
        attempts = [tuple(row) for row in db.execute("""SELECT attempt_id,sequence,environment_id,input_digest,
                    sample_seed,prompt_seed,evidence_digest,cancel_requested FROM batch_attempts
                    WHERE batch_id=? ORDER BY rowid""", (batch_id,))]
        return digest([1, self.opened, tuple(request), attempts])

    @contextmanager
    def _external(self, create=False):
        # The application owns the workspace lock; CAS below also fences concurrent processes.
        if (not self.directory.is_absolute() or self.directory.resolve().is_relative_to(self.workspace)
                or self.directory.resolve().is_relative_to(self.history.path.resolve().parent)):
            raise OSError("派发依据须位于资料目录之外")
        for path in (self.directory.parent, self.directory):
            if create:
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
            _ordinary(path, directory=True)
        for file in (self.path, *(self.path.with_name(self.path.name + ext) for ext in ("-journal", "-wal", "-shm"))):
            if os.path.lexists(file):
                _ordinary(file)
        mode = "rwc" if create else "rw"
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=0.15)) as state:
            _ordinary(self.path)
            state.execute("PRAGMA synchronous=FULL")
            if create:
                state.execute("CREATE TABLE IF NOT EXISTS grants (batch TEXT PRIMARY KEY, mark TEXT NOT NULL)")
            with state:
                yield state

    def register(self, db, batch_id):
        try:
            mark = self._mark(db, batch_id)
            with self._external(create=True) as state:
                state.execute("INSERT INTO grants(batch,mark) VALUES (?,?)", (digest(batch_id), mark))
        except (OSError, sqlite3.Error, ValueError):
            # A brand-new job can still run once. No older copy carries its permission.
            self.transient.add(batch_id)
            logger.warning("无法持久核对新批次派发记录，重启后不允许继续此批次")

    def matches(self, db, batch_id):
        try:
            mark = self._mark(db, batch_id)
            with self._external() as state:
                return state.execute("SELECT 1 FROM grants WHERE batch=? AND mark=?",
                                     (digest(batch_id), mark)).fetchone() is not None
        except (Discontinuous, OSError, sqlite3.Error, ValueError):
            return False

    @contextmanager
    def advance(self, db, ids, *, retire=False):
        protected = [key for key in ids if key not in self.transient]
        if not protected:
            if ids:
                self._check_generation()
            yield
            return
        try:
            previous = {key: self._mark(db, key) for key in protected}
        except (OSError, ValueError) as exc:
            raise Discontinuous("原资料或生效版本已变化，已停止派发") from exc
        yield
        try:
            with self._external() as state:
                state.execute("BEGIN IMMEDIATE")
                for key, old in previous.items():
                    updated = "retired" if retire else self._mark(db, key)
                    if not state.execute("""UPDATE grants SET mark=? WHERE batch=?
                            AND (mark=? OR (? AND mark='retired'))""",
                            (updated, digest(key), old, retire)).rowcount:
                        raise Discontinuous("无法证明上次派发后资料连续，已隔离此批次")
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise Discontinuous("派发记录暂时无法核对或保存，已隔离此批次") from exc
