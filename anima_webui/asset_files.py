"""File identity checks and reversible retirement on the owning volume."""
from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path

from .comfy_extension.atelier_resources.inspection_cache import file_identity
from .image_location import reserved_windows_name
from .workflow import WorkflowError


def native_file_path(path: Path) -> Path:
    """Use the extended Windows spelling for local I/O only, never as a stored address."""
    if os.name != "nt" or not path.is_absolute():
        return path
    name = str(path)
    if name.startswith("\\\\?\\") or len(name.encode("utf-16-le")) < 248 * 2:
        return path
    # The extended namespace disables normal Win32 path normalisation. Never
    # introduce it for a traversal, device path or ambiguous component.
    if (name.startswith("\\\\.\\") or any(part in (".", "..") or part.endswith((" ", "."))
                                            or ":" in part or reserved_windows_name(part)
                                            for part in path.parts[1:])):
        raise ValueError("长文件路径含有无法核对的特殊名称")
    return Path("\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name)


def file_stamp(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise WorkflowError("导入图片或记录含有不受支持的链接")
    return file_identity(path, info)


def move_exclusive(source: Path, destination: Path) -> None:
    """Publish or restore on the same volume without clobbering a new file."""
    if os.name == "nt":
        source.rename(destination)
    else:
        # POSIX rename replaces the target if it appeared after a path check.
        os.link(source, destination, follow_symlinks=False)
        try:
            os.unlink(source)
        except OSError:
            # The source may be read-only. Do not leave a second link that
            # would prevent the next attempt from recognizing the original.
            if os.path.samestat(source.lstat(), destination.lstat()):
                os.unlink(destination)
            raise


def validate_directory(path: Path) -> None:
    if (path.is_symlink() or not path.is_dir() or path.resolve() != path.parent.resolve() / path.name
            or getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise WorkflowError("导入图片目录不是本机受管目录")


class AssetRemoval:
    """Keep original files recoverable until all checks have passed."""

    def __init__(self, paths: list[tuple[Path, str]]):
        self.paths = paths
        self.folder: Path | None = None
        self._identity = None
        self._moved: dict[Path, Path] = {}
        self._verified: dict[Path, tuple[int, ...]] = {}

    def _check_folder(self) -> None:
        if self.folder is None or self._identity is None:
            raise WorkflowError("缺少图片暂存目录，保留文件")
        validate_directory(self.folder)
        if not os.path.samestat(self._identity, self.folder.lstat()):
            raise WorkflowError(f"图片暂存目录发生变化，请保留并核对 {self.folder}")

    def stage(self, stamps: dict) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix=".removing-", dir=self.paths[0][0].parent))
        self._identity = self.folder.lstat()
        for path, _ in self.paths:
            if stamps[path] is None:
                continue
            if file_stamp(path) != stamps[path]:
                raise WorkflowError("图片文件在清理前发生变化，保留文件")
            staged = self.folder / path.name
            move_exclusive(path, staged)
            self._moved[path] = staged
            # A rename can change ctime, but not the underlying file identity.
            if file_stamp(staged)[:4] != stamps[path][:4]:
                raise WorkflowError("图片文件在移入暂存时发生变化，保留文件")

    def verify(self, digest: Callable[[Path], str]) -> None:
        """Read potentially large files outside both SQLite reservations."""
        self._check_folder()
        for path, expected in self.paths:
            if path in self._moved:
                staged = self._moved[path]
                before = file_stamp(staged)
                if digest(staged) != expected or file_stamp(staged) != before:
                    raise WorkflowError("图片文件内容已变化，保留文件")
                self._verified[staged] = before

    def check(self) -> None:
        self._check_folder()
        if (any(os.path.lexists(path) for path, _ in self.paths) or
                any(file_stamp(staged) != self._verified.get(staged) for staged in self._moved.values())):
            raise WorkflowError(f"图片文件在清理前被替换，已保留暂存文件 {self.folder}")

    def discard(self) -> tuple[int, int, str]:
        count = freed = 0
        try:
            self.check()
            for path, staged in list(self._moved.items()):
                stamp = self._verified[staged]
                if file_stamp(staged) != stamp:
                    raise WorkflowError("暂存文件在清理前被替换，保留文件")
                staged.unlink()
                del self._moved[path]
                count += 1
                freed += stamp[2]
        except (OSError, WorkflowError) as error:
            return count, freed, str(error)
        return count, freed, ""

    def restore(self) -> None:
        if self.folder is None:
            return
        self._check_folder()
        # A new file at the original path belongs to someone else. Leave both
        # versions intact and report the private folder for manual recovery.
        failures = []
        for path, staged in self._moved.items():
            try:
                file_stamp(staged)
                move_exclusive(staged, path)
            except (OSError, WorkflowError) as error:
                failures.append(str(error))
        if failures:
            raise WorkflowError(f"原路径已变化，未覆盖文件，请核对 {self.folder}（{failures[0]}）")
        self.folder.rmdir()
