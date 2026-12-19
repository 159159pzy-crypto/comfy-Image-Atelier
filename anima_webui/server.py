from __future__ import annotations

import argparse
import asyncio
import copy
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import sys
import webbrowser
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from email.utils import formatdate
from importlib.metadata import PackageNotFoundError, distribution
from itertools import count
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from aiohttp import BodyPartReader, MultipartReader, web
from aiohttp.http_exceptions import BadHttpMessage
from aiohttp.web_protocol import RequestPayloadError

from .comfy import ComfyClient, ComfyError, ResourceScanError
from .artwork_deletion import ArtworkDeletionService
from .artwork_files import reveal_image
from .artwork_originals import artwork_references, read_original, require_original, require_reference, verify_environment
from .artwork_previews import ArtworkPreviews
from .artwork_exports import ArtworkExportService, register_export_routes
from .imported_images import ImportedImageService
from .catalog import CatalogError, CharacterReviewRequired, PromptCatalog, SECTIONS, resolve_history_selection
from .persistence import StorageReadOnlyError
from .custom_prompts import CustomPromptStore
from .catalog_natural_text import CatalogNaturalTextStore
from .favorites import FavoriteSavePendingError, FavoritesService, favorite_key
from .pool_lifecycle import PoolLifecycleError
from .creative_pools import PoolDocuments
from .local_pools import LocalFavorites, LocalPools
from .input_images import InputImageStore, MAX_IMAGE_BYTES
from .moss_layout import canvas_size, export_layout, import_layout
from .image_location import ImageLocationError
from .prompt_images import PromptImageStore
from .single_workbench import SINGLE_DEFAULTS, active_lora_pipelines
from .history import ArtworkCollectionConflict, HistoryStore
from .creative import CreativeStore
from .single_drafts import register_single_drafts
from .entry_identity import EntryConflict
from .entry_cover_routes import register_entry_cover_routes
from .entry_covers import EntryCovers
from .workbench_directory import WorkbenchBusy, directory_writer
from .data_pair import PAIRS, DataPair, PairError, check_root, paired_directory
from .history_filters import HistoryFilterError, HistoryFilterService, parse_content_filters, validate_query
from .http_security import (
    SQLITE_MAX_INTEGER,
    LimitedMultipartStream,
    parse_authority,
    parse_origin,
    strict_json_loads,
)
from .lora_triggers import LoraTriggerOverrideStore
from .lora_library import LoraLibraryService, LoraLibraryStore, register_lora_routes
from .lora_binding import validate_frozen_resources
from .prompt_rules import PromptRuleStore
from .prompt_editor_api import register_prompt_editor_routes
from .prompt_assistant import generation_settings
from . import krea_cast
from .krea_motifs import KreaMotifStore
from .krea_motif_api import register_krea_motif_routes
from .draw_state import DrawStateStore
from .batch_requests import BatchRequest, BatchUnavailable
from .batch_witness import DispatchWitness, configured_root
from .runner import BatchConflict, BatchManager
from .regeneration import is_krea_random, retired_pool_in_history
from .style_presets import StylePresetStore
from .style_preset_covers import StylePresetCoverStore
from .thumbnails import ThumbnailStore
from .workflow import RETIRED_KREA_POOL, WorkflowError, WorkflowTemplates, normalize_lora_path, validate_settings
from .model_profiles import (
    DEFAULT_MODEL_PROFILE,
    MODEL_PROFILE_IDS,
    MODEL_PROFILE_VERSION,
    ModelProfileError,
    model_profile_defaults,
    normalize_model_profile,
    recorded_profile,
    profile_public,
)
from .launcher import configure_resources, read_resource_mapping
from .resource_service import ResourceService, compare_frozen_resources
from .submission_models import ConfirmationRequired, model_attempt, plan_model
from .resource_resolution import RESOURCE_FIELDS, resources_changed
from .resource_usage import ResourceUsageStore


_SOURCE_ROOT = Path(__file__).resolve().parents[1]


def _application_root() -> Path:
    # Source checkouts and launcher payloads keep the original tree beside run.py.
    if (_SOURCE_ROOT / "run.py").is_file() and (_SOURCE_ROOT / "static" / "index.html").is_file():
        return _SOURCE_ROOT
    marker = Path("share/comfy-image-atelier/static/index.html")
    # pip --target places wheel data inside the target directory. For normal
    # installations RECORD lists paths relative to the owning dist-info base.
    if (_SOURCE_ROOT / marker).is_file():
        return (_SOURCE_ROOT / marker).parent.parent
    try:
        installed = distribution("anima-random-studio")
    except PackageNotFoundError:
        return _SOURCE_ROOT
    for item in installed.files or ():
        if item.parts[-len(marker.parts):] == marker.parts:
            page = Path(installed.locate_file(item))
            if page.is_file():
                return page.resolve().parent.parent
    return _SOURCE_ROOT


APP_DIR = _application_root()


def _default_data_dir(root: Path) -> Path:
    if root != APP_DIR or APP_DIR == _SOURCE_ROOT:
        return root / "data"
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        return base / "AnimaRandomStudio/data"
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return base / "anima-random-studio/data"

logger = logging.getLogger(__name__)

# aiohttp 4 将移除字符串 app key;统一使用 AppKey(消除弃用告警)。
COMFY_KEY: web.AppKey[Any] = web.AppKey("comfy", object)
HISTORY_KEY: web.AppKey[Any] = web.AppKey("history", object)
CREATIVE_KEY = web.AppKey("creative", CreativeStore)
HISTORY_FILTERS_KEY: web.AppKey[Any] = web.AppKey("history_filters", object)
MANAGER_KEY: web.AppKey[Any] = web.AppKey("manager", object)
SWITCH_EPOCH = web.RequestKey("switch_epoch", int)
CATALOG_KEY: web.AppKey[Any] = web.AppKey("catalog", object)
CUSTOM_PROMPTS_KEY: web.AppKey[Any] = web.AppKey("custom_prompts", object)
FAVORITES_KEY: web.AppKey[Any] = web.AppKey("favorites", object)
STYLE_PRESETS_KEY: web.AppKey[Any] = web.AppKey("style_presets", object)
STYLE_PRESET_COVERS_KEY: web.AppKey[Any] = web.AppKey("style_preset_covers", object)
LORA_TRIGGER_OVERRIDES_KEY: web.AppKey[Any] = web.AppKey("lora_trigger_overrides", object)
LORA_LIBRARY_KEY: web.AppKey[Any] = web.AppKey("lora_library", object)
PROMPT_RULES_KEY: web.AppKey[Any] = web.AppKey("prompt_rules", object)
KREA_MOTIFS_KEY = web.AppKey("krea_motifs", KreaMotifStore)
INPUT_IMAGES_KEY: web.AppKey[Any] = web.AppKey("input_images", object)
PROMPT_IMAGES_KEY: web.AppKey[Any] = web.AppKey("prompt_images", object)
THUMBNAILS_KEY: web.AppKey[Any] = web.AppKey("thumbnails", object)
ARTWORK_PREVIEWS_KEY = web.AppKey("artwork_previews", ArtworkPreviews)
IMPORTED_IMAGES_KEY: web.AppKey[Any] = web.AppKey("imported_images", object)
ARTWORK_DELETION_KEY: web.AppKey[Any] = web.AppKey("artwork_deletion", object)
ARTWORK_EXPORTS_KEY = web.AppKey("artwork_exports", ArtworkExportService)
RESOURCE_USAGE_KEY: web.AppKey[Any] = web.AppKey("resource_usage", object)
ALLOWED_HOSTNAMES_KEY: web.AppKey[frozenset[str]] = web.AppKey(
    "allowed_hostnames", frozenset
)

LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
RESOURCE_KINDS = ("models", "loras")


def _hostname(value: str) -> str:
    """从 Host 头(host[:port])或 Origin(scheme://host[:port])提取主机名。"""
    try:
        target = value if "://" in value else f"//{value}"
        return (urlsplit(target).hostname or "").lower()
    except ValueError:
        return ""


def _find_inventory_model_match(requested: Any, candidates: list[str]) -> str | None:
    """Resolve an exact model path or an unambiguous basename in an inventory."""
    normalized = normalize_lora_path(requested)
    identity = normalized.casefold()
    exact = [
        candidate
        for candidate in candidates
        if normalize_lora_path(candidate).casefold() == identity
    ]
    if exact:
        return exact[0] if len(exact) == 1 else None
    # A path-shaped request is an explicit path selection.  Do not silently
    # redirect it to another directory; only legacy basename settings use the
    # basename fallback.
    if "/" in normalized:
        return None
    matches = [
        candidate
        for candidate in candidates
        if normalize_lora_path(candidate).rsplit("/", 1)[-1].casefold()
        == identity
    ]
    return matches[0] if len(matches) == 1 else None


