"""LoRA Manager's shared progress feed is advisory. Only the POST owns a receipt."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

import aiohttp

_RATE_LIMIT = "资料来源限流，请稍后重试"


def _count(item: dict, field: str) -> int:
    value = item.get(field)
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError(field)
    return value


def _name(value: Any) -> str:
    # Some plugin errors include a file path instead of a display name.
    if not isinstance(value, str):
        return ""
    name = re.sub(r"[\x00-\x1f\x7f\ud800-\udfff]", "", value.replace("\\", "/").rsplit("/", 1)[-1])
    return name.strip()[:256]


def _failure_reason(value: Any) -> str:
    # Plugin exceptions can include the entire model_data record, URLs or credentials.
    error = str(value).lower().partition(" (file=")[0].partition(" in model_data=")[0]
    if "rate limit" in error or re.search(r"\b429\b", error):
        return _RATE_LIMIT
    if re.search(r"\b404\b", error) or any(word in error for word in (
            "not found", "deleted", "no provider returned metadata")):
        return "资料来源未找到此模型"
    if "calculate hash" in error:
        return "无法计算模型文件摘要"
    if re.search(r"\b40[13]\b", error) or "unauthorized" in error:
        return "访问被拒绝，请检查插件的授权设置"
    if any(word in error for word in ("offline", "timeout", "timed out", "network", "connect")):
        return "无法连接资料来源或请求超时"
    if "missing key" in error:
        return "模型资料缺少必要字段"
    return "插件获取失败，请查看 LoRA Manager 日志"


def receipt(data: dict) -> dict:
    """Keep the plugin's processed count separate from all handled files.

    Pre-filtered models count only as skipped. Models skipped during processing
    (e.g. missing a hash) increment *both* processed and skipped_count.
    """
    counts = {key: _count(data, key) for key in ("total", "processed", "updated", "skipped_count", "failure_count")}
    attempted = counts["updated"] + counts["failure_count"]
    handled = attempted + counts["skipped_count"]
    if not attempted <= counts["processed"] <= handled <= counts["total"]:
        raise ValueError("counts")
    failures = data.get("failures", [])
    if not isinstance(failures, list) or len(failures) > counts["failure_count"]:
        raise ValueError("failures")
    details = [{"name": _name(row.get("name")) or "未知模型", "error": _failure_reason(row.get("error"))}
               for row in failures if isinstance(row, dict)]
    message = str(data.get("message", "")).lower()
    if data.get("success") is True and handled == counts["total"] and not data.get("error"):
        # The native batch only aborts after three consecutive rate limits.
        # A shorter batch can finish with a 429 and should not start another.
        if any(row["error"] == _RATE_LIMIT for row in details):
            status, summary = "rate_limited", _RATE_LIMIT
        else:
            status, summary = "completed", ""
    elif data.get("success") is False:
        if "rate limit" in message or data.get("status") == "rate_limited":
            status, summary = "rate_limited", "资料来源限流，已停止获取"
        elif "cancel" in message or data.get("status") == "cancelled":
            status, summary = "cancelled", "插件已取消获取"
        else:
            status, summary = "failed", "插件未能完成获取"
    else:
        raise ValueError("success")
    return {**counts, "status": status, "message": summary, "unprocessed": counts["total"] - handled,
            "failures": details}


async def _observe(ws: aiohttp.ClientWebSocketResponse, report: Callable[[dict], None]) -> None:
    # There is no operation ID on this channel. Stop showing numeric progress
    # at the first conflicting sequence and never use terminal events as receipts.
    last = None
    try:
        async for frame in ws:
            if frame.type != aiohttp.WSMsgType.TEXT:
                break
            event = frame.json()
            if not isinstance(event, dict):
                break
            status = event.get("status")
            if last and status in ("completed", "cancelled", "rate_limited", "error"):
                return
            if status != ("processing" if last else "started"):
                break
            row = {key: _count(event, key) for key in ("total", "handled", "skipped_count", "failure_count")}
            row["updated"] = _count(event, "success")
            if not row["updated"] + row["failure_count"] + row["skipped_count"] == row["handled"] <= row["total"]:
                break
            if last and (row["total"] != last["total"] or row["handled"] <= last["handled"]
                         or any(row[key] < last[key] for key in ("skipped_count", "failure_count", "updated"))):
                break
            last = row
            report({**row, "status": status, "current_name": _name(event.get("current_name"))})
    except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
        pass
    report({"status": "unavailable"})


@asynccontextmanager
async def progress(session: aiohttp.ClientSession, base_url: str, report: Callable[[dict], None]):
    """Subscribe before the POST, for exactly the lifetime of this foreground call."""
    try:
        async with asyncio.timeout(5):
            ws = await session.ws_connect(f"{base_url}/ws/fetch-progress", heartbeat=30,
                                          timeout=aiohttp.ClientWSTimeout(ws_close=1))
    except (aiohttp.ClientError, TimeoutError):
        report({"status": "unavailable"})
        yield
        return
    async with ws:
        observer = asyncio.create_task(_observe(ws, report))
        try:
            yield
        finally:
            observer.cancel()
            await asyncio.gather(observer, return_exceptions=True)
