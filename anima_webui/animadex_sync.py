"""Authenticated startup sync for the documented AnimaDex offline export."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlencode, urlparse

from .animadex_directory import AnimaDexDirectory


logger = logging.getLogger(__name__)
SITE = "https://animadex.net"
USER_AGENT = "AnimaRandomStudio/AnimaDexDirectory"
Transport = Callable[[str, dict[str, str], int], bytes]
MAX_CACHED_CATEGORY_MEMBERSHIPS = 2000


class SyncCancelled(RuntimeError):
    pass


def _http_get(url: str, headers: dict[str, str], timeout: int) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


class AnimaDexSync:
    """One startup sync runner. Token is kept in memory only for the request."""

    def __init__(self, directory: AnimaDexDirectory, *, transport: Transport | None = None, site: str = SITE):
        self.directory = directory
        self.transport = transport or _http_get
        self.site = site.rstrip("/")
        self._lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._status: dict[str, Any] | None = None
        self._initial = not directory.has_snapshot()
        self._failure_consumed = False
        self._cancel_requested = threading.Event()

    def cancel(self) -> None:
        """Stop after the current bounded HTTP request and before the next write."""
        self._cancel_requested.set()

    def _check_cancelled(self) -> None:
        if self._cancel_requested.is_set():
            raise SyncCancelled("AnimaDex 启动同步因 Studio 关闭而停止")

    async def start_on_startup(self, token: str | None) -> None:
        """Run without holding up the Studio server startup lifecycle."""
        if not token:
            if self._initial:
                self._set_status("not_configured", "等待启动器中的 AnimaDex 令牌", 0)
            return
        self._set_status("checking", "检查 AnimaDex 目录", 0)
        try:
            await asyncio.to_thread(self._sync_once, token)
        except SyncCancelled:
            return
        except Exception as error:
            if self._initial:
                self._set_status("failed", "首次目录下载未完成，请检查启动器凭据和网络", 0, error=str(error)[:240])
            else:
                logger.info("AnimaDex 增量同步失败，继续使用本机快照 (%s)", type(error).__name__)

    async def sync_once(self, token: str | None) -> dict[str, Any] | None:
        """Isolated test seam for one sync operation."""
        if not token:
            return None
        return await asyncio.to_thread(self._sync_once, token)

    def _sync_once(self, token: str) -> dict[str, Any]:
        if not token:
            return {"characters": 0, "artists": 0, "version": self.directory.snapshot_version()}
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("AnimaDex 同步已在进行")
        initial = not self.directory.has_snapshot()
        self._initial = initial
        try:
            self._check_cancelled()
            manifest_url = self.site + "/api/export/manifest" + ("?full=1" if initial else "")
            self._set_status("manifest", "读取导出清单", 5)
            manifest = self._manifest(manifest_url, token, initial)
            self._check_cancelled()
            self._validate_manifest(manifest)
            version = str(manifest["version"])
            if self.directory.snapshot_version() == version:
                self._refresh_artist_categories()
                self._set_status("ready", "目录已就绪", 100)
                return {"characters": None, "artists": None, "version": version, "unchanged": True}
            self._set_status("metadata", "下载人物目录", 20)
            characters = self.transport(manifest["csv"]["characters"], {}, 120)
            self._check_cancelled()
            self._set_status("metadata", "下载画师目录", 35)
            artists = self.transport(manifest["csv"]["artists"], {}, 120)
            self._check_cancelled()
            self._set_status("index", "读取缩略图版本索引", 55)
            index = json.loads(self.transport(manifest["index_url"], {}, 60).decode("utf-8"))
            self._check_cancelled()
            prefixes = {key: self._join_r2(manifest["r2_base"], value)
                        for key, value in manifest["prefixes"].items() if key in {"char_thumb", "artist_thumb"}}
            self._set_status("import", "导入离线目录", 80)
            result = self.directory.apply_export(characters, artists, index, version, prefixes=prefixes)
            self._refresh_artist_categories()
            self._set_status("ready", "目录已就绪", 100)
            self._initial = False
            return {**result, "version": version}
        finally:
            self._lock.release()

    def _refresh_artist_categories(self) -> int | None:
        """Cache the small classified subsets, without paging through the full artist directory."""
        try:
            payload = json.loads(self.transport(self.site + "/api/artists/facets", {}, 30).decode("utf-8"))
            facets = payload.get("facets") if isinstance(payload, dict) else None
            category_facet = facets.get("category") if isinstance(facets, dict) else None
            categories = category_facet.get("values") if isinstance(category_facet, dict) else None
            if not isinstance(categories, list) or type(category_facet.get("total")) is not int:
                raise ValueError("画师分类列表格式无效")
            if category_facet["total"] != len(categories):
                raise ValueError("画师分类列表不完整")
            planned: dict[str, list[str]] = {}
            metrics: dict[str, dict[str, Any]] = {}
            total_memberships = 0
            for row in categories:
                if not isinstance(row, dict):
                    raise ValueError("画师分类记录格式无效")
                category = str(row.get("value") or "").strip()
                if not category or type(row.get("count")) is not int or row["count"] < 0:
                    raise ValueError("画师分类记录缺少名称或数量")
                expected = row["count"]
                total_memberships += expected
                if total_memberships > MAX_CACHED_CATEGORY_MEMBERSHIPS:
                    logger.info("AnimaDex 分类目录超过本地补充上限，继续使用既有分类快照")
                    return None
                page_size = 36
                pages = (expected + page_size - 1) // page_size
                seen: set[str] = set()
                for page in range(1, pages + 1):
                    url = self.site + "/api/artists/search?" + urlencode({"category": category, "page": page})
                    result = json.loads(self.transport(url, {}, 30).decode("utf-8"))
                    self._check_cancelled()
                    rows = result.get("results") if isinstance(result, dict) else None
                    if (not isinstance(rows, list) or type(result.get("total")) is not int
                            or result["total"] != expected or type(result.get("page")) is not int
                            or result["page"] != page or type(result.get("pages")) is not int
                            or result["pages"] != pages):
                        raise ValueError("画师分类结果格式无效")
                    for artist in rows:
                        slug = str(artist.get("slug") or "") if isinstance(artist, dict) else ""
                        if not slug or slug in seen:
                            raise ValueError("画师分类结果包含空标识或重复项")
                        seen.add(slug)
                        planned.setdefault(slug, []).append(category)
                        rating = artist.get("rating")
                        if not isinstance(rating, dict) or not all(key in rating for key in ("up", "down")):
                            rating = None
                        else:
                            try:
                                rating = {"up": max(0, int(rating["up"])), "down": max(0, int(rating["down"]))}
                            except (TypeError, ValueError):
                                rating = None
                        fav_count = artist.get("fav_count")
                        try:
                            fav_count = None if fav_count is None else max(0, int(fav_count))
                        except (TypeError, ValueError):
                            fav_count = None
                        metrics[slug] = {"fav_count": fav_count, "rating": rating}
                if len(seen) != expected:
                    raise ValueError("画师分类结果不完整")
            self.directory.cache_artist_metrics(
                metrics, updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            )
            return self.directory.replace_artist_categories(planned, source="animadex-api")
        except Exception as error:
            # Community categories are an optional supplement to the full offline CSV.
            # A transient API failure never damages the last local category snapshot.
            logger.info("AnimaDex 画师分类刷新失败，继续使用本机分类 (%s)", type(error).__name__)
            return None

    def public_status(self, *, consume_failure: bool = False) -> dict[str, Any] | None:
        with self._status_lock:
            if self.directory.has_snapshot() and not self._initial:
                return None
            if self._status is None:
                return None
            if self._status["state"] == "failed" and self._failure_consumed:
                return None
            result = dict(self._status)
            if consume_failure and result["state"] == "failed":
                self._failure_consumed = True
            return result

    def _set_status(self, state: str, message: str, percent: int, *, error: str = "") -> None:
        if not self._initial:
            return
        status = {"state": state, "message": message, "percent": max(0, min(100, percent))}
        if error:
            status["error"] = error
        with self._status_lock:
            self._status = status

    def _manifest(self, url: str, token: str, initial: bool) -> dict[str, Any]:
        try:
            return json.loads(self.transport(url, {"X-Export-Token": token}, 60).decode("utf-8"))
        except urllib.error.HTTPError as error:
            if error.code == 429 and initial:
                # The published importer falls back to delta inside the token's
                # 48-hour full-export interval. CSV metadata remains complete.
                return json.loads(self.transport(self.site + "/api/export/manifest", {"X-Export-Token": token}, 60).decode("utf-8"))
            if error.code == 401:
                raise RuntimeError("AnimaDex 令牌无效或已撤销") from None
            if error.code == 503:
                raise RuntimeError("AnimaDex 尚未发布离线目录导出") from None
            raise RuntimeError(f"AnimaDex 清单请求失败，HTTP {error.code}") from None
        except (UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("AnimaDex 导出清单无法解析") from error

    def _validate_manifest(self, manifest: Any) -> None:
        if not isinstance(manifest, dict):
            raise ValueError("AnimaDex 导出清单格式无效")
        required = ("version", "r2_base", "csv", "index_url", "prefixes")
        if any(not manifest.get(key) for key in required):
            raise ValueError("AnimaDex 导出清单缺少目录版本或下载位置")
        if not isinstance(manifest["csv"], dict) or not all(manifest["csv"].get(key) for key in ("characters", "artists")):
            raise ValueError("AnimaDex 导出清单缺少人物或画师 CSV")
        if not isinstance(manifest["prefixes"], dict):
            raise ValueError("AnimaDex 图片路径清单格式无效")
        base = self._trusted_url(manifest["r2_base"])
        for url in (manifest["csv"]["characters"], manifest["csv"]["artists"], manifest["index_url"]):
            parsed = self._trusted_url(url)
            if parsed.hostname != base.hostname:
                raise ValueError("AnimaDex 导出文件与缩略图目录主机不一致")
        if not all(manifest["prefixes"].get(key) for key in ("char_thumb", "artist_thumb")):
            raise ValueError("AnimaDex 导出清单缺少人物或画师缩略图路径")

    @staticmethod
    def _trusted_url(value: Any):
        parsed = urlparse(str(value or ""))
        host = (parsed.hostname or "").lower()
        allowed_host = host == "animadex.net" or host.endswith(".animadex.net") or host.endswith(".r2.dev")
        if parsed.scheme != "https" or not allowed_host or parsed.username or parsed.password or parsed.port not in (None, 443):
            raise ValueError("AnimaDex 导出清单包含不受信任的 HTTPS 位置")
        return parsed

    @classmethod
    def _join_r2(cls, base: str, path: str) -> str:
        root = cls._trusted_url(base).geturl().rstrip("/")
        suffix = str(path).strip().lstrip("/")
        if ".." in suffix.split("/") or "\\" in suffix:
            raise ValueError("AnimaDex 缩略图路径无效")
        return root + "/" + suffix