def _resolve_owned_model(
    requested: Any,
    model_names: list[str],
    owners: dict[str, str | None],
    profile: str,
    classifications: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Resolve and enforce the owner of the model selected by a request."""
    normalized = normalize_lora_path(requested)
    identity = normalized.casefold()
    exact = [
        candidate
        for candidate in model_names
        if normalize_lora_path(candidate).casefold() == identity
    ]
    if len(exact) > 1:
        raise WorkflowError(f"主模型路径匹配不唯一: {normalized}")
    if exact:
        actual = exact[0]
    elif "/" in normalized:
        raise WorkflowError(f"主模型不存在于当前 ComfyUI 清单: {normalized}")
    else:
        basename_matches = [
            candidate
            for candidate in model_names
            if normalize_lora_path(candidate).rsplit("/", 1)[-1].casefold()
            == identity
        ]
        if not basename_matches:
            raise WorkflowError(f"主模型不存在于当前 ComfyUI 清单: {normalized}")
        if len(basename_matches) != 1:
            raise WorkflowError(f"主模型 basename 匹配不唯一: {normalized}")
        actual = basename_matches[0]

    assigned = owners.get(actual)
    if assigned != profile:
        item = (classifications or {}).get(actual, {})
        reason = item.get("classification_reason") or f"插件分类为 {item.get('base_model') or assigned or 'Unknown'}"
        raise WorkflowError(
            f"主模型不适用于 {profile} 档案: {actual}；{reason}，请在 LoRA Manager 中检查分类"
        )
    return actual


@web.middleware
async def local_only_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    # 只信任本机来源:防御恶意网页发起的 CSRF 与 DNS 重绑定。
    allowed_hostnames = request.app[ALLOWED_HOSTNAMES_KEY]
    hosts = request.headers.getall("Host", [])
    authority = parse_authority(hosts[0]) if len(hosts) == 1 else None
    if authority is None or authority[0] not in allowed_hostnames:
        return web.json_response({"error": "仅允许本机访问"}, status=403)
    hostname, host_port = authority
    origins = request.headers.getall("Origin", [])
    if origins:
        origin = parse_origin(origins[0]) if len(origins) == 1 else None
        if origin is None or origin[1] != hostname:
            return web.json_response({"error": "仅允许同源访问"}, status=403)
        scheme, _, origin_port = origin
        # Explicit non-local trusted hosts may terminate TLS at a reverse
        # proxy. Its public Host (including any non-default port) must be
        # preserved. Never trust client-supplied X-Forwarded-* headers.
        if hostname in LOCAL_HOSTNAMES and scheme != request.scheme:
            return web.json_response({"error": "仅允许同源访问"}, status=403)
        if origin_port != (host_port or (443 if scheme == "https" else 80)):
            return web.json_response({"error": "仅允许同源访问"}, status=403)
    if request.path.startswith("/api/") and request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
        return web.json_response({"error": "仅允许同源访问"}, status=403)
    return await handler(request)


@web.middleware
async def error_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        response = await handler(request)
    except HistoryFilterError as error:
        response = web.json_response(error.payload, status=error.status)
    except EntryConflict as error:
        response = web.json_response(error.payload, status=409)
    except PoolLifecycleError as error:
        response = web.json_response(error.payload, status=503)
    except FavoriteSavePendingError as error:
        response = web.json_response(
            {"error": str(error), "code": "favorite_save_pending", "item_id": error.item_id,
             "source_saved": True, "retryable": True},
            status=502,
        )
    except StorageReadOnlyError as error:
        response = web.json_response({"error": str(error), "code": error.code, "store": error.store,
                                      "path": str(error.path), "source_committed": False,
                                      "recovery_required": False}, status=503)
    except ArtworkCollectionConflict as error:
        response = web.json_response(error.payload, status=409)
    except ConfirmationRequired as error:
        response = web.json_response(error.payload, status=409)
    except (WorkflowError, ModelProfileError) as error:
        reason = error if isinstance(error, ModelProfileError) else error.__cause__
        payload = {"error": str(error)}
        if isinstance(reason, ModelProfileError):
            payload["code"] = "unknown_model_profile"
        response = web.json_response(payload, status=400)
    except CharacterReviewRequired as error:
        response = web.json_response(
            {"error": str(error), "code": "character_review_required", "characters": error.pending},
            status=400,
        )
    except CatalogError as error:
        response = web.json_response({"error": str(error)}, status=400)
    except BatchConflict as error:
        response = web.json_response({"error": str(error)}, status=409)
    except BatchUnavailable as error:
        response = web.json_response({"error": str(error), "code": "batch_unavailable"}, status=503)
    except KeyError:
        response = web.json_response({"error": "记录不存在"}, status=404)
    except ImageLocationError as error:
        response = web.json_response({"error": str(error), "code": error.code}, status=error.status)
    except ComfyError as error:
        response = web.json_response({"error": str(error)}, status=503)
    except json.JSONDecodeError:
        response = web.json_response({"error": "请求 JSON 无效"}, status=400)
    except RequestPayloadError:
        response = web.json_response({"error": "请求体传输或压缩编码无效"}, status=400)
        # The payload parser cannot recover this HTTP connection reliably.
        response.force_close()
    except web.HTTPException as error:
        if error.status < 400 or not request.path.startswith("/api/"):
            raise
        response = web.json_response(
            {"error": error.reason},
            status=error.status,
            headers={
                name: value for name, value in error.headers.items()
                if name.lower() not in {"content-type", "content-length"}
            },
        )
    except Exception:
        # Preserve cancellation (a BaseException) and never return internal
        # paths, provider responses or tracebacks to API consumers.
        logger.exception("Unhandled request failure: %s %s", request.method, request.path)
        response = web.json_response({"error": "服务内部错误，请检查服务日志", "code": "internal_error"}, status=500)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    if request.path == "/" or request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


async def _json_body(request: web.Request) -> dict[str, Any]:
    if request.content_type != "application/json" and not (
        request.content_type.startswith("application/") and request.content_type.endswith("+json")
    ):
        raise web.HTTPUnsupportedMediaType(reason="请求 Content-Type 必须是 application/json")
    try:
        value = await request.json(loads=strict_json_loads)
    except (ValueError, UnicodeError, LookupError, RecursionError) as error:
        raise WorkflowError("请求 JSON 无效") from error
    if not isinstance(value, dict):
        raise WorkflowError("请求内容必须是对象")
    return value


def _image_id(raw: Any) -> int:
    if isinstance(raw, str) and raw.isascii() and raw.isdecimal() and len(raw) <= 19:
        raw = int(raw)
    if type(raw) is not int or not 1 <= raw <= SQLITE_MAX_INTEGER:
        raise WorkflowError("image_id 必须为有效作品 ID")
    return raw


def _query_bool(request: web.Request, name: str, default: bool = False) -> bool:
    raw = request.query.get(name)
    if raw is None:
        return default
    if raw.lower() in {"1", "true", "yes"}:
        return True
    if raw.lower() in {"0", "false", "no"}:
        return False
    raise WorkflowError(f"{name} 必须是布尔值")


def _require_local_file_request(request: web.Request) -> None:
    """Filesystem actions require a direct, same-origin local browser request."""
    authority = parse_authority(request.headers.get("Host", ""))
    origin = parse_origin(request.headers.get("Origin", ""))
    peer = request.transport.get_extra_info("peername") if request.transport else None
    try:
        local_peer = bool(peer) and ipaddress.ip_address(peer[0]).is_loopback
    except ValueError:
        local_peer = False
    if (not local_peer or not authority or authority[0] not in LOCAL_HOSTNAMES
            or origin != (request.scheme, authority[0], authority[1] or (443 if request.scheme == "https" else 80))
            or any(name.lower() == "forwarded" or name.lower().startswith("x-forwarded-") for name in request.headers)):
        raise web.HTTPForbidden(reason="原图文件操作仅允许在本机工作台中进行")


def create_app(
    *,
    app_dir: str | Path = APP_DIR,
    comfy: Any | None = None,
    history_path: str | Path | None = None,
    custom_prompts_path: str | Path | None = None,
    style_presets_path: str | Path | None = None,
    lora_trigger_overrides_path: str | Path | None = None,
    resource_profiles_path: str | Path | None = None,
    prompt_replacements_path: str | Path | None = None,
    anima_tools_dir: str | Path | None = None,
    builtin_pools: bool = True,
    trusted_hostnames: set[str] | frozenset[str] | None = None,
    data_dir: str | Path | None = None,
    witness_root: Path | None = None,
    resource_paths: dict[str, str] | None = None,
    shutdown_token: str | None = None,
) -> web.Application:
    root = Path(app_dir)
    storage = Path(data_dir) if data_dir is not None else _default_data_dir(root)
    writer = ExitStack()
    try:
        check_root(storage)
        storage = writer.enter_context(directory_writer(storage, Path(history_path) if history_path else None))
        pair = None
        if (storage / PAIRS).exists():
            if any((history_path, custom_prompts_path, style_presets_path, lora_trigger_overrides_path,
                    prompt_replacements_path)):
                raise PairError("已配对的工作台不能混用其他资料路径")
            pair = writer.enter_context(paired_directory(storage))
            storage = pair.storage
        return _build_workbench(
            root, storage, writer=writer, pair=pair, comfy=comfy, history_path=history_path,
            custom_prompts_path=custom_prompts_path,
            style_presets_path=style_presets_path, lora_trigger_overrides_path=lora_trigger_overrides_path,
            prompt_replacements_path=prompt_replacements_path, anima_tools_dir=anima_tools_dir,
            builtin_pools=builtin_pools, trusted_hostnames=trusted_hostnames, resource_paths=resource_paths,
            shutdown_token=shutdown_token, witness_root=witness_root,
        )
    except BaseException:
        writer.close()
        raise


def _build_workbench(
    root: Path, storage: Path, *, history_path: str | Path | None = None, **options: Any,
) -> web.Application:
    history = HistoryStore(history_path or storage / "history.sqlite3", recover=False)
    creative = None
    try:
        pair = options.get("pair")
        creative = CreativeStore(storage, library_id=pair.library_id if pair else history.library_id,
                                 expected=pair.creative_id if pair else None)
        return _configure_workbench(root, storage, history, creative, **options)
    except BaseException:
        if creative is not None:
            creative.close_unstarted()
        history.close_unstarted()
        raise


def _configure_workbench(
    root: Path, storage: Path, history: HistoryStore, creative: CreativeStore, *,
    writer: ExitStack | None = None, comfy: Any | None = None,
    pair: DataPair | None = None, witness_root: Path | None = None,
    custom_prompts_path: str | Path | None = None,
    style_presets_path: str | Path | None = None, lora_trigger_overrides_path: str | Path | None = None,
    prompt_replacements_path: str | Path | None = None, anima_tools_dir: str | Path | None = None,
    builtin_pools: bool = True, trusted_hostnames: set[str] | frozenset[str] | None = None,
    resource_paths: dict[str, str] | None = None, shutdown_token: str | None = None,
) -> web.Application:
    templates = WorkflowTemplates.load(root / "templates")
    startup_defaults = configure_resources(templates, resource_paths)
    client = comfy or ComfyClient()
    if comfy is None:
        client.bind_environment()
    instance_id = secrets.token_hex(16)
    resource_read_sequence = count(1)
    local_only_reason = getattr(client, "local_only_reason", None)
    previews = ArtworkPreviews(storage / "artwork-previews", history, client, creative=creative, pair=pair)
    thumbnails = ThumbnailStore(storage / "history-thumbnails", client, history=history, previews=previews)
    catalog = PromptCatalog(root, anima_tools_dir, builtin_pools=builtin_pools)
    documents = PoolDocuments(creative, catalog)
    natural_texts = CatalogNaturalTextStore(storage / "catalog_natural_text.json", catalog, documents=documents)
    custom_prompts = CustomPromptStore(
        custom_prompts_path or storage / "custom_prompts.json", catalog,
        migration_journal_path=storage / "favorites-lifecycle-anima.json", documents=documents,
    )
    favorite_extensions = LocalFavorites(storage / "favorite_extensions.json", documents)
    favorites = FavoritesService(client, catalog, expression_store=favorite_extensions)
    profile_favorites = {"anima": favorites}
    input_images = InputImageStore(storage / "input-images")
    prompt_images = PromptImageStore(storage / "prompt-images")
    prompt_rules = PromptRuleStore(
        prompt_replacements_path or storage / "prompt_replacements.json"
    )
    lora_trigger_overrides = LoraTriggerOverrideStore(
        lora_trigger_overrides_path or storage / "lora_trigger_overrides.json"
    )
    lora_library_store = LoraLibraryStore(storage / "lora_library.json")
    resource_usages = ResourceUsageStore(storage / "resource_usages.json")
    resource_service = ResourceService(client, resource_usages)
    lora_library = LoraLibraryService(client, lora_library_store, lora_trigger_overrides, catalog, resource_usages)
    style_presets = StylePresetStore(
        style_presets_path or storage / "style_presets.json", prompt_rules
    )
    style_preset_covers = StylePresetCoverStore(storage / "style-preset-covers", style_presets)
    krea_motifs = KreaMotifStore(storage / "krea_motifs.json", documents=documents)
    pool_lifecycle = LocalPools(storage, custom_prompts, profile_favorites)
    covers = EntryCovers(storage / "entry-covers", documents, pool_lifecycle, natural_texts, krea_motifs)
    krea_motifs.cover_lookup = lambda identity: covers.url("motif", identity)
    history_filters = HistoryFilterService(history, catalog, pool_lifecycle)
    # Deprecated argument retained for embedded callers. The legacy ownership
    # file is intentionally never opened, migrated, repaired, or overwritten.
    manager = BatchManager(
        templates, history, client, catalog, prompt_rules, input_images, prompt_images,
        ai_config_path=storage / "ai" / "config.json",
    )
    witness_root = witness_root or configured_root()
    if witness_root is not None and str(history.path) != ":memory:":
        manager.requests.witness = DispatchWitness(
            history, Path(witness_root), workspace=pair.root if pair else storage,
            pair_pointer=pair.root / PAIRS / "pair.json" if pair else None,
            creative_id=pair.creative_id if pair else None,
        )
    draw_store = DrawStateStore(storage / "pool_draw_state.json")
    manager.draw_store = draw_store
    manager.krea_motifs = krea_motifs
    manager.lora_library = lora_library
    imported_images = ImportedImageService(history, input_images, prompt_images, client, creative=creative)
    manager.imported_images = imported_images
    exports = ArtworkExportService(storage, history, client, manager)
    artwork_deletion = ArtworkDeletionService(history, thumbnails, client=client, previews=previews,
                                             exporting=exports.using_original)

    startup_warnings = [
        *([local_only_reason] if local_only_reason else []),
        *catalog.load_warnings,
        *history.load_warnings,
        *creative.load_warnings,
        *custom_prompts.load_warnings,
        *natural_texts.load_warnings,
        *style_presets.load_warnings,
        *lora_trigger_overrides.load_warnings,
        *lora_library_store.load_warnings,
        *resource_usages.load_warnings,
        *prompt_rules.load_warnings,
        *krea_motifs.load_warnings,
        *favorite_extensions.load_warnings,
    ]

    in_flight = 0

    def require_session(request: web.Request) -> None:
        session = request.headers.get("X-Atelier-Workbench")
        if session is not None and session != f"{instance_id}.{manager.switch.epoch}":
            raise BatchConflict("生成环境或工作台已变化，请在当前窗口重新核对")

    @web.middleware
    async def workbench_requests(request: web.Request, handler: Any) -> web.StreamResponse:
        nonlocal in_flight
        if not request.path.startswith("/api/") or request.path in {"/api/launcher-health", "/api/launcher-shutdown"}:
            return await handler(request)
        if manager.shutting_down:
            return web.json_response({"error": "工作台正在关闭，请稍后重试", "code": "shutting_down"}, status=503)
        in_flight += 1
        request[SWITCH_EPOCH] = manager.switch.epoch
        try:
            # A stale window may still claim its original receipt. Both
            # admission handlers check the session before creating any new job.
            if handler not in (start_batch, regenerate_history):
                require_session(request)
            return await handler(request)
        finally:
            in_flight -= 1

    app = web.Application(middlewares=[error_middleware, local_only_middleware, workbench_requests],
                          client_max_size=MAX_IMAGE_BYTES + 1024 * 1024)
    register_krea_motif_routes(app, krea_motifs, _json_body)
    register_entry_cover_routes(app, covers)
    register_prompt_editor_routes(app, storage, _json_body, _query_bool)
    register_export_routes(app, exports, _json_body)
    register_single_drafts(app, creative, _json_body)
    normalized_trusted_hostnames = {
        hostname
        for value in trusted_hostnames or set()
        if (hostname := _hostname(value))
    }
    app[ALLOWED_HOSTNAMES_KEY] = frozenset(LOCAL_HOSTNAMES | normalized_trusted_hostnames)
    app[COMFY_KEY] = client
    app[HISTORY_KEY] = history
    app[CREATIVE_KEY] = creative
    app[HISTORY_FILTERS_KEY] = history_filters
    app[MANAGER_KEY] = manager
    app[CATALOG_KEY] = catalog
    app[CUSTOM_PROMPTS_KEY] = custom_prompts
    app[FAVORITES_KEY] = favorites
    app[STYLE_PRESETS_KEY] = style_presets
    app[STYLE_PRESET_COVERS_KEY] = style_preset_covers
    app[LORA_TRIGGER_OVERRIDES_KEY] = lora_trigger_overrides
    app[LORA_LIBRARY_KEY] = lora_library
    app[PROMPT_RULES_KEY] = prompt_rules
    app[KREA_MOTIFS_KEY] = krea_motifs
    app[INPUT_IMAGES_KEY] = input_images
    app[PROMPT_IMAGES_KEY] = prompt_images
    app[THUMBNAILS_KEY] = thumbnails
    app[ARTWORK_PREVIEWS_KEY] = previews
    app[IMPORTED_IMAGES_KEY] = imported_images
    app[ARTWORK_DELETION_KEY] = artwork_deletion
    app[ARTWORK_EXPORTS_KEY] = exports
    app[RESOURCE_USAGE_KEY] = resource_usages
    cleanup_task: asyncio.Task[None] | None = None
    shutdown_exit_handle: asyncio.TimerHandle | None = None

    async def favorite_keys(section: str, collection: str = "") -> set[str] | None:
        if not collection:
            return None
        payload = await favorites.get(section)
        collection_ids = {collection}
        if collection != "__all__":
            pending = [collection]
            while pending:
                parent_id = pending.pop()
                children = [
                    group["id"]
                    for group in payload["groups"]
                    if group.get("parentId") == parent_id and group["id"] not in collection_ids
                ]
                collection_ids.update(children)
                pending.extend(children)
        return {
            favorite_key(section, item)
            for item in payload["items"]
            if (collection == "__all__" and item.get("groupIds"))
            or bool(collection_ids.intersection(item.get("groupIds") or []))
        }

    async def config(_: web.Request) -> web.Response:
        return web.json_response(
            {
                "defaults": startup_defaults,
                "library_id": history.library_id,
                "instance_id": instance_id,
                **manager.switch.describe(export_busy=exports.busy()),
                "model_profile_version": MODEL_PROFILE_VERSION,
                "default_model_profile": DEFAULT_MODEL_PROFILE,
                "model_profiles": {profile_id: profile_public(profile_id) for profile_id in MODEL_PROFILE_IDS},
                "single_defaults": SINGLE_DEFAULTS,
                "comfy_url": getattr(client, "base_url", "local"),
                "catalog": {
                    "available": catalog.available,
                    "path": str(catalog.tools_dir or ""),
                    "counts": {section: catalog.count(section) for section in SECTIONS},
                    "discovery": catalog.discovery,
                    "ambiguous_ids": sorted(catalog.ambiguous_ids),
                },
                "storage_status": {
                    store.store_name: {**store.storage_status(), "path": str(store.path)}
                    for store in (history, creative, custom_prompts, natural_texts, style_presets, lora_trigger_overrides,
                                  lora_library_store, prompt_rules, krea_motifs, favorite_extensions, resource_usages)
                },
                "warnings": startup_warnings,
            }
        )

    async def _pool_response(
        section: str, params: dict[str, Any], selection: dict[str, Any] | None,
        *, ids_only: bool = False,
    ) -> web.Response:
        """列表和全部匹配 ID 共用参数归一化、筛选与排序。"""
        try:
            model_profile = normalize_model_profile(params.get("model_profile", "anima"))
        except ValueError as error:
            raise WorkflowError(str(error)) from error
        if model_profile == "krea2":
            raise WorkflowError("Krea 人物与服装请使用共享 Anima 目录")
        await pool_lifecycle.ensure_ready("anima" if model_profile == "moss_image" else model_profile)
        try:
            page = 1 if ids_only else int(params.get("page") or 1)
            limit = 48 if ids_only else int(params.get("limit") or 48)
        except (TypeError, ValueError) as error:
            raise WorkflowError("分页参数无效") from error
        selection_state = params.get("selection_state")
        if selection_state is not None and not isinstance(selection_state, dict):
            raise WorkflowError("selection_state 必须是对象")
        if selection_state is not None:
            if selection_state.get("mode", "include") not in ("include", "all"):
                raise WorkflowError("selection_state.mode 必须是 include 或 all")
            for key in ("ids", "excluded_ids"):
                if key in selection_state and not isinstance(selection_state[key], list):
                    raise WorkflowError(f"selection_state.{key} 必须是数组")
        collection = str(params.get("collection") or "")
        sort = str(params.get("sort") or "")
        custom_group = str(params.get("custom_group") or "")
        keys = await favorite_keys(section, collection or ("__all__" if sort == "favorite-first" else ""))
        cast_pool = params.get("krea_cast") is True
        if cast_pool and section not in {"character", "clothing"}:
            raise WorkflowError("Krea 人物搭配仅使用人物和服装目录")
        result = catalog.search(
            section,
            query=str(params.get("q") or ""),
            categories=[str(value) for value in params.get("categories") or []],
            traits=[str(value) for value in params.get("traits") or []],
            gender=str(params.get("gender") or ""),
            hair=str(params.get("hair") or ""),
            eye=str(params.get("eye") or ""),
            series=str(params.get("series") or ""),
            tier=str(params.get("tier") or ""),
            custom_group=custom_prompts.group_filter_ids(section, custom_group)
            if custom_group
            else "",
            favorite_keys=keys,
            favorites_only=bool(collection),
            sort=sort,
            page=page,
            limit=limit,
            selection=selection,
            selection_state=selection_state,
            ids_only=ids_only,
            **({"predicate": lambda item: krea_cast.eligible_item(section, item)} if cast_pool else {}),
        )
        for item in result.get("items", ()):
            if url := covers.url(section, item["id"]):
                item["cover_url"] = url
        return web.json_response(result)

    async def pool(request: web.Request) -> web.Response:
        params: dict[str, Any] = {
            key: request.query.get(key, "")
            for key in ("q", "gender", "hair", "eye", "series", "tier", "custom_group", "collection", "sort")
        }
        params["page"] = request.query.get("page", "1")
        params["limit"] = request.query.get("limit", "48")
        params["model_profile"] = request.query.get("model_profile", "anima")
        params["categories"] = request.query.getall("category", [])
        params["traits"] = request.query.getall("trait", [])
        return await _pool_response(request.match_info["section"], params, None)

    async def _pool_query_response(request: web.Request, *, ids_only: bool = False) -> web.Response:
        body = await _json_body(request)
        params = dict(body)
        params.setdefault("model_profile", "anima")
        params["categories"] = body.get("categories") if isinstance(body.get("categories"), list) else []
        params["traits"] = body.get("traits") if isinstance(body.get("traits"), list) else []
        selection = body.get("selection") if isinstance(body.get("selection"), dict) else None
        return await _pool_response(request.match_info["section"], params, selection, ids_only=ids_only)

    async def pool_query(request: web.Request) -> web.Response:
        return await _pool_query_response(request)

    async def cast_compatibility(request: web.Request) -> web.Response:
        settings = validate_settings(await _json_body(request))
        report = await asyncio.to_thread(
            krea_cast.compatibility_report, settings, catalog.snapshot_for_selection(), copy.copy(krea_motifs),
            rules=prompt_rules.freeze(),
        )
        return web.json_response(report)

    async def pool_ids(request: web.Request) -> web.Response:
        return await _pool_query_response(request, ids_only=True)

    def request_favorites(request: web.Request) -> FavoritesService:
        try:
            profile = normalize_model_profile(request.query.get("model_profile", "anima"))
        except ValueError as error:
            raise WorkflowError(str(error)) from error
        if request.match_info["section"] == "prompt":
            raise web.HTTPNotFound()
        if profile == "moss_image":
            profile = "anima"
        if profile != "anima":
            raise WorkflowError("该分类使用 Anima 共享收藏")
        service = favorites
        service._section(request.match_info["section"])
        return service

    async def get_favorites(request: web.Request) -> web.Response:
        service = request_favorites(request)
        await pool_lifecycle.ensure_ready(service.model_profile)
        return web.json_response(await service.get(request.match_info["section"]))

    async def reconcile_favorites(request: web.Request) -> web.Response:
        service = request_favorites(request)
        return web.json_response(await pool_lifecycle.reconcile(service.model_profile, request.match_info["section"]))

    async def import_favorites(request: web.Request) -> web.Response:
        request_favorites(request)
        return web.json_response(await pool_lifecycle.import_favorites(
            request.match_info["section"], await _json_body(request)))

    async def update_favorite(request: web.Request) -> web.Response:
        return web.json_response(
            await pool_lifecycle.favorite(request_favorites(request).model_profile,
                                          request.match_info["section"], "update_item", await _json_body(request))
        )

    async def save_favorite_text(request: web.Request) -> web.Response:
        service = request_favorites(request)
        return web.json_response(
            await pool_lifecycle.save_text(service.model_profile, request.match_info["section"], await _json_body(request))
        )

    async def update_favorite_selection(request: web.Request) -> web.Response:
        service = request_favorites(request)
        body = await _json_body(request)
        return web.json_response(
            await pool_lifecycle.favorite(
                service.model_profile, request.match_info["section"], "update_selection",
                body.get("selection"), body.get("groupIds")
            )
        )

    async def create_favorite_group(request: web.Request) -> web.Response:
        return web.json_response(
            await pool_lifecycle.favorite(request_favorites(request).model_profile,
                                          request.match_info["section"], "create_group", await _json_body(request)),
            status=201,
        )

    async def update_favorite_group(request: web.Request) -> web.Response:
        return web.json_response(
            await pool_lifecycle.favorite(
                request_favorites(request).model_profile, request.match_info["section"], "update_group",
                request.match_info["group_id"], await _json_body(request)
            )
        )

    async def import_favorite_child_group(request: web.Request) -> web.Response:
        service = request_favorites(request)
        section = request.match_info["section"]
        body = await _json_body(request)
        custom_group_id = str(body.get("customGroupId") or "").strip()
        if not custom_group_id:
            raise WorkflowError("customGroupId 不能为空")
        source_groups = custom_prompts.list_groups(section)["groups"]
        source_group = next(
            (
                group
                for group in source_groups
                if group["id"] == custom_group_id
            ),
            None,
        )
        if source_group is None:
            raise KeyError(custom_group_id)
        return web.json_response(
            await pool_lifecycle.favorite(
                service.model_profile, section, "import_custom_group",
                request.match_info["parent_id"],
                source_group,
                custom_prompts.list(section, custom_group_id),
            ),
            status=201,
        )

    async def delete_favorite_group(request: web.Request) -> web.Response:
        return web.json_response(
            await pool_lifecycle.favorite(
                request_favorites(request).model_profile, request.match_info["section"], "delete_group",
                request.match_info["group_id"],
                _query_bool(request, "deleteItems"),
            )
        )

    async def list_custom_prompts(request: web.Request) -> web.Response:
        await pool_lifecycle.ensure_ready("anima")
        section = request.query.get("section") or None
        return web.json_response({"items": [pool_lifecycle.with_identity(v) for v in custom_prompts.list(section)]})

    def entry_revision(request, body=None) -> str:
        value = request.headers.get("If-Match")
        expected = (body or {}).get("entry_revision", "")
        if value is not None:
            value = value.strip('"')
            if expected and expected != value:
                raise EntryConflict()
            expected = value
        return expected if isinstance(expected, str) else ""

    async def update_natural_text(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) - {"id", "natural_text", "entry_revision"} or not isinstance(body.get("id"), str) or "natural_text" not in body:
            raise CatalogError("请提供词条 ID 和适配正文")
        return web.json_response({"item": await natural_texts.update(
            body["id"], body["natural_text"], expected_revision=entry_revision(request, body))})

    async def create_custom_prompt(request: web.Request) -> web.Response:
        body = await _json_body(request)
        result = await pool_lifecycle.source("anima", body.get("section", ""), "create", body)
        return web.json_response(result, status=201)

    async def update_custom_prompt(request: web.Request) -> web.Response:
        custom_prompts.ensure_writable()
        item = catalog.get(request.match_info["item_id"])
        if item is None:
            raise KeyError(request.match_info["item_id"])
        body = await _json_body(request)
        if body.get("section", item["section"]) != item["section"]:
            raise CatalogError("不能将已有词条改为其他分类")
        result = await pool_lifecycle.source("anima", item["section"], "update", item["id"], body,
                                             expected_revision=entry_revision(request, body))
        return web.json_response(result)

    async def delete_custom_prompt(request: web.Request) -> web.Response:
        custom_prompts.ensure_writable()
        item = catalog.get(request.match_info["item_id"])
        if item is None:
            raise KeyError(request.match_info["item_id"])
        return web.json_response(await pool_lifecycle.source("anima", item["section"], "delete", item["id"],
                                                            expected_revision=entry_revision(request)))

    async def list_custom_groups(request: web.Request) -> web.Response:
        await pool_lifecycle.ensure_ready("anima")
        return web.json_response(custom_prompts.list_groups(request.match_info["section"]))

    async def create_custom_group(request: web.Request) -> web.Response:
        return web.json_response(
            await pool_lifecycle.source("anima", request.match_info["section"], "create_group",
                                        request.match_info["section"], await _json_body(request)),
            status=201,
        )

    async def update_custom_group(request: web.Request) -> web.Response:
        return web.json_response(
            await pool_lifecycle.source("anima", request.match_info["section"], "update_group",
                request.match_info["section"], request.match_info["group_id"], await _json_body(request)
            )
        )

    async def delete_custom_group(request: web.Request) -> web.Response:
        delete_mode = request.query.get("deleteMode")
        delete_items = False if delete_mode is not None else _query_bool(request, "deleteItems")
        return web.json_response(
            await pool_lifecycle.source("anima", request.match_info["section"], "delete_group",
                request.match_info["section"],
                request.match_info["group_id"],
                delete_items,
                delete_mode,
            )
        )

    async def custom_template(request: web.Request) -> web.Response:
        get_file = custom_prompts.export if request.match_info.get("kind") == "export" else custom_prompts.template
        filename, content_type, body = get_file(
            request.match_info["section"], request.match_info["format"]
        )
        return web.Response(
            body=body,
            content_type=content_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
        )

    async def preview_custom_import(request: web.Request) -> web.Response:
        body = await _json_body(request)
        return web.json_response(
            custom_prompts.preview_import(
                str(body.get("format") or ""),
                str(body.get("content") or ""),
                str(body.get("section") or ""),
                str(body.get("bundleName") or ""),
            )
        )

    async def analyze_custom_character(request: web.Request) -> web.Response:
        body = await _json_body(request)
        reanalyze = body.pop("reanalyze", False)
        previous = body.pop("previous", None)
        if type(reanalyze) is not bool:
            raise CatalogError("reanalyze 必须是布尔值")
        if previous is not None and not isinstance(previous, dict):
            raise CatalogError("previous 必须是角色分类对象")
        # Classification reads local dictionaries only. It neither mutates the
        # pool nor needs the source store to be writable or ComfyUI to be online.
        return web.json_response(catalog.analyze_character(body, previous=previous, reanalyze=reanalyze))

    async def commit_custom_import(request: web.Request) -> web.Response:
        body = await _json_body(request)
        return web.json_response(
            await pool_lifecycle.source("anima", str(body.get("section") or ""), "commit_import",
                body.get("rows"),
                str(body.get("section") or ""),
                body.get("targetGroupIds"),
                str(body.get("bundleName") or ""),
                require_review=True,
            )
        )

    def capabilities(online: bool) -> dict[str, bool]:
        writable = history.available and not history.read_only_reason and not manager.shutting_down
        return {
            "local_read": history.available,
            "local_write": writable,
            "creative_read": creative.available,
            "creative_write": creative.available and not creative.read_only_reason and not manager.shutting_down,
            "environment_reachable": online,
            "generate": (writable and online and not manager.switch.id and not local_only_reason
                         and getattr(client, "generation_capable", True)),
            "idle_shutdown": (shutdown_token is not None and not manager.shutting_down and not exports.busy()
                              and manager.switch.idle()),
        }

    async def status(_: web.Request) -> web.Response:
        try:
            stats = await client.status()
            system = stats.get("system") or {}
            devices = stats.get("devices") or []
            problem = None
            if isinstance(client, ComfyClient):
                try:
                    await client.check_generation()
                except ComfyError as error:
                    if not client.environment_id:
                        raise
                    problem = str(error)
            return web.json_response(
                {
                    "online": True,
                    **manager.switch.describe(export_busy=exports.busy()),
                    "generation_error": "正在切换生成环境，保留本机浏览和编辑" if manager.switch.id else problem,
                    "capabilities": capabilities(True),
                    "environment_id": getattr(client, "environment_id", None),
                    "instance_id": instance_id,
                    "library_id": history.library_id,
                    "version": system.get("comfyui_version", ""),
                    "device": devices[0].get("name", "") if isinstance(devices, list) and devices and isinstance(devices[0], dict) else "",
                }
            )
        except ComfyError as error:
            return web.json_response({"online": False, "error": str(error), "capabilities": capabilities(False),
                                      **manager.switch.describe(export_busy=exports.busy()),
                                      "environment_id": None, "instance_id": instance_id, "library_id": history.library_id})

    async def _lora_inventory_item(filename: Any) -> tuple[dict[str, Any], str]:
        target = str(filename or "")
        if not target:
            raise WorkflowError("filename 不能为空")
        from .workflow import normalize_lora_path

        identity = normalize_lora_path(target).casefold()
        inventory = await lora_library.classifications()
        matches = [
            item
            for item in inventory.get("items") or []
            if normalize_lora_path(item.get("filename")).casefold() == identity
        ]
        if len(matches) != 1:
            raise WorkflowError(f"LoRA 文件不存在: {target}")
        return matches[0], normalize_lora_path(matches[0]["filename"])

    def _public_lora_item(
        item: dict[str, Any], model_profile: str = "anima"
    ) -> dict[str, Any]:
        value = dict(item)
        source_words = value.get("trigger_words") or []
        effective_words, overridden = lora_trigger_overrides.effective(
            value["filename"], source_words, model_profile
        )
        # Trigger overrides remain profile-scoped; they must not rewrite the
        # authoritative classification when editing an unavailable resource.
        value.setdefault("model_profile", model_profile)
        value["source_trigger_words"] = source_words
        value["trigger_words"] = effective_words
        value["trigger_override"] = overridden
        value["default_strength"] = lora_library.default_strength(value["filename"])
        if overridden:
            value["trigger_metadata_available"] = True
        preview = str(value.get("preview") or "")
        value["preview"] = (
            f"/api/loras/preview?{urlencode({'filename': value['filename']})}"
            if preview
            else ""
        )
        return value

    async def loras(request: web.Request) -> web.Response:
        model_profile = request.query.get("model_profile", "anima")
        # Validation happens even when inventory is empty.
        from .model_profiles import normalize_model_profile
        try:
            model_profile = normalize_model_profile(model_profile)
        except ValueError as error:
            raise WorkflowError(str(error)) from error
        inventory = await manager.switch.read(request[SWITCH_EPOCH],
            lambda: lora_library.classifications(refresh=_query_bool(request, "refresh")))
        return web.json_response(_public_loras(inventory, model_profile))

    def _public_loras(inventory: dict, model_profile: str) -> dict:
        inventory_items = inventory.get("items") or []
        public = {
            "items": [],
            "count": 0,
            "source": inventory["source"],
            "manager_url": inventory["manager_url"],
            "instance_id": instance_id,
            "switch_epoch": manager.switch.epoch,
            "read_sequence": next(resource_read_sequence),
            "environment_id": inventory.get("environment_id"),
            "manager_available": inventory.get("manager_available", True),
            "classification_items": inventory_items,
        }
        for item in inventory_items:
            if item.get("model_profile") != model_profile:
                continue
            public["items"].append(_public_lora_item(item, model_profile))
        public["count"] = len(public["items"])
        public["model_profile"] = model_profile
        return public

    async def update_lora_triggers(request: web.Request) -> web.Response:
        body = await _json_body(request)
        from .model_profiles import normalize_model_profile
        try:
            model_profile = normalize_model_profile(body.get("model_profile", "anima"))
        except ValueError as error:
            raise WorkflowError(str(error)) from error
        item, filename = await _lora_inventory_item(body.get("filename"))
        words = await lora_trigger_overrides.set(
            filename, body.get("triggerWords"), model_profile
        )
        value = _public_lora_item({**item, "filename": filename}, model_profile)
        value["trigger_words"] = words
        value["trigger_override"] = True
        return web.json_response(value)

    async def reset_lora_triggers(request: web.Request) -> web.Response:
        from .model_profiles import normalize_model_profile
        try:
            model_profile = normalize_model_profile(
                request.query.get("model_profile", "anima")
            )
        except ValueError as error:
            raise WorkflowError(str(error)) from error
        item, filename = await _lora_inventory_item(request.query.get("filename"))
        await lora_trigger_overrides.delete(filename, model_profile)
        return web.json_response(
            _public_lora_item({**item, "filename": filename}, model_profile)
        )

    async def lora_preview(request: web.Request) -> web.Response:
        filename = request.query.get("filename")
        if not filename:
            raise WorkflowError("filename 不能为空")
        body, content_type, cache_control = await client.lora_preview(filename)
        return web.Response(
            body=body,
            content_type=content_type.split(";", 1)[0],
            headers={"Cache-Control": cache_control},
        )

    async def resources(request: web.Request) -> web.Response:
        try:
            selected_profile = normalize_model_profile(
                request.query.get("model_profile", "anima")
            )
        except ValueError as error:
            raise WorkflowError(str(error)) from error
        inventory = await manager.switch.read(request[SWITCH_EPOCH],
            lambda: resource_service.inventory(refresh=_query_bool(request, "refresh")))
        return web.json_response(_public_resources(inventory, selected_profile))

    def _public_resources(inventory: dict, selected_profile: str) -> dict:
        inventory["instance_id"] = instance_id
        inventory["switch_epoch"] = manager.switch.epoch
        inventory["read_sequence"] = next(resource_read_sequence)
        inventory.setdefault("clips", [])
        inventory.setdefault("vaes", [])
        inventory.setdefault("seedvr2_models", [])
        inventory.setdefault("seedvr2_vaes", [])
        inventory.setdefault("nodes", {})
        inventory.setdefault("plugins", {})
        model_items = inventory["model_items"]
        model_names = list(inventory.get("models", []))
        full_inventory = dict(inventory)
        full_inventory["models"] = model_names
        model_ownership = {
            name: next((profile for profile, names in inventory["profile_models"].items() if name in names), None)
            for name in model_names
        }
        inventory["model_items"] = model_items
        inventory["model_assignments"] = {
            name: model_ownership.get(name) for name in model_names
        }
        inventory["profile_models"] = {
            profile_id: [
                name for name in model_names if model_ownership.get(name) == profile_id
            ]
            for profile_id in MODEL_PROFILE_IDS
        }
        inventory["unassigned_models"] = [
            name for name in model_names if model_ownership.get(name) is None
        ]
        # Preserve the existing compact inventory keys while making the
        # profile-specific model dropdown safe by construction.
        inventory["models"] = list(inventory["profile_models"].get(selected_profile, []))
        inventory["model_profile"] = selected_profile
        profile_details: dict[str, dict[str, Any]] = {}
        for profile_id in MODEL_PROFILE_IDS:
            profile_models = inventory["profile_models"][profile_id]
            profile_inventory = {**full_inventory, "models": profile_models}
            if full_inventory.get("resource_inspection", {}).get("supported"):
                for kind, role in (("clips", "clip"), ("vaes", "vae")):
                    profile_inventory[kind] = [row["name"] for row in inventory["resource_catalog"]
                                               if row["kind"] == kind and f"{profile_id}.{role}" in row["roles"]]
            details = profile_public(profile_id, available=profile_inventory)
            profile_model_name = details["model_name"]
            if profile_id == "moss_image":
                for variant, entry in details["variants"].items():
                    candidates = [item["name"] for item in inventory["resource_catalog"]
                                  if item["kind"] == "models" and item.get("moss_variant") == variant]
                    entry["available"] = bool(candidates)
                    entry["models"] = candidates
                    if candidates:
                        entry["model_name"] = _find_inventory_model_match(entry["model_name"], candidates) or candidates[0]
                sft = details["variants"]["sft"]
                resolved_model_name = sft["model_name"] if sft["available"] else None
            else:
                resolved_model_name = _find_inventory_model_match(profile_model_name, model_names)
            if resolved_model_name not in profile_models:
                resolved_model_name = None
            if resolved_model_name is not None:
                details["model_name"] = resolved_model_name
                if profile_model_name in details["missing"]:
                    details["missing"].remove(profile_model_name)
            # profile_public's basename-aware resource check intentionally
            # works for generic callers. Here ownership and ambiguity must be
            # reflected too: only an exact or unique match in this profile's
            # full inventory makes the default model available. A known but
            # incompatible exact path must never redirect to a subfolder.
            details["available"]["model"] = resolved_model_name is not None
            if not details["available"]["model"] and profile_model_name not in details["missing"]:
                details["missing"].append(profile_model_name)
            profile_details[profile_id] = details
        inventory["model_profile_version"] = MODEL_PROFILE_VERSION
        inventory["model_profiles"] = profile_details
        return inventory

    async def scan_resources(request: web.Request) -> web.Response:
        body = await _json_body(request)
        kind, expected = body.get("kind"), body.get("environment_id")
        if set(body) - {"kind", "environment_id", "instance_id", "model_profile", "switch_epoch"} or kind not in RESOURCE_KINDS:
            raise WorkflowError("只能扫描 models 或 loras 本地资源")
        if not isinstance(expected, str) or not expected.strip() or len(expected) > 512:
            raise WorkflowError("请先读取当前生成环境的资源清单")
        epoch = body.get("switch_epoch", 0)
        if body.get("instance_id") != instance_id or type(epoch) is not int or epoch != request[SWITCH_EPOCH]:
            return web.json_response({"error": "工作台已变化，请重新读取资源清单", "kind": kind,
                                      "code": "scan_environment_changed"}, status=409)
        try:
            profile = normalize_model_profile(body.get("model_profile", "anima"))
        except ValueError as error:
            raise WorkflowError(str(error)) from error
        try:
            inventory = await manager.switch.read(epoch, lambda: resource_service.scan(kind, expected, lora_library))
        except BatchConflict as error:
            return web.json_response({"error": str(error), "code": "scan_environment_changed", "kind": kind}, status=409)
        except ComfyError as error:
            code = error.code if isinstance(error, ResourceScanError) else "scan_failed"
            status = {"scan_timeout": 504, "scan_environment_changed": 409, "scan_busy": 409,
                      "scan_cancelled": 409, "scan_unavailable": 503}.get(code, 502)
            return web.json_response({"error": str(error), "code": code, "kind": kind}, status=status)
        public = _public_loras(inventory, profile) if kind == "loras" else _public_resources(inventory, profile)
        return web.json_response({"kind": kind, "status": "success", "environment_id": expected,
                                  "instance_id": instance_id, "switch_epoch": epoch, "inventory": public})

    async def resource_ownership(request: web.Request) -> web.Response:
        kind = request.query.get("kind", "models")
        if kind not in RESOURCE_KINDS:
            raise WorkflowError("kind 必须是 models 或 loras")
        refresh = _query_bool(request, "refresh")
        if kind == "loras":
            classified = await manager.switch.read(request[SWITCH_EPOCH],
                lambda: lora_library.classifications(refresh=refresh))
            items = classified["items"]
        else:
            classified = await manager.switch.read(request[SWITCH_EPOCH],
                lambda: resource_service.inventory(refresh=refresh))
            items = classified["model_items"]
            if classified.get("classification_error") and not classified.get("resource_inspection", {}).get("supported"):
                raise ComfyError(classified["classification_error"])
        return web.json_response(
            {
                "kind": kind,
                "source": classified["source"],
                "manager_url": classified["manager_url"],
                "instance_id": instance_id,
                "switch_epoch": manager.switch.epoch,
                "read_sequence": next(resource_read_sequence),
                "environment_id": classified.get("environment_id"),
                "manager_available": classified.get("manager_available", True),
                "items": items,
                "unassigned": [item for item in items if item["model_profile"] is None],
                "assignments": {
                    item["name"]: item["model_profile"] for item in items
                },
            }
        )

    async def update_resource_ownership(request: web.Request) -> web.Response:
        return web.json_response(
            {"error": "旧版归属接口已停用。请在“模型用途 / LoRA 分类”中指定用途，或使用 ComfyUI-Lora-Manager 编辑补充信息。",
             "code": "classification_managed_by_lora_manager"},
            status=410,
        )

    def preset_public(item: dict[str, Any]) -> dict[str, Any]:
        return {**item, "cover_url": style_preset_covers.url(item.get("cover_id"))}

    def presets_public(payload: dict[str, Any]) -> dict[str, Any]:
        return {**payload, "items": [preset_public(item) for item in payload.get("items", [])]}

    async def list_style_presets(request: web.Request) -> web.Response:
        return web.json_response(presets_public(style_presets.list(request.query.get("model_profile"))))

    async def create_style_preset(request: web.Request) -> web.Response:
        body = await _json_body(request)
        item = await style_preset_covers.mutate(style_presets.create, body, payload=body)
        return web.json_response(preset_public(item), status=201)

    async def update_style_preset(request: web.Request) -> web.Response:
        body = await _json_body(request)
        item = await style_preset_covers.mutate(
            style_presets.update, request.match_info["preset_id"], body, payload=body
        )
        return web.json_response(preset_public(item))

    async def delete_style_preset(request: web.Request) -> web.Response:
        style_presets.ensure_writable()
        style_presets.get(request.match_info["preset_id"], request.query.get("model_profile"))
        if not await style_preset_covers.mutate(style_presets.delete, request.match_info["preset_id"]):
            raise KeyError(request.match_info["preset_id"])
        return web.json_response({"deleted": True})

    async def resolve_style_preset(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) - {"settings", "model_profile"} or not isinstance(body.get("settings"), dict):
            raise WorkflowError("应用预设需要 settings 对象及可选的 model_profile")
        return web.json_response(style_presets.resolve(
            request.match_info["preset_id"], body["settings"], body.get("model_profile")
        ))

    async def list_style_preset_groups(request: web.Request) -> web.Response:
        payload = style_presets.list(request.query.get("model_profile"))
        return web.json_response({"groups": payload["groups"], "model_profile": payload["model_profile"]})

    async def create_style_preset_group(request: web.Request) -> web.Response:
        return web.json_response(await style_presets.create_group(await _json_body(request)), status=201)

    async def update_style_preset_group(request: web.Request) -> web.Response:
        return web.json_response(await style_presets.update_group(
            request.match_info["group_id"], await _json_body(request)
        ))

    async def delete_style_preset_group(request: web.Request) -> web.Response:
        if not await style_presets.delete_group(request.match_info["group_id"], request.query.get("model_profile")):
            raise KeyError(request.match_info["group_id"])
        return web.json_response({"deleted": True})

    async def batch_style_presets(request: web.Request) -> web.Response:
        result = await style_preset_covers.mutate(style_presets.batch, await _json_body(request))
        return web.json_response(presets_public(result))

    async def upload_style_preset_cover(request: web.Request) -> web.Response:
        style_presets.ensure_writable()
        body, _, crop = await read_uploaded_fields(request, allow_crop=True)
        return web.json_response(await style_preset_covers.add(body, crop), status=201)

    async def style_preset_cover(request: web.Request) -> web.Response:
        asset_id = request.match_info["asset_id"]
        body = await style_preset_covers.read(asset_id)
        return web.Response(body=body, content_type="image/webp", headers={
            "Cache-Control": "private, max-age=31536000, immutable", "ETag": f'"{asset_id}"',
            "X-Content-Type-Options": "nosniff",
        })

    async def list_prompt_rules(request: web.Request) -> web.Response:
        return web.json_response(prompt_rules.list(request.query.get("model_profile", "anima")))

    async def create_prompt_rule(request: web.Request) -> web.Response:
        body = await _json_body(request)
        profile = body.pop("model_profile", "anima")
        return web.json_response(
            await prompt_rules.create(body, model_profile=profile), status=201
        )

    async def update_prompt_rule(request: web.Request) -> web.Response:
        body = await _json_body(request)
        profile = body.pop("model_profile", "anima")
        return web.json_response(
            await prompt_rules.update(
                request.match_info["rule_id"], body, model_profile=profile
            )
        )

    async def delete_prompt_rule(request: web.Request) -> web.Response:
        rule_id = request.match_info["rule_id"]
        if not await prompt_rules.delete(rule_id, model_profile=request.query.get("model_profile", "anima")):
            raise KeyError(rule_id)
        return web.json_response({"deleted": True})

    async def normalize_prompts(request: web.Request) -> web.Response:
        body = await _json_body(request)
        unknown = set(body) - {"fields", "managedTriggers", "model_profile", "workbench", "prompt_source"}
        if unknown:
            raise WorkflowError(f"提示词规范请求包含未知参数: {', '.join(sorted(unknown))}")
        try:
            profile = normalize_model_profile(body.get("model_profile", "anima"))
        except ValueError as error:
            raise WorkflowError(str(error)) from error
        result = prompt_rules.normalize_fields(
            body.get("fields"), body.get("managedTriggers", []), model_profile=profile,
            moss_tag_pool=body.get("workbench") == "random" and body.get("prompt_source", "anima_tags") == "anima_tags",
        )
        result["model_profile"] = profile
        return web.json_response(result)

    async def validate_resource_ownership(settings: dict[str, Any], *, validate_model: bool = True, refresh: bool = True) -> None:
        """Reject stale or cross-profile model/LoRA selections at the API edge."""
        try:
            profile = normalize_model_profile(settings.get("model_profile", "anima"))
        except ValueError as error:
            raise WorkflowError(str(error)) from error
        # Submission must observe plugin edits/disconnection even when a list
        # request populated the short-lived display cache moments earlier.
        if validate_model:
            inventory = await resource_service.inventory(refresh=refresh)
            classifications = {item["name"]: item for item in inventory["model_items"]}
            model_names = list(classifications)
            model_owners = {name: item["model_profile"] for name, item in classifications.items()}
            model_name = settings.get("model_name") or model_profile_defaults(profile)["model_name"]
            settings["model_name"] = _resolve_owned_model(
                model_name, model_names, model_owners, profile, classifications
            )

        active = active_lora_pipelines(validate_settings(settings))
        stacks = []
        if "primary" in active:
            stacks.extend(settings.get("loras") or [])
        if "secondary" in active:
            stacks.extend((settings.get("single") or {}).get("loras_secondary") or [])
        lora_items = [item for item in stacks if isinstance(item, dict) and item.get("enabled")]
        if not lora_items:
            return
        lora_inventory = await lora_library.classifications(refresh=refresh)
        available = {item["name"].casefold(): item for item in lora_inventory["items"]}
        for item in lora_items:
            name = normalize_lora_path(item.get("filename"))
            classified = available.get(name.casefold())
            if classified is None:
                raise WorkflowError(f"LoRA 不存在于当前 ComfyUI 清单: {name}")
            if classified.get("model_profile") != profile or classified.get("classification_status") not in (None, "recognized"):
                reason = classified.get("classification_reason") or "请在资源库查看识别依据和当前用途"
                raise WorkflowError(f"LoRA 不适用于 {profile} 档案: {name}；{reason}")

    async def resolve_generation_settings(raw: dict[str, Any], *, refresh: bool = False,
                                          frozen_spectrum: dict | None = None,
                                          default_fields: frozenset[str] = frozenset(),
                                          submission: dict[str, Any] | None = None,
                                          prepare_model: bool = False, model_load=None) -> dict[str, Any]:
        settings = validate_settings(raw)
        if raw.get("model_name"):
            settings["model_name"] = raw["model_name"]
        try:
            native_modules = [name for name in ("nvidia", "dlss") if settings["upscalers"].get(name, {}).get("enabled")]
            if settings.get("pipeline_version", 2) < 3 and "nvidia" in native_modules and "dlss" not in native_modules:
                native_modules.append("dlss")
            inventory = await resource_service.inventory(refresh=refresh, modules=native_modules)
        except ComfyError as error:
            return {"version": 1, "effective_settings": settings, "replacements": [], "ready": False,
                    "issues": [{"module": "connection", "field": "", "code": "inventory_unavailable", "message": str(error)}]}
        resolution = resource_service.resolve(settings, inventory, frozen_spectrum=frozen_spectrum, default_fields=default_fields)
        effective = resolution["effective_settings"]
        issues = resolution["issues"]
        try:
            await validate_resource_ownership(effective, validate_model=False, refresh=refresh)
        except (WorkflowError, ComfyError) as error:
            issues.append({"module": "loras", "field": "loras", "code": "lora_unavailable", "message": str(error)})
        if prepare_model and not issues:
            plan = await plan_model(client, resolution, inventory["environment_id"])
            resolution["model_load"] = plan
            model_load = model_attempt(plan, "admission")
        await resource_service.verify_workflow(templates, resolution, inventory, submission=submission, model_load=model_load)
        try:
            legacy_issues = await manager.resource_issues(effective, inventory=inventory)
        except ComfyError as error:
            legacy_issues = [{"type": "inventory", "name": str(error), "label": "资源检查"}]
        modules = {"model": "base", "clip": "base", "vae": "base", "sampler": "base", "scheduler": "base",
                   "lora": "loras", "lora_node": "loras", "input_image": "base", "upscale_model": "pixel_hires",
                   "post_scheduler": "post_sampler", "second_sampler": "post_sampler", "second_scheduler": "post_sampler",
                   "dual_sampler": "base_dual", "dual_scheduler": "base_dual"}
        for issue in legacy_issues:
            kind = issue["type"]
            if settings["model_profile"] == "moss_image" and issue["name"] == "SpectrumMOSSImageAdaptive" and kind in {"single_parameter", "sampling_parameter"}:
                # The resolver checked the actual submission values, including any frozen historical overrides.
                continue
            module = modules.get(kind, next((key for key in ("seedvr2", "face_refine", "pixel_hires", "latent", "post_sampler", "nvidia", "dlss") if kind.startswith(key)), "base"))
            if module == "base":
                for label, owner in (("像素", "pixel_hires"), ("SeedVR2", "seedvr2"), ("脸部", "face_refine"),
                                     ("整图后", "post_sampler"), ("潜空间", "latent"), ("NVIDIA DLSS", "dlss"),
                                     ("DLSS", "dlss"), ("NVIDIA", "nvidia"), ("双采样", "base_dual"),
                                     ("第一阶段", "base_dual"), ("第二阶段", "base_dual")):
                    if issue["label"].startswith(label):
                        module = owner
                        break
            label = issue["label"]
            message = f"{label}{'' if label.endswith('不可用') else '不可用'}：{issue['name']}"
            resource_name = str(issue["name"]).split("=", 1)[-1] if kind in {"single_parameter", "sampling_parameter"} else str(issue["name"])
            # The resolver owns model/node diagnostics. Keep parameter and
            # legacy-only checks without showing the same missing resource twice.
            if not any(
                (item["field"] == "nodes." + resource_name and item["code"] == "missing_node")
                or (item["module"] == module and (item["message"].endswith("：" + resource_name)
                    or kind in {"model", "clip", "vae", "seedvr2", "seedvr2_vae", "upscale_model"}))
                for item in issues
            ):
                issues.append({"module": module, "field": kind, "code": "unavailable", "message": message})
        resolution["ready"] = not issues
        return resolution

    async def resolve_resources_request(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) - {"settings", "default_fields"} or not isinstance(body.get("settings"), dict):
            raise WorkflowError("请求必须包含 settings 对象")
        defaults = body.get("default_fields", [])
        if not isinstance(defaults, list) or not all(isinstance(field, str) and field in RESOURCE_FIELDS for field in defaults):
            raise WorkflowError("待初始化的资源字段无效")
        result = await manager.switch.read(request[SWITCH_EPOCH],
            lambda: resolve_generation_settings(body["settings"], default_fields=frozenset(defaults)))
        return web.json_response(result)

    async def resource_usage(request: web.Request) -> web.Response:
        if request.method == "GET":
            return web.json_response(resource_usages.public())
        resource_usages.ensure_writable()
        body = await _json_body(request)
        deleting = request.method == "DELETE"
        required = {"kind", "name"} if deleting else {"kind", "name", "roles", "fingerprint"}
        optional = {"usage_token", "fingerprint"} if deleting else {"usage_token", "confirm_conflict", "carry"}
        if not required <= body.keys() or body.keys() - required - optional:
            raise WorkflowError("请提供当前模型的类型、名称和用途信息")
        for field in ("kind", "name", "usage_token", "fingerprint"):
            if field in body and not isinstance(body[field], str):
                raise WorkflowError("模型类型、名称和文件身份必须是字符串")
        if any(type(body.get(field, False)) is not bool for field in ("confirm_conflict", "carry")):
            raise WorkflowError("用途确认状态无效")
        if body["kind"] == "loras":
            candidates = (await lora_library.classifications(refresh=True))["items"]
        else:
            candidates = (await resource_service.inventory(refresh=True))["resource_catalog"]
        matches = [row for row in candidates if row["kind"] == body["kind"] and row["name"] == body["name"]]
        if len(matches) != 1 or "fingerprint" in body and body["fingerprint"] != matches[0]["fingerprint"]:
            raise WorkflowError("模型文件已变化或无法确认身份，请刷新后重试")
        item = matches[0]
        if not item.get("can_assign"):
            raise WorkflowError("文件已损坏、加载名称不唯一或无法核对所属环境")
        if getattr(client, "environment", None) is not None:
            await client.verify_environment(item["environment_id"])
        if deleting:
            await resource_usages.remove_usage(body["kind"], body["name"], item=item, fingerprint=body.get("fingerprint"),
                                               usage_token=body.get("usage_token"))
            return web.json_response({"deleted": True})
        result = await resource_usages.set_usage(body["kind"], body["name"], body["roles"], body["fingerprint"],
                                                item=item, usage_token=body.get("usage_token"),
                                                confirm_conflict=body.get("confirm_conflict", False), carry=body.get("carry", False))
        return web.json_response(result)

    async def hydrate_single_triggers(settings: dict[str, Any]) -> int | None:
        if settings.get("workbench") != "single":
            return
        single = settings.setdefault("single", {})
        primary = [item for item in settings.get("loras", []) if isinstance(item, dict) and item.get("enabled")]
        secondary = [item for item in single.get("loras_secondary", []) if isinstance(item, dict) and item.get("enabled")]
        validated = validate_settings(settings)
        active = active_lora_pipelines(validated)
        restored = validated["single"].get("restored_lora_triggers", {})
        if not primary:
            settings["lora_managed_triggers"] = []
        if not secondary:
            single["secondary_managed_triggers"] = []
        if not (("primary" in active and primary) or ("secondary" in active and secondary)):
            return
        lookup = {}
        revision = None
        if any(stack and name in active and name not in restored for name, stack in (("primary", primary), ("secondary", secondary))):
            revision = lora_trigger_overrides.revision
            inventory = await lora_library.classifications(refresh=True)
            lookup = {normalize_lora_path(item.get("filename") or item.get("name")).casefold(): item for item in inventory["items"]}
        profile = settings.get("model_profile", "anima")
        for name, selected, target, key in (("primary", primary, settings, "lora_managed_triggers"), ("secondary", secondary, single, "secondary_managed_triggers")):
            if name not in active:
                continue
            if name in restored:
                target[key] = list(restored[name]["words"])
                continue
            words = []
            for selection in selected:
                item = lookup.get(normalize_lora_path(selection.get("filename")).casefold())
                if item:
                    public = _public_lora_item(item, profile)
                    for word in public.get("trigger_words") or []:
                        if isinstance(word, str) and word.strip() and word.casefold() not in {value.casefold() for value in words}:
                            words.append(word.strip())
            target[key] = words
        return revision

    async def normalize_settings(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) != {"settings"} or not isinstance(body["settings"], dict):
            raise WorkflowError("请求必须包含 settings 对象")
        # This endpoint is deliberately offline and read-only. In particular,
        # it must not hydrate triggers, check resources or modify a snapshot.
        return web.json_response({"settings": validate_settings(body["settings"], for_editing=True)})

    async def start_batch(request: web.Request) -> web.Response:
        history.ensure_writable()
        body = await _json_body(request)
        submitted = BatchRequest.take(body, "generation")
        async with manager.requests.admission:
            existing = await manager.recall(submitted)
            if existing is not None:
                return web.json_response({**existing, "recalled": True}, status=201)
            require_session(request)
            submitted.validate(catalog)
            return await submit_batch(request, body, submitted=submitted)

    async def launcher_test_generation(request: web.Request) -> web.Response:
        history.ensure_writable()
        body = await _json_body(request)
        profile = normalize_model_profile(body.get("model_profile"))
        if (set(body) - {"model_profile", "moss_variant"}
                or ("moss_variant" in body and (profile != "moss_image" or body["moss_variant"] not in ("sft", "base")))):
            raise WorkflowError("请选择有效的模型档案。")
        return await submit_batch(request, {
            "model_profile": profile, "workbench": "single", "base_mode": "normal",
            **({"moss_variant": body["moss_variant"]} if "moss_variant" in body else {}),
            "width": 512, "height": 512, "steps": 4, "count": 1,
            "pipeline_version": startup_defaults["pipeline_version"],
            "single": {"positive_prompt": "A red apple on a wooden table"},
            "upscalers": {key: {"enabled": False} for key in startup_defaults["upscalers"]},
        }, only_if_idle=True)

    async def batch_result(request: web.Request) -> web.Response:
        return web.json_response(await history.batch_result(request.match_info["batch_id"]))

    async def submit_batch(request: web.Request, body: dict[str, Any], *, only_if_idle: bool = False,
                           submitted: BatchRequest | None = None) -> web.Response:
        manager.switch.require_current(request[SWITCH_EPOCH])
        confirmations = request.headers.getall("X-Atelier-Confirm-Model", [])
        if len(confirmations) > 1:
            raise WorkflowError("只能提交一次主模型风险确认")
        if local_only_reason:
            raise ComfyError(local_only_reason)
        if "model_profile" in body:
            body["model_profile"] = normalize_model_profile(body["model_profile"])
        editor_replacements = body.pop("resource_replacements", [])
        if not isinstance(editor_replacements, list) or len(editor_replacements) > 32:
            raise WorkflowError("resource_replacements 必须是最多 32 项的数组")
        valid_replacements = []
        resource_fields = RESOURCE_FIELDS | {"clip_type"}
        for replacement in editor_replacements:
            if (not isinstance(replacement, dict) or not {"module", "field", "from", "to"} <= set(replacement)
                    or set(replacement) - {"module", "field", "from", "to", "reason"}
                    or any(not isinstance(value, str) or len(value) > 2048 for value in replacement.values())
                    or replacement["field"] not in resource_fields):
                raise WorkflowError("模型替换记录无效")
            current: Any = body
            for part in replacement["field"].split("."):
                current = current.get(part) if isinstance(current, dict) else None
            if current == replacement["to"] and replacement["from"] != replacement["to"]:
                valid_replacements.append(replacement)
        seeds = body.pop("seeds", None)  # 复现历史图片时携带固定种子,不属于 settings
        if resource_paths is not None:
            supplied = body
            launch_defaults = startup_defaults
            if "model_profile" in supplied:
                try:
                    profile_defaults = model_profile_defaults(supplied["model_profile"])
                except ValueError as error:
                    raise WorkflowError(str(error)) from error
                if profile_defaults["model_profile"] != startup_defaults["model_profile"]:
                    for key in ("model_name", "clip_name", "vae_name"):
                        profile_defaults[key] = templates.resource_paths.get(profile_defaults[key], profile_defaults[key])
                    launch_defaults = {**startup_defaults, **profile_defaults}
            body = {**launch_defaults, **supplied}
            if body.get("model_profile") == "moss_image":
                if "model_name" not in supplied:
                    body.pop("model_name", None)
                if "base_mode" not in supplied:
                    body["base_mode"] = "normal"
            # Only a submitted version chooses interpretation. Fresh launcher
            # defaults must not hide legacy nested stage settings before validation.
            body["pipeline_version"] = supplied.get("pipeline_version", 5 if body.get("model_profile") == "moss_image" else 2)
            # These fields depend on the submitted mode and legacy values.
            # Launcher defaults must not hide their absence before migration.
            for key in ("steps", "cfg", "sampler_name", "scheduler", "dual", "single", "krea_variance", "upscalers",
                        "count", "female_count", "male_count"):
                if key not in supplied:
                    body.pop(key, None)
        body = generation_settings(body)
        requested_model_name = body.get("model_name")
        authored_artist = body.get("manual_artist")
        # The editor submits its source version. New defaults choose the
        # current version explicitly; legacy drafts keep their original graph.
        body = validate_settings(body)
        if authored_artist is not None and body["workbench"] == "random" and (
            body["model_profile"] == "anima" or body["model_profile"] == "moss_image" and body["prompt_source"] == "anima_tags"
        ):
            body["manual_artist"] = authored_artist.strip()
        await client.status()
        if requested_model_name:
            body["model_name"] = requested_model_name
        trigger_revision = await hydrate_single_triggers(body)
        manager.switch.require_current(request[SWITCH_EPOCH])
        state = await manager.start(body, seeds=seeds, resource_resolution={"replacements": valid_replacements},
                                    only_if_idle=only_if_idle, request=submitted, trigger_revision=trigger_revision,
                                    model_confirmation=confirmations[0] if confirmations else "")
        return web.json_response(state, status=201)

    async def read_uploaded_fields(request: web.Request, *, allow_crop: bool = False) -> tuple[bytes, str, Any]:
        if request.content_type != "multipart/form-data":
            raise WorkflowError("请以 multipart image 字段上传图片")
        if request.content_length is not None and request.content_length > request.client_max_size:
            raise web.HTTPRequestEntityTooLarge(max_size=request.client_max_size, actual_size=request.content_length)
        found = None
        crop = None
        fields = set()
        try:
            stream = LimitedMultipartStream(request.content, request.client_max_size)
            reader = MultipartReader(request.headers, stream)
            async for part in reader:
                allowed = {"image", "crop"} if allow_crop else {"image"}
                if not isinstance(part, BodyPartReader) or part.name not in allowed or part.name in fields:
                    raise WorkflowError("上传请求字段无效或重复")
                fields.add(part.name)
                data = bytearray()
                limit = MAX_IMAGE_BYTES if part.name == "image" else 4096
                while chunk := await part.read_chunk():
                    if len(data) + len(chunk) > limit:
                        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data) + len(chunk))
                    data.extend(chunk)
                if part.name == "image":
                    found = (bytes(data), part.filename or "image")
                else:
                    try:
                        crop = strict_json_loads(bytes(data).decode("utf-8"))
                    except (UnicodeError, ValueError) as error:
                        raise WorkflowError("封面裁切 JSON 无效") from error
            # MultipartReader may stop before the optional MIME epilogue.
            # Account for that tail too, including bodies without a length.
            while await stream.read(64 * 1024):
                pass
        except WorkflowError:
            raise
        except (ValueError, AssertionError, EOFError, RuntimeError, BadHttpMessage) as error:
            raise WorkflowError("上传 multipart 数据无效") from error
        if found is None:
            raise WorkflowError("缺少 image 文件")
        return *found, crop

    async def read_uploaded_image(request: web.Request) -> tuple[bytes, str]:
        body, filename, _ = await read_uploaded_fields(request)
        return body, filename

    async def upload_input_image(request: web.Request) -> web.Response:
        found = await read_uploaded_image(request)
        result = await imported_images.add("input", found[0], filename=found[1])
        return web.json_response(result, status=201)

    async def upload_prompt_image(request: web.Request) -> web.Response:
        found = await read_uploaded_image(request)
        result = await imported_images.add("prompt", found[0], filename=found[1])
        return web.json_response(result, status=201)

    async def lease_prompt_images(request: web.Request) -> web.Response:
        body = await _json_body(request)
        return web.json_response(await imported_images.prompt_cache.lease(request.match_info["client_id"], body))

    async def prompt_image_metadata(request: web.Request) -> web.Response:
        return web.json_response(await imported_images.read("prompt", request.match_info["asset_id"]))

    async def prompt_image_content(request: web.Request) -> web.Response:
        content = await imported_images.read_bytes("prompt", request.match_info["asset_id"])
        return web.Response(body=content, content_type="image/png")

    async def input_image_from_history(request: web.Request) -> web.Response:
        body = await _json_body(request)
        image_id = body.get("image_id")
        if set(body) - {"image_id", "artwork"} or type(image_id) is not int:
            raise WorkflowError("image_id 必须为有效作品 ID")
        image_id = _image_id(image_id)
        record = await history.get_image_file(image_id)
        require_reference(record, body.get("artwork"))
        content, _ = await read_original(client, record)
        require_reference(await history.get_image_file(image_id), record["artwork_ref"])
        result = await imported_images.add("input", content, filename=record["filename"], source_image_id=image_id)
        return web.json_response(result, status=201)

    async def input_image_from_prompt(request: web.Request) -> web.Response:
        body = await _json_body(request)
        image_id = body.get("image_id")
        if set(body) != {"image_id"} or not isinstance(image_id, str):
            raise WorkflowError("image_id 必须为有效反推图片 ID")
        result = await imported_images.adopt_prompt(image_id)
        return web.json_response(result, status=201)

    async def input_image_metadata(request: web.Request) -> web.Response:
        return web.json_response(await imported_images.read("input", request.match_info["asset_id"]))

    async def input_image_content(request: web.Request) -> web.Response:
        content = await imported_images.read_bytes("input", request.match_info["asset_id"])
        return web.Response(body=content, content_type="image/png")

    async def prepared_input(request: web.Request) -> web.Response:
        try:
            width, height = canvas_size(int(request.query["width"]), int(request.query["height"]))
        except (KeyError, ValueError) as error:
            raise WorkflowError("预览需要有效的画布宽高") from error
        content = await imported_images.prepare(request.match_info["asset_id"], width, height,
                                                request.query.get("resize_mode", "crop"))
        return web.Response(body=content, content_type="image/png")

    async def convert_moss_layout(request: web.Request) -> web.Response:
        body = await _json_body(request)
        width, height = canvas_size(body.get("width"), body.get("height"))
        if body.get("operation") == "import":
            return web.json_response(import_layout(body.get("layout"), width, height))
        if body.get("operation") == "export":
            caption = body.get("caption", "")
            return web.json_response({"layout": export_layout(body.get("layout"), caption, width, height),
                                      "caption": caption})
        raise WorkflowError("布局转换操作必须为 import 或 export")

    async def prompt_assistant_options(request: web.Request) -> web.Response:
        kind = request.query.get("kind", "rewrite")
        if kind != "reverse":
            return web.json_response(await manager.prompt_assistant.options(kind))
        vision = await manager.prompt_assistant.options(kind)
        # New clients load the ComfyUI tagger separately. Keep the combined response for older clients.
        tagger = await manager.prompt_tagger.options() if _query_bool(request, "include_tagger", True) else None
        return web.json_response({**vision, "methods": {
            "metadata": {"available": True, "reason": ""},
            "vision": {"available": vision["available"], "reason": vision["reason"]},
            **({"tagger": tagger} if tagger is not None else {}),
        }})

    async def prompt_tagger_options(_: web.Request) -> web.Response:
        return web.json_response(await manager.prompt_tagger.options())

    async def create_prompt_job(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if body.get("kind") == "rewrite":
            return web.json_response(await manager.start_rewrite(body), status=201)
        if body.get("kind") == "reverse":
            if body.get("method") == "tagger":
                manager.switch.require_current(request[SWITCH_EPOCH])
            return web.json_response(await manager.start_reverse(body), status=201)
        if set(body) - {"settings", "force"} or not isinstance(body.get("settings"), dict) or not isinstance(body.get("force", False), bool):
            raise WorkflowError("提示词预览需要 settings 对象及可选 force 布尔值")
        validate_settings(body["settings"])
        await hydrate_single_triggers(body["settings"])
        result = await manager.start_prompt_preview(body["settings"], force=body.get("force", False))
        return web.json_response(result, status=201)

    async def get_prompt_job(request: web.Request) -> web.Response:
        return web.json_response(manager.prompt_job_snapshot(await manager.prompt_jobs.get(request.match_info["job_id"])))

    async def cancel_prompt_job(request: web.Request) -> web.Response:
        return web.json_response(await manager.cancel_prompt_preview(request.match_info["job_id"]))

    async def current_batch(_: web.Request) -> web.Response:
        return web.json_response({"batch": manager.snapshot(), "queue": manager.queue_snapshot(),
                                  "recovery": manager.recovery, "ai_busy": manager.ai_queue.busy(),
                                  "instance_id": instance_id, "library_id": history.library_id,
                                  **manager.switch.describe(export_busy=exports.busy())})

    async def stop_batch(request: web.Request) -> web.Response:
        state = await manager.request_stop(
            request.match_info["batch_id"],
            clear_queue=_query_bool(request, "clearQueue", True),
        )
        return web.json_response({"batch": state, "queue": manager.queue_snapshot()})

    async def recover_batch(request: web.Request) -> web.Response:
        action = request.match_info["action"]
        batch_id = request.match_info["batch_id"]
        if action == "check":
            await manager.resume_service.check(batch_id)
            return await current_batch(request)
        body = await _json_body(request)
        replacement = body.get("attempt_id") if action == "replace" else None
        if action == "replace" and (not isinstance(replacement, str) or not replacement):
            raise BatchConflict("请选择需要补图的原尝试")
        manager.switch.require_current(request[SWITCH_EPOCH])
        status = await manager.resume_service.resume(batch_id, body.get("revision"), replacement=replacement)
        return web.json_response(status, status=201)

    async def remove_queued_batch(request: web.Request) -> web.Response:
        entry = next((item for item in manager.queue if item["queue_id"] == request.match_info["queue_id"]), None)
        if entry and entry.get("kind") == "prompt_preview":
            await manager.cancel_prompt_preview(entry["job_id"])
            return web.json_response({"queue": manager.queue_snapshot()})
        if not await manager.remove_queued(request.match_info["queue_id"]):
            raise KeyError(request.match_info["queue_id"])
        return web.json_response({"queue": manager.queue_snapshot()})

    async def batch_preview(request: web.Request) -> web.Response:
        preview = manager.preview
        owner = manager.preview_metadata
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if preview is None:
            return web.Response(status=204, headers=headers)
        for key in ("batch_id", "prompt_id", "node_id"):
            if key in request.query and (owner is None or request.query[key] != owner[key]):
                return web.Response(status=204, headers=headers)
        if "epoch" in request.query and (owner is None or request.query["epoch"] != str(owner.get("epoch"))):
            return web.Response(status=204, headers=headers)
        if owner is not None:
            state = manager.state or {}
            if (owner["batch_id"] != state.get("id") or owner["prompt_id"] != state.get("prompt_id")
                    or owner["epoch"] != state.get("preview_epoch")
                    or state.get("stage") != "generating" or state.get("status") not in ("running", "stopping")):
                return web.Response(status=204, headers=headers)
            headers.update({"X-Preview-Batch-Id": owner["batch_id"], "X-Preview-Prompt-Id": owner["prompt_id"],
                            "X-Preview-Node-Id": owner["node_id"], "X-Preview-Epoch": str(owner["epoch"])})
        seq, content_type, body = preview
        headers["X-Preview-Id"] = str(seq)
        return web.Response(body=body, content_type=content_type, headers=headers)

    def collection_response(payload: dict, *, status: int = 200) -> web.Response:
        collection = f"{history.library_id}.{instance_id}" if history.library_id else None
        return web.json_response({**payload, "collection_id": collection}, status=status)

    def require_collection(request: web.Request, *, deleting: bool = False) -> None:
        history.ensure_writable()
        # A selection is valid across restarts of the same library. Deleting
        # an entire folder requires a current view of its affected members.
        headers = request.headers.getall("X-Atelier-Collection", [])
        token = headers[0] if len(headers) == 1 else ""
        if (not re.fullmatch(r"[a-f0-9]{32}\.[a-f0-9]{32}", token)
                or token[:32] != history.library_id or (deleting and token[33:] != instance_id)):
            raise ArtworkCollectionConflict("请刷新当前资料库的作品收藏后再操作")

    async def list_artwork_folders(_: web.Request) -> web.Response:
        return collection_response(await history.list_artwork_folders())

    async def create_artwork_folder(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) != {"name"}:
            raise WorkflowError("收藏夹只接受 name")
        require_collection(request)
        return collection_response(await history.create_artwork_folder(body["name"]), status=201)

    async def rename_artwork_folder(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) != {"name"}:
            raise WorkflowError("收藏夹只接受 name")
        require_collection(request)
        return collection_response(await history.rename_artwork_folder(request.match_info["folder_id"], body["name"]))

    async def delete_artwork_folder(request: web.Request) -> web.Response:
        require_collection(request, deleting=True)
        return collection_response(await history.delete_artwork_folder(request.match_info["folder_id"]))

    async def reorder_artwork_folders(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) != {"folder_ids"}:
            raise WorkflowError("收藏夹排序只接受 folder_ids")
        require_collection(request)
        return collection_response(await history.reorder_artwork_folders(body["folder_ids"]))

    async def update_artwork_members(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) - {"artworks"} != {"image_ids", "folder_ids", "action"}:
            raise WorkflowError("收藏请求需要 image_ids、artworks、folder_ids 和 action")
        require_collection(request)
        return collection_response(await history.update_artwork_memberships(
            body["image_ids"], body["folder_ids"], body["action"], artworks=body.get("artworks") or {},
        ))

    async def read_artwork_members(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) != {"image_ids"}:
            raise WorkflowError("收藏归属查询只接受 image_ids")
        return collection_response(await history.read_artwork_memberships(body["image_ids"]))

    async def list_history(request: web.Request) -> web.Response:
        try:
            page = int(request.query.get("page", "1"))
            limit = int(request.query.get("limit", "24"))
        except ValueError as error:
            raise WorkflowError("分页参数无效") from error
        if max(0, page - 1) * min(60, max(1, limit)) > SQLITE_MAX_INTEGER:
            raise WorkflowError("分页参数超出有效范围")
        before_id = None
        if "before_id" in request.query:
            raw_before_id = request.query["before_id"]
            if not raw_before_id.isascii() or not raw_before_id.isdecimal():
                raise WorkflowError("before_id 必须为正整数图片 ID")
            try:
                before_id = int(raw_before_id)
            except ValueError as error:
                raise WorkflowError("before_id 必须为正整数图片 ID") from error
            if not 1 <= before_id <= 2**63 - 1:
                raise WorkflowError("before_id 必须为正整数图片 ID")
        workbench = request.query.get("workbench") or None
        if workbench not in {None, "random", "single"}:
            raise WorkflowError("workbench 必须为 random 或 single")
        folder_id = request.query.get("folder_id")
        if folder_id is not None and before_id is not None:
            raise WorkflowError("收藏夹按收藏时间分页，不能与 before_id 同时使用")
        filter_args: dict[str, Any] = {}
        revision = None
        if "q" in request.query or "content_filters" in request.query:
            filters = parse_content_filters(request.query.get("content_filters"))
            resolved, revision = await history_filters.resolve(filters, request.query.get("group_revision"))
            filter_args = {"q": validate_query(request.query.get("q", "")), "content_filter": resolved}
        records = await history.list_images(page, limit, workbench, before_id=before_id, folder_id=folder_id, **filter_args)
        for item in records["items"]:
            if item.get("preview"):
                item["preview"] = previews.display(item, item["preview"])
        return web.json_response({
            **records,
            "available": history.available,
            **({"group_revision": revision} if revision is not None else {}),
        })

    async def history_filter_catalog(_: web.Request) -> web.Response:
        snapshot = await history_filters.snapshot()
        return web.json_response({"sections": snapshot.sections, "group_revision": snapshot.revision})

    async def history_filter_options(request: web.Request) -> web.Response:
        try:
            page, limit = int(request.query.get("page", "1")), int(request.query.get("limit", "40"))
        except ValueError as error:
            raise WorkflowError("候选分页参数无效") from error
        return web.json_response(await history_filters.options(
            section=request.query.get("section", ""), kind=request.query.get("group_kind", ""),
            value=request.query.get("group_id", ""), query=request.query.get("q", ""),
            page=page, limit=limit, revision=request.query.get("group_revision"),
        ))

    async def _regeneration_record(image_id: int) -> dict[str, Any]:
        record = await history.get_image(image_id)
        settings = dict(record.get("settings") or {})
        profile = recorded_profile(settings, record.get("bound_resources") or {})
        if profile is not None:
            settings["model_profile"] = profile
        return {**record, "settings": settings}

    async def _regeneration_context(record: dict[str, Any], *, check_live_pools: bool = True) -> dict[str, Any]:
        settings = record["settings"]
        retired_pool = retired_pool_in_history(settings, record.get("resolved_selection"))
        settings.pop("krea_prompt_pool", None)
        positive = ""
        for candidate in (record.get("positive_prompt"), record.get("resolved_prompt")):
            text = str(candidate or "")
            if text.strip():
                positive = text
                break
        krea_random = is_krea_random(settings)
        saved_negative = record.get("negative_prompt")
        assembly = record.get("prompt_assembly") or {}
        encoders = assembly.get("encoder_inputs") or []
        recorded_negative = next((row["text"] for row in encoders if row.get("slot") == "negative"
                                  and isinstance(row.get("text"), str)), None)
        if recorded_negative is not None:
            negative = recorded_negative
        elif (assembly.get("version") == 1 or krea_random or settings.get("model_profile") == "moss_image") and isinstance(saved_negative, str):
            # Empty is a valid saved final negative prompt, even when an old
            # settings snapshot contains a different authored value.
            negative = saved_negative
        else:
            negative = next((str(value) for value in (saved_negative, settings.get("negative_prompt"))
                             if str(value or "").strip()), "")
        selected = record.get("resolved_selection") or {}
        if not isinstance(selected, dict):
            selected = {}
        if retired_pool and "krea_prompt_pool" not in selected:
            # Some old records kept the source setting but no selected item details.
            selected = {**selected, "krea_prompt_pool": []}
        cast_enabled = bool((settings.get("krea_cast") or {}).get("enabled"))
        allows_redraw = (check_live_pools and not krea_random
                         and (settings.get("model_profile") != "moss_image" or settings.get("workbench") != "single"))
        restored, preserve_issues = resolve_history_selection(selected, settings, catalog, positive) if allows_redraw else ({}, {})
        if allows_redraw and not assembly and settings.get("workbench", "random") == "random":
            from .five_pool import recover_legacy
            loras = record.get("lora_runtime") or {}
            assembly, ambiguous = recover_legacy(settings, restored, positive, loras.get("automatic_trigger_words", []))
            preserve_issues.update(ambiguous)
        def historical_issues(resolution: dict[str, Any]) -> list[dict[str, Any]]:
            return [{**issue, "type": issue["code"], "label": issue["module"], "name": issue["message"]}
                    for issue in resolution["issues"]]

        frozen_spectrum = (record.get("execution_context") or {}).get("moss_sampling", {}).get("spectrum")
        frozen_resolution = await resolve_generation_settings(settings, refresh=True, frozen_spectrum=frozen_spectrum)
        frozen_resource_issues = historical_issues(frozen_resolution)
        runtime = record.get("lora_runtime") or {}
        has_lora_runtime = isinstance(runtime, dict) and runtime.get("version") == 1 and isinstance(runtime.get("manual_loras"), list)
        resource_resolution = frozen_resolution
        resource_issues = list(frozen_resource_issues)
        if frozen_spectrum and not has_lora_runtime and any(x.get("field") == "spectrum_enabled" for x in frozen_resolution["issues"]):
            resource_resolution = await resolve_generation_settings(settings)
            resource_issues = historical_issues(resource_resolution)
        if settings.get("model_profile") == "moss_image":
            recorded = (record.get("bound_resources") or {}).get("resource_resolution") or {}
            changes = await compare_frozen_resources(client, recorded, frozen_resolution)
            frozen_resource_issues.extend(historical_issues({"issues": changes}))
        if has_lora_runtime:
            if not frozen_resource_issues:
                try:
                    inventory = await lora_library.available_bindings(runtime.get("applied", []))
                    validate_frozen_resources(frozen_resolution["effective_settings"], runtime, inventory)
                except (WorkflowError, ComfyError) as error:
                    frozen_resource_issues = [{"type": "lora", "name": str(error), "label": "历史 LoRA"}]
            manual_settings = copy.deepcopy(settings)
            manual_settings["loras"] = copy.deepcopy(runtime["manual_loras"])
            resource_resolution = await resolve_generation_settings(manual_settings)
            resource_issues = historical_issues(resource_resolution)
            if frozen_resource_issues and not resource_issues:
                preserve_issues["character"] = "历史人物 LoRA 已失效，请同时重抽人物以使用当前绑定"
        sections: dict[str, Any] = {}
        if check_live_pools and cast_enabled:
            try:
                manager.prepare_cast_sources(resource_resolution["effective_settings"])
            except WorkflowError as error:
                resource_issues = [*resource_issues, {"type": "krea_cast", "label": "三池配置", "name": str(error)}]
        elif check_live_pools and retired_pool:
            resource_issues = [*resource_issues, {"type": "retired_prompt_pool", "label": "旧提示词池", "name": RETIRED_KREA_POOL}]
        for section in (SECTIONS if allows_redraw else ()):
            random_enabled = bool(settings.get(f"random_{section}"))
            actual = selected.get(section) if isinstance(selected.get(section), list) else []
            previous_ids = [item.get("id") for item in actual if isinstance(item, dict)]
            sections[section] = {
                "random": random_enabled,
                "hasSnapshot": bool(actual),
                "canRedraw": random_enabled,
                "hasAlternative": random_enabled and catalog.redraw_alternative(
                    resource_resolution["effective_settings"], section, previous_ids
                ),
                "canPreserve": section not in preserve_issues,
                "preserveReason": preserve_issues.get(section, ""),
            }
        warnings = [
            "资源文件内容已被覆盖时无法识别，原种子重跑不承诺像素级一致。"
        ]
        from .five_pool import has_empty_snapshot
        has_positive = bool(positive) or has_empty_snapshot(record.get("prompt_assembly"))
        if not has_positive:
            warnings.append("历史记录缺少最终正向提示词，无法可靠回放。")
        context = {
            "positive": positive,
            "negative": negative,
            "selected": selected,
            "restored": restored,
            "prompt_assembly": assembly,
            "has_positive": has_positive,
            "resourceIssues": resource_issues,
            "frozenResourceIssues": frozen_resource_issues,
            "resourceResolution": resource_resolution,
            "frozenResourceResolution": frozen_resolution,
            "sections": sections,
            "warnings": warnings,
        }
        return context

    async def regeneration_options(request: web.Request) -> web.Response:
        record = await _regeneration_record(_image_id(request.match_info["image_id"]))
        context = await manager.switch.read(request[SWITCH_EPOCH], lambda: _regeneration_context(record))
        resources_ok = not context["resourceIssues"] and not history.read_only_reason
        frozen_context = {**context, "resourceIssues": context["frozenResourceIssues"]}
        frozen_resources_ok = not context["frozenResourceIssues"] and not history.read_only_reason
        positive_ok = bool(context["positive"])
        frozen = {
            "available": frozen_resources_ok and positive_ok,
            "reasons": _regeneration_reasons(frozen_context, require_prompt=True),
            "resourceIssues": context["frozenResourceIssues"],
            "replacements": context["frozenResourceResolution"]["replacements"],
            "resourceChanged": resources_changed(context["frozenResourceResolution"]["replacements"]),
        }
        reroll = {
            "available": resources_ok,
            "reasons": _regeneration_reasons(context),
            "resourceIssues": context["resourceIssues"],
            "replacements": context["resourceResolution"]["replacements"],
            "resourceChanged": resources_changed(context["resourceResolution"]["replacements"]),
        }
        modes = {"replay": frozen, "prompt_variant": frozen, "settings_reroll": reroll}
        if context["sections"]:
            sections = context["sections"].values()
            has_random = any(value["random"] for value in sections)
            can_redraw = any(value["hasAlternative"] for value in sections)
            reasons = _regeneration_reasons(context, require_random=has_random)
            if has_random and not can_redraw:
                reasons.append("所选维度无可用替代组合")
            modes["content_redraw"] = {**reroll, "available": can_redraw and not reasons, "reasons": reasons}
        return web.json_response({"modes": modes, "resourceIssues": context["resourceIssues"],
                                  "warnings": context["warnings"], "sections": context["sections"]})

    def _regeneration_reasons(
        context: dict[str, Any],
        *,
        require_prompt: bool = False,
        require_random: bool = True,
    ) -> list[str]:
        reasons = [
            f"{item['label']} 不可用: {item['name']}"
            for item in context["resourceIssues"]
        ]
        if history.read_only_reason:
            reasons.append(history.read_only_reason)
        if require_prompt and not context["has_positive"]:
            reasons.append("历史记录缺少最终正向提示词")
        if require_random is False:
            reasons.append("历史设置没有可重新抽取的随机维度")
        return reasons

    async def regenerate_history(request: web.Request) -> web.Response:
        history.ensure_writable()
        image_id = _image_id(request.match_info["image_id"])
        body = await _json_body(request)
        submitted = BatchRequest.take(body, f"regenerate:{image_id}")
        async with manager.requests.admission:
            existing = await manager.recall(submitted)
            if existing is not None:
                return web.json_response({**existing, "recalled": True}, status=201)
            require_session(request)
            submitted.validate(catalog)
            manager.switch.require_current(request[SWITCH_EPOCH])
            return await submit_regeneration(request, image_id, body, submitted)

    async def submit_regeneration(request: web.Request, image_id: int, body: dict, submitted: BatchRequest) -> web.Response:
        unknown = set(body) - {"mode", "count", "sections"}
        if unknown:
            raise WorkflowError(
                f"再生成请求包含未知参数: {', '.join(sorted(unknown))}"
            )
        mode = body.get("mode")
        if not isinstance(mode, str) or mode not in {"replay", "prompt_variant", "content_redraw", "settings_reroll"}:
            raise WorkflowError("mode 无效")
        record = await _regeneration_record(image_id)
        if mode == "content_redraw" and is_krea_random(record.get("settings") or {}):
            raise WorkflowError("当前随机提示词来源仅支持按配置整组重抽")
        await client.status()
        context = await _regeneration_context(record, check_live_pools=mode not in {"replay", "prompt_variant"})
        relevant_issues = context["frozenResourceIssues"] if mode in {"replay", "prompt_variant"} else context["resourceIssues"]
        if relevant_issues:
            missing = "；".join(
                f"{item['label']}: {item['name']}" for item in relevant_issues
            )
            raise WorkflowError(f"历史资源不可用: {missing}")
        resolution = context["frozenResourceResolution"] if mode in {"replay", "prompt_variant"} else context["resourceResolution"]
        settings = copy.deepcopy(resolution["effective_settings"])
        if mode in {"replay", "prompt_variant"} and (is_krea_random(settings) or settings.get("model_profile") == "moss_image"):
            settings["negative_prompt"] = context["negative"]
        if mode == "replay":
            if set(body) - {"mode"}:
                raise WorkflowError("replay 不接受 count 或 sections")
            if not context["has_positive"]:
                raise WorkflowError("历史记录缺少可回放的最终正向提示词")
            settings["count"] = 1
            regeneration = {
                "mode": mode,
                "frozen_positive_prompt": context["positive"],
                "frozen_negative_prompt": context["negative"],
                "fixed_selection": context["selected"],
            }
            seeds = {
                "sample_seed": record["sample_seed"],
                "prompt_seed": record["prompt_seed"],
            }
        else:
            count = body.get("count", 4)
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100:
                raise WorkflowError("count 必须是 1-100 之间的整数")
            settings["count"] = count
            seeds = None
            if mode == "prompt_variant":
                if "sections" in body:
                    raise WorkflowError("prompt_variant 不接受 sections")
                if not context["has_positive"]:
                    raise WorkflowError("历史记录缺少可回放的最终正向提示词")
                regeneration = {
                    "mode": mode,
                    "frozen_positive_prompt": context["positive"],
                    "frozen_negative_prompt": context["negative"],
                    "fixed_selection": context["selected"],
                    "prompt_seed": record["prompt_seed"],
                }
            elif mode == "settings_reroll":
                if "sections" in body:
                    raise WorkflowError("settings_reroll 不接受 sections")
                regeneration = {"mode": mode, "original_selection": context["selected"]}
            else:
                sections = body.get("sections")
                if not isinstance(sections, list) or not sections:
                    raise WorkflowError("content_redraw 至少选择一个重抽维度")
                if any(not isinstance(section, str) for section in sections):
                    raise WorkflowError("sections 必须是字符串数组")
                if len(sections) != len(set(sections)):
                    raise WorkflowError("重抽维度不能重复")
                invalid = set(sections) - set(SECTIONS)
                if invalid:
                    raise WorkflowError(f"不支持的重抽维度: {', '.join(sorted(invalid))}")
                not_random = [
                    section for section in sections if not context["sections"][section]["random"]
                ]
                if not_random:
                    raise WorkflowError(
                        f"这些维度在历史设置中不是随机池: {', '.join(not_random)}"
                    )
                missing_fixed = [
                    section
                    for section, value in context["sections"].items()
                    if value["random"] and section not in sections and not value["canPreserve"]
                ]
                if missing_fixed:
                    raise WorkflowError(
                        "无法可靠保留历史内容，请同时重抽: " + "; ".join(
                            f"{section}: {context['sections'][section]['preserveReason']}" for section in missing_fixed
                        )
                    )
                if not any(context["sections"][section]["hasAlternative"] for section in sections):
                    raise WorkflowError("所选维度无可用替代组合")
                fixed_selection = {
                    section: context["restored"].get(section, [])
                    for section, value in context["sections"].items()
                    if value["random"] and section not in sections
                }
                regeneration = {
                    "mode": mode,
                    "redraw_sections": sections,
                    "fixed_selection": fixed_selection,
                    "original_selection": context["selected"],
                }
        if context.get("prompt_assembly") and mode in {"replay", "prompt_variant", "content_redraw"}:
            regeneration["prompt_assembly"] = copy.deepcopy(context["prompt_assembly"])
        if mode == "settings_reroll":
            settings.update((record.get("prompt_assembly") or {}).get("authored_fields", {}))
        if mode == "content_redraw":
            regeneration["frozen_negative_prompt"] = context["negative"]
        lora_runtime = record.get("lora_runtime") or {}
        if isinstance(lora_runtime, dict) and lora_runtime.get("version") == 1 and isinstance(lora_runtime.get("manual_loras"), list):
            regeneration["lora_runtime"] = copy.deepcopy(lora_runtime)
            uses_current_bindings = mode == "settings_reroll" or (
                mode == "content_redraw" and "character" in regeneration.get("redraw_sections", [])
            )
            if uses_current_bindings:
                settings["loras"] = copy.deepcopy(lora_runtime["manual_loras"])
                settings["lora_managed_triggers"] = copy.deepcopy(lora_runtime.get("manual_managed_triggers", []))
        await validate_resource_ownership(settings, validate_model=False)
        if mode in {"replay", "prompt_variant"} and settings.get("spectrum_enabled"):
            frozen_spectrum = (record.get("execution_context") or {}).get("moss_sampling", {}).get("spectrum")
            if frozen_spectrum is not None:
                regeneration["frozen_spectrum"] = frozen_spectrum
        if settings.get("workbench") == "single" and mode in {"replay", "prompt_variant"}:
            runtime = record.get("single_runtime") or {}
            if not runtime.get("effective_positive"):
                runtime = {"positive": context["positive"], "effective_positive": {"primary": context["positive"], "secondary": context["positive"]}, "negative": context["negative"]}
            regeneration["single_runtime"] = runtime
        manager.switch.require_current(request[SWITCH_EPOCH])
        state = await manager.start(settings, seeds=seeds, regeneration=regeneration,
                                    resource_resolution=resolution, request=submitted)
        return web.json_response(state, status=201)

    async def delete_artwork(request: web.Request, image_ids: int | list[int], mode: Any, *,
                             artworks: Any = None) -> dict[str, Any]:
        if not isinstance(mode, str) or mode not in {"record", "file"}:
            raise WorkflowError("删除方式必须为 record 或 file")
        history.ensure_writable()
        if mode == "file":
            _require_local_file_request(request)
        if isinstance(image_ids, list):
            operation = artwork_deletion.delete_many
            references = artwork_references(image_ids, artworks)
        else:
            operation = artwork_deletion.delete
            references = {image_ids: request.query.get("artwork")}
        stats = await client.status() if mode == "file" else None
        deletion = asyncio.create_task(operation(
            image_ids, mode, stats=stats, comfy_url=getattr(client, "base_url", ""), references=references,
        ))
        try:
            return await asyncio.shield(deletion)
        except asyncio.CancelledError:
            # Complete a started deletion and its thumbnail invalidation even
            # if the browser closes or repeatedly cancels its request.
            while not deletion.done():
                try:
                    await asyncio.shield(deletion)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not deletion.cancelled():
                deletion.exception()
            raise

    async def delete_history_batch(request: web.Request) -> web.Response:
        body = await _json_body(request)
        if set(body) - {"artworks"} != {"image_ids", "mode"} or request.query:
            raise WorkflowError("批量删除只接受作品编号、版本与删除方式，不接受文件路径")
        image_ids = history.artwork_image_ids(body["image_ids"])
        payload = await delete_artwork(request, image_ids, body["mode"], artworks=body.get("artworks"))
        return web.json_response(payload)

    async def delete_history(request: web.Request) -> web.Response:
        image_id = _image_id(request.match_info["image_id"])
        if set(request.query) - {"mode", "artwork"}:
            raise WorkflowError("删除操作只接受作品版本与删除方式，不接受文件路径")
        payload = await delete_artwork(request, image_id, request.query.get("mode", "record"))
        result = payload["results"][0]
        if result.get("code") == "already_missing":
            raise KeyError(image_id)
        return web.json_response({"deleted": bool(result.get("record_deleted")), **payload},
                                 status=200 if result.get("record_deleted") else 409)

    async def image(request: web.Request) -> web.Response:
        image_id = _image_id(request.match_info["image_id"])
        record = await history.get_image_file(image_id)
        require_reference(record, request.query.get("artwork"))
        body, content_type = await read_original(client, record)
        require_reference(await history.get_image_file(image_id), record["artwork_ref"])
        return web.Response(body=body, content_type=content_type.split(";", 1)[0])

    def preview_target(request: web.Request) -> tuple[int, str]:
        refs = request.query.getall("artwork", [])
        if len(refs) != 1 or set(request.query) != {"artwork"}:
            raise ImageLocationError("请从作品记录打开对应版本的预览", code="artwork_changed")
        return _image_id(request.match_info["image_id"]), refs[0]

    async def artwork_preview(request: web.Request) -> web.Response:
        return web.Response(body=await previews.read(*preview_target(request)), content_type="image/webp")

    async def artwork_preview_status(request: web.Request) -> web.Response:
        return web.json_response(await previews.status(*preview_target(request)))

    async def retry_artwork_preview(request: web.Request) -> web.Response:
        if await _json_body(request):
            raise WorkflowError("补齐预览仅接受作品版本，不接受文件路径或其他参数")
        result = await previews.retry(*preview_target(request))
        return web.json_response(result, status=202 if result["status"] == "pending" else 200)

    async def thumbnail(request: web.Request) -> web.Response:
        image_id = _image_id(request.match_info["image_id"])
        record = await history.get_image_file(image_id, read_only=True)
        require_reference(record, request.query.get("artwork"))
        if record["original"]["status"] != "verified":
            if (await previews.status(image_id, record["artwork_ref"]))["status"] != "ready":
                require_original(record)
        result = await thumbnails.get(record)
        require_reference(await history.get_image_file(image_id, read_only=True), record["artwork_ref"])
        headers = {
            "Cache-Control": "private, max-age=3600",
            "ETag": f'"{result.etag}"',
            "Last-Modified": formatdate(result.modified, usegmt=True),
        }
        if "If-None-Match" in request.headers:
            unchanged = any(tag.value in {"*", result.etag} for tag in request.if_none_match or ())
        else:
            since = request.if_modified_since
            unchanged = since is not None and int(result.modified) <= int(since.timestamp())
        if unchanged:
            return web.Response(status=304, headers=headers)
        return web.Response(body=result.body, content_type="image/webp", headers=headers)

    async def reveal_history_image(request: web.Request) -> web.Response:
        _require_local_file_request(request)
        body = await _json_body(request)
        if body:
            raise WorkflowError("打开所在文件夹仅接受作品 ID，不接受文件路径")
        image_id = _image_id(request.match_info["image_id"])
        record = await history.get_image_file(image_id)
        require_reference(record, request.query.get("artwork"))
        await verify_environment(client, require_original(record)["environment_id"])
        stats = await client.status()
        require_reference(await history.get_image_file(image_id), record["artwork_ref"])
        await asyncio.to_thread(reveal_image, record, stats, getattr(client, "base_url", ""), client)
        return web.json_response({"opened": True})

    async def index(_: web.Request) -> web.FileResponse:
        return web.FileResponse(root / "static" / "index.html")

    async def favicon(_: web.Request) -> web.Response:
        return web.Response(status=204)

    async def launcher_health(_: web.Request) -> web.Response:
        proof = await client.environment_health() if isinstance(client, ComfyClient) else {}
        environment_id = getattr(client, "environment_id", None)
        return web.json_response({
            "app": "anima-random-studio",
            **proof,
            "instance_id": instance_id,
            "pid": os.getpid(),
            "environment_id": environment_id,
            "local_only": bool(local_only_reason),
            "capabilities": capabilities(bool(environment_id)),
            "app_dir": str(root.resolve()),
            "python_executable": sys.executable,
            "data_dir": str(pair.root if pair else storage.resolve()),
            "active_data_dir": str(storage.resolve()),
            "data_format": pair.description()["format"] if pair else None,
            "library_id": history.library_id,
            "comfy_url": getattr(client, "base_url", "local"),
            "idle_shutdown_supported": shutdown_token is not None,
            "switch_supported": shutdown_token is not None,
            **manager.switch.describe(export_busy=exports.busy()),
        })

    async def launcher_proof(request: web.Request) -> dict:
        # 未配置 token 时端点不存在,旧版本天然返回 404 —— 启动器据此探测能力。
        if shutdown_token is None:
            raise web.HTTPNotFound()
        body = await _json_body(request)
        candidate = body.get("token")
        if not isinstance(candidate, str) or not hmac.compare_digest(
            candidate.encode("utf-8", errors="surrogatepass"),
            shutdown_token.encode("utf-8", errors="surrogatepass"),
        ):
            raise web.HTTPForbidden()
        return body

    async def launcher_switch(request: web.Request) -> web.Response:
        body = await launcher_proof(request)
        if body.get("instance_id") != instance_id:
            raise BatchConflict("工作台实例已变化，未切换")
        result = await manager.switch.act(body.get("switch_id"), body.get("action"), exports.busy,
                                          attempt_id=body.get("attempt_id"))
        return web.json_response({"instance_id": instance_id, **result})

    async def launcher_shutdown(request: web.Request) -> web.Response:
        nonlocal shutdown_exit_handle
        body = await launcher_proof(request)
        if ("switch_id" in body or "instance_id" in body) and body.get("instance_id") != instance_id:
            raise BatchConflict("工作台实例已变化，未关闭")
        # Check idleness under the same lock as start; a launcher-side probe
        # alone races with requests that are still validating resources.
        def busy() -> bool:
            if exports.busy():
                return True
            if in_flight:
                raise BatchConflict("工作台还有请求处理中，请稍后重试")
            return False

        await manager.begin_idle_shutdown(busy, switch_id=body.get("switch_id"))
        try:
            await cleanup(app)
        except Exception:
            if shutdown_exit_handle is None:
                shutdown_exit_handle = asyncio.get_running_loop().call_later(0.5, os._exit, 1)
            raise
        # Flush the response after all owned resources have been released.
        # Repeated authenticated requests share cleanup and schedule one exit.
        if shutdown_exit_handle is None:
            shutdown_exit_handle = asyncio.get_running_loop().call_later(0.5, os._exit, 0)
        return web.json_response({"stopping": True})

    app.router.add_get("/api/launcher-health", launcher_health)
    app.router.add_post("/api/launcher-switch", launcher_switch)
    app.router.add_post("/api/launcher-shutdown", launcher_shutdown)
    app.router.add_get("/api/config", config)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/loras", loras)
    app.router.add_get("/api/loras/preview", lora_preview)
    app.router.add_put("/api/loras/triggers", update_lora_triggers)
    app.router.add_delete("/api/loras/triggers", reset_lora_triggers)
    register_lora_routes(app, lora_library)
    manager.resource_resolver = resolve_generation_settings
    app.router.add_get("/api/resources", resources)
    app.router.add_post("/api/resources/resolve", resolve_resources_request)
    app.router.add_get("/api/resource-usages", resource_usage)
    app.router.add_put("/api/resource-usages", resource_usage)
    app.router.add_delete("/api/resource-usages", resource_usage)
    app.router.add_get("/api/resource-ownership", resource_ownership)
    app.router.add_post("/api/resources/scan", scan_resources)
    app.router.add_put("/api/resource-ownership", update_resource_ownership)
    app.router.add_get("/api/style-presets", list_style_presets)
    app.router.add_post("/api/style-presets", create_style_preset)
    app.router.add_post("/api/style-presets/batch", batch_style_presets)
    app.router.add_post("/api/style-presets/{preset_id}/resolve", resolve_style_preset)
    app.router.add_put("/api/style-presets/{preset_id}", update_style_preset)
    app.router.add_delete("/api/style-presets/{preset_id}", delete_style_preset)
    app.router.add_get("/api/style-preset-groups", list_style_preset_groups)
    app.router.add_post("/api/style-preset-groups", create_style_preset_group)
    app.router.add_put("/api/style-preset-groups/{group_id}", update_style_preset_group)
    app.router.add_delete("/api/style-preset-groups/{group_id}", delete_style_preset_group)
    app.router.add_post("/api/style-preset-covers", upload_style_preset_cover)
    app.router.add_get("/api/style-preset-covers/{asset_id}", style_preset_cover)
    app.router.add_get("/api/prompt-rules", list_prompt_rules)
    app.router.add_post("/api/prompt-rules", create_prompt_rule)
    app.router.add_put("/api/prompt-rules/{rule_id}", update_prompt_rule)
    app.router.add_delete("/api/prompt-rules/{rule_id}", delete_prompt_rule)
    app.router.add_post("/api/prompts/normalize", normalize_prompts)
    app.router.add_get("/api/favorites/{section}", get_favorites)
    app.router.add_post("/api/favorites/{section}/reconcile", reconcile_favorites)
    app.router.add_post("/api/favorites/{section}/legacy-import", import_favorites)
    app.router.add_put("/api/favorites/{section}/item", update_favorite)
    app.router.add_post("/api/favorites/{section}/text", save_favorite_text)
    app.router.add_post("/api/favorites/{section}/selection", update_favorite_selection)
    app.router.add_post("/api/favorites/{section}/groups", create_favorite_group)
    app.router.add_put("/api/favorites/{section}/groups/{group_id}", update_favorite_group)
    app.router.add_post(
        "/api/favorites/{section}/groups/{parent_id}/children/import",
        import_favorite_child_group,
    )
    app.router.add_delete("/api/favorites/{section}/groups/{group_id}", delete_favorite_group)
    app.router.add_get("/api/pools/{section}", pool)
    app.router.add_post("/api/pools/{section}/query", pool_query)
    app.router.add_post("/api/krea-cast/compatibility", cast_compatibility)
    app.router.add_post("/api/pools/{section}/ids", pool_ids)
    app.router.add_get("/api/custom-prompts", list_custom_prompts)
    app.router.add_put("/api/catalog/natural-text", update_natural_text)
    app.router.add_post("/api/custom-prompts", create_custom_prompt)
    app.router.add_post("/api/custom-prompts/character-analysis", analyze_custom_character)
    app.router.add_put("/api/custom-prompts/{item_id}", update_custom_prompt)
    app.router.add_delete("/api/custom-prompts/{item_id}", delete_custom_prompt)
    app.router.add_get("/api/custom-prompts/{kind:templates|export}/{section}/{format}", custom_template)
    app.router.add_post("/api/custom-prompts/import/preview", preview_custom_import)
    app.router.add_post("/api/custom-prompts/import", commit_custom_import)
    app.router.add_get("/api/custom-groups/{section}", list_custom_groups)
    app.router.add_post("/api/custom-groups/{section}", create_custom_group)
    app.router.add_put("/api/custom-groups/{section}/{group_id}", update_custom_group)
    app.router.add_delete("/api/custom-groups/{section}/{group_id}", delete_custom_group)
    app.router.add_post("/api/settings/normalize", normalize_settings)
    app.router.add_post("/api/batches", start_batch)
    app.router.add_post("/api/launcher-test-generation", launcher_test_generation)
    app.router.add_get("/api/artwork-folders", list_artwork_folders)
    app.router.add_post("/api/artwork-folders", create_artwork_folder)
    app.router.add_post("/api/artwork-folders/reorder", reorder_artwork_folders)
    app.router.add_post("/api/artwork-folders/members/query", read_artwork_members)
    app.router.add_post("/api/artwork-folders/members", update_artwork_members)
    app.router.add_patch("/api/artwork-folders/{folder_id}", rename_artwork_folder)
    app.router.add_delete("/api/artwork-folders/{folder_id}", delete_artwork_folder)
    app.router.add_post("/api/input-images", upload_input_image)
    app.router.add_post("/api/input-images/from-history", input_image_from_history)
    app.router.add_post("/api/input-images/from-prompt", input_image_from_prompt)
    app.router.add_get("/api/input-images/{asset_id}/image", input_image_content)
    app.router.add_get("/api/input-images/{asset_id}/prepared", prepared_input)
    app.router.add_post("/api/moss-layout/convert", convert_moss_layout)
    app.router.add_get("/api/input-images/{asset_id}", input_image_metadata)
    app.router.add_post("/api/prompt-images", upload_prompt_image)
    app.router.add_put("/api/prompt-images/leases/{client_id}", lease_prompt_images)
    app.router.add_get("/api/prompt-images/{asset_id}/image", prompt_image_content)
    app.router.add_get("/api/prompt-images/{asset_id}", prompt_image_metadata)
    app.router.add_get("/api/prompt-assistant/options", prompt_assistant_options)
    app.router.add_get("/api/prompt-tagger/options", prompt_tagger_options)
    app.router.add_post("/api/prompt-jobs", create_prompt_job)
    app.router.add_get("/api/prompt-jobs/{job_id}", get_prompt_job)
    app.router.add_post("/api/prompt-jobs/{job_id}/cancel", cancel_prompt_job)
    app.router.add_get("/api/batches/current", current_batch)
    app.router.add_get(r"/api/batches/{batch_id:[0-9a-f]{12}}", batch_result)
    app.router.add_get("/api/batches/current/preview", batch_preview)
    app.router.add_post("/api/batches/{batch_id}/stop", stop_batch)
    app.router.add_post(r"/api/batches/{batch_id:[0-9a-f]{12}}/{action:check|resume|replace}", recover_batch)
    app.router.add_delete("/api/batches/queue/{queue_id}", remove_queued_batch)
    app.router.add_get("/api/history", list_history)
    app.router.add_get("/api/history/filter-catalog", history_filter_catalog)
    app.router.add_get("/api/history/filter-options", history_filter_options)
    app.router.add_post("/api/history/delete", delete_history_batch)
    app.router.add_get(
        r"/api/history/{image_id:\d+}/regeneration-options",
        regeneration_options,
    )
    app.router.add_post(
        r"/api/history/{image_id:\d+}/regenerate", regenerate_history
    )
    app.router.add_delete(r"/api/history/{image_id:\d+}", delete_history)
    app.router.add_post(r"/api/history/{image_id:\d+}/reveal", reveal_history_image)
    app.router.add_get(r"/api/images/{image_id:\d+}", image)
    app.router.add_get(r"/api/images/{image_id:\d+}/thumbnail", thumbnail)
    app.router.add_get(r"/api/images/{image_id:\d+}/preview", artwork_preview)
    app.router.add_get(r"/api/images/{image_id:\d+}/preview/status", artwork_preview_status)
    app.router.add_post(r"/api/images/{image_id:\d+}/preview/retry", retry_artwork_preview)
    app.router.add_get("/", index)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_static("/static/", root / "static", show_index=False)

    async def start_resources() -> None:
        await thumbnails.start()
        recovery_failures = await pool_lifecycle.recover_pending()
        for profile, failure in recovery_failures.items():
            startup_warnings.append(failure["error"])
            logger.warning("%s 收藏一致性恢复尚未完成: %s", profile, failure["error"])
        await imported_images.start(manager)
        style_preset_covers.start()
        await exports.start()
        if history.available:
            await history.recover_interrupted()
            try:
                await manager.resume_service.startup()
            except BatchUnavailable as error:
                startup_warnings.append(str(error))
                logger.warning("批次状态无法核对，已保留可读历史: %s", error)
            await previews.start()

    async def close_client() -> None:
        close = getattr(client, "close", None)
        if close:
            result = close()
            if asyncio.iscoroutine(result):
                await result

    async def cleanup_resources() -> None:
        # Drain services before their HTTP client and history database, even if
        # one cleanup fails. AsyncExitStack runs callbacks in reverse order.
        async with AsyncExitStack() as stack:
            for close in (history.close, creative.close, close_client, thumbnails.close, previews.close, imported_images.close,
                          manager.shutdown, imported_images.prompt_cache.stop, lora_library.close,
                          style_preset_covers.close, exports.close):
                stack.push_async_callback(close)

    async def cleanup(_: web.Application) -> None:
        nonlocal cleanup_task
        if cleanup_task is None:
            cleanup_task = asyncio.create_task(cleanup_resources())
        # A disconnected shutdown caller must not cancel resource cleanup.
        await asyncio.shield(cleanup_task)

    @asynccontextmanager
    async def lifetime(application: web.Application):
        try:
            await start_resources()
            yield
        finally:
            # A shutdown reply can precede listener disposal. Keep ownership
            # through final cleanup, including aiohttp's partial-startup path.
            try:
                await cleanup(application)
            finally:
                if writer is not None:
                    if cleanup_task and not cleanup_task.done():
                        cleanup_task.add_done_callback(lambda _: writer.close())
                    else:
                        writer.close()

    app.cleanup_ctx.append(lifetime)
    return app


def _setup_logging(root: Path, data_dir: Path | None = None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        directory = data_dir if data_dir is not None else _default_data_dir(root)
        directory.mkdir(parents=True, exist_ok=True)
        from logging.handlers import RotatingFileHandler
        handlers.append(RotatingFileHandler(directory / "webui.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"))
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=handlers,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Comfy Image Atelier")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8190)
    parser.add_argument("--comfy-url", default="http://127.0.0.1:8188")
    parser.add_argument("--anima-tools-dir", default=None)
    parser.add_argument("--data-dir", default=None, help="用户数据目录；源码运行默认使用项目 data，wheel 使用用户数据目录")
    parser.add_argument("--select-data", choices=("current", "legacy"), help="停写后验证并选择配套资料，完成后退出")
    parser.add_argument("--resource-paths", default=None, help="启动器解析的模型相对路径映射 JSON")
    parser.add_argument("--local-only", action="store_true", help="仅打开本机工作台，不连接生成环境")
    parser.add_argument("--comfy-root", help=argparse.SUPPRESS)
    parser.add_argument("--comfy-pid", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--comfy-started", type=int, help=argparse.SUPPRESS)
    parser.add_argument(
        "--trusted-host",
        action="append",
        default=[],
        help="额外允许的反向代理主机名；可重复指定",
    )
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--shutdown-token", default=None, help="启动器下发的停机令牌;未提供则关闭停机端点")
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("WebUI 只允许监听本机地址")
    storage = Path(args.data_dir) if args.data_dir else _default_data_dir(APP_DIR)
    host = "::1" if args.host == "::1" else "127.0.0.1"
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    with ExitStack() as stack:
        try:
            check_root(storage)
            storage = stack.enter_context(directory_writer(storage))
            if args.select_data:
                pair = stack.enter_context(paired_directory(storage, args.select_data, verify=True))
                print(json.dumps(pair.description()), flush=True)
                return
            listener = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            if os.name == "nt":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((host, args.port))
            pair = stack.enter_context(paired_directory(storage))
            storage = pair.storage
        except (OSError, WorkbenchBusy, PairError) as exc:
            raise SystemExit(f"无法启动工作台：{exc}") from exc
        _setup_logging(APP_DIR, storage)
        mapping = None
        local_only_reason = "仅打开本机工作台，未连接生成环境。" if args.local_only else None
        if args.resource_paths is not None and not args.local_only:
            try:
                mapping = read_resource_mapping(args.resource_paths)
            except (OSError, ValueError, RecursionError) as exc:
                logger.warning("启动器模型映射不可用: %s", exc)
                local_only_reason = "启动器模型映射缺失或损坏，已保留本地浏览和编辑。请从启动器重新连接生成环境。"
        client = ComfyClient(args.comfy_url, local_only_reason=local_only_reason)
        if not local_only_reason:
            client.bind_environment(root=args.comfy_root, pid=args.comfy_pid, started=args.comfy_started)
        app = _build_workbench(
            APP_DIR, storage, pair=pair, comfy=client, witness_root=configured_root(production=True),
            anima_tools_dir=args.anima_tools_dir, trusted_hostnames=set(args.trusted_host),
            resource_paths=mapping,
            shutdown_token=args.shutdown_token,
        )
        address = f"http://{'[::1]' if host == '::1' else host}:{listener.getsockname()[1]}"

        def ready(message: str) -> None:
            print(message, flush=True)
            if not args.no_browser:
                webbrowser.open(address)

        web.run_app(app, sock=listener, print=ready)
