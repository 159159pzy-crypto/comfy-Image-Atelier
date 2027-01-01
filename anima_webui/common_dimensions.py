"""Windows-user-wide common dimensions shared by all Studio workbenches."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


DEFAULT_DIMENSIONS = (
    {"id": "builtin:1x1", "name": "1:1", "width": 1024, "height": 1024},
    {"id": "builtin:4x3", "name": "4:3", "width": 1024, "height": 768},
    {"id": "builtin:3x2", "name": "3:2", "width": 1152, "height": 768},
    {"id": "builtin:16x9", "name": "16:9", "width": 1152, "height": 648},
    # Round 1260 × 540 to the nearest supported pixels, retaining the preset label.
    {"id": "builtin:21x9", "name": "21:9", "width": 1264, "height": 544},
    {"id": "builtin:3x4", "name": "3:4", "width": 768, "height": 1024},
    {"id": "builtin:2x3", "name": "2:3", "width": 768, "height": 1152},
    {"id": "builtin:9x16", "name": "9:16", "width": 648, "height": 1152},
)

_PROCESS_LOCK = threading.RLock()


def default_common_dimensions_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    root = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return root / "AnimaRandomStudio" / "studio-settings" / "common-dimensions.json"


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _PROCESS_LOCK, lock_path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            deadline = time.monotonic() + 10
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("常用尺寸列表正由另一个工作台更新，请稍后重试")
                    time.sleep(0.025)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class CommonDimensions:
    """Atomic, cross-process persistence for the current Windows user's sizes."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else default_common_dimensions_path()

    def list(self) -> dict[str, list[dict[str, Any]]]:
        with _file_lock(self.path):
            return {"builtins": copy.deepcopy(list(DEFAULT_DIMENSIONS)), "custom": self._read()}

    def add(self, name: str, width: int, height: int) -> dict[str, Any]:
        entry = {"id": "custom:" + uuid.uuid4().hex, "name": self._name(name),
                 "width": self._dimension(width), "height": self._dimension(height)}
        self._mutate(lambda entries: self._append(entries, entry))
        return copy.deepcopy(entry)

    def rename(self, item_id: str, name: str) -> dict[str, Any]:
        if item_id.startswith("builtin:"):
            raise ValueError("内置尺寸不能改名")
        clean = self._name(name)
        updated: dict[str, Any] = {}

        def change(entries: list[dict[str, Any]]) -> None:
            item = next((value for value in entries if value["id"] == item_id), None)
            if item is None:
                raise KeyError(item_id)
            if self._name_key(clean) != self._name_key(item["name"]):
                self._ensure_unique_name(entries, clean)
            item["name"] = clean
            updated.update(item)

        self._mutate(change)
        return copy.deepcopy(updated)

    def delete(self, item_id: str) -> bool:
        removed = False

        def change(entries: list[dict[str, Any]]) -> None:
            nonlocal removed
            for index, item in enumerate(entries):
                if item["id"] == item_id:
                    entries.pop(index)
                    removed = True
                    return

        if item_id.startswith("builtin:"):
            raise ValueError("内置尺寸不能删除")
        self._mutate(change, write_only_if_changed=True)
        return removed

    def _mutate(self, change, *, write_only_if_changed: bool = False) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _file_lock(self.path):
            entries = self._read()
            before = copy.deepcopy(entries)
            change(entries)
            if write_only_if_changed and entries == before:
                return
            self._write(entries)

    def _read(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("custom"), list):
                raise ValueError("常用尺寸文件格式无效")
            entries = []
            seen_ids: set[str] = set()
            for raw in payload["custom"]:
                if not isinstance(raw, dict):
                    raise ValueError("自定义尺寸记录格式无效")
                item_id = raw.get("id")
                if not isinstance(item_id, str) or not item_id.startswith("custom:") or item_id in seen_ids:
                    raise ValueError("自定义尺寸标识无效或重复")
                item = {"id": item_id, "name": self._name(raw.get("name")),
                        "width": self._dimension(raw.get("width")), "height": self._dimension(raw.get("height"))}
                # A saved name can predate a built-in ratio with the same label.
                self._ensure_unique_name(entries, item["name"], check_builtins=False)
                seen_ids.add(item_id)
                entries.append(item)
                if len(entries) > 256:
                    raise ValueError("自定义尺寸数量超过 256 项")
            return entries
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as error:
            raise ValueError(f"无法安全读取常用尺寸列表，原文件已保留：{error}") from error

    def _write(self, entries: list[dict[str, Any]]) -> None:
        body = json.dumps({"version": 1, "custom": entries}, ensure_ascii=False, indent=2) + "\n"
        fd, temporary = tempfile.mkstemp(prefix=self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def _append(self, entries: list[dict[str, Any]], item: dict[str, Any]) -> None:
        if len(entries) >= 256:
            raise ValueError("自定义尺寸最多保存 256 项")
        self._ensure_unique_name(entries, item["name"])
        entries.append(copy.deepcopy(item))

    @classmethod
    def _ensure_unique_name(cls, entries: list[dict[str, Any]], name: str, *, check_builtins: bool = True) -> None:
        candidates = [*DEFAULT_DIMENSIONS, *entries] if check_builtins else entries
        key = cls._name_key(name)
        if any(cls._name_key(item["name"]) == key for item in candidates):
            raise ValueError("常用尺寸名称已存在")

    @staticmethod
    def _name_key(name: str) -> str:
        return " ".join(name.casefold().split())

    @staticmethod
    def _name(value: Any) -> str:
        name = str(value or "").strip()
        if not name or len(name) > 64 or any(ord(char) < 32 for char in name):
            raise ValueError("尺寸名称需要 1-64 个可见字符")
        return name

    @staticmethod
    def _dimension(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 64 <= value <= 4096 or value % 8:
            raise ValueError("宽高需为 64-4096 范围内的 8 的倍数")
        return value
