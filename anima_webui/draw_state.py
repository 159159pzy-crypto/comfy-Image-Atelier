"""Bounded cross-batch recent selections. Generation can continue without this cache."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .async_utils import serialized_mutation
from .draw import MAX_AVOID_RECENT

logger = logging.getLogger(__name__)
MAX_POOLS = 512


class DrawStateStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = asyncio.Lock()
        self._pools = {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or type(data.get("version")) is not int
                    or data["version"] != 1 or not isinstance(data.get("pools"), dict)):
                raise ValueError("抽选记录格式无效")
            for entry in data["pools"].values():
                if (not isinstance(entry, dict) or not isinstance(entry.get("updated_at"), str)
                        or not isinstance(entry.get("recent"), list)
                        or not all(isinstance(item, str) for item in entry["recent"])):
                    raise ValueError("抽选记录格式无效")
                entry["recent"] = entry["recent"][-MAX_AVOID_RECENT:]
                updated = datetime.fromisoformat(entry["updated_at"])
                if updated.tzinfo is None:
                    raise ValueError("抽选记录时间缺少时区")
                entry["updated_at"] = updated.astimezone(timezone.utc).isoformat()
            self._pools = self._bounded(data["pools"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, OverflowError, RecursionError) as error:
            logger.warning("无法读取最近抽选记录，将从空记录开始：%s", error)

    @staticmethod
    def _bounded(pools: dict) -> dict:
        newest = sorted(pools, key=lambda key: pools[key]["updated_at"], reverse=True)[:MAX_POOLS]
        return {key: pools[key] for key in newest}

    def snapshot(self) -> dict[str, list[str]]:
        return {key: list(entry["recent"]) for key, entry in self._pools.items()}

    @serialized_mutation
    async def merge(self, updates: dict[str, list[str]]) -> None:
        if not updates:
            return
        now = datetime.now(timezone.utc).isoformat()
        pools = dict(self._pools)
        for key, ids in updates.items():
            previous = pools.get(key, {}).get("recent", [])
            pools[key] = {"recent": (previous + ids)[-MAX_AVOID_RECENT:], "updated_at": now}
        pools = self._bounded(pools)
        try:
            await asyncio.to_thread(self._write, pools)
        except OSError as error:
            logger.warning("无法保存最近抽选记录，本次仅在内存中保留：%s", error)
        self._pools = pools

    def _write(self, pools: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix="pool-draw-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "pools": pools}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)
