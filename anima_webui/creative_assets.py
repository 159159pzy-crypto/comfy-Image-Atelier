"""Bind local reference IDs to verified files without storing pixels in SQLite."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .asset_files import AssetRemoval, file_stamp, move_exclusive, validate_directory
from .creative import CreativeStore
from .persistence import StorageReadOnlyError
from .workflow import WorkflowError

IDENTITY = re.compile(r"[0-9a-f]{64}")


def _digest(path: Path) -> tuple[str, tuple[int, ...]]:
    before = file_stamp(path)
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != before[:2]:
            raise WorkflowError("导入图片在读取时发生变化")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if file_stamp(path) != before:
        raise WorkflowError("导入图片在读取时发生变化")
    return digest, before


@dataclass(frozen=True)
class Asset:
    kind: str
    identity: str
    digest: str
    metadata: str
    stamps: tuple[tuple[int, ...], ...] = field(compare=False, repr=False)

    def require_current(self, directory: Path) -> None:
        validate_directory(directory)
        if self.stamps != tuple(file_stamp(directory / (self.identity + suffix)) for suffix in (".png", ".json")):
            raise WorkflowError("导入图片或记录在保存期间发生变化，文件已保留")

    @classmethod
    def inspect(cls, directory: Path, kind: str, identity: str) -> Asset:
        if not IDENTITY.fullmatch(identity):
            raise WorkflowError("导入图片标识无效")
        validate_directory(directory)
        try:
            digest, pixels = _digest(directory / (identity + ".png"))
            metadata, record = _digest(directory / (identity + ".json"))
        except FileNotFoundError as error:
            raise KeyError(identity) from error
        if kind == "input" and digest != identity:
            raise WorkflowError("参考图内容校验失败，请重新导入原图")
        return cls(kind, identity, digest, metadata, (pixels, record))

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
    references = set()
    for kind in ("input", "prompt"):
        folder = directory / f"{kind}-images"
        if not folder.exists():
            continue
        validate_directory(folder)
        identities = {p.stem for p in folder.iterdir()
                      if p.suffix in (".json", ".png") and IDENTITY.fullmatch(p.stem)}
        for identity in identities:
            references.add((kind, identity))
            try:
                items.append(Asset.inspect(folder, kind, identity))
            except (KeyError, WorkflowError, OSError) as error:
                creative.load_warnings.append(f"旧参考图 {identity[:12]} 未能核对，保留原件 ({error})")

    previews = directory / "artwork-previews"
    if rollback and previews.exists():
        validate_directory(previews)
        references.update(("artwork_preview", item.stem) for item in previews.iterdir()
                          if item.suffix == ".webp" and IDENTITY.fullmatch(item.stem))

    def record(db: sqlite3.Connection):
        for item in items:
            item.register(db, "legacy")
        if rollback:
            # An incomplete pair can be repaired later. Keep the association
            # even if only a sidecar or a previous catalog entry survived.
            references.update(tuple(row) for row in db.execute("SELECT kind,asset_id FROM assets"))
            db.executemany("INSERT OR IGNORE INTO asset_references VALUES('rollback',?,?,?)",
                           ((creative.library_id, kind, identity) for kind, identity in references))

    if items or rollback:
        creative.initialize(record)


async def verify_asset(service: Any, kind: str, identity: str) -> Asset | None:
    library = service.creative
    if library is None:
        return
    directory = service.stores[kind].path
    item = await service._thread(Asset.inspect, directory, kind, identity)
    if library.available:
        if await library.read(item.check):
            return item
        if not library.read_only_reason:
            def register(db):
                item.require_current(directory)
                item.register(db, "legacy")

            await library.write(register)
            return item
    if kind == "prompt":
        # The prompt ID identifies the original upload, not the converted
        # preview. Without the catalog there is no trusted preview digest.
        raise StorageReadOnlyError(library.path, library.store_name,
                                   library.read_only_reason or "无法核对反推图片，请先恢复创作库")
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
        return store.get(identity, expected_metadata=existing.metadata), existing, False
    moved = []
    try:
        for path in paths:
            move_exclusive(folder / path.name, path)
            moved.append(path)
        published = Asset.inspect(dest, kind, identity)
        if published != item:
            raise WorkflowError("导入图片在发布期间发生变化，文件已保留")
    except BaseException:
        if moved:
            _undo_new(moved, item)
        raise
    return result, published, True


def _undo_new(paths: list[Path], asset: Asset) -> None:
    # Never move a replacement into an auto-cleaned upload directory. A rename
    # can change ctime, so compare the file ID and verify the staged bytes too.
    stamps = {path: file_stamp(path) for path in paths}
    if any(stamps[p][:2] != asset.stamps[i][:2] for i, p in enumerate(paths)):
        raise WorkflowError("导入图片在保存失败后被替换，文件已保留")
    pending = AssetRemoval(list(zip(paths, (asset.digest, asset.metadata))))
    try:
        pending.stage(stamps)
        pending.verify(lambda path: _digest(path)[0])
        _, _, error = pending.discard()
        if error:
            raise WorkflowError(f"导入图片未能撤回，请核对原件 ({error})")
    finally:
        pending.restore()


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

            def register(db):
                item.require_current(store.path)
                item.register(db, "import")

            try:
                await library.write(register)
            except BaseException:
                if created:
                    paths = [store.path / (item.identity + suffix) for suffix in (".png", ".json")]
                    await service._thread(_undo_new, paths, item)
                raise
            await service._thread(item.require_current, store.path)
            return result
    except OSError as error:
        raise StorageReadOnlyError(store.path, library.store_name, f"参考图未能保存 ({error})") from error
