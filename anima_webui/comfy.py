from __future__ import annotations

import asyncio
import copy
import json
import os
import re
from collections.abc import AsyncIterator, Callable
from io import BytesIO
from typing import Any, BinaryIO
from urllib.parse import quote, urlencode, urlparse

import aiohttp
from PIL import Image, UnidentifiedImageError

from . import image_location, manager_metadata
from .comfy_extension.atelier_resources.model_protocol import (
    CHECK, LOADER, VERSION as LOAD_VERSION, ModelReceipt, ModelTarget, validate_selection,
)
from .generation_environment import EnvironmentUnavailable, GenerationEnvironment
from .resource_classification import classify_resources, merge_inspected_loras
from .workflow import WorkflowError, normalize_lora_path


HISTORY_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 8.0)
HISTORY_RECOVERY_TIMEOUT = 60.0
# A cold inspection can verify a multi-gigabyte published model on the peer.
RESOURCE_INSPECTION_TIMEOUT = aiohttp.ClientTimeout(total=300, sock_connect=5)
_IMAGE_TYPES = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
    "GIF": "image/gif",
    "AVIF": "image/avif",
}


class ComfyError(RuntimeError):
    def __init__(self, message: str, *, node_id: str = "", node_type: str = ""):
        super().__init__(message)
        self.node_id = node_id
        self.node_type = node_type


class ComfyExecutionError(ComfyError):
    """Comfy positively recorded a failed execution for the requested prompt."""


class ComfyTransportError(ComfyError):
    """A failed connection/read, distinct from a reported execution failure."""


