"""Bind local reference IDs to verified files without storing pixels in SQLite."""
from __future__ import annotations

import hashlib
import re
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .creative import CreativeStore
from .persistence import StorageReadOnlyError
from .workflow import WorkflowError

IDENTITY = re.compile(r"[0-9a-f]{64}")


def _digest(path: Path) -> str:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise WorkflowError("导入图片或记录含有不受支持的链接")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_directory(path: Path) -> None:
    if (path.is_symlink() or not path.is_dir() or path.resolve() != path.parent.resolve() / path.name
            or getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise WorkflowError("导入图片目录不是本机受管目录")


@dataclass(frozen=True)
class Asset:
    kind: str
    identity: str
    digest: str
    metadata: str

    @classmethod
    def inspect(cls, directory: Path, kind: str, identity: str) -> Asset:
        if not IDENTITY.fullmatch(identity):
            raise WorkflowError("导入图片标识无效")
        validate_directory(directory)
        try:
            digest = _digest(directory / (identity + ".png"))
            metadata = _digest(directory / (identity + ".json"))
        except FileNotFoundError as error:
            raise KeyError(identity) from error
        if kind == "input" and digest != identity:
            raise WorkflowError("参考图内容校验失败，请重新导入原图")
        return cls(kind, identity, digest, metadata)

    def check(self, db: sqlite3.Connection) -> bool:
        row = db.execute("SELECT sha256,metadata_sha256 FROM assets WHERE kind=? AND asset_id=?",
                         (self.kind, self.identity)).fetchone()
        if row and tuple(row) != (self.digest, self.metadata):
            raise WorkflowError("导入图片内容或描述校验失败，文件已保留")
        return bool(row)

    def register(self, db: sqlite3.Connection, origin: str) -> None:
        if not self.check(db):
            db.execute("INSERT INTO assets VALUES(?,?,?,?,?)",
                       (self.kind, self.identity, self.digest, self.metadata, origin))


def index_existing(directory: Path, creative: CreativeStore, *, rollback: bool) -> None:
    """Import known files once. Files with missing counterparts stay in place."""
    items = []
    for kind in ("input", "prompt"):
        folder = directory / f"{kind}-images"
        if not folder.exists():
            continue
        validate_directory(folder)
        for path in folder.glob("*.json"):
            if not IDENTITY.fullmatch(path.stem):
                continue
            try:
                items.append(Asset.inspect(folder, kind, path.stem))
            except (KeyError, WorkflowError, OSError) as error:
                creative.load_warnings.append(f"旧参考图 {path.stem[:12]} 未能核对，保留原件 ({error})")

    def record(db: sqlite3.Connection):
        for item in items:
            item.register(db, "legacy")
            if rollback:
                db.execute("INSERT OR IGNORE INTO asset_references VALUES('rollback',?,?,?)",
                           (creative.library_id, item.kind, item.identity))

    if items:
        creative.initialize(record)


async def verify_asset(service: Any, kind: str, identity: str) -> Asset | None:
    library = service.creative
    if library is None:
        return
    item = await service._thread(Asset.inspect, service.stores[kind].path, kind, identity)
    if library.available:
        exists = await library.read(item.check)
        if not exists and not library.read_only_reason:
            await library.write(lambda db: item.register(db, "legacy"))
    return item


def _stage(folder: Path, store: Any, kind: str, operation: Callable) -> tuple[dict, Asset, bool]:
    staged = type(store)(folder)
    result = operation(staged)
    identity = result["id"]
    item = Asset.inspect(folder, kind, identity)
    dest = store.path
    validate_directory(dest)
    paths = [dest / f"{identity}{suffix}" for suffix in (".png", ".json")]
    if any(path.is_symlink() for path in paths):
        raise WorkflowError("导入图片路径包含链接")
    if any(path.exists() for path in paths):
        # A content ID cannot be reassigned by another same-name upload. In
        # particular, adopting a reverse preview must preserve the original source.
        existing = Asset.inspect(dest, kind, identity)
        if existing.digest != item.digest:
            raise WorkflowError("相同标识的参考图内容不一致，已保留原件")
        return store.get(identity), existing, False
    moved = []
    try:
        for path in paths:
            (folder / path.name).rename(path)
            moved.append(path)
    except BaseException:
        for path in moved:
            path.rename(folder / path.name)
        raise
    return result, item, True


def _undo_new(folder: Path, dest: Path, asset: Asset) -> None:
    # Only move back the pair just written by this request. A replacement
    # made by someone else must never be cleaned up as our failed upload.
    if Asset.inspect(dest, asset.kind, asset.identity) == asset:
        for suffix in (".json", ".png"):
            name = asset.identity + suffix
            (dest / name).rename(folder / name)


async def publish_asset(service: Any, kind: str, operation: Callable) -> dict:
    """Caller owns the service lock and shields the full operation from cancellation."""
    library = service.creative
    store = service.stores[kind]
    library.ensure_writable()
    try:
        await service._thread(validate_directory, store.path)
        with tempfile.TemporaryDirectory(prefix=".import-", dir=store.path) as work:
            folder = Path(work)
            result, item, created = await service._thread(_stage, folder, store, kind, operation)
            try:
                await library.write(lambda db: item.register(db, "import"))
            except BaseException:
                if created:
                    await service._thread(_undo_new, folder, store.path, item)
                raise
            return result
    except OSError as error:
        raise StorageReadOnlyError(store.path, library.store_name, f"参考图未能保存 ({error})") from error
