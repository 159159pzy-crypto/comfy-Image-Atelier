"""Ownership of a local workbench, independent of its HTTP or ComfyUI port."""
from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator


class WorkbenchBusy(RuntimeError):
    """Opening the directory would give a second process permission to recover."""


@contextmanager
def directory_writer(directory: Path, history: Path | None = None) -> Iterator[Path]:
    """Hold OS locks until the last writer (including background cleanup) has drained.

    Do not unlink the file on exit. A replacement inode could be locked by a
    different writer while another opener still holds the original one.
    """
    root = directory.resolve()
    locks = {root / ".atelier.lock"}
    if history is not None and str(history) != ":memory:":
        # Embedded installations can share an explicit history outside data_dir.
        target = history.resolve()
        locks.add(target.with_name(".atelier.lock" if target.name.casefold() == "history.sqlite3"
                                   else f".{target.name}.atelier.lock"))
    with ExitStack() as handles:
        for path in sorted(locks):
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink():
                raise WorkbenchBusy("资料目录锁不能指向其他文件")
            handle = handles.enter_context(path.open("a+b"))
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise WorkbenchBusy(f"无法独占资料目录 {path.parent}，请复用已打开的工作台或检查目录权限") from exc
        yield root