class ResourceScanError(ComfyError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class LoraClassificationUnavailable(ComfyError):
    """The loader advertised these choices, but no file catalog was available."""

    def __init__(self, message: str, names: list[str]):
        super().__init__(message)
        self.names = names.copy()


class ComfyImageReadError(ComfyError):
    """An original-image transfer failed with a reason suitable for export results."""

    def __init__(self, reason: str, *, retryable: bool):
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


class ComfyHTTPError(ComfyError):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


class ComfyResultUnavailable(ComfyError):
    def __init__(self, prompt_id: str):
        super().__init__(f"ComfyUI 结果查询重试已耗尽，结果未确认；任务 {prompt_id} 可能仍在远端执行，请在 ComfyUI 中检查")
        self.prompt_id = prompt_id


class ComfyAborted(RuntimeError):
    """等待 ComfyUI 结果时收到停止请求。不是错误,由调用方决定如何收尾。"""


class ComfyCleanupSkipped(ComfyError):
    """Lightweight cleanup was not started; the message is safe for the UI."""


class ComfyMetadataPendingError(ComfyError):
    """The plugin acknowledged a save; only verification remains retryable."""


async def checked_index_digest(client, kind: str, name: str, fingerprint: str,
                               indexed: str, observed: str | None) -> str:
    """Bind a Manager-only role to the file inspected on this peer, including inspect-v1."""
    if not re.fullmatch("[a-f0-9]{64}", indexed):
        raise ComfyError("插件索引缺少有效的内容摘要，请刷新索引或手动核对用途")
    if not observed:
        digest = getattr(client, "resource_file_sha256", None)
        if not digest:
            raise ComfyError("当前扩展无法核对内容摘要，请更新扩展或手动核对用途")
        observed = await digest(kind, name, fingerprint)
    if observed != indexed:
        raise ComfyError("插件索引与当前文件的内容摘要不符，请刷新索引或手动核对用途")
    return observed


def _check_selected_item(item: dict[str, Any]) -> None:
    """Do not silently reduce an inspector's file evidence to a name-only match."""
    for key in ("roles", "compatible_roles", "incompatible_roles", "structural_roles", "evidence", "trigger_words"):
        values = item.get(key, [])
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ComfyError("资源复核返回了无效的用途或文件依据")
    for key in ("status", "source", "classification_status", "structural_status", "file_path", "root"):
        if key in item and not isinstance(item[key], str):
            raise ComfyError("资源复核返回了无效的分类信息")
    digest = item.get("sha256", "")
    if not isinstance(digest, str) or digest and not re.fullmatch("[a-f0-9]{64}", digest):
        raise ComfyError("资源复核返回了无效的内容摘要")
    fingerprint = item.get("fingerprint")
    if (not isinstance(fingerprint, str) or (fingerprint or item.get("status") != "invalid")
            and not re.fullmatch("v2:[a-f0-9]{64}", fingerprint)):
        raise ComfyError("资源复核未提供有效的文件身份")


def _lora_preview_image_type(body: bytes) -> str:
    """Identify generic binary previews without changing their original bytes."""
    try:
        with Image.open(BytesIO(body), formats=list(_IMAGE_TYPES)) as image:
            content_type = _IMAGE_TYPES[image.format]
            image.verify()
        return content_type
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        raise ComfyError("LoRA 预览格式不支持") from error


def _open_legacy_image(record: dict[str, Any], stats: dict[str, Any], url: str,
                       max_bytes: int | None, size_error: str) -> tuple[BinaryIO, int, str] | None:
    path = image_location.legacy_output_path(record, stats, url)
    if path is None:
        return None
    stream = path.open("rb")
    try:
        size = os.fstat(stream.fileno()).st_size
        if max_bytes is not None and size > max_bytes:
            raise ComfyImageReadError(size_error, retryable=False)
        # Identify the actual image, but preserve every byte of the original.
        with Image.open(stream, formats=list(_IMAGE_TYPES)) as source:
            mime = _IMAGE_TYPES[source.format]
        stream.seek(0)
        return stream, size, mime
    except BaseException:
        stream.close()
        raise


def validate_comfy_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ComfyError("ComfyUI 地址必须是本机 HTTP 地址")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ComfyError("ComfyUI 地址格式无效")
    return value.rstrip("/")


def _choices(nodes: dict[str, Any], node_name: str, input_name: str) -> list[str]:
    node = nodes.get(node_name)
    inputs = node.get("input") if isinstance(node, dict) else None
    required = inputs.get("required") if isinstance(inputs, dict) else None
    value = required.get(input_name) if isinstance(required, dict) else None
    if isinstance(value, list) and value and isinstance(value[0], list):
        return [str(item) for item in value[0]]
    if (isinstance(value, list) and len(value) > 1 and isinstance(value[1], dict)
            and isinstance(value[1].get("options"), list)):
        return [str(item) for item in value[1]["options"]]
    return []


class ComfyClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8188", poll_interval: float = 0.75,
                 *, local_only_reason: str | None = None):
        self.base_url = validate_comfy_url(base_url)
        self.local_only_reason = local_only_reason
        self.environment_id: str | None = None
        self.environment: GenerationEnvironment | None = None
        self.poll_interval = poll_interval
        self.session: aiohttp.ClientSession | None = None
        self._object_info_cache: tuple[float, dict[str, Any] | None] = (0.0, None)
        self._object_info_generation = 0
        self._object_info_pending: dict[int, asyncio.Task[dict[str, Any]]] = {}
        self._classification_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._classification_generations = {kind: 0 for kind in ("models", "loras")}
        self._classification_locks = {kind: asyncio.Lock() for kind in ("models", "loras")}
        self._classification_pending: dict[tuple[str, bool], asyncio.Task[dict[str, Any]]] = {}
        self._node_info_supported = True
        self._inspection_cache: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}
        self._inspection_lock = asyncio.Lock()
        self._selection_supported = False

    def bind_environment(self, *, root: str | None = None, pid: int | None = None, started: int | None = None) -> None:
        if self.environment is not None:
            raise ComfyError("当前工作台已指定生成环境。")
        try:
            self.environment = GenerationEnvironment(self.base_url, root=root, pid=pid, started=started)
        except (EnvironmentUnavailable, image_location.ImageLocationError, ValueError) as error:
            self.local_only_reason = f"生成环境身份不可用，已保留本机工作台。{error}"

    async def verify_environment(self, expected: str | None = None) -> str:
        if self.environment is None:
            self.bind_environment()
        await self.status()
        if not self.environment_id or expected is not None and self.environment_id != expected:
            raise ComfyError("无法确认原生成环境，已拒绝跨环境操作。")
        return self.environment_id

    async def environment_health(self) -> dict[str, Any]:
        # Health checks must not initiate a backend connection or leave a
        # previously successful process claim visible after disconnection.
        if self.environment_id and self.environment:
            try:
                await asyncio.to_thread(self.environment.check_request, probe=False)
            except EnvironmentUnavailable:
                self.environment_id = None
            else:
                listener = self.environment.listener
                if listener:
                    return {"environment_root": str(self.environment.roots[0]),
                            "environment_pid": listener.pid, "environment_started": listener.started}
        return {}

    async def _get_session(self, *, probe: bool = False) -> aiohttp.ClientSession:
        if self.local_only_reason:
            raise ComfyError(self.local_only_reason)
        if self.environment is not None and not probe and self.environment_id is None:
            await self.verify_environment()
        if self.session is None or self.session.closed:
            timeout = aiohttp.ClientTimeout(total=20, sock_read=20)
            owner = self

            class BoundRequest(aiohttp.ClientRequest):
                # Check after connecting, before sending data. This also covers a
                # keep-alive retry, uploads, direct image reads and WebSockets.
                async def send(self, conn: Any) -> aiohttp.ClientResponse:
                    binding = owner.environment
                    if binding is not None:
                        peer = conn.transport.get_extra_info("peername") if conn.transport else None
                        if not peer or peer[0] not in {"127.0.0.1", "::1"} or peer[1] != binding.port:
                            raise ComfyError("不允许重定向到其他生成环境。")
                        try:
                            await asyncio.to_thread(binding.check_request,
                                                    probe=self.method == "GET" and self.url.path == "/system_stats")
                        except EnvironmentUnavailable as error:
                            owner.environment_id = None
                            raise ComfyError(str(error)) from error
                    return await super().send(conn)

            # aiohttp's WebSocket handshake has no allow_redirects parameter.
            trace = aiohttp.TraceConfig()

            async def check_redirect(session, context, params):
                if params.url.path.endswith("/ws/fetch-progress"):
                    params.response.close()
                    raise aiohttp.ClientError("LoRA Manager 进度接口已重定向")

            trace.on_request_redirect.append(check_redirect)
            self.session = aiohttp.ClientSession(timeout=timeout, request_class=BoundRequest, trace_configs=[trace])
        return self.session

    async def close(self) -> None:
        pending = list(self._object_info_pending.values()) + list(self._classification_pending.values())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self.session is not None and not self.session.closed:
            await self.session.close()

    async def _json(self, method: str, path: str, *, expected_type: type = dict,
                    require_status: int | None = None, **kwargs: Any) -> Any:
        session = await self._get_session(probe=method == "GET" and path == "/system_stats")
        try:
            kwargs.setdefault("allow_redirects", False)
            async with session.request(method, f"{self.base_url}{path}", **kwargs) as response:
                raw = await response.text()
                try:
                    data = json.loads(raw)
                except ValueError:
                    # 非 JSON 响应(如原版 ComfyUI 对未知路由返回纯文本 404)必须归一化为
                    # ComfyError,否则 JSONDecodeError 会绕过所有 except ComfyError 的降级逻辑。
                    data = None
                if response.status >= 400 or require_status is not None and response.status != require_status:
                    message = data.get("error") if isinstance(data, dict) else raw[:200]
                    raise ComfyHTTPError(f"ComfyUI 返回 {response.status}: {message}", response.status)
                if not isinstance(data, expected_type):
                    raise ComfyError("ComfyUI 返回了无效数据")
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise ComfyTransportError(f"无法连接 ComfyUI: {error}") from error

    async def status(self) -> dict[str, Any]:
        try:
            stats = await self._json("GET", "/system_stats")
            if self.environment is not None:
                self.environment_id = await asyncio.to_thread(self.environment.confirm, stats)
            return stats
        except EnvironmentUnavailable as error:
            self.environment_id = None
            raise ComfyError(str(error)) from error
        except ComfyError:
            self.environment_id = None
            raise

    @property
    def generation_capable(self) -> bool:
        nodes = self._object_info_cache[1]
        if not nodes or not {"KSamplerAdvanced", "VAEDecodeTiled", "EmptyLatentImage"} <= nodes.keys():
            return False
        return all(_choices(nodes, name, field) for name, field in (
            ("UNETLoader", "unet_name"), ("CLIPLoader", "clip_name"), ("VAELoader", "vae_name"),
            ("KSampler", "sampler_name"), ("KSampler", "scheduler"),
        ))

    async def check_generation(self) -> None:
        # Inspect the same cached loader inventory as the resources route. A
        # reachable process may have no models. Individual requests still need
        # the complete, profile-specific validation before admission.
        if self._object_info_cache[1] is None:
            await self.object_info()

    async def object_info(self) -> dict[str, Any]:
        # /object_info 返回可达数 MB;批次启动会连续用到两次(LoRA 清单 + 模型校验),
        # 5 秒内复用同一份结果,避免重复拉取放大启动延迟。
        loop = asyncio.get_running_loop()
        timestamp, cached = self._object_info_cache
        if cached is not None and loop.time() - timestamp < 5.0:
            return cached
        generation = self._object_info_generation
        task = self._object_info_pending.get(generation)
        if task is None:
            async def fetch() -> dict[str, Any]:
                try:
                    data = await self._json("GET", "/object_info")
                    if generation == self._object_info_generation:
                        self._object_info_cache = (loop.time(), data)
                    return data
                finally:
                    self._object_info_pending.pop(generation, None)

            task = asyncio.create_task(fetch())
            self._object_info_pending[generation] = task
            # A cancelled HTTP waiter must neither cancel the shared request
            # nor leave an unobserved exception if every waiter disconnects.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(task)

    async def _resource_object_info(self, node_name: str) -> dict[str, Any]:
        """Read only the loader needed by classification, without downloading all nodes."""
        if self._node_info_supported:
            try:
                return await self._json("GET", f"/object_info/{node_name}")
            except ComfyHTTPError as error:
                if error.status not in {404, 405}:
                    raise
                self._node_info_supported = False
        return await self.object_info()

    async def _manager_roots(self, kind: str) -> list[str]:
        path = "/api/lm/checkpoints/unet_roots" if kind == "models" else "/api/lm/loras/roots"
        data = await self._json("GET", path)
        roots = data.get("roots")
        if data.get("success") is not True or not isinstance(roots, list):
            raise ComfyError("LoRA Manager 返回了无效的模型根目录")
        return roots

    async def selected_metadata(self, kind: str, files: list[dict]) -> tuple[list[dict], list[str]]:
        """Refresh only classifications which cannot be derived from the local file.

        A plugin edit can change a role without touching the weight. Never
        reuse the old classification as authority, or read a side-effecting
        metadata endpoint. The extension caches the digest by file identity.
        """
        status = "classification_status" if kind == "loras" else "status"
        unknown = [row for row in files if row.get("kind") == kind and row.get(status) == "unknown"
                   and row.get("fingerprint") and not row.get("conflict")]
        if not unknown:
            return [], []
        try:
            roots = await self._manager_roots(kind)
        except ComfyError:
            return [], []
        items = []
        checked = set()
        for row in unknown:
            try:
                digest = row.get("sha256") or await self.resource_file_sha256(kind, row["name"], row["fingerprint"])
                if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
                    raise ComfyError("无法核实资源检查扩展返回的内容摘要")
                digest = digest.lower()
                row["sha256"] = digest
                if digest not in checked:
                    checked.add(digest)
                    items.extend(await self._manager_inventory("loras" if kind == "loras" else "checkpoints",
                                                               sha256=digest, exact=True))
            except ComfyError:
                # Manual decisions remain scoped to the inspected file. A
                # manager-only role has no authority without a fresh match.
                continue
        return items, roots

    async def _manager_inventory(self, prefix: str, *, sha256: str = "", exact: bool = False) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        expected_pages: int | None = None
        expected_total: int | None = None
        seen_pages: set[str] = set()
        page = 1
        while True:
            payload = await self._json(
                "GET", f"/api/lm/{prefix}/list?{urlencode({'page': page, 'page_size': 100, **({'hash': sha256} if sha256 else {})})}"
            )
            values = payload.get("items")
            total_pages = payload.get("total_pages")
            if (
                not isinstance(values, list)
                or not all(isinstance(value, dict) for value in values)
                or isinstance(total_pages, bool)
                or not isinstance(total_pages, int)
                or total_pages < 0
                or total_pages == 0 and values
                or total_pages > 1 and not values
                or len(values) > 100
            ):
                raise ComfyError("LoRA Manager 返回了无效的分页清单")
            if exact and (not sha256 or any(str(item.get("sha256")).lower() != sha256 for item in values)):
                raise ComfyError("LoRA Manager 未按所选文件的内容摘要返回清单")
            if "page" in payload and (type(payload["page"]) is not int or payload["page"] != page):
                raise ComfyError("LoRA Manager 返回的页码不一致")
            if "page_size" in payload and (type(payload["page_size"]) is not int or payload["page_size"] != 100):
                raise ComfyError("LoRA Manager 返回的分页大小不一致")
            if expected_pages is not None and total_pages != expected_pages:
                raise ComfyError("LoRA Manager 清单在分页期间发生变化，请刷新重试")
            expected_pages = total_pages
            page_identity = json.dumps(values, sort_keys=True)
            if values and page_identity in seen_pages:
                raise ComfyError("LoRA Manager 返回了重复分页，无法确认完整清单")
            seen_pages.add(page_identity)
            if "total" in payload:
                total = payload["total"]
                if type(total) is not int or total < 0:
                    raise ComfyError("LoRA Manager 返回了无效的模型总数")
                if expected_total is not None and total != expected_total:
                    raise ComfyError("LoRA Manager 清单在分页期间发生变化，请刷新重试")
                expected_total = total
            items.extend(values)
            if page >= max(1, total_pages):
                if expected_total is not None and len(items) != expected_total:
                    raise ComfyError("LoRA Manager 返回的清单不完整，请在插件中检查并刷新")
                return items
            page += 1

    @staticmethod
    def _manager_prefix(kind: str) -> str:
        if kind not in {"models", "loras"}:
            raise ValueError("资源类型必须是 models 或 loras")
        return "checkpoints" if kind == "models" else "loras"

    async def scan_resources(self, kind: str) -> None:
        """Only the explicit workbench action can request a local index rebuild."""
        prefix = self._manager_prefix(kind)
        try:
            receipt = await self._json("GET", f"/api/lm/{prefix}/scan?full_rebuild=true",
                                       require_status=200, timeout=RESOURCE_INSPECTION_TIMEOUT)
        except ComfyHTTPError as error:
            if error.status in {404, 405}:
                raise ResourceScanError("scan_unavailable", "未安装 LoRA Manager 或插件不支持本地扫描") from error
            raise ResourceScanError("scan_failed", f"插件扫描失败（HTTP {error.status}）") from error
        except ComfyTransportError as error:
            if isinstance(error.__cause__, TimeoutError):
                raise ResourceScanError("scan_timeout", "等待插件扫描超时，插件可能仍在运行") from error
            raise
        if receipt.get("status") == "cancelled":
            raise ResourceScanError("scan_cancelled", "插件已取消扫描")
        if receipt.get("status") != "success" or receipt.get("error") or receipt.get("success") is False:
            raise ResourceScanError("scan_failed", "插件未确认扫描完成")
        await self._drain_classification_refresh(kind)

    async def _drain_classification_refresh(self, kind: str) -> None:
        # A refresh that started before the scan may still be reading old
        # pages. Drain it so that our readback cannot join that same task.
        pending = self._classification_pending.get((kind, True))
        if pending:
            await asyncio.gather(asyncio.shield(pending), return_exceptions=True)

    async def fetch_manager_metadata(self, kind: str, on_progress: Callable[[dict], None]) -> dict:
        prefix = self._manager_prefix(kind)
        session = await self._get_session()
        try:
            async with manager_metadata.progress(session, self.base_url, on_progress):
                # A cancel during the socket handshake must suppress the POST.
                on_progress({"status": "submitting"})
                result = await self._json(
                    "POST", f"/api/lm/{prefix}/fetch-all-civitai", json={}, require_status=200,
                    # The plugin sends no HTTP body until it finishes the whole library.
                    timeout=aiohttp.ClientTimeout(total=3600, sock_connect=5),
                )
            receipt = manager_metadata.receipt(result)
        except ResourceScanError:
            raise
        except ComfyHTTPError as error:
            if error.status in {404, 405}:
                raise ResourceScanError("fetch_unavailable", "未安装 LoRA Manager 或插件不支持获取资料") from error
            if error.status == 429:
                raise ResourceScanError("fetch_rate_limited", "资料来源限流，已停止获取") from error
            raise ResourceScanError("fetch_failed", f"插件获取资料失败（HTTP {error.status}）") from error
        except ComfyTransportError as error:
            if isinstance(error.__cause__, TimeoutError):
                raise ResourceScanError("fetch_timeout", "等待获取资料超时，插件可能仍在运行") from error
            raise ResourceScanError("fetch_failed", "与插件连接中断，无法确认获取结果") from error
        except (ComfyError, ValueError) as error:
            raise ResourceScanError("fetch_failed", "未收到插件的有效获取结果") from error
        await self._drain_classification_refresh(kind)
        return receipt

    async def cancel_manager_metadata(self, kind: str) -> None:
        prefix = self._manager_prefix(kind)
        try:
            result = await self._json("POST", f"/api/lm/{prefix}/cancel-task", require_status=200)
        except ComfyError as error:
            raise ResourceScanError("fetch_cancel_failed", "无法请求插件取消获取，插件可能仍在运行") from error
        if result.get("status") != "success" or result.get("error") or result.get("success") is False:
            raise ResourceScanError("fetch_cancel_failed", "插件未接受取消请求")

    async def resource_classifications(self, kind: str, *, refresh: bool = False) -> dict[str, Any]:
        if kind not in {"models", "loras"}:
            raise ValueError("资源类型必须是 models 或 loras")
        # Concurrent refreshes share one new read. A refresh queued behind an
        # older ordinary read still gets its own turn under the source lock.
        key = (kind, refresh)
        task = self._classification_pending.get((kind, True)) or self._classification_pending.get(key)
        if task is None:
            async def fetch() -> dict[str, Any]:
                try:
                    return await self._load_resource_classifications(kind, refresh=refresh)
                finally:
                    self._classification_pending.pop(key, None)

            task = asyncio.create_task(fetch())
            self._classification_pending[key] = task
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(task)

    async def _load_resource_classifications(self, kind: str, *, refresh: bool) -> dict[str, Any]:
        async with self._classification_locks[kind]:
            loop = asyncio.get_running_loop()
            if refresh:
                self._object_info_generation += 1
                self._object_info_cache = (0.0, None)
                self._classification_cache.pop(kind, None)
            cached = self._classification_cache.get(kind)
            if cached is not None and loop.time() - cached[0] < 5.0:
                return cached[1]

            node_name, input_name = ("UNETLoader", "unet_name") if kind == "models" else ("LoraLoader", "lora_name")
            object_info = await self._resource_object_info(node_name)
            node = object_info.get(node_name)
            inputs = node.get("input") if isinstance(node, dict) else None
            required = inputs.get("required") if isinstance(inputs, dict) else None
            choices = required.get(input_name) if isinstance(required, dict) else None
            names = None
            if isinstance(choices, list) and choices and isinstance(choices[0], list):
                names = choices[0]
            elif isinstance(choices, list) and len(choices) > 1 and isinstance(choices[1], dict):
                names = choices[1].get("options")
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                raise ComfyError(f"ComfyUI 未返回有效的 {node_name} 资源列表")

            prefix = "checkpoints" if kind == "models" else "loras"
            inspection = await self.resource_inspection(refresh=refresh) if kind == "loras" else {}
            local_files = inspection.get("lora_files") if inspection.get("lora_detection_version") == 1 else None
            manager_error = ""
            try:
                roots = await self._manager_roots(kind)
                manager_items = await self._manager_inventory(prefix)
                if isinstance(local_files, list):
                    items, roots = merge_inspected_loras(names, local_files, manager_items, roots)
                else:
                    items = classify_resources(names, manager_items, roots)
            except (ComfyError, ValueError, WorkflowError) as error:
                if not isinstance(local_files, list):
                    message = f"LoRA Manager 分类读取失败: {error}；请确认资源检查扩展或插件可用"
                    if kind == "loras":
                        raise LoraClassificationUnavailable(message, names) from error
                    raise ComfyError(message) from error
                manager_error = str(error)
                roots, manager_items = [], []
                items, roots = merge_inspected_loras(names, local_files, manager_items, roots)
            result = {
                "items": items,
                "count": len(items),
                "source": "local" if isinstance(local_files, list) else "lora-manager",
                "manager_url": "" if manager_error else f"{self.base_url}/{prefix}",
                "roots": roots,
                "manager_items": manager_items,
            }
            if isinstance(local_files, list):
                result["local_files"] = local_files
                result["manager_available"] = not manager_error
                if manager_error:
                    result["manager_error"] = manager_error
            self._classification_cache[kind] = (loop.time(), result)
            self._classification_generations[kind] += 1
            return result

    def classification_generation(self, kind: str) -> int:
        """Version of the last successful classification refresh for a kind."""
        return self._classification_generations[kind]

    async def lora_inventory(self, *, refresh: bool = False) -> dict[str, Any]:
        return await self.resource_classifications("loras", refresh=refresh)

    async def lora_digest(self, name: str, fingerprint: str) -> str:
        return await self.resource_file_sha256("loras", name, fingerprint)

    async def resource_file_sha256(self, kind: str, name: str, fingerprint: str) -> str:
        route = "/anima/resources/lora-sha256" if kind == "loras" else "/anima/resources/sha256"
        payload = {"name": name, "fingerprint": fingerprint}
        if kind != "loras":
            payload["kind"] = kind
        result = await self._json("POST", route, json=payload, timeout=RESOURCE_INSPECTION_TIMEOUT)
        digest = result.get("sha256")
        if (result.get("fingerprint") != fingerprint or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
            raise ComfyError("无法核实当前文件摘要，请刷新资源")
        return digest.lower()

    def _cached_lora_sha(self, file_path: str) -> str:
        from .resource_classification import _absolute_path, _path_key

        identity = _path_key(_absolute_path(file_path))
        cached = self._classification_cache.get("loras")
        matches = [item for item in cached[1]["manager_items"]
                   if _path_key(_absolute_path(item["file_path"])) == identity] if cached else []
        return str(matches[0].get("sha256") or "") if len(matches) == 1 else ""

    async def _manager_item_by_path(self, file_path: str, *, sha256: str = "") -> dict[str, Any]:
        from .resource_classification import _absolute_path, _path_key

        identity = _path_key(_absolute_path(file_path))
        items = await self._manager_inventory("loras", sha256=sha256)
        matches = [item for item in items if _path_key(_absolute_path(item.get("file_path"))) == identity]
        if not matches and sha256:
            # A replaced file can have a new hash at the same indexed path.
            # Fall back only to the plugin list; loader metadata is irrelevant.
            items = await self._manager_inventory("loras")
            matches = [item for item in items if _path_key(_absolute_path(item.get("file_path"))) == identity]
        if len(matches) != 1:
            raise ComfyError("LoRA 文件不存在或路径不唯一，请刷新后重试")
        return matches[0]

    async def lora_metadata(self, file_path: str, *, sha256: str = "") -> dict[str, Any]:
        """Validate an indexed path and read its current editable metadata."""
        async with self._classification_locks["loras"]:
            result = await self._manager_item_by_path(file_path, sha256=sha256 or self._cached_lora_sha(file_path))
            self._patch_lora_metadata(file_path, result)
            return result

    def _patch_lora_metadata(self, file_path: str, metadata: dict[str, Any]) -> None:
        from .resource_classification import _absolute_path, _path_key

        cached = self._classification_cache.get("loras")
        if cached is None:
            return
        updates = {"favorite": metadata.get("favorite") is True, "tags": metadata.get("tags", []),
                   "notes": str(metadata.get("notes") or ""), "sha256": str(metadata.get("sha256") or "").casefold()}
        identity = _path_key(_absolute_path(file_path))
        for collection in ("manager_items", "items"):
            for item in cached[1].get(collection, []):
                if item.get("file_path") and _path_key(_absolute_path(item["file_path"])) == identity:
                    item.update({k: copy.deepcopy(v) for k, v in updates.items()
                                 if k != "sha256" or not item.get("locally_inspected")})
        # Do not extend the strict inventory TTL just because one item changed.
        self._classification_generations["loras"] += 1

    async def update_lora_metadata(self, file_path: str, updates: dict[str, Any]) -> dict[str, Any]:
        """Write only library metadata for an exact, currently indexed file."""
        if not updates or set(updates) - {"favorite", "tags", "notes"}:
            raise ComfyError("不支持此 LoRA 元数据修改")
        # Sharing the source lock prevents an older full refresh from publishing
        # a pre-save favorite after this transaction has been verified.
        async with self._classification_locks["loras"]:
            item = await self._manager_item_by_path(file_path, sha256=self._cached_lora_sha(file_path))
            response = await self._json("POST", "/api/lm/loras/save-metadata",
                                        json={"file_path": item["file_path"], **updates})
            if response.get("success") is not True:
                self._classification_cache.pop("loras", None)
                raise ComfyError("LoRA Manager 未确认元数据已保存")
            try:
                result = await self._manager_item_by_path(item["file_path"], sha256=str(item.get("sha256") or ""))
                if any(result.get(key) != value for key, value in updates.items()):
                    raise ComfyError("LoRA 元数据写入后回读不一致")
            except (ComfyError, ValueError) as error:
                self._classification_cache.pop("loras", None)
                raise ComfyMetadataPendingError(f"插件已确认保存，回读待确认：{error}") from error
            self._patch_lora_metadata(item["file_path"], result)
            return result

    async def lora_preview(self, filename: str) -> tuple[bytes, str, str]:
        normalized = normalize_lora_path(filename)
        inventory = await self.lora_inventory()
        item = next(
            (
                value
                for value in inventory.get("items") or []
                if normalize_lora_path(value.get("filename")).casefold() == normalized.casefold()
            ),
            None,
        )
        if not item or not item.get("preview"):
            raise KeyError(filename)
        return await self.lora_preview_asset(str(item["preview"]))

    async def lora_preview_asset(self, preview: str) -> tuple[bytes, str, str]:
        """Proxy only bounded raster/video assets from the configured local plugin."""
        parsed = urlparse(preview)
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
            raise ComfyError("LoRA 预览地址无效")
        session = await self._get_session()
        try:
            async with session.get(f"{self.base_url}{preview}", allow_redirects=False) as response:
                if response.status == 404:
                    raise KeyError(preview)
                if response.status >= 300:
                    raise ComfyError(f"ComfyUI 返回 {response.status}: 无法读取 LoRA 预览")
                content_type = response.headers.get("Content-Type", "application/octet-stream")
                media_type = content_type.split(";", 1)[0].strip().lower()
                generic_type = media_type in {"", "application/octet-stream"}
                if not generic_type and media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif", "image/avif", "video/mp4", "video/webm"}:
                    raise ComfyError("LoRA 预览格式不支持")
                limit = 32 * 1024 * 1024
                if response.content_length is not None and response.content_length > limit:
                    raise ComfyError("LoRA 预览超过 32 MiB 限制")
                chunks, size = [], 0
                async for chunk in response.content.iter_chunked(64 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise ComfyError("LoRA 预览超过 32 MiB 限制")
                    chunks.append(chunk)
                body = b"".join(chunks)
                if generic_type:
                    content_type = await asyncio.to_thread(_lora_preview_image_type, body)
                cache_control = response.headers.get("Cache-Control", "private, max-age=300")
                return body, content_type, cache_control
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise ComfyError(f"无法连接 ComfyUI: {error}") from error

    async def lora_filenames(self) -> list[str]:
        inventory = await self.lora_inventory()
        return [str(item["filename"]) for item in inventory.get("items") or []]

    async def workflow_schemas(self, classes: set[str]) -> dict[str, dict[str, Any]]:
        """Read only this graph's schemas from the same cached /object_info snapshot.

        Do not publish the complete input registry (including local image lists)
        through /api/resources or persist it with a batch.
        """
        return self._schemas(await self.object_info(), classes)

    @staticmethod
    def _schemas(info: dict, classes: set[str]) -> dict[str, dict[str, Any]]:
        schemas = {}
        for name in sorted(classes & info.keys()):
            node = info[name]
            inputs = node.get("input") if isinstance(node, dict) else None
            if (not isinstance(inputs, dict)
                    or any(not isinstance(inputs.get(group, {}), dict) for group in ("required", "optional"))):
                raise ComfyError(f"无法读取节点 {name} 的输入定义，请检查插件版本")
            schemas[name] = inputs
        return schemas

    async def resource_inventory(self) -> dict[str, Any]:
        return self._inventory(await self.object_info())

    @staticmethod
    def _inventory(object_info: dict[str, Any]) -> dict[str, Any]:
        def choices(node_name: str, input_name: str) -> list[str]:
            return _choices(object_info, node_name, input_name)

        models = choices("UNETLoader", "unet_name")
        clips = choices("CLIPLoader", "clip_name")
        clip_types = choices("CLIPLoader", "type")
        vaes = choices("VAELoader", "vae_name")
        upscale_models = choices("UpscaleModelLoader", "model_name") or choices("easy hiresFix", "model_name")
        samplers = choices("KSampler", "sampler_name")
        schedulers = choices("KSampler", "scheduler")
        # Empty loader inventories are valid on a fresh installation. Keep
        # configuration usable; task-aware resolution reports missing assets.
        node_names = set(object_info)
        seedvr_nodes = sorted(
            name for name in node_names if "seedvr" in name.casefold()
        )
        nvidia_nodes = sorted(
            name
            for name in node_names
            if name == "RTXVideoSuperResolution"
            or any(token in name.casefold() for token in ("dlss", "vsr", "nvidia"))
        )
        face_node = "ForbiddenVisionFaceProcessorIntegrated"
        seedvr2_models = [
            name
            for name in models
            if "seedvr2" in name.casefold() or "seedvr" in name.casefold()
        ]
        seedvr2_vaes = [
            name
            for name in vaes
            if "seedvr" in name.casefold() or "ema_vae" in name.casefold()
        ]
        result = {
            "models": models,
            "clips": clips,
            "clip_types": clip_types,
            "vaes": vaes,
            "seedvr2_models": seedvr2_models,
            "seedvr2_vaes": seedvr2_vaes,
            "upscale_models": upscale_models,
            "samplers": samplers,
            "schedulers": schedulers,
            "nodes": {
                "UNETLoader": "UNETLoader" in node_names,
                "CLIPLoader": "CLIPLoader" in node_names,
                "VAELoader": "VAELoader" in node_names,
                "SeedVR2": bool(seedvr_nodes),
                "NvidiaUpscale": "RTXVideoSuperResolution" in node_names,
                "RTXVideoSuperResolution": "RTXVideoSuperResolution" in node_names,
                "DLSS5NeuralRender": "DLSS5NeuralRender" in node_names,
                "UpscaleModelLoader": "UpscaleModelLoader" in node_names,
                "ImageUpscaleWithModel": "ImageUpscaleWithModel" in node_names,
                "ForbiddenVisionFaceProcessorIntegrated": face_node in node_names,
            },
            "plugins": {
                "seedvr2": bool(seedvr_nodes),
                "nvidia_upscale": "RTXVideoSuperResolution" in node_names,
                "dlss": "DLSS5NeuralRender" in node_names,
                "pixel_hires": {"UpscaleModelLoader", "ImageUpscaleWithModel"}.issubset(node_names),
                "forbidden_vision_face": face_node in node_names,
            },
            "node_inputs": {
                name: (object_info[name].get("input") or {}).get("required", {})
                for name in ("UNETLoader", "CLIPLoader", "VAELoader", "KSampler", "KSamplerAdvanced",
                             "SpectrumMOSSImageAdaptive", "SkipLayerGuidanceDiTSimple", "EmptyFlux2LatentImage",
                             "VAEDecodeTiled", "VAEEncodeTiled", "VAEDecode", "VAEEncode", "LoadImage",
                             "SesquiLatentUpscale", "LatentUpscaleBy", "DLSS5NeuralRender", "KreaSeedVarianceEnhancer",
                             "ForbiddenVisionFaceProcessorIntegrated", "RTXVideoSuperResolution", "SeedVR2PostProcessing",
                             "UpscaleModelLoader", "ImageUpscaleWithModel", "ImageScale", "ImageScaleBy",
                             "PrimitiveInt", "ComfyMathExpression")
                if name in object_info
            },
            "node_types": sorted(node_names),
        }
        spectrum = object_info.get("SpectrumMOSSImageAdaptive")
        if spectrum:
            required = result["node_inputs"]["SpectrumMOSSImageAdaptive"]
            declared_order = (spectrum.get("input_order") or {}).get("required") or []
            result["node_inputs"]["SpectrumMOSSImageAdaptive"] = {
                key: required[key] for key in dict.fromkeys([*declared_order, *required]) if key in required
            }
        # Preserve the compact inventory shape used by stock/legacy test
        # clients which do not expose CLIP/VAE or optional plugin nodes.  A
        # modern ComfyUI advertises those nodes, so the extended v2 contract
        # is returned automatically there.
        if "CLIPLoader" not in node_names and "VAELoader" not in node_names and not seedvr_nodes and not nvidia_nodes and face_node not in node_names:
            return {
                "models": models,
                "upscale_models": upscale_models,
                "samplers": samplers,
                "schedulers": schedulers,
            }
        return result

    async def resource_inspection(self, *, refresh: bool = False,
                                  modules: list[str] | None = None) -> dict[str, Any]:
        """Read header-derived compatibility; request native probes explicitly.

        Absence of the optional extension must not make the inventory endpoint
        unavailable. Unknown remains unknown, never a fabricated success.
        """
        selected = tuple(sorted(set(modules or [])))
        if set(selected) - {"nvidia", "dlss"}:
            raise ComfyError("未知模块能力检查")
        async with self._inspection_lock:
            now = asyncio.get_running_loop().time()
            cached = self._inspection_cache.get(selected)
            if not refresh and cached and now - cached[0] < 5:
                return cached[1]
            query = "?" + urlencode({"probe": ",".join(selected)}) if selected else ""
            try:
                result = await self._json("GET", "/anima/resources/inspect" + query, timeout=RESOURCE_INSPECTION_TIMEOUT)
                if result.get("version") != 1 or not isinstance(result.get("items"), list) or not isinstance(result.get("capabilities"), dict):
                    raise ComfyError("模型检查扩展返回了无效数据")
                if urlparse(self.base_url).hostname in {"localhost", "127.0.0.1", "::1"}:
                    from .moss_resources import pending_local_headers, recheck_local_headers
                    pending = pending_local_headers(result["items"])
                    if pending:
                        try:
                            folders = await self._json("GET", "/experiment/models", expected_type=list, allow_redirects=False)
                        except ComfyError:
                            folders = []
                        await asyncio.to_thread(recheck_local_headers, pending, folders)
            except ComfyError as error:
                result = {"version": 1, "supported": False, "items": [], "capabilities": {}, "error": str(error)}
            self._selection_supported = (result.get("supported") is True and type(result.get("version")) is int
                                         and type(result.get("selection_version")) is int
                                         and result["selection_version"] == 1)
            self._inspection_cache[selected] = (now, result)
            return result

    async def selected_inspection(self, selection: dict[str, list[str]], *,
                                  modules: list[str] | None = None) -> dict[str, Any] | None:
        """Read only the selected loader paths. Never put a subset into the display cache."""
        if not getattr(self, "_selection_supported", False):
            return None
        selected = sorted(set(modules or ()))
        if set(selected) - {"nvidia", "dlss"}:
            raise ComfyError("未知模块能力检查")
        query = "?" + urlencode({"probe": ",".join(selected)}) if selected else ""
        result = await self._json("POST", "/anima/resources/inspect-selected" + query,
                                  json={"version": 1, "selection": selection},
                                  require_status=200, timeout=RESOURCE_INSPECTION_TIMEOUT)
        if (result.get("supported") is not True or not isinstance(result.get("capabilities"), dict)
                or any(type(result.get(k)) is not int or result[k] != 1
                       for k in ("version", "selection_version", "lora_detection_version"))):
            raise ComfyError("当前扩展无法复核已选资源，请刷新资源或更新扩展")
        wanted = {kind: {name.replace("\\", "/").casefold() for name in names} for kind, names in selection.items()}
        for field in ("items", "lora_files"):
            if not isinstance(result.get(field), list):
                raise ComfyError("资源复核未返回有效清单")
            for item in result[field]:
                if (not isinstance(item, dict) or not isinstance(item.get("kind"), str)
                        or (item["kind"] == "loras") != (field == "lora_files")
                        or not isinstance(item.get("name"), str)
                        or item["name"].replace("\\", "/").casefold() not in wanted.get(item["kind"], ())):
                    raise ComfyError("资源复核返回了本次选择以外的文件")
                _check_selected_item(item)
        return result

    async def _dispatch_nodes(self, names: list[str]) -> dict:
        # An older provider may only expose the full registry. Never authorize
        # a submission with the five-second display cache, even on that path.
        if not self._node_info_supported:
            return await self._json("GET", "/object_info")
        info = {}
        for start in range(0, len(names), 4):
            group = names[start:start + 4]
            reads = await asyncio.gather(
                *(self._json("GET", "/object_info/" + quote(name, safe="")) for name in group),
                return_exceptions=True)
            fallback = False
            for name, response in zip(group, reads):
                if isinstance(response, ComfyHTTPError) and response.status in {404, 405}:
                    fallback = True
                elif isinstance(response, BaseException):
                    raise response
                elif name in response:
                    info[name] = response[name]
            if fallback:
                return await self._json("GET", "/object_info")
        return info

    async def dispatch_inventory(self, classes: set[str], selection: dict[str, list[str]]) -> dict[str, Any]:
        """Re-read graph inputs without listing every unrelated plugin and its resources."""
        names = classes | {"UNETLoader", "CLIPLoader", "VAELoader", "CLIPTextEncode", "SaveImage", "KSampler"}
        if "loras" in selection:
            names.add("LoraLoader")
        if "upscale_models" in selection:
            # A face-only repair can load a model inside its own node.
            names.add("UpscaleModelLoader")
        info = await self._dispatch_nodes(sorted(names))
        if ("upscale_models" in selection and self._node_info_supported and "easy hiresFix" not in info
                and not _choices(info, "UpscaleModelLoader", "model_name")):
            info.update(await self._dispatch_nodes(["easy hiresFix"]))
        inventory = self._inventory(info)
        inventory["workflow_schemas"] = self._schemas(info, classes)
        if "loras" in selection:
            inventory["loras"] = _choices(info, "LoraLoader", "lora_name")
        for kind in ("models", "clips", "vaes", "upscale_models", "loras"):
            wanted = {s.replace("\\", "/").casefold() for s in selection.get(kind, ())}
            inventory[kind] = [s for s in inventory.get(kind, []) if s.replace("\\", "/").casefold() in wanted]
        return inventory

    async def model_load_capability(self) -> dict[str, Any]:
        """Negotiated separately. inspect v1 and installation alone are never evidence."""
        try:
            result = await self._json("GET", "/anima/model-load", allow_redirects=False)
        except ComfyHTTPError as error:
            if error.status not in {404, 405, 501}:
                raise
            return {"supported": False}
        if (type(result.get("version")) is not int or result["version"] != LOAD_VERSION
                or result.get("supported") is not True or result.get("loader") != LOADER
                or result.get("check") != CHECK or result.get("scope") != "attempt"):
            return {"supported": False}
        return result

    async def prepare_model_load(self, unet_name: str, fingerprint: str, *,
                                 original: ModelReceipt | None = None) -> ModelTarget:
        """Pin a selected object. Only a verified previous load can qualify a rename."""
        if original is not None and type(original) is not ModelReceipt:
            raise ComfyError("原主模型缺少可信的加载凭据")
        try:
            validate_selection(unet_name, fingerprint)
            if not (await self.model_load_capability())["supported"]:
                raise ComfyError("当前 ComfyUI 缺少主模型核验能力")
            request = {"version": LOAD_VERSION, "unet_name": unet_name, "fingerprint": fingerprint}
            result = await self._json("POST", "/anima/model-load/target", json=request,
                                      timeout=RESOURCE_INSPECTION_TIMEOUT, allow_redirects=False)
            if (type(result.get("version")) is not int or
                    any(result.get(k) != value for k, value in request.items())):
                raise ComfyError("主模型核验对象与本次选择不一致")
            target = ModelTarget(unet_name, fingerprint, result.get("sha256"))
        except ValueError as error:
            raise ComfyError(str(error)) from error
        if original is not None and target.sha256 != original.attempt.target.sha256:
            raise ComfyError("当前文件与原主模型的内容摘要不同")
        return target

    async def favorites(self) -> dict[str, Any]:
        return await self._json("GET", "/anima-tools/favorites")

    async def save_favorites(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._json("POST", "/anima-tools/favorites", json=payload)

    async def submit(self, payload: dict[str, Any]) -> str:
        data = await self._json("POST", "/prompt", json=payload)
        prompt_id = data.get("prompt_id")
        if not prompt_id:
            raise ComfyError("ComfyUI 未返回 prompt_id")
        return str(prompt_id)

    async def upload_image(self, body: bytes, filename: str) -> str:
        """Upload a server-owned image; callers never supply a filesystem path."""
        form = aiohttp.FormData()
        form.add_field("image", body, filename=filename, content_type="image/png")
        form.add_field("type", "input")
        form.add_field("subfolder", "AnimaStudio")
        form.add_field("overwrite", "true")
        data = await self._json("POST", "/upload/image", data=form)
        name = data.get("name")
        folder = data.get("subfolder", "")
        if not isinstance(name, str) or not name or any(char in name for char in ("/", "\\", ":")):
            raise ComfyError("ComfyUI 返回无效的输入图片名称")
        if not isinstance(folder, str) or folder not in {"", "AnimaStudio"}:
            raise ComfyError("ComfyUI 返回无效的输入图片目录")
        return f"{folder}/{name}" if folder else name

    async def cancel_prompt(self, prompt_id: str) -> None:
        """Cancel only our own Comfy job, including jobs waiting behind others."""
        try:
            await self._cancel_prompt(prompt_id)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise ComfyError(f"取消任务失败: {error}") from error

    async def _cancel_prompt(self, prompt_id: str) -> None:
        session = await self._get_session()
        async with session.post(f"{self.base_url}/api/jobs/{prompt_id}/cancel") as response:
            if response.status not in {404, 405}:
                if response.status >= 400:
                    raise ComfyError(f"取消任务失败: HTTP {response.status}")
                await response.read()
                return
        # Legacy /interrupt implementations ignore the request body and stop
        # whichever job is running, even when a prompt_id is supplied. Only
        # deleting this id from the pending queue is safe without the job API.
        async with session.post(
            f"{self.base_url}/queue", json={"delete": [prompt_id]}
        ) as response:
            await response.read()
            if response.status >= 400:
                raise ComfyError(f"取消任务失败: HTTP {response.status}")
        if await self.prompt_queued(prompt_id):
            raise ComfyError(
                "当前 ComfyUI 不支持安全的按任务取消；已移除等待项，"
                "远端正在执行的任务可能继续，请在 ComfyUI 中手动停止"
            )

    async def progress_stream(self, client_id: str) -> AsyncIterator[dict[str, Any]]:
        """连接 ComfyUI 的 websocket,产出进度事件与预览帧。

        文本消息 → {"kind": "event", "payload": {...}}(progress/executing 等);
        二进制类型 4 携带 prompt/node 元数据;旧服务的类型 1 仍兼容。
        帧使用同一个 preview 结构,新协议额外提供 prompt_id/node_id。
        连接失败或断开由调用方处理重连;本方法只负责单次连接的读取。
        """
        session = await self._get_session()
        async with session.ws_connect(
            f"{self.base_url}/ws?clientId={client_id}", heartbeat=30, max_msg_size=32 * 1024 * 1024
        ) as ws:
            await ws.send_json({"type": "feature_flags", "data": {"supports_preview_metadata": True}})
            async for message in ws:
                if message.type == aiohttp.WSMsgType.TEXT:
                    try:
                        payload = json.loads(message.data)
                    except ValueError:
                        continue
                    if isinstance(payload, dict):
                        yield {"kind": "event", "payload": payload}
                elif message.type == aiohttp.WSMsgType.BINARY:
                    raw = message.data
                    if len(raw) <= 8:
                        continue
                    event_type = int.from_bytes(raw[:4], "big")
                    if event_type == 1:
                        image_format = int.from_bytes(raw[4:8], "big")
                        if image_format not in (1, 2):
                            continue
                        yield {
                            "kind": "preview",
                            "format": "png" if image_format == 2 else "jpeg",
                            "bytes": raw[8:],
                        }
                    elif event_type == 4:
                        metadata_size = int.from_bytes(raw[4:8], "big")
                        if not 0 < metadata_size <= 65536 or 8 + metadata_size >= len(raw):
                            continue
                        try:
                            metadata = json.loads(raw[8:8 + metadata_size])
                        except (ValueError, UnicodeDecodeError):
                            continue
                        if not isinstance(metadata, dict):
                            continue
                        prompt_id, node_id = metadata.get("prompt_id"), metadata.get("node_id")
                        image_type = metadata.get("image_type")
                        if not isinstance(prompt_id, str) or not prompt_id or not isinstance(node_id, str) or not node_id:
                            continue
                        if image_type not in ("image/jpeg", "image/png"):
                            continue
                        yield {
                            "kind": "preview", "format": image_type.removeprefix("image/"),
                            "bytes": raw[8 + metadata_size:], "prompt_id": prompt_id,
                            "node_id": node_id,
                            "display_node_id": metadata.get("display_node_id"),
                            "parent_node_id": metadata.get("parent_node_id"),
                        }
                elif message.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                    break

    async def interrupt(self) -> None:
        """尽力中断 ComfyUI 当前正在执行的任务。"""
        session = await self._get_session()
        try:
            async with session.post(f"{self.base_url}/interrupt") as response:
                await response.read()
                if response.status >= 400:
                    raise ComfyError(f"ComfyUI 返回 {response.status}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise ComfyError(f"无法连接 ComfyUI: {error}") from error

    async def prompt_queued(self, prompt_id: str) -> bool:
        """检查任务是否仍在 ComfyUI 的运行/等待队列中。"""
        data = await self._json("GET", "/queue")
        return self._queue_contains(data, prompt_id)

    async def queue_idle(self) -> bool:
        """Confirm that both queues are valid and empty before lightweight cleanup."""
        data = await self._json("GET", "/queue")
        self._queue_contains(data, "")  # Validate every queue and entry.
        return not data["queue_running"] and not data["queue_pending"]

    async def cleanup_memory(self) -> None:
        """Confirm cache cleanup and GC without unloading models or resetting caches.

        Never fall back to /free: even free_memory=true alone can unload models
        and reset the executor. A timeout leaves the cleanup outcome unknown.
        """
        try:
            result = await self._json("POST", "/anima/memory/cleanup", json={})
        except ComfyHTTPError as error:
            if error.status == 409:
                raise ComfyCleanupSkipped("ComfyUI 队列忙碌，已跳过清缓存与垃圾回收") from error
            if error.status in {404, 405, 501}:
                raise ComfyCleanupSkipped(
                    "清理扩展尚未就绪，已跳过清缓存与垃圾回收；请更新工作台，并在任务结束后通过启动器重启 ComfyUI"
                ) from error
            raise
        if result.get("status") != "completed":
            raise ComfyError("ComfyUI 未确认清缓存与垃圾回收完成")

    @staticmethod
    def _queue_contains(data: dict[str, Any], prompt_id: str) -> bool:
        if not isinstance(data, dict):
            raise ComfyError("ComfyUI 返回了无效的队列数据")
        found = False
        for key in ("queue_running", "queue_pending"):
            entries = data.get(key)
            if not isinstance(entries, (list, tuple)):
                raise ComfyError(f"ComfyUI 返回了无效的队列字段: {key}")
            for entry in entries:
                if (not isinstance(entry, (list, tuple)) or len(entry) < 2
                        or type(entry[1]) not in (str, int) or str(entry[1]) == ""):
                    raise ComfyError(f"ComfyUI 返回了无效的队列条目: {key}")
                found = found or str(entry[1]) == prompt_id
        return found

    @staticmethod
    def _history_entry(data: dict[str, Any], prompt_id: str) -> dict[str, Any] | None:
        if not isinstance(data, dict):
            raise ComfyError("ComfyUI 返回了无效的历史数据")
        if prompt_id not in data:
            return None
        entry = data[prompt_id]
        if not isinstance(entry, dict):
            raise ComfyError("ComfyUI 返回了无效的历史条目")
        prompt = entry.get("prompt")
        if prompt is not None and (not isinstance(prompt, (list, tuple))
                                   or len(prompt) < 2 or str(prompt[1]) != prompt_id):
            raise ComfyError("ComfyUI 历史记录与原任务编号不符")
        # Older histories may omit status/outputs. Explicit incompatible
        # types must not become an empty queue, successful result or retry.
        status = entry.get("status", {})
        if not isinstance(status, dict):
            raise ComfyError("ComfyUI 返回了无效的历史状态")
        if (("completed" in status and type(status["completed"]) is not bool)
                or ("status_str" in status and not isinstance(status["status_str"], str))
                or not isinstance(status.get("messages", []), (list, tuple))):
            raise ComfyError("ComfyUI 返回了无效的历史状态字段")
        outputs = entry.get("outputs", {})
        if not isinstance(outputs, dict) or any(not isinstance(output, dict) for output in outputs.values()):
            raise ComfyError("ComfyUI 返回了无效的历史输出")
        return entry

    async def history_receipt(self, prompt_id: str) -> dict[str, Any] | None:
        """Check an accepted prompt exactly once without ever submitting or cancelling."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", prompt_id):
            raise ComfyError("历史任务编号无效")
        data = await self._json("GET", f"/history/{prompt_id}", timeout=aiohttp.ClientTimeout(total=5))
        return self._history_entry(data, prompt_id)

    async def wait_for_history(
        self,
        prompt_id: str,
        should_abort: Callable[[], bool] | None = None,
        missing_timeout: float = 30.0,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        missing_since: float | None = None
        next_queue_check = 0.0
        queued = True
        recovery_deadline: float | None = None
        retries = 0
        while True:
            if should_abort is not None and should_abort():
                raise ComfyAborted("收到停止请求")
            try:
                if recovery_deadline is not None and loop.time() >= recovery_deadline:
                    raise ComfyResultUnavailable(prompt_id)
                data = await self._history_read(f"/history/{prompt_id}", should_abort, recovery_deadline)
                entry = self._history_entry(data, prompt_id)
                now = loop.time()
                if not entry and now >= next_queue_check:
                    queue = await self._history_read("/queue", should_abort, recovery_deadline)
                    queued = self._queue_contains(queue, prompt_id)
                    next_queue_check = now + max(self.poll_interval, 5.0)
            except ComfyError as error:
                retryable = isinstance(error, ComfyTransportError) or (
                    isinstance(error, ComfyHTTPError) and error.status in {502, 503, 504}
                )
                if not retryable:
                    raise
                if recovery_deadline is None:
                    recovery_deadline = loop.time() + HISTORY_RECOVERY_TIMEOUT
                remaining = recovery_deadline - loop.time()
                if retries >= len(HISTORY_RETRY_DELAYS) or remaining <= 0:
                    raise ComfyResultUnavailable(prompt_id) from error
                # A failed lookup is not evidence that the prompt vanished.
                missing_since, next_queue_check = None, 0.0
                delay = min(HISTORY_RETRY_DELAYS[retries], remaining)
                retries += 1
                await self._history_delay(delay, should_abort)
                continue
            # Only a complete successful poll (including a required queue
            # lookup) ends an outage. Empty history alone cannot reset retries.
            recovery_deadline, retries = None, 0
            if entry:
                status = entry.get("status") or {}
                if status.get("status_str") == "error" or status.get("completed") is False:
                    messages = status.get("messages") or []
                    detail = "未知错误"
                    failed_node_id = failed_node_type = ""
                    for message in reversed(messages):
                        if isinstance(message, (list, tuple)) and len(message) > 1 and isinstance(message[1], dict):
                            data = message[1]
                            if message[0] == "execution_interrupted":
                                detail = "任务已中断"
                                break
                            if data.get("exception_message"):
                                failed_node_id = str(data.get("node_id") or "")
                                failed_node_type = str(data.get("node_type") or "")
                                node = str(data.get("node_type") or data.get("node_id") or "节点")
                                summary = str(data["exception_message"]).strip().splitlines()[0][:600]
                                detail = f"{node}: {summary}"
                                break
                        elif isinstance(message, str):
                            detail = message[:600]
                    raise ComfyExecutionError(f"ComfyUI 执行失败: {detail}", node_id=failed_node_id, node_type=failed_node_type)
                return entry
            # 任务既不在 history 也不在队列时(历史被清空、ComfyUI 重启丢任务),
            # 持续 missing_timeout 秒即放弃,避免批次永久卡死。
            now = loop.time()
            if queued:
                missing_since = None
            elif missing_since is None:
                missing_since = now
            elif now - missing_since >= missing_timeout:
                raise ComfyError("ComfyUI 的队列与历史中都找不到该任务,已放弃等待(历史可能被清空或 ComfyUI 已重启)")
            await self._history_delay(self.poll_interval, should_abort)

    @staticmethod
    async def _history_delay(delay: float, should_abort: Callable[[], bool] | None) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + delay
        while True:
            if should_abort is not None and should_abort():
                raise ComfyAborted("收到停止请求")
            remaining = end - loop.time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.1, remaining))

    async def _history_read(self, path: str, should_abort: Callable[[], bool] | None,
                            recovery_deadline: float | None) -> dict[str, Any]:
        """Only accepted-job GETs get a cancellable, bounded read wrapper."""
        loop = asyncio.get_running_loop()
        deadline = min(loop.time() + 20.0, recovery_deadline) if recovery_deadline is not None else loop.time() + 20.0
        task = asyncio.create_task(self._json("GET", path))
        try:
            while True:
                if should_abort is not None and should_abort():
                    raise ComfyAborted("收到停止请求")
                if task.done():
                    return task.result()
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise ComfyTransportError("ComfyUI 结果查询超时")
                await asyncio.wait({task}, timeout=min(0.1, remaining))
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _image_url(self, image: dict[str, Any]) -> str:
        query = urlencode(
            {
                "filename": image["filename"],
                "subfolder": image.get("subfolder") or "",
                "type": image.get("file_type") or image.get("type") or "output",
            }
        )
        return f"{self.base_url}/view?{query}"

    async def _legacy_image(self, image: dict[str, Any], max_bytes: int | None,
                            size_error: str) -> tuple[BinaryIO, int, str] | None:
        """Only a missing /view for a saved output can trigger a local lookup."""
        if not image_location.is_history_output(image):
            return None
        try:
            stats = await self.status()
        except ComfyError:
            return None
        try:
            return await asyncio.to_thread(_open_legacy_image, image, stats, self.base_url, max_bytes, size_error)
        except (image_location.ImageLocationError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            return None

    async def stream_image(self, image: dict[str, Any], *, max_bytes: int, timeout: float) -> AsyncIterator[bytes]:
        """Read the original without previews or redirects, including pre-isolation outputs."""
        if max_bytes < 1 or timeout <= 0:
            raise ValueError("image transfer limits must be positive")
        session = await self._get_session()
        limit = f"{max_bytes // (1024 * 1024)} MiB" if max_bytes % (1024 * 1024) == 0 else f"{max_bytes} 字节"
        size_error = f"原图超过单图上限（{limit}）"
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            async with session.get(
                self._image_url(image), headers={"Accept-Encoding": "identity"}, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                if response.status == 404:
                    response.release()
                    async with asyncio.timeout_at(deadline):
                        local = await self._legacy_image(image, max_bytes, size_error)
                    if local is None:
                        raise ComfyImageReadError("ComfyUI 找不到原图", retryable=False)
                    stream, remaining, _ = local
                    with stream:
                        while remaining:
                            async with asyncio.timeout_at(deadline):
                                chunk = await asyncio.to_thread(stream.read, min(remaining, 128 * 1024))
                            if not chunk:
                                raise ComfyImageReadError("原图读取不完整", retryable=True)
                            remaining -= len(chunk)
                            yield chunk
                        if await asyncio.to_thread(stream.read, 1):
                            raise ComfyImageReadError("原图大小已变化", retryable=True)
                    return
                if response.status != 200 or "Content-Range" in response.headers:
                    status = response.status
                    reason = f"ComfyUI 未返回完整原图（HTTP {status}）"
                    raise ComfyImageReadError(reason, retryable=status in (408, 425, 429) or status >= 500)
                if response.content_type in {"text/html", "application/json", "application/problem+json"}:
                    raise ComfyImageReadError("ComfyUI 返回了网页或错误信息", retryable=True)
                # The payload reader checks HTTP framing even for compressed transfers.
                # Compare the on-disk byte count with Content-Length only for identity.
                encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
                if encoding not in {"identity", "gzip", "deflate", "br", "zstd"}:
                    raise ComfyImageReadError("ComfyUI 使用了无法读取的传输编码", retryable=False)
                declared = response.content_length if encoding == "identity" else None
                if declared is not None and declared > max_bytes:
                    raise ComfyImageReadError(size_error, retryable=False)
                total = 0
                async for chunk in response.content.iter_chunked(128 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ComfyImageReadError(size_error, retryable=False)
                    yield chunk
                if not total or (declared is not None and total != declared):
                    raise ComfyImageReadError("ComfyUI 原图数据为空或读取不完整", retryable=True)
        except asyncio.TimeoutError as error:
            raise ComfyImageReadError(f"读取 ComfyUI 原图超过 {timeout:g} 秒", retryable=True) from error
        except aiohttp.ClientError as error:
            raise ComfyImageReadError("ComfyUI 连接中断或原图未传输完整", retryable=True) from error
        except OSError as error:
            raise ComfyImageReadError("历史原图读取失败", retryable=True) from error

    async def image_bytes(self, image: dict[str, Any], *, max_bytes: int | None = None) -> tuple[bytes, str]:
        """Read an original, optionally bounding the thumbnail source while downloading."""
        if max_bytes is not None and max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        session = await self._get_session()
        try:
            async with session.get(self._image_url(image)) as response:
                if response.status == 404 and not response.history:
                    response.release()
                    local = await self._legacy_image(image, max_bytes, "历史图片超过缩略图处理大小限制")
                    if local is not None:
                        stream, size, mime = local
                        with stream:
                            body = await asyncio.to_thread(stream.read, size + 1)
                        if len(body) != size:
                            raise ComfyError("历史原图读取不完整")
                        return body, mime
                if response.status >= 400:
                    raise ComfyError(f"读取图片失败: HTTP {response.status}")
                if max_bytes is None:
                    body = await response.read()
                else:
                    if response.content_length is not None and response.content_length > max_bytes:
                        raise ComfyError("历史图片超过缩略图处理大小限制")
                    collected = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        if len(collected) + len(chunk) > max_bytes:
                            raise ComfyError("历史图片超过缩略图处理大小限制")
                        collected.extend(chunk)
                    body = bytes(collected)
                return body, response.headers.get("Content-Type", "image/png")
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise ComfyError(f"读取图片失败: {error}") from error
        except OSError as error:
            raise ComfyError("历史原图读取失败") from error


def extract_images(history_entry: dict[str, Any]) -> list[dict[str, Any]]:
    images: list[dict[str, Any]] = []
    for output in (history_entry.get("outputs") or {}).values():
        for image in output.get("images") or []:
            # PreviewImage and similar nodes are marked ``temp`` in ComfyUI
            # history. They are not generated gallery assets and must not be
            # persisted as additional results for one batch item.
            if (
                isinstance(image, dict)
                and image.get("filename")
                and image.get("type", "output") == "output"
            ):
                images.append(image)
    return images


def extract_positive_prompt(history_entry: dict[str, Any]) -> str:
    prompt_data = history_entry.get("prompt") or []
    if len(prompt_data) > 2 and isinstance(prompt_data[2], dict):
        positive = prompt_data[2].get("42") or {}
        if positive.get("class_type") == "CLIPTextEncode":
            text = (positive.get("inputs") or {}).get("text")
            if isinstance(text, str):
                return text
    if len(prompt_data) > 3 and isinstance(prompt_data[3], dict):
        extra = prompt_data[3].get("extra_pnginfo") or {}
        records = extra.get("anima_prompt") or {}
        if isinstance(records, dict):
            for value in records.values():
                if isinstance(value, dict) and value.get("positive"):
                    positive = str(value["positive"])
                    if "['60', 0]" not in positive and '["60", 0]' not in positive:
                        return positive

        composers = extra.get("anima_prompt_composer") or {}
        composer = composers.get("60") if isinstance(composers, dict) else None
        resolved = composer.get("resolved_prompt", "") if isinstance(composer, dict) else ""
        metadata = extra.get("anima_random_webui") or {}
        resolved_full = metadata.get("resolved_prompt_full") if isinstance(metadata, dict) else ""
        if resolved_full:
            return str(resolved_full)
        settings = metadata.get("settings") or {}
        if resolved and isinstance(settings, dict):
            parts = []
            for value in (settings.get("quality_prompt", ""),):
                parts.extend(_prompt_tokens(value))
            for artist in _prompt_tokens(settings.get("manual_artist", "")):
                clean = artist[1:].strip() if artist.startswith("@") else artist[3:].strip() if artist.lower().startswith("by ") else artist
                if clean:
                    parts.append(f"@{clean}")
            for enabled, name in (
                ("random_character", "fixed_character"),
                ("random_clothing", "fixed_clothing"),
                ("random_pose", "fixed_pose"),
                ("random_background", "fixed_background"),
            ):
                if not settings.get(enabled, True):
                    parts.extend(_prompt_tokens(settings.get(name, "")))
            parts.extend(_prompt_tokens(resolved))
            extra_tokens = _prompt_tokens(settings.get("extra_prompt", ""))
            resolved_tokens = _prompt_tokens(resolved)
            if extra_tokens and resolved_tokens[-len(extra_tokens):] != extra_tokens:
                parts.extend(extra_tokens)
            return f"{', '.join(parts)}, " if parts else ""
    if len(prompt_data) > 2 and isinstance(prompt_data[2], dict):
        composer = prompt_data[2].get("60") or {}
        resolved = (composer.get("inputs") or {}).get("resolved_prompt")
        if resolved:
            return str(resolved)
    return ""


def _prompt_tokens(value: Any) -> list[str]:
    normalized = str(value or "").replace("\r", ",").replace("\n", ",")
    return [part.replace("_raw_:", "", 1).strip() for part in normalized.split(",") if part.replace("_raw_:", "", 1).strip()]
