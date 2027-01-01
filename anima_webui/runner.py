from __future__ import annotations

import asyncio
import copy
import logging
import secrets
import uuid
import hashlib
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .comfy import (ComfyAborted, ComfyCleanupSkipped, ComfyError, ComfyExecutionError, ComfyHTTPError,
                    ComfyResultUnavailable)
from .five_pool_tags import MOSS_PERSON_TAGS
from .catalog import PromptCatalog, normalize_text, resolve_history_selection, split_prompt
from .async_utils import finish_mutation
from .batch_attempts import Attempt, BatchAttempts, valid_prompt_id
from .batch_outputs import BatchOutputs, counts
from .workbench_switch import WorkbenchSwitch, PAUSE_REASON
from .batch_recovery import BatchRecovery, Continuation, replacement_settings
from .batch_inputs import BatchCatalog, freeze_candidates, relevant_recent
from .batch_requests import BatchConflict, BatchRequest, BatchRequests, MAX_QUEUE
from .draw import DrawSession
from .draw_state import DrawStateStore
from . import krea_cast
from .history import HistoryStore
from .five_pool import append_loras, compile_selection, has_empty_snapshot
from .pool_definitions import BUILTINS, is_custom_id, sections_for
from .prompt_rules import PromptRuleStore
from .model_profiles import get_model_profile, uses_moss_tag_pool
from .resource_resolution import merge_resource_replacements, resources_changed
from .resource_service import compare_frozen_resources
from .history_models import HistoryOrigin
from .submission_models import model_attempt, recheck_model
from .lora_binding import (PreparedBindings, append_trigger_words, binding_policy, frozen_adapters, manual_settings,
                           resolve_character_loras, runtime_snapshot, validate_frozen_resources)
from .prompt_jobs import PromptJobStore
from .ai_queue import DirectPromptQueue
from .prompt_assistant import (LAYOUT_FORMAT, PromptAssistant, generation_settings, recognition_result,
                               request_identity, rewrite_fingerprint)
from .prompt_tagger import PromptTagger
from .single_workbench import active_lora_pipelines
from .pipeline_v3 import STAGE_LABELS
from .regeneration import is_krea_random
from .prompt_processing import (build_tagger_graph, compose_prompt, extract_prompt_result,
                                final_prompts, prompt_fingerprint)
from .workflow import (MAX_SAMPLE_SEED, WorkflowError, WorkflowTemplates, bind_catalog_pools,
                       encoder_prompt_inputs, migrate_settings, validate_loras, validate_settings)


logger = logging.getLogger(__name__)


PROMPT_JOB_TIMEOUT = 300
SHUTDOWN_GRACE = 2.0
CANCEL_PROMPT_TIMEOUT = 5.0
MEMORY_RELEASE_TIMEOUT = 5.0
REGENERATION_MODES = {"replay", "prompt_variant", "content_redraw", "settings_reroll"}
MAX_EXECUTION_NONCE = 2**53 - 1
OUTPUT_FOLDER = "Comfy Image Atelier"
_last_execution_nonce = 0


def new_execution_context() -> dict[str, Any]:
    """Allocate an execution identity independently of the sampling seeds.

    A process-wide monotonic microsecond counter also separates images created
    in the same clock tick or after a clock adjustment. The UUID identifies
    the execution independently across server processes and restarts.
    """
    global _last_execution_nonce
    clock_nonce = max(0, time.time_ns() // 1_000) % (MAX_EXECUTION_NONCE + 1)
    _last_execution_nonce = max(clock_nonce, _last_execution_nonce + 1) % (MAX_EXECUTION_NONCE + 1)
    return {"execution_id": uuid.uuid4().hex, "execution_nonce": _last_execution_nonce}


def validate_seeds(value: Any) -> dict[str, int] | None:
    """固定图像种子；提示词种子可省略以保持每张随机，双种子用于复现。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise WorkflowError("seeds 必须是对象")
    unknown = set(value) - {"sample_seed", "prompt_seed"}
    if unknown:
        raise WorkflowError(f"seeds 包含未知参数: {', '.join(sorted(unknown))}")
    result: dict[str, int] = {}
    for name, maximum in (("sample_seed", MAX_SAMPLE_SEED), ("prompt_seed", 2**31 - 1)):
        if name == "prompt_seed" and name not in value:
            continue
        raw = value.get(name)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise WorkflowError(f"seeds.{name} 必须是整数")
        if not 0 <= raw <= maximum:
            raise WorkflowError(f"seeds.{name} 必须在 0-{maximum} 之间")
        result[name] = raw
    return result


def _redraw_orders(regeneration: dict) -> dict[str, list[str]]:
    original = regeneration.get("original_selection") or {}
    orders = {}
    for section in regeneration["redraw_sections"]:
        entries = original.get(section)
        orders[section] = [item.get("id") for item in entries if isinstance(item, dict)] if isinstance(entries, list) else []
    return orders


class BatchManager:
    def __init__(
        self,
        templates: WorkflowTemplates,
        history: HistoryStore,
        comfy: Any,
        catalog: PromptCatalog | None = None,
        prompt_rules: PromptRuleStore | None = None,
        input_images: Any | None = None,
        prompt_images: Any | None = None,
        *, ai_config_path: Path | None = None,
    ):
        self.templates = templates
        self.history = history
        self.comfy = comfy
        self.task: asyncio.Task[None] | None = None
        self.state: dict[str, Any] | None = None
        self.stop_requested = False
        self.client_id = str(uuid.uuid4())
        self.catalog = catalog
        self.prompt_rules = prompt_rules
        self.krea_motifs = None
        self.draw_store: DrawStateStore | None = None
        self.input_images = input_images
        self.prompt_images = prompt_images
        # Optional service attached by the HTTP application after construction.
        self.imported_images = None
        self.lora_library = None
        self.resource_resolver = None
        self.prompt_jobs = PromptJobStore(history)
        self.prompt_assistant = PromptAssistant(ai_config_path or Path(getattr(history, "path", "history.sqlite3")).parent / "ai" / "config.json")
        self.ai_queue = DirectPromptQueue(self.prompt_jobs, self._wake_prompt_cache)
        self._starting_reverse: set[str] = set()
        self.prompt_tagger = PromptTagger(comfy)
        self.requests = BatchRequests(history)
        self.attempts = BatchAttempts(self.requests)
        self.outputs = BatchOutputs(self.attempts)
        self.switch = WorkbenchSwitch(self)
        self._run_epoch = 0
        self.resume_service = BatchRecovery(self)
        # Only entries accepted by this process are eligible for automatic dispatch.
        self.recovery: list[dict[str, Any]] = []
        self.queue: list[dict[str, Any]] = []
        self.shutting_down = False
        # 实时进度:由 _monitor_progress 通过 ComfyUI websocket 更新。
        self.preview: tuple[int, str, bytes] | None = None
        self.preview_metadata: dict[str, Any] | None = None
        self._preview_context: tuple[str, str, str] | None = None
        self._preview_execution: tuple[str, str, str] | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._monitor_tasks: set[asyncio.Task[None]] = set()
        self._preview_seq = 0
        self._preview_epoch = 0
        self._submitted_node_stages: dict[str, tuple[str, str]] = {}
        self._submitted_node_phases: dict[str, str] = {}
        self._cancel_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        # Keep text-job cancellation evidence after the next queued job starts.
        # This is process-local state; no cancellation outcome is inferred from
        # a persisted local "cancelled" status after a server restart.
        self._prompt_cancel_states: dict[str, dict[str, str]] = {}
        # start 里的资源校验要 await 多次 ComfyUI 请求,期间若不上锁,
        # 第二个并发 start 也能通过 active() 检查并启动重复批次。
        self._preflight_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._dispatch_lock = asyncio.Lock()
        self._queue_epoch = 0
        self._shutdown_lock = asyncio.Lock()

    def active(self) -> bool:
        return bool(self.task and not self.task.done())

    def busy(self) -> bool:
        return bool(self.active() or self.queue or self.ai_queue.busy() or self._starting_reverse)

    def _ensure_accepting(self) -> None:
        if self.shutting_down:
            raise BatchConflict("服务正在关闭，无法接受新任务")
        if self.switch.id:
            raise BatchConflict("切换生成环境期间已暂停派发，仍可浏览和编辑")
        if self.state and self.state.get("memory_release") == "pending":
            raise BatchConflict("正在清缓存与垃圾回收，请稍后再试")

    async def begin_idle_shutdown(self, export_busy: Callable[[], bool] | None = None,
                                  *, switch_id: str | None = None) -> None:
        """Reserve an idle manager for a launcher update without a start race."""
        async with self._preflight_lock, self._start_lock:
            if self.shutting_down:
                return
            if export_busy and export_busy():
                raise BatchConflict("图片正在准备、打包或下载，请在导出结束后重试")
            if self.busy():
                raise BatchConflict("还有任务正在运行或等待，请先完成或停止任务")
            self.switch.require_shutdown(switch_id)
            self.shutting_down = True

    async def shutdown(self) -> None:
        """Drain owned work before the HTTP client and database are closed."""
        # Set this before waiting for preflight/dispatch, so a runner finishing
        # concurrently cannot advance to another queued batch.
        self.shutting_down = True
        self.stop_requested = True
        async with self._shutdown_lock:
            await self.ai_queue.shutdown()
            async with self._preflight_lock, self._start_lock:
                self.stop_requested = True
                queued, self.queue = self.queue, []
            try:
                task = self.task
                if task is not None:
                    if not task.done():
                        # Give an in-flight submit a chance to return its id;
                        # cancellation can then target the accepted Comfy job.
                        _, pending = await asyncio.wait({task}, timeout=SHUTDOWN_GRACE)
                        if pending:
                            task.cancel()
                    results = await asyncio.gather(task, return_exceptions=True)
                    for result in results:
                        if isinstance(result, Exception):
                            logger.warning("关闭时任务收尾失败: %s", result)
            finally:
                if self._cancel_tasks:
                    await asyncio.gather(*self._cancel_tasks.values(), return_exceptions=True)
                self._stop_monitor()
                if self._monitor_tasks:
                    await asyncio.gather(*self._monitor_tasks, return_exceptions=True)
            # These jobs never reach _process_prompt, so shutdown owns their
            # durable terminal transition as well as their in-memory removal.
            for entry in queued:
                if entry.get("kind") == "prompt_preview":
                    await self.prompt_jobs.update(
                        entry["job_id"], status="cancelled", error="服务关闭，排队任务已取消"
                    )

    def _uses_v2_workflow(self) -> bool:
        """Return whether submissions use the namespaced v2 API template.

        Fake/template adapters used by older integrations do not expose an
        ``api`` mapping, so they retain the v1 compatibility settings.
        """
        api = getattr(self.templates, "api", None)
        return isinstance(api, dict) and any(":" in str(node_id) for node_id in api)

    def _bound_resources(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Snapshot the actual ComfyUI-relative paths used by this profile."""
        profile = get_model_profile(settings.get("model_profile", "anima"))
        mappings = getattr(self.templates, "resource_paths", None)
        mapped = {
            str(source).replace("\\", "/").casefold(): str(target).replace("\\", "/")
            for source, target in (mappings.items() if isinstance(mappings, dict) else [])
        }

        def resolve(filename: Any) -> str:
            if self.resource_resolver is not None:
                return str(filename or "")
            value = str(filename or "").replace("\\", "/")
            return mapped.get(value.casefold(), value)

        v2 = self._uses_v2_workflow()
        active = active_lora_pipelines(settings)
        lora_values = [
            resolve(item.get("filename"))
            for item in settings.get("loras") or []
            if "primary" in active and isinstance(item, dict) and item.get("enabled")
        ]
        return {
            "model_profile": profile["id"],
            **({"moss_variant": settings["moss_variant"], "spectrum_enabled": settings["spectrum_enabled"]}
               if profile["id"] == "moss_image" else {}),
            "unet": resolve(settings.get("model_name") if v2 else settings.get("model_name")),
            "clip": resolve(settings.get("clip_name")),
            "vae": resolve(settings.get("vae_name")),
            "seedvr2_model": resolve(
                (settings.get("upscalers") or {}).get("seedvr2", {}).get("model_name")
                or profile["seedvr2_model"]
            ),
            "seedvr2_vae": resolve(
                (settings.get("upscalers") or {}).get("seedvr2", {}).get("vae_name")
                or profile["seedvr2_vae"]
            ),
            **({"pixel_hires_model": resolve(settings["upscalers"]["pixel_hires"]["model_name"])}
               if settings.get("pipeline_version", 2) >= 3 else {}),
            "loras": lora_values,
            **({"loras_secondary": [resolve(item["filename"]) for item in settings["single"]["loras_secondary"] if "secondary" in active and item["enabled"]]} if settings.get("workbench") == "single" else {}),
        }

    @staticmethod
    def _validate_regeneration(value: Any) -> dict[str, Any] | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise WorkflowError("regeneration 必须是对象")
        unknown = set(value) - {
            "mode",
            "frozen_positive_prompt",
            "frozen_negative_prompt",
            "fixed_selection",
            "redraw_sections",
            "original_selection",
            "prompt_seed",
            "single_runtime",
            "lora_runtime",
            "frozen_spectrum",
            "frozen_post_sampler_seed",
            "prompt_assembly",
        }
        if unknown:
            raise WorkflowError(
                f"regeneration 包含未知参数: {', '.join(sorted(unknown))}"
            )
        mode = value.get("mode")
        if not isinstance(mode, str) or mode not in REGENERATION_MODES:
            raise WorkflowError("regeneration.mode 无效")
        result = copy.deepcopy(value)
        result["mode"] = mode
        if "frozen_post_sampler_seed" in result:
            seed = result["frozen_post_sampler_seed"]
            if mode != "replay" or type(seed) is not int or not 0 <= seed <= MAX_SAMPLE_SEED:
                raise WorkflowError("历史整图后采样种子无效")
        if "frozen_spectrum" in result and (mode not in {"replay", "prompt_variant"} or not isinstance(result["frozen_spectrum"], dict)):
            raise WorkflowError("历史 Spectrum 参数快照无效")
        if "single_runtime" in result and not isinstance(result["single_runtime"], dict):
            raise WorkflowError("历史单图运行快照无效")
        if "lora_runtime" in result and not isinstance(result["lora_runtime"], dict):
            raise WorkflowError("历史 LoRA 运行快照无效")
        if mode in {"replay", "prompt_variant"}:
            positive = str(value.get("frozen_positive_prompt") or "")
            if not positive.strip() and not has_empty_snapshot(value.get("prompt_assembly")):
                raise WorkflowError("历史记录缺少可回放的最终正向提示词")
            result["frozen_positive_prompt"] = positive
            result["frozen_negative_prompt"] = str(
                value.get("frozen_negative_prompt") or ""
            )
            fixed_selection = value.get("fixed_selection") or {}
            if not isinstance(fixed_selection, dict):
                raise WorkflowError("regeneration.fixed_selection 必须是对象")
            result["fixed_selection"] = copy.deepcopy(fixed_selection)
            if mode == "prompt_variant":
                prompt_seed = value.get("prompt_seed")
                if isinstance(prompt_seed, bool) or not isinstance(prompt_seed, int):
                    raise WorkflowError("regeneration.prompt_seed 必须是整数")
                if not 0 <= prompt_seed <= 2**31 - 1:
                    raise WorkflowError("regeneration.prompt_seed 超出范围")
                result["prompt_seed"] = prompt_seed
        elif mode == "content_redraw":
            sections = value.get("redraw_sections")
            if not isinstance(sections, list) or not sections:
                raise WorkflowError("content_redraw 至少选择一个重抽维度")
            if any(not isinstance(section, str) for section in sections):
                raise WorkflowError("regeneration.redraw_sections 必须是字符串数组")
            if len(sections) != len(set(sections)):
                raise WorkflowError("重抽维度不能重复")
            invalid = {s for s in sections if s not in BUILTINS and not is_custom_id(s)}
            if invalid:
                raise WorkflowError(f"不支持的重抽维度: {', '.join(sorted(invalid))}")
            fixed_selection = value.get("fixed_selection") or {}
            original_selection = value.get("original_selection") or {}
            if not isinstance(fixed_selection, dict) or not isinstance(
                original_selection, dict
            ):
                raise WorkflowError("历史实际抽取结果无效")
            result["redraw_sections"] = list(sections)
            result["fixed_selection"] = copy.deepcopy(fixed_selection)
            result["original_selection"] = copy.deepcopy(original_selection)
        return result

    async def _validate_input_image(self, asset_id: str) -> None:
        if self.imported_images is not None:
            await self.imported_images.read("input", asset_id)
        elif self.input_images is not None:
            self.input_images.get(asset_id)
        else:
            raise KeyError(asset_id)

    async def resource_issues(self, overrides: dict[str, Any], *, inventory: dict[str, Any] | None = None) -> list[dict[str, str]]:
        # Keep diagnostics for callers that still submit a v1 settings
        # object, while treating a clean v2 payload as authoritative.  The
        # compatibility aliases remain in ``DEFAULT_SETTINGS`` for embedded
        # clients, so the raw request is the only reliable way to tell which
        # contract requested the legacy resources.
        v2_workflow = self._uses_v2_workflow()
        legacy_requested = (
            not v2_workflow
            and (overrides or {}).get("pipeline_version", 2) < 3
            and any(
                key in (overrides or {})
                for key in ("hires", "detailers", "cfg_zero_star", "second_sampler")
            )
        )
        settings = validate_settings(overrides)
        if v2_workflow:
            # ``DEFAULT_SETTINGS`` still carries aliases for embedded v1
            # callers.  Never let those removed controls enter v2 resource
            # checks or persisted batch/history state.
            settings = migrate_settings(settings)
        issues: list[dict[str, str]] = []
        lora_filenames = getattr(self.comfy, "lora_filenames", None)
        active = active_lora_pipelines(settings)
        all_loras = list(settings["loras"]) if "primary" in active else []
        if settings.get("workbench") == "single":
            if "secondary" in active:
                all_loras.extend(settings["single"]["loras_secondary"])
            if settings.get("generation_mode") == "img2img":
                try:
                    await self._validate_input_image(settings["single"]["input_image_id"])
                except KeyError:
                    issues.append({"type": "input_image", "name": settings["single"]["input_image_id"], "label": "输入图片"})
                except WorkflowError as error:
                    issues.append({"type": "input_image", "name": str(error), "label": "输入图片"})
        available_loras = set()
        if any(item.get("enabled") for item in all_loras):
            names = (inventory or {}).get("loras")
            if names is None and lora_filenames:
                names = await lora_filenames()
            available_loras = {str(value).replace("\\", "/").casefold() for value in names or ()}
        for item in all_loras:
            if item["enabled"] and item["filename"].replace("\\", "/").casefold() not in available_loras:
                issues.append({"type": "lora", "name": item["filename"], "label": "LoRA"})
        resource_inventory = getattr(self.comfy, "resource_inventory", None)
        if resource_inventory or inventory is not None:
            resources = inventory if inventory is not None else await resource_inventory()
            issues.extend(
                self._resource_inventory_issues(
                    settings, resources, legacy_requested=legacy_requested,
                    lora_loader=getattr(self.templates, "lora_loader_class", None),
                )
            )
        return issues

    @staticmethod
    def _resource_inventory_issues(
        settings: dict[str, Any],
        resources: dict[str, Any],
        *,
        legacy_requested: bool = False,
        lora_loader: str | None = None,
    ) -> list[dict[str, str]]:
        """Validate only resources used by the selected pipeline graph.

        Older ComfyUI clients return only UNet/sampler inventories.  Empty
        optional lists therefore mean "not advertised" and are tolerated for
        disabled stages, while an explicitly enabled plugin stage requires
        its matching node and any stage-specific model resources when the
        server reports those inventories.
        """

        def norm(value: Any) -> str:
            return str(value).replace("\\", "/").casefold()

        def contains(values: Any, value: Any) -> bool:
            if values is None:
                return False
            if isinstance(values, dict):
                values = values.keys()
            if isinstance(values, (str, bytes)):
                values = [values]
            try:
                wanted = norm(value)
                wanted_base = wanted.rsplit("/", 1)[-1]
                available = {norm(item) for item in values}
                # ComfyUI's object_info returns paths relative to the model
                # root (for example ``Anima/anima-base-v1.0.safetensors``),
                # while settings/history persist the canonical filename.
                # Treat a unique basename as the same resource so launcher
                # subfolder mappings do not produce false preflight errors.
                return wanted in available or (
                    "/" not in wanted and sum(item.rsplit("/", 1)[-1] == wanted_base for item in available) == 1
                )
            except TypeError:
                return False

        def check(kind: str, label: str, name: Any, values: Any, *, required: bool = True) -> None:
            # ``None`` means an old client did not advertise this category;
            # an explicit empty list means it advertised the category but the
            # requested resource is absent.
            if required and values is not None and not contains(values, name):
                issues.append({"type": kind, "name": str(name), "label": label})

        issues: list[dict[str, str]] = []
        profile = get_model_profile(settings.get("model_profile", "anima"))
        check("model", "主模型", settings["model_name"], resources.get("models"))
        single = settings.get("workbench") == "single"
        check("clip", "CLIP", settings["clip_name"], resources.get("clips"))
        check("vae", "VAE", settings["vae_name"], resources.get("vaes"))
        check("sampler", "Sampler", settings["sampler_name"], resources.get("samplers"))
        check("scheduler", "Scheduler", settings["scheduler"], resources.get("schedulers"))

        # These four controls are the only post-processing stages exposed by
        # v2.  Their node flags come from /object_info and are checked even
        # when the optional model inventory is not exposed by ComfyUI.
        upscalers = settings.get("upscalers") or {}
        v3 = settings.get("pipeline_version", 2) >= 3
        nodes = resources.get("nodes")
        plugins = resources.get("plugins")

        def advertised_node(container: Any, *names: str) -> bool | None:
            """Preserve absent-vs-explicit-missing node inventory semantics."""
            if container is None:
                return None
            if isinstance(container, dict):
                return any(container.get(name) is True for name in names)
            try:
                available = {str(item).casefold() for item in container}
            except TypeError:
                return False
            return any(name.casefold() in available for name in names)

        def stage_node(node_name: str, kind: str, label: str, plugin: str) -> None:
            # Exact node inventories are authoritative. A broadly named plugin
            # (in particular DLSS) cannot stand in for a different VSR node.
            advertised = resources.get("node_types")
            if isinstance(advertised, list):
                available = node_name in advertised
            elif isinstance(nodes, dict) and node_name in nodes:
                available = nodes[node_name] is True
            else:
                available = advertised_node(nodes, node_name)
                plugin_available = advertised_node(plugins, plugin)
                if available is None and plugin_available is None:
                    return
                available = available is True or plugin_available is True
            if not available:
                issues.append({"type": kind, "name": node_name, "label": label})

        pixel = upscalers.get("pixel_hires") or {}
        if v3 and pixel.get("enabled"):
            check("upscale_model", "像素高清模型", pixel.get("model_name"), resources.get("upscale_models"))
            stage_node("UpscaleModelLoader", "pixel_hires_node", "像素高清模型加载节点", "pixel_hires")
            stage_node("ImageUpscaleWithModel", "pixel_hires_node", "像素高清放大节点", "pixel_hires")
        post_sampler = upscalers.get("post_sampler") or {}
        if v3 and post_sampler.get("enabled"):
            check("post_sampler", "整图后采样 Sampler", post_sampler.get("sampler_name"), resources.get("samplers"))
            check("post_scheduler", "整图后采样 Scheduler", post_sampler.get("scheduler"), resources.get("schedulers"))

        latent = upscalers.get("latent") or {}
        if settings.get("pipeline_version", 2) >= 4 and latent.get("enabled"):
            latent_sampler = latent.get("sampler") or {}
            check("latent_sampler", "潜空间重采样 Sampler", latent_sampler.get("sampler_name"), resources.get("samplers"))
            check("latent_scheduler", "潜空间重采样 Scheduler", latent_sampler.get("scheduler"), resources.get("schedulers"))
        second_sampler = latent.get("second_sampler") or {}
        if not v3 and latent.get("enabled") and second_sampler.get("enabled"):
            check(
                "second_sampler",
                "潜空间后二次采样 Sampler",
                second_sampler.get("sampler_name"),
                resources.get("samplers"),
            )
            check(
                "second_scheduler",
                "潜空间后二次采样 Scheduler",
                second_sampler.get("scheduler"),
                resources.get("schedulers"),
            )

        seedvr2 = upscalers.get("seedvr2") or {}
        if seedvr2.get("enabled"):
            node_available = advertised_node(
                nodes,
                "SeedVR2",
                "SeedVR2Conditioning",
                "SeedVR2Preprocess",
                "SeedVR2PostProcessing",
            )
            plugin_available = advertised_node(plugins, "seedvr2")
            if (node_available is not None or plugin_available is not None) and not (
                node_available is True or plugin_available is True
            ):
                issues.append({"type": "seedvr2_node", "name": "SeedVR2", "label": "SeedVR2 节点"})
            seed_name = seedvr2.get("model_name") or profile["seedvr2_model"]
            available = resources.get("seedvr2_models")
            if available is None:
                available = resources.get("models")
            if available is not None and not contains(available, seed_name):
                issues.append({"type": "seedvr2", "name": str(seed_name), "label": "SeedVR2 模型"})
            seed_vae = seedvr2.get("vae_name") or profile["seedvr2_vae"]
            available_vae = resources.get("seedvr2_vaes")
            if available_vae is None:
                available_vae = resources.get("vaes")
            if available_vae is not None and not contains(available_vae, seed_vae):
                issues.append({"type": "seedvr2_vae", "name": str(seed_vae), "label": "SeedVR2 VAE"})
            sampler = seedvr2.get("sampler") or {}
            check("seedvr2_sampler", "SeedVR2 Sampler", sampler.get("sampler_name"), resources.get("samplers"))
            check("seedvr2_scheduler", "SeedVR2 Scheduler", sampler.get("scheduler"), resources.get("schedulers"))
        nvidia = upscalers.get("nvidia") or {}
        if v3 and nvidia.get("enabled"):
            stage_node("RTXVideoSuperResolution", "nvidia_node", "N 卡 VSR 节点", "nvidia_upscale")
        elif nvidia.get("enabled"):
            node_available = advertised_node(
                nodes, "NvidiaUpscale", "RTXVideoSuperResolution"
            )
            plugin_available = advertised_node(plugins, "nvidia_upscale")
            if (node_available is not None or plugin_available is not None) and not (
                node_available is True or plugin_available is True
            ):
                issues.append({"type": "nvidia_node", "name": "RTXVideoSuperResolution", "label": "N 卡放大节点"})
        if v3 and (upscalers.get("dlss") or {}).get("enabled"):
            stage_node("DLSS5NeuralRender", "dlss_node", "DLSS 节点", "dlss")
        face = upscalers.get("face_refine") or {}
        if face.get("enabled"):
            node_available = advertised_node(nodes, "ForbiddenVisionFaceProcessorIntegrated")
            plugin_available = advertised_node(plugins, "forbidden_vision_face")
            if (node_available is not None or plugin_available is not None) and not (
                node_available is True or plugin_available is True
            ):
                issues.append(
                    {
                        "type": "face_refine_node",
                        "name": "ForbiddenVisionFaceProcessorIntegrated",
                        "label": "脸部细化节点",
                    }
                )
            def face_choices(field: str, fallback: str) -> Any:
                spec = resources.get("node_inputs", {}).get("ForbiddenVisionFaceProcessorIntegrated", {}).get(field)
                if isinstance(spec, list) and spec:
                    if isinstance(spec[0], list):
                        return spec[0]
                    if len(spec) > 1 and isinstance(spec[1], dict) and isinstance(spec[1].get("options"), list):
                        return spec[1]["options"]
                return resources.get(fallback)

            check("face_refine_sampler", "脸部细化 Sampler", face.get("sampler"), face_choices("sampler", "samplers"))
            check("face_refine_scheduler", "脸部细化 Scheduler", face.get("scheduler"), face_choices("scheduler", "schedulers"))

        # Keep v1 resource diagnostics meaningful when a caller explicitly
        # submits a legacy settings object during migration tests.
        if legacy_requested and "second_sampler" in settings and (settings.get("second_sampler") or {}).get("enabled"):
            second = settings["second_sampler"]
            check("second_sampler", "2ndSampler Sampler", second["sampler_name"], resources.get("samplers"))
            check("second_scheduler", "2ndSampler Scheduler", second["scheduler"], resources.get("schedulers"))
        if legacy_requested and "hires" in settings and (settings.get("hires") or {}).get("enabled"):
            check("upscale_model", "高清模型", settings["hires"]["model_name"], resources.get("upscale_models"))
        if v3 and isinstance(resources.get("node_types"), list):
            from .pipeline_v3 import required_node_classes
            advertised = set(resources["node_types"])
            missing = {item["name"] for item in issues if item["type"].endswith("_node")}
            for node_name in sorted(required_node_classes(settings) - advertised - missing):
                label = ("清缓存和垃圾回收节点（请安装或更新 ComfyUI-KJNodes 后重启 ComfyUI）"
                         if node_name == "VRAM_Debug" else "当前处理链节点")
                issues.append({"type": "pipeline_node", "name": node_name, "label": label})
        if single:
            from .single_workbench import single_resource_issues
            issues.extend(single_resource_issues(settings, resources, lora_loader=lora_loader or "Lora Loader (LoraManager)"))
        else:
            from .sampling import random_sampling_resource_issues
            if lora_loader and settings.get("model_profile") != "moss_image":
                advertised = resources.get("node_types")
                if (isinstance(advertised, list) and lora_loader not in advertised
                        or isinstance(nodes, dict) and nodes.get(lora_loader) is False and not isinstance(advertised, list)):
                    issues.append({"type": "lora_node", "name": lora_loader, "label": "LoRA 加载节点"})
            issues.extend(random_sampling_resource_issues(settings, resources))
        return issues

    async def start_reverse(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.shutting_down:
            raise BatchConflict("服务正在关闭，无法接受新任务")
        kind, profile = request_identity(payload)
        if kind != "reverse" or self.prompt_images is None:
            raise WorkflowError("图像反推服务不可用")
        method = payload.get("method", "metadata")
        if method == "metadata":
            return await self._start_local_reverse(payload, profile)
        active = (self.state or {}).get("settings", {}) if self.active() else {}
        waiting = [entry.get("settings", {}) for entry in self.queue]
        if (profile in self._starting_reverse or self.ai_queue.recognizing(profile)
                or any(item.get("kind") == "reverse" and item.get("model_profile", "anima") == profile
                       for item in [active, *waiting])):
            raise BatchConflict("此模型档案已有反推任务，请等待完成或取消后重试")
        # Reserve across both schedulers before any asynchronous preparation.
        self._starting_reverse.add(profile)
        try:
            if method == "vision":
                return await self._start_ai(payload)
            return await self._start_local_reverse(payload, profile)
        finally:
            self._starting_reverse.discard(profile)

    async def _start_local_reverse(self, payload: dict[str, Any], profile: str) -> dict[str, Any]:
        self._ensure_accepting()
        async with self._start_lock:
            self._ensure_accepting()
            self.history.ensure_writable()
            asset = (await self.imported_images.read("prompt", payload["image_id"]) if self.imported_images
                     else await asyncio.to_thread(self.prompt_images.get, payload["image_id"]))
            if payload.get("method", "metadata") == "metadata":
                metadata = asset["metadata"]
                has_metadata = metadata.get("source") == "metadata" and bool(metadata.get("candidates"))
                settings = {"kind": "reverse", "workbench": "single", "model_profile": profile,
                            "image_id": asset["id"], "source": "metadata", "method": "metadata"}
                self._ensure_accepting()
                job = await self.prompt_jobs.create(settings, rewrite_fingerprint(settings))
                return await self.prompt_jobs.update(job["id"], status="completed",
                                                     result={**metadata, "image_id": asset["id"], "method": "metadata",
                                                             "outcome": "found" if has_metadata else "no_metadata"})
            if self.active() and len(self.queue) >= MAX_QUEUE:
                raise BatchConflict(f"队列已满(最多 {MAX_QUEUE} 个)")
            settings = await self.prompt_tagger.prepare(payload)
            environment_id = await self._verify_environment()
            self._ensure_accepting()
            job = await self.prompt_jobs.create(settings, rewrite_fingerprint(settings))
            job["environment_id"] = environment_id
            if self.active():
                self.queue.append({"queue_id": job["id"], "kind": "prompt_preview", "settings": settings,
                                   "environment_id": environment_id, "job_id": job["id"]})
            else:
                await self._begin_prompt_preview(job)
            return await self.prompt_jobs.get(job["id"])

    async def start_rewrite(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.shutting_down:
            raise BatchConflict("服务正在关闭，无法接受新任务")
        if payload.get("kind") != "rewrite":
            raise WorkflowError("提示词任务类型无效")
        return await self._start_ai(payload)

    async def _start_ai(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with self.ai_queue.admission:
            if self.shutting_down:
                raise BatchConflict("服务正在关闭，无法接受新任务")
            self.history.ensure_writable()
            if self.ai_queue.full():
                raise BatchConflict("AI 队列已满（最多等待 20 个任务）")
            settings, service = await self.prompt_assistant.prepare(payload)
            layout = settings.get("output_format") == LAYOUT_FORMAT
            try:
                if settings["kind"] == "reverse":
                    kind = "input" if layout else "prompt"
                    asset_id = settings["input_image_id" if layout else "image_id"]
                    self.ai_queue.reserved_image = None if layout else asset_id
                    if self.imported_images:
                        await self.imported_images.read(kind, asset_id)
                    else:
                        store = self.input_images if layout else self.prompt_images
                        await asyncio.to_thread(store.get, asset_id)

                async def execute() -> dict[str, Any]:
                    image = await self._recognition_image(settings) if settings["kind"] == "reverse" else None
                    return await self.prompt_assistant.execute(settings, service, image)

                if self.shutting_down:
                    raise BatchConflict("服务正在关闭，无法接受新任务")
                return await self.ai_queue.submit(settings, execute, PROMPT_JOB_TIMEOUT)
            finally:
                self.ai_queue.reserved_image = None

    async def _recognition_image(self, settings: dict[str, Any]) -> bytes:
        if settings.get("output_format") == LAYOUT_FORMAT:
            params = (settings["input_image_id"], settings["width"], settings["height"], settings["resize_mode"])
            return (await self.imported_images.prepare(*params) if self.imported_images
                    else await asyncio.to_thread(self.input_images.prepare, *params))
        if self.imported_images is not None:
            return await self.imported_images.read_bytes("prompt", settings["image_id"])
        path = await asyncio.to_thread(self.prompt_images.image_path, settings["image_id"])
        return await asyncio.to_thread(path.read_bytes)

    async def start_prompt_preview(self, overrides: dict[str, Any], *, force: bool = False) -> dict[str, Any]:
        self._ensure_accepting()
        async with self._start_lock:
            self._ensure_accepting()
            self.history.ensure_writable()
            settings = validate_settings(overrides)
            if settings.get("workbench") != "single":
                raise WorkflowError("提示词预览仅适用于单图工作台")
            if any(stage["enabled"] for stage in settings["single"]["prompt_processing"].values()):
                raise WorkflowError("旧扩写与 OC 处理已停用，请在提示词工作台重新选择服务、模型和模板")
            self._ensure_accepting()
            if self.active() and len(self.queue) >= MAX_QUEUE:
                raise BatchConflict(f"队列已满(最多 {MAX_QUEUE} 个)")
            fingerprint = prompt_fingerprint(settings)
            job = await self.prompt_jobs.create(settings, fingerprint)
            if self.active():
                self.queue.append({"queue_id": job["id"], "kind": "prompt_preview", "settings": settings, "job_id": job["id"]})
            else:
                await self._begin_prompt_preview(job)
            return await self.prompt_jobs.get(job["id"])

    async def _begin_prompt_preview(self, job: dict[str, Any]) -> None:
        self.stop_requested = False
        self._clear_preview()
        self._cancel_tasks = {key: task for key, task in self._cancel_tasks.items() if not task.done()}
        self.state = {"id": job["id"], "kind": "prompt_preview", "stage": "prompt_processing",
                      "status": "running", "total": 1, "current": 1, "completed": 0,
                      "prompt_id": "", "error": "", "cancel_state": "not_requested",
                      "memory_release": "not_requested", "memory_release_message": "", "settings": job["settings"]}
        if job.get("environment_id"):
            self.state["environment_id"] = job["environment_id"]
        self.task = asyncio.create_task(self._run_prompt_preview(job))
        self.task.add_done_callback(lambda _: self._wake_prompt_cache())
        self._ensure_monitor()

    async def _process_prompt(self, job: dict[str, Any]) -> dict[str, Any]:
        job_id = job["id"]
        settings = job["settings"]
        try:
            await self.prompt_jobs.update(job_id, status="running")
            if self.state is not None:
                self.state.update(stage="prompt_processing", prompt_job_id=job_id, prompt_id="")
                self._clear_preview()
            if self.stop_requested:
                raise ComfyAborted("收到停止请求")
            if settings.get("method") == "tagger":
                snapshot = await self.prompt_tagger.transport(settings)
                body = await self._recognition_image(settings)
                expected = await self._verify_environment(self.state.get("environment_id"))
                self.state["environment_id"] = expected
                if self.stop_requested:
                    raise ComfyAborted("收到停止请求")
                filename = "reverse-" + settings["image_id"] + ".png"
                image = (await self.imported_images.upload_comfy(body, filename)
                         if self.imported_images is not None else await self.comfy.upload_image(body, filename))
                graph = build_tagger_graph(snapshot, self.client_id, image)
                await self._verify_environment(expected)
                if self.stop_requested:
                    raise ComfyAborted("收到停止请求")
                self.state["tagger_phase"] = "sending"
                prompt_id = await self.comfy.submit(graph)
                self.state.update(prompt_id=prompt_id, tagger_phase="submitted")
                async with asyncio.timeout(PROMPT_JOB_TIMEOUT):
                    await self.prompt_jobs.update(job_id, prompt_id=prompt_id)
                    entry = await self.comfy.wait_for_history(prompt_id, should_abort=lambda: self.stop_requested)
                    self.state["tagger_phase"] = "completed"
                    text = extract_prompt_result(entry)
                result = recognition_result(settings, text)
            else:
                text = compose_prompt(settings)
                if not text.strip():
                    raise WorkflowError("提示词处理结果为空")
                result = final_prompts(settings, text)
            if self.stop_requested:
                raise ComfyAborted("收到停止请求")
            if self.state and self.state.get("kind") == "prompt_preview":
                # Match generation's terminal transition before its final DB
                # await; a late Stop must not overwrite the completed job.
                self.state.update(status="completed", completed=1)
            await self.prompt_jobs.update(job_id, status="completed", result=result)
            return result
        except (ComfyAborted, asyncio.CancelledError):
            await self._interrupt_current()
            await self.prompt_jobs.update(job_id, status="cancelled", error="提示词处理已取消")
            raise
        except asyncio.TimeoutError:
            await self._interrupt_current()
            message = f"提示词处理超过 {PROMPT_JOB_TIMEOUT} 秒，已取消本次任务"
            await self.prompt_jobs.update(job_id, status="error", error=message)
            raise WorkflowError(message) from None
        except Exception as error:
            if settings.get("method") == "tagger":
                message = str(error) if isinstance(error, (WorkflowError, ComfyResultUnavailable)) else "图像反推失败，请在启动器中检查本地模型与节点"
                await self.prompt_jobs.update(job_id, status="error", error=message)
                raise WorkflowError(message) from None
            await self.prompt_jobs.update(job_id, status="error", error=str(error))
            raise

    async def _run_prompt_preview(self, job: dict[str, Any]) -> None:
        try:
            await self._process_prompt(job)
            self.state.update(status="completed", completed=1)
        except (ComfyAborted, asyncio.CancelledError):
            self.state["status"] = "stopped"
        except Exception as error:
            self.state.update(status="error", error=str(error))
        finally:
            await self._advance_queue()

    async def cancel_prompt_preview(self, job_id: str) -> dict[str, Any]:
        job = await self.prompt_jobs.get(job_id)
        if job["settings"].get("executor") == "direct":
            return await self.ai_queue.cancel(job_id)
        async with self._start_lock:
            result = await self._cancel_prompt_preview(job_id)
            self._wake_prompt_cache()
            return self.prompt_job_snapshot(result)

    def prompt_job_snapshot(self, job: dict[str, Any]) -> dict[str, Any]:
        fields = ("cancel_state", "cancel_warning")
        cached = self._prompt_cancel_states.get(job["id"], {})
        result = {**job, **{key: cached[key] for key in fields if key in cached}}
        state = self.state
        if state and state.get("id") == job["id"] and state.get("kind") == "prompt_preview":
            result.update({key: state[key] for key in fields if key in state})
        return result

    def _wake_prompt_cache(self) -> None:
        cache = getattr(self.imported_images, "prompt_cache", None)
        if cache is not None:
            cache.wake()

    async def _cancel_prompt_preview(self, job_id: str) -> dict[str, Any]:
        job = await self.prompt_jobs.get(job_id)
        if job["status"] in {"completed", "error", "cancelled", "interrupted"}:
            return job
        queued = next((entry for entry in self.queue if entry.get("job_id") == job_id), None)
        if queued:
            async def remove():
                job = await self.prompt_jobs.update(job_id, status="cancelled", error="提示词预览已取消")
                self.queue.remove(queued)
                return job
            return await finish_mutation(remove())
        if self.state and (self.state.get("id") == job_id or self.state.get("prompt_job_id") == job_id):
            await finish_mutation(self._request_stop(self.state["id"], clear_queue=False))
        return await self.prompt_jobs.get(job_id)

    async def _prepare_single_runtime(self, settings: dict[str, Any], regeneration: dict[str, Any] | None) -> dict[str, Any]:
        single = settings["single"]
        frozen = (regeneration or {}).get("single_runtime")
        if frozen:
            runtime = copy.deepcopy(frozen)
        else:
            # The rewrite bench is an independent text tool. Old AI settings
            # remain readable for migration but never run implicitly here.
            text = compose_prompt(settings)
            final = final_prompts(settings, text)
            runtime = {"positive": text, "effective_positive": {key: final[key] for key in ("primary", "secondary")},
                       "negative": final["negative"], "prompt_job_id": ""}
            if settings.get("model_profile") == "moss_image":
                # The MOSS renderer composes each LoRA stack with its layout.
                # Only historical effective_positive is already compiled.
                runtime.pop("effective_positive")
        if self.stop_requested:
            raise ComfyAborted("收到停止请求")
        if settings.get("generation_mode") == "img2img":
            if self.input_images is None:
                raise WorkflowError("输入图片服务不可用")
            asset_id = single["input_image_id"]
            self.input_images.get(asset_id)
            mode = single["resize_mode"]
            body = (await self.imported_images.prepare(asset_id, settings["width"], settings["height"], mode)
                    if self.imported_images is not None else
                    await asyncio.to_thread(self.input_images.prepare, asset_id, settings["width"], settings["height"], mode))
            filename = hashlib.sha256(body).hexdigest() + ".png"
            runtime["input_image"] = (await self.imported_images.upload_comfy(body, filename)
                                      if self.imported_images is not None else await self.comfy.upload_image(body, filename))
            runtime["input_image_id"] = asset_id
        self.state.update(stage="generating", prompt_id="")
        self._clear_preview()
        return runtime

    async def start(
        self,
        overrides: dict[str, Any],
        seeds: dict[str, int] | None = None,
        regeneration: dict[str, Any] | None = None,
        resource_resolution: dict[str, Any] | None = None,
        *,
        only_if_idle: bool = False,
        request: BatchRequest | None = None,
        trigger_revision: int | None = None,
        model_confirmation: str = "",
        origin: HistoryOrigin | None = None,
    ) -> dict[str, Any]:
        self._ensure_accepting()
        if request is None:
            submitted = dict(overrides)
            body = {**submitted, "seeds": seeds, "regeneration": regeneration, "resource_resolution": resource_resolution}
            request = BatchRequest.take(body, "embedded")
            submitted.pop("request_id", None)
            submitted.pop("input_revision", None)
            overrides = submitted
        admission_epoch = self._queue_epoch
        async with self._preflight_lock:
            existing = await self.recall(request)
            if existing is not None:
                return existing
            self._ensure_accepting()
            request.validate(self.catalog, self.krea_motifs)
            if only_if_idle and (self.active() or self.queue):
                raise BatchConflict("有任务正在运行或等待，请在队列空闲后再试生成。")
            ensure_writable = getattr(self.history, "ensure_writable", None)
            if ensure_writable is not None:
                ensure_writable()
            regeneration = self._validate_regeneration(regeneration)
            overrides = generation_settings(overrides)
            if regeneration is None:
                overrides = bind_catalog_pools(overrides, self.catalog)
            # Direct single-image submissions and exact replay remain one
            # image. Historical variants carry their explicit batch count
            # through every later settings migration and metadata export.
            replay = regeneration and regeneration["mode"] == "replay"
            if replay or overrides.get("workbench") == "single" and regeneration is None:
                if type(overrides.get("count", 1)) is not int or overrides.get("count", 1) != 1:
                    raise WorkflowError("普通单图与复现每次只生成 1 张")
                overrides["count"] = 1
            if regeneration and not replay:
                count = overrides.get("count", 1)
                if type(count) is not int or not 1 <= count <= 100:
                    raise WorkflowError("历史变体数量必须为 1–100")
            if binding_policy(regeneration) == "current":
                overrides = manual_settings(overrides, runtime_snapshot(regeneration))
            rules = self.prompt_rules.freeze() if self.prompt_rules else None
            try:
                profile = get_model_profile(overrides.get("model_profile", "anima"))["id"]
            except ValueError as error:
                raise WorkflowError(str(error)) from error
            native_five = (isinstance(self.catalog, PromptCatalog) and overrides.get("workbench", "random") == "random"
                           and (profile == "anima" or profile == "moss_image"
                                and overrides.get("prompt_source", "anima_tags") == "anima_tags"))
            normalized_overrides = overrides
            frozen_text = (regeneration or {}).get("mode") in {"replay", "prompt_variant"}
            if frozen_text:
                normalized_overrides = {**overrides, "negative_prompt": regeneration["frozen_negative_prompt"]}
                normalized_overrides.pop("krea_prompt_pool", None)
            if rules and not native_five and not is_krea_random(overrides) and overrides.get("workbench") != "single" and not frozen_text:
                normalized_overrides, _ = rules.normalize_settings(
                    overrides, model_profile=profile, apply_custom=profile in {"krea2", "moss_image"})
                if profile == "anima" and "negative_prompt" in overrides:
                    normalized_overrides.update(rules.normalize_fields(
                        {"negative_prompt": overrides["negative_prompt"]}, model_profile=profile)["fields"])
            settings = validate_settings(normalized_overrides)
            if (regeneration or {}).get("mode") == "content_redraw" and is_krea_random(settings):
                raise WorkflowError("当前随机提示词来源仅支持按配置整组重抽")
            v2_workflow = self._uses_v2_workflow()
            if v2_workflow:
                # Keep queue entries, batch snapshots and history on the v2
                # schema even when an embedded caller submits DEFAULT_SETTINGS
                # with the four deprecated aliases attached.
                settings = migrate_settings(settings)
            if self.resource_resolver is not None:
                frozen = (regeneration or {}).get("frozen_spectrum")
                if bool(regeneration) != bool(origin):
                    raise WorkflowError("直接重生成需要经过核对的原作品")
                resolved = await self.resource_resolver(settings, refresh=True, prepare_model=not regeneration,
                                                       **({"origin": origin} if origin else {}),
                                                       **({"frozen_spectrum": frozen} if frozen is not None else {}))
                if origin:
                    reviewed = resource_resolution or {}
                    resolved["issues"].extend(await compare_frozen_resources(self.comfy, reviewed, resolved))
                    if resources_changed(resolved["replacements"]):
                        raise WorkflowError("复查时出现未经确认的资源替换，请重新打开作品后核对")
                    if not resolved["issues"] and (not reviewed.get("model_load")
                                                   or resolved.get("model_load") != reviewed["model_load"]):
                        raise WorkflowError("主模型或生成环境已变化，请重新打开作品后核对")
                if resolved["issues"]:
                    raise WorkflowError("；".join(item["message"] for item in resolved["issues"]))
                settings = resolved["effective_settings"]
                replacements = merge_resource_replacements((resource_resolution or {}).get("replacements", []), resolved["replacements"])
                resource_resolution = {"version": 1, "replacements": replacements, "resourceChanged": resources_changed(replacements),
                                       "resources": copy.deepcopy(resolved.get("resources", []))}
                if "spectrum_inputs" in resolved:
                    resource_resolution["spectrum_inputs"] = copy.deepcopy(resolved["spectrum_inputs"])
                resource_resolution["model_load"] = resolved["model_load"]
            if native_five and "manual_artist" in overrides:
                settings["manual_artist"] = overrides["manual_artist"].strip()
            seeds = validate_seeds(seeds)
            if settings.get("workbench") == "single":
                if settings.get("generation_mode") == "img2img":
                    if self.input_images is None:
                        raise WorkflowError("输入图片服务不可用")
                    await self._validate_input_image(settings["single"]["input_image_id"])
            lora_filenames = getattr(self.comfy, "lora_filenames", None)
            active = active_lora_pipelines(settings)
            uses_loras = ("primary" in active and any(item["enabled"] for item in settings["loras"])) or (
                "secondary" in active and any(item["enabled"] for item in settings["single"]["loras_secondary"]))
            if uses_loras and not lora_filenames:
                raise ComfyError("ComfyUI 客户端无法读取 LoRA 列表")
            available_loras = await lora_filenames() if uses_loras else []
            if "primary" in active:
                settings["loras"] = validate_loras(settings, available_loras)
            if "secondary" in active:
                settings["single"]["loras_secondary"] = validate_loras({"loras": settings["single"]["loras_secondary"]}, available_loras)
            resource_inventory = getattr(self.comfy, "resource_inventory", None)
            if resource_inventory and self.resource_resolver is None:
                resources = await resource_inventory()
                issues = self._resource_inventory_issues(
                    settings,
                    resources,
                    legacy_requested=(
                        not v2_workflow
                        and settings.get("pipeline_version", 2) < 3
                        and any(
                            key in (overrides or {})
                            for key in ("hires", "detailers", "cfg_zero_star", "second_sampler")
                        )
                    ),
                )
                if issues:
                    first = issues[0]
                    legacy_messages = {
                        "model": "主模型不存在",
                        "sampler": "Sampler 不可用",
                        "scheduler": "Scheduler 不可用",
                        "second_sampler": "2ndSampler Sampler 不可用",
                        "second_scheduler": "2ndSampler Scheduler 不可用",
                        "upscale_model": "高清修复模型不存在",
                    }
                    prefix = legacy_messages.get(first["type"], f"{first['label']}不可用")
                    raise WorkflowError(f"{prefix}: {first['name']}")
            binding_snapshot = None
            if (self.lora_library is not None and settings.get("workbench") == "random"
                    and settings["model_profile"] == "anima" and settings.get("random_character")
                    and binding_policy(regeneration) == "current"):
                trigger_revision = getattr(getattr(self.lora_library, "trigger_store", None), "revision", None)
                binding_snapshot = copy.deepcopy(await self.lora_library.binding_snapshot())
            self._ensure_accepting()
            if only_if_idle and (self.active() or self.queue or not await self.comfy.queue_idle()):
                raise BatchConflict("有任务正在运行或等待，请在队列空闲后再试生成。")
            if self.active() and len(self.queue) >= MAX_QUEUE:
                raise BatchConflict(f"队列已满(最多 {MAX_QUEUE} 个)")
            environment_id = await self._verify_environment()
            # No await from this final revision check through copying the selected records.
            # Slow resource and binding lookups above must not mix old rules with new inputs.
            request.validate(self.catalog, self.krea_motifs)
            self._ensure_accepting()
            if (regeneration is None and native_five
                    and settings.get("custom_pools", []) != self.catalog.custom_pools):
                raise BatchConflict("自定义池已变化，请刷新池列表后重新提交")
            if rules and not frozen_text and settings["workbench"] == "random":
                if self.prompt_rules.revision(profile) != rules.revision(profile):
                    raise BatchConflict("提示词替换规则已变化，请核对后重新提交")
            if trigger_revision is not None and trigger_revision != self.lora_library.trigger_store.revision:
                raise BatchConflict("LoRA 触发词已变化，请核对后重新提交")
            if binding_snapshot and (store := getattr(self.lora_library, "store", None)) is not None:
                if binding_snapshot["revision"] != store.data["revision"]:
                    raise BatchConflict("人物绑定已变化，请核对后重新提交")
            cast_sources = self.prepare_cast_sources(settings, regeneration, rules=rules)
            if cast_sources is not None:
                cast_sources = copy.deepcopy(cast_sources, {id(rules): rules})
            if self.catalog and not settings["krea_cast"]["enabled"] and settings.get("workbench") != "single" and not (
                regeneration and regeneration.get("mode") in {"replay", "prompt_variant"}
            ):
                validation_settings = settings
                if regeneration and regeneration.get("mode") == "content_redraw":
                    # Preserved dimensions use historical effective prompts,
                    # even if their current source now needs classification.
                    validation_settings = copy.deepcopy(settings)
                    for section in (regeneration.get("fixed_selection") or {}):
                        validation_settings[f"random_{section}"] = False
                if regeneration and regeneration.get("mode") == "content_redraw" and isinstance(self.catalog, PromptCatalog):
                    previous_orders = _redraw_orders(regeneration)
                    self.catalog.validate_settings(validation_settings, previous_orders=previous_orders)
                else:
                    self.catalog.validate_settings(validation_settings)
            candidates = None
            if native_five and not frozen_text and cast_sources is None:
                candidates = freeze_candidates(self.catalog, settings, regeneration)
                if binding_snapshot:
                    characters = {item["id"] for item in candidates.get("character", ())}
                    binding_snapshot["bindings"] = {key: value for key, value in binding_snapshot["bindings"].items()
                                                    if key in characters}
            entry = {
                "candidates": candidates,
                "settings": settings, "seeds": seeds, "regeneration": regeneration,
                "binding_snapshot": binding_snapshot, "cast_sources": cast_sources, "rules": rules,
                "kind": "generation", "resource_resolution": resource_resolution, "environment_id": environment_id,
            }
            if not replay and settings["pipeline_version"] >= 3 and settings["upscalers"]["post_sampler"]["enabled"]:
                entry["randomize_post_sampler"] = True
            if self.resource_resolver is not None:
                await self.requests.model_consent.check(resource_resolution["model_load"], environment_id,
                                                        request.content_digest, model_confirmation)
            encoded = await self.requests.encode_input(request, entry)
            async with self._start_lock:
                self._ensure_accepting()
                if admission_epoch != self._queue_epoch:
                    raise BatchConflict("队列已清空，本次准备已失效")
                if only_if_idle and (self.active() or self.queue):
                    raise BatchConflict("有任务正在运行或等待，请在队列空闲后再试生成。")
                queued = self.active()
                if queued and len(self.queue) >= MAX_QUEUE:
                    raise BatchConflict(f"队列已满(最多 {MAX_QUEUE} 个)")
                # Singles retain their individual submission date, even across midnight.
                folder = self._random_folder() if settings["workbench"] == "random" and not queued else None

                async def accept():
                    receipt = await self.requests.accept(request, entry, encoded=encoded, queued=queued, folder=folder)
                    return self._publish(entry, receipt, queued)

                return await finish_mutation(accept())

    async def _verify_environment(self, expected: str | None = None) -> str:
        verify = getattr(self.comfy, "verify_environment", None)
        identity = await verify(expected) if verify else getattr(self.comfy, "environment_id", None)
        if (not isinstance(identity, str) or not identity or len(identity) > 128 or
                any(not (c.isascii() and (c.isalnum() or c in "-_:")) for c in identity) or
                expected is not None and expected != identity):
            raise ComfyError("无法确认原生成环境，未派发任务")
        return identity

    async def recall(self, request: BatchRequest) -> dict | None:
        existing = await self.requests.lookup(request)
        if existing is None:
            return None
        if self.state and self.state["id"] == existing["id"]:
            return self.snapshot()
        if existing["status"] == "queued":
            for index, queued in enumerate(self.queue):
                if queued.get("id") == existing["id"]:
                    existing.update(position=index + 1, resource_resolution=queued.get("resource_resolution"))
                    break
        return existing

    @staticmethod
    def _random_folder() -> str:
        return f"{OUTPUT_FOLDER}/Random/{datetime.now():%Y-%m-%d/%H-%M-%S}"

    def _publish(self, entry: dict, receipt: dict, queued: bool) -> dict:
        if receipt.get("recalled"):
            return receipt
        entry.update(receipt)
        if queued:
            # Waiting batches reload these potentially large values from the receipt.
            for name in ("candidates", "cast_sources", "binding_snapshot", "rules", "regeneration"):
                entry.pop(name)
            self.queue.append(entry)
            return {key: entry[key] for key in ("id", "request_id", "queue_id", "admission_order",
                                               "kind", "resource_resolution")} | {
                "status": "queued", "position": len(self.queue), "count": entry["settings"]["count"],
            }
        self._begin_batch(entry)
        return self.snapshot()

    def _begin_batch(self, entry: dict) -> None:
        batch_id = entry["id"]
        self._run_epoch = self.switch.epoch
        settings = entry["settings"]
        resource_resolution = entry["resource_resolution"]
        random_folder = entry["output_folder"] if settings["workbench"] == "random" else None
        self.stop_requested = False
        self._clear_preview()
        self._submitted_node_stages = {}
        self._cancel_tasks = {key: task for key, task in self._cancel_tasks.items() if not task.done()}
        self.state = {
            "id": batch_id,
            "request_id": entry["request_id"],
            "admission_order": entry["admission_order"],
            "environment_id": entry["environment_id"],
            "kind": "generation",
            "stage": "generating",
            "generation_phase": "preparing",
            "status": "running",
            "total": settings["count"],
            "completed": 0,
            "unknown_count": 0,
            "output_count": 0,
            "current": 0,
            "prompt_id": "",
            "error": "",
            "cancel_state": "not_requested",
            "memory_release": "not_requested",
            "memory_release_message": "",
            "settings": copy.deepcopy(settings),
            "resource_resolution": copy.deepcopy(resource_resolution),
        }
        continuation = entry.get("continuation")
        if continuation:
            self.state.update(**continuation.progress)
        self.task = asyncio.create_task(self._run(
            batch_id, settings, entry["seeds"], entry["regeneration"], entry["binding_snapshot"],
            resource_resolution, entry["cast_sources"], entry["rules"], candidates=entry["candidates"],
            randomize_post_sampler=entry.get("randomize_post_sampler", False),
            random_folder=random_folder, input_digest=entry["input_digest"], continuation=continuation,
        ))

    def queue_snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "queue_id": entry["queue_id"],
                **{key: entry[key] for key in ("id", "request_id", "admission_order") if key in entry},
                "position": index + 1,
                "count": entry["settings"].get("count", 1),
                "model_name": entry["settings"].get("model_name", ""),
                "kind": entry.get("kind", "generation"),
                **({"prompt_kind": entry["settings"].get("kind", "legacy_preview")}
                   if entry.get("kind") == "prompt_preview" else {}),
                "workbench": entry["settings"].get("workbench", "random"),
                "resource_resolution": entry.get("resource_resolution"),
            }
            for index, entry in enumerate(self.queue)
        ]

    def prepare_cast_sources(self, settings: dict, regeneration: dict | None = None, *, rules=None) -> dict[str, list] | None:
        return krea_cast.prepare_sources(settings, self.catalog, self.krea_motifs, regeneration,
                                         rules=rules if rules is not None else self.prompt_rules)

    def _resolve_prompt(
        self, settings: dict[str, Any], prompt_seed: int, *, draw_session: DrawSession | None = None,
        rules: PromptRuleStore | None = None, defer_compilation: bool = False, catalog=None,
    ) -> dict[str, Any]:
        """Resolve Anima taxonomy pools or one seeded Krea natural prompt."""
        catalog = self.catalog if catalog is None else catalog
        if settings.get("workbench") == "single":
            text = compose_prompt(settings)
            return {"composer_prompt": text, "full_prompt": text, "selected": {}}
        if settings.get("krea_cast", {}).get("enabled"):
            sources = self.prepare_cast_sources(settings, rules=rules)
            return krea_cast.resolve(settings, prompt_seed, sources, draw_session, rules=rules)
        if settings.get("model_profile") == "krea2":
            extra = str(settings.get("extra_prompt") or "").strip()
            return {"composer_prompt": extra, "full_prompt": extra, "selected": {}}
        if isinstance(catalog, PromptCatalog):
            return catalog.resolve_prompt(settings, prompt_seed, draw_session=draw_session, rules=rules, defer_compilation=defer_compilation)
        if catalog:
            if draw_session is not None:
                return catalog.resolve_prompt(settings, prompt_seed, draw_session=draw_session)
            return catalog.resolve_prompt(settings, prompt_seed)
        return {"composer_prompt": "", "full_prompt": "", "selected": {}}

    async def remove_queued(self, queue_id: str) -> bool:
        async with self._start_lock:
            for entry in self.queue:
                if entry["queue_id"] == queue_id and entry["kind"] == "generation":
                    async def remove():
                        await self.requests.remove([entry["id"]])
                        self.queue.remove(entry)
                        self._wake_prompt_cache()
                        if "continuation" in entry:
                            await self.resume_service.refresh()

                    await finish_mutation(remove())
                    return True
            return False

    def snapshot(self) -> dict[str, Any] | None:
        return copy.deepcopy(self.state) if self.state else None

    async def request_stop(self, batch_id: str, clear_queue: bool = True) -> dict[str, Any]:
        async with self._start_lock:
            return await finish_mutation(self._request_stop(batch_id, clear_queue, release_memory=True))

    async def _request_stop(self, batch_id: str, clear_queue: bool = True,
                            *, release_memory: bool = False, switch_attempt: str | None = None) -> dict[str, Any]:
        async with self._dispatch_lock:
            if not self.state or self.state["id"] != batch_id:
                raise KeyError(batch_id)
            stopping = self.active() and self.state.get("status") in {"running", "stopping"}
            preview = self.state.get("kind") == "prompt_preview"
            if switch_attempt and (not stopping or preview or self.stop_requested
                                   or self.state.get("attempt_id") != switch_attempt
                                   or self.state.get("attempt_status") not in {"sending", "submitted"}
                                   or self.state.get("generation_phase") == "saving"):
                return self.snapshot()
            pending = self.queue if clear_queue else []
            removed_continuation = any("continuation" in item for item in pending)
            await self.requests.remove(
                [item["id"] for item in pending if item["kind"] == "generation"],
                previews=[item["job_id"] for item in pending if item["kind"] == "prompt_preview"],
                stop_id=batch_id if stopping else None, stop_preview=preview,
            )
            if clear_queue:
                self._queue_epoch += 1
                self.queue.clear()
                self._wake_prompt_cache()
            if stopping and self.state.get("status") in {"running", "stopping"}:
                self.stop_requested = True
                self.state["status"] = "stopping"
                if release_memory and not preview and self.state.get("memory_release") == "not_requested":
                    self.state.update(memory_release="pending", memory_release_message="任务停止后将清缓存与垃圾回收")
        if stopping and self.state.get("prompt_id") and self.state.get("attempt_status") != "completed":
            await self._interrupt_current(wait=not switch_attempt)
        if removed_continuation:
            await self.resume_service.refresh()
        return self.snapshot()

    async def wait(self) -> dict[str, Any] | None:
        # 队列自动接续会替换 self.task,循环等待直到全部批次收尾。
        while self.task and not self.task.done():
            await self.task
            await asyncio.sleep(0)
        return self.snapshot()

    async def _binding_inventory(self, expected=()) -> dict[str, Any]:
        if self.lora_library is not None and hasattr(self.lora_library, "available_bindings"):
            return await self.lora_library.available_bindings(expected)
        classify = getattr(self.comfy, "resource_classifications", None)
        if classify is None:
            raise ComfyError("无法核验人物 LoRA 的模型归属")
        inventory = await classify("loras", refresh=True)
        if not isinstance(inventory, dict) or not isinstance(inventory.get("items"), list):
            raise ComfyError("LoRA 资源分类清单无效")
        return inventory

    async def _prepare_character_loras(self, settings: dict[str, Any], resolved: dict[str, Any],
                                      snapshot: dict[str, Any] | None,
                                      regeneration: dict[str, Any] | None) -> PreparedBindings:
        historical = runtime_snapshot(regeneration)
        policy = binding_policy(regeneration)
        if settings.get("workbench") != "random" or settings.get("model_profile") != "anima":
            return PreparedBindings(settings, resolved, {})
        if historical and policy != "current":
            # Unlike a new binding, every enabled historical resource is
            # required. Recheck at execution, since this task may have queued.
            expected = frozen_adapters(settings, historical)
            inventory = await self._binding_inventory(expected)
            validate_frozen_resources(settings, historical, inventory)
            historical["effective_loras"] = copy.deepcopy(settings["loras"])
            if policy == "preserve_character":
                resolved = append_trigger_words(resolved, historical.get("automatic_trigger_words", []))
            return PreparedBindings.checked(copy.deepcopy(settings), resolved, historical, inventory)
        if snapshot is None:
            return PreparedBindings(settings, resolved, {})
        characters = resolved.get("selected", {}).get("character", [])
        bound = [row for item in characters for row in
                 (snapshot.get("bindings") or {}).get(item.get("id"), {}).get("loras", []) if row.get("enabled", True)]
        inventory = await self._binding_inventory(bound) if bound else {"items": []}
        effective, runtime = resolve_character_loras(settings, resolved.get("selected", {}), snapshot, inventory)
        resolved = append_trigger_words(resolved, runtime["automatic_trigger_words"])
        return PreparedBindings.checked(effective, resolved, runtime, inventory)

    def _new_draw_session(
        self, settings: dict[str, Any], *, seeds: dict[str, int] | None, regeneration: dict[str, Any] | None,
        candidates: dict | None = None, cast_sources=None,
    ) -> DrawSession | None:
        mode = (regeneration or {}).get("mode")
        if settings["workbench"] != "random" or mode in {"replay", "prompt_variant"}:
            return None
        previous_ids = {}
        if settings.get("krea_cast", {}).get("enabled"):
            if mode == "settings_reroll":
                previous_ids = krea_cast.previous_ids(regeneration.get("original_selection"))
                if previous := krea_cast.previous_combination(regeneration.get("original_selection")):
                    previous_ids["krea_cast.combination"] = previous
        elif settings["model_profile"] == "krea2":
            return None
        else:
            sections = regeneration["redraw_sections"] if mode == "content_redraw" else sections_for(settings)
            if not any(settings[f"random_{section}"] for section in sections):
                return None
        fixed_seed = (seeds or {}).get("prompt_seed")
        recent = None
        if self.draw_store and fixed_seed is None:
            recent = relevant_recent(self.draw_store.snapshot(), candidates, cast_sources)
        return DrawSession(session_seed=fixed_seed if fixed_seed is not None else secrets.randbits(31),
                           recent=recent, previous_ids=previous_ids)

    async def _run(
        self,
        batch_id: str,
        settings: dict[str, Any],
        seeds: dict[str, int] | None = None,
        regeneration: dict[str, Any] | None = None,
        binding_snapshot: dict[str, Any] | None = None,
        resource_resolution: dict[str, Any] | None = None,
        cast_sources: dict[str, list] | None = None,
        rules: PromptRuleStore | None = None,
        *,
        random_folder: str | None,
        candidates: dict | None = None,
        input_digest: str,
        continuation: Continuation | None = None,
        randomize_post_sampler: bool = False,
    ) -> None:
        draw_session = None
        attempt = None
        stage = "preparing"
        environment_id = self.state["environment_id"]
        # A supplement reuses the frozen text of its own earlier attempt. It
        # does not change a new creation into a run from a historical work.
        historical_run = regeneration is not None
        replacement = continuation.replacement if continuation else None
        replacing = replacement["attempt_id"] if replacement else None
        try:
            if replacement:
                settings, seeds, regeneration = replacement_settings(replacement)
                # The draw cursor has already moved past this slot. Replay its
                # recorded card recipe just as we replay its encoder text.
                cast_sources = None
                binding_snapshot = None
            catalog = BatchCatalog(candidates) if candidates is not None else self.catalog
            prompt_settings = settings
            natural_fields = None
            if is_krea_random(settings):
                natural_fields = {field: copy.deepcopy(settings[field]) for field in
                                  ("extra_prompt", "negative_prompt", "lora_managed_triggers")}
                if (regeneration or {}).get("mode") in {"replay", "prompt_variant"}:
                    natural_fields.update((regeneration.get("prompt_assembly") or {}).get("authored_fields", {}))
                elif rules:
                    settings, _ = rules.normalize_settings(settings, model_profile=settings["model_profile"])
                    prompt_settings = {**settings, "lora_managed_triggers": natural_fields["lora_managed_triggers"]}
            single_runtime = await self._prepare_single_runtime(settings, regeneration) if settings.get("workbench") == "single" else None
            if continuation and continuation.cursor:
                draw_session = continuation.session
                previous_draw = continuation.cursor
            else:
                draw_session = self._new_draw_session(settings, seeds=seeds, regeneration=regeneration,
                                                      candidates=candidates, cast_sources=cast_sources)
                previous_draw = await self.requests.prepare_draw(batch_id, 0, draw_session)
                async with self._dispatch_lock:
                    if self.stop_requested:
                        raise ComfyAborted("收到停止请求")
                    await self.requests.start_draw(batch_id, previous_draw)
            last_filename_time: datetime | None = None
            start = continuation.position + 1 if continuation else 1
            positions = [replacement["sequence"]] if replacement else range(start, settings["count"] + 1)
            for sequence in positions:
                if self.stop_requested or self._run_epoch != self.switch.epoch:
                    break
                self.state.update(current=sequence, prompt_id="", generation_phase="preparing")
                self._clear_preview()
                spectrum_inputs = (resource_resolution or {}).get("spectrum_inputs")
                frozen = (regeneration or {}).get("frozen_spectrum")
                if settings.get("spectrum_enabled") and spectrum_inputs is None:
                    from .moss_workflow import spectrum_parameters
                    inventory = await self.comfy.resource_inventory()
                    spectrum_inputs = spectrum_parameters((inventory.get("node_inputs") or {}).get("SpectrumMOSSImageAdaptive"), frozen)
                # 固定提示词种子可复现整批抽选顺序，每张仍保留原本的种子取值。
                sample_seed = seeds["sample_seed"] if seeds else secrets.randbelow(MAX_SAMPLE_SEED + 1)
                prompt_seed = (
                    seeds["prompt_seed"]
                    if seeds and "prompt_seed" in seeds
                    else regeneration.get("prompt_seed")
                    if regeneration and regeneration.get("mode") == "prompt_variant"
                    else secrets.randbelow(2**31)
                )
                trial = draw_session.fork() if draw_session is not None else None
                if cast_sources is not None:
                    resolved = krea_cast.resolve(prompt_settings, prompt_seed, cast_sources, trial, regeneration, rules=rules,
                                                authored_fields=natural_fields)
                elif regeneration:
                    resolved = self._resolve_regeneration(prompt_settings, prompt_seed, regeneration, draw_session=trial,
                                                          rules=rules, defer_compilation=True, catalog=catalog)
                else:
                    resolved = self._resolve_prompt(prompt_settings, prompt_seed, draw_session=trial, rules=rules,
                                                    defer_compilation=True, catalog=catalog)
                bindings = await self._prepare_character_loras(settings, resolved, binding_snapshot, regeneration)
                effective_settings, resolved, lora_runtime = bindings.settings, bindings.resolved, bindings.runtime
                if "compile_five_pool" in resolved:
                    resolved = compile_selection(catalog, effective_settings, resolved["selected"], rules,
                                                 **resolved["compile_five_pool"])
                if "assembly" in resolved and (regeneration or {}).get("mode") not in {"replay", "prompt_variant"}:
                    effective_settings = dict(effective_settings)
                    previous = (regeneration or {}).get("prompt_assembly") or {}
                    preserved_lora = bool(previous and (regeneration or {}).get("mode") == "content_redraw"
                                          and "character" not in regeneration["redraw_sections"])
                    raw_managed = settings.get("lora_managed_triggers", [])
                    append_loras(resolved, raw_managed, rules,
                                 frozen_words=previous.get("manual_lora_words") if previous else None)
                    words = lora_runtime.get("automatic_trigger_words", [])
                    append_loras(resolved, words, rules, automatic=True,
                                 frozen_words=previous.get("automatic_lora_words") if preserved_lora else None)
                    resolved["assembly"]["authored_fields"] = {
                        "negative_prompt": settings["negative_prompt"], "lora_managed_triggers": list(raw_managed),
                        "manual_artist": settings["manual_artist"],
                    }
                    if previous.get("authored_fields") and (regeneration or {}).get("mode") == "content_redraw":
                        resolved["assembly"]["authored_fields"].update(previous["authored_fields"])
                    word_pairs = resolved["assembly"]["manual_lora_words"] + resolved["assembly"]["automatic_lora_words"]
                    effective_settings["lora_managed_triggers"] = list(dict.fromkeys(pair["text"] for pair in word_pairs))
                    if rules:
                        effective_settings["negative_prompt"] = rules.normalize_text(
                            settings["negative_prompt"], "negative", model_profile=settings["model_profile"])[0]
                    if regeneration and "frozen_negative_prompt" in regeneration:
                        effective_settings["negative_prompt"] = regeneration["frozen_negative_prompt"]
                if lora_runtime:
                    self.state["lora_runtime"] = copy.deepcopy(lora_runtime)
                    self.state["lora_warning_count"] = self.state.get("lora_warning_count", 0) + len(lora_runtime.get("skipped", []))
                if rules is not None and cast_sources is None and "assembly" not in resolved and settings.get("workbench") != "single" and not (
                    regeneration and regeneration.get("frozen_positive_prompt")
                ):
                    protected = effective_settings.get("lora_managed_triggers", [])
                    composer_prompt, _ = rules.normalize_text(
                        resolved["composer_prompt"],
                        "positive",
                        protected_lora_words=protected,
                        model_profile=settings["model_profile"], apply_custom=settings["model_profile"] == "anima",
                    )
                    full_prompt, _ = rules.normalize_text(
                        resolved["full_prompt"],
                        "positive",
                        protected_lora_words=protected,
                        model_profile=settings["model_profile"], apply_custom=settings["model_profile"] == "anima",
                    )
                    selected = copy.deepcopy(resolved["selected"])
                    for entries in selected.values():
                        for snapshot in entries:
                            if snapshot.get("snapshot_version") != 2:
                                continue
                            snapshot["prompt"], _ = rules.normalize_text(
                                snapshot["prompt"], "positive", protected_lora_words=protected,
                                model_profile=settings["model_profile"],
                            )
                            if snapshot.get("trigger"):
                                trigger, _ = rules.normalize_text(
                                    ", ".join(split_prompt(snapshot["trigger"])),
                                    "positive", protected_lora_words=protected,
                                    model_profile=settings["model_profile"],
                                )
                                snapshot["trigger"] = split_prompt(trigger)
                    resolved = {
                        **resolved,
                        "composer_prompt": composer_prompt,
                        "full_prompt": full_prompt,
                        "selected": selected,
                    }
                submitted_at = datetime.now().replace(microsecond=0)
                filename_time = submitted_at
                if last_filename_time is not None and filename_time <= last_filename_time:
                    filename_time = last_filename_time + timedelta(seconds=1)
                last_filename_time = filename_time
                folder = random_folder or f"{OUTPUT_FOLDER}/Single/{submitted_at:%Y-%m-%d}"
                # A resume can re-enter an existing random folder, even with the same clock and seed.
                prefix = await self.history.reserve_single_prefix(batch_id, folder, filename_time, sample_seed)
                submission_args = (
                    effective_settings, sample_seed, prompt_seed, prefix, self.client_id, sequence
                )
                execution_context = new_execution_context() if settings.get("pipeline_version", 2) >= 3 else None
                post_sampler_seed = None
                if execution_context is not None and settings["upscalers"]["post_sampler"]["enabled"]:
                    if randomize_post_sampler and not replacement:
                        # Draw uniformly from the inclusive seed range with the base seed removed.
                        draw = secrets.randbelow(MAX_SAMPLE_SEED)
                        post_sampler_seed = draw if draw < sample_seed else draw + 1
                    else:
                        # Pre-upgrade batches and artworks shared the base image seed.
                        post_sampler_seed = (regeneration or {}).get("frozen_post_sampler_seed", sample_seed)
                # The renderer receives the resolved prompt for both model
                # profiles.  Krea 2 deliberately has no Anima catalog, so
                # gating these arguments on ``self.catalog`` would silently
                # discard its natural-language pool selection.
                plan = (resource_resolution or {}).get("model_load")
                if self.resource_resolver is not None and (not plan or historical_run and (
                        plan.get("status") != "required" or not plan.get("original")
                        or plan["target"]["sha256"] != plan["original"]["sha256"])):
                    raise WorkflowError("该批次缺少可核对的主模型依据，不能继续派发")
                protected = model_attempt(plan, uuid.uuid4().hex) if plan else None
                payload = self.templates.submission(
                    *submission_args,
                    resolved_prompt=resolved["composer_prompt"],
                    resolved_selection=resolved["selected"],
                    resolved_prompt_full=resolved["full_prompt"],
                    frozen_positive_prompt=(regeneration or {}).get(
                        "frozen_positive_prompt", ""
                    ),
                    frozen_negative_prompt=(regeneration or {}).get(
                        "frozen_negative_prompt", ""
                    ),
                    **({"single_runtime": single_runtime} if single_runtime is not None else {}),
                    **({"execution_nonce": execution_context["execution_nonce"]} if execution_context is not None else {}),
                    **({"post_sampler_seed": post_sampler_seed} if post_sampler_seed is not None else {}),
                    **({"spectrum_inputs": spectrum_inputs} if spectrum_inputs is not None else {}),
                    **({"resolved_resources": True} if self.resource_resolver is not None else {}),
                    **({"model_load": protected} if protected else {}),
                )
                if plan and protected is None and settings["pipeline_version"] == 2 and self._uses_v2_workflow():
                    from .native_v2_workflow import prepare_native_v2
                    prepare_native_v2(payload, self.templates.ui)
                assembly = copy.deepcopy(resolved.get("assembly") or {})
                encoders = encoder_prompt_inputs(payload.get("prompt", {}))
                if encoders:
                    if not assembly:
                        kind = "single" if single_runtime is not None else "cards" if settings["krea_cast"]["enabled"] else "text"
                        assembly = {"version": 1, "kind": kind, "model_profile": settings["model_profile"]}
                    else:
                        assembly.setdefault("kind", "five_pool")
                    assembly["encoder_inputs"] = encoders
                    cards = resolved["selected"].get("krea_cast")
                    if cards and "trigger_sources" in cards[0]:
                        assembly["trigger_sources"] = copy.deepcopy(cards[0]["trigger_sources"])
                if assembly or execution_context is not None or lora_runtime or resource_resolution:
                    metadata = payload.setdefault("extra_data", {}).setdefault("extra_pnginfo", {}).setdefault("anima_random_webui", {})
                if assembly:
                    if natural_fields is not None:
                        assembly["authored_fields"] = natural_fields
                        if "settings" in metadata:
                            metadata["settings"].update(natural_fields)
                    metadata["prompt_assembly"] = assembly
                if resolved.get("assembly") and "settings" in metadata:
                    metadata["settings"]["manual_artist"] = effective_settings["manual_artist"]
                if single_runtime is not None and settings["model_profile"] == "moss_image":
                    compiled = payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]["single_runtime"]
                    single_runtime = {**single_runtime, "effective_positive": copy.deepcopy(compiled["effective_positive"])}
                if execution_context is not None:
                    if post_sampler_seed is not None:
                        execution_context["post_sampler_seed"] = metadata["execution_context"]["post_sampler_seed"]
                    if settings["model_profile"] == "moss_image":
                        execution_context["moss_sampling"] = metadata["execution_context"]["moss_sampling"]
                    metadata["execution_context"] = copy.deepcopy(execution_context)
                    self.state["execution_context"] = copy.deepcopy(execution_context)
                if lora_runtime:
                    metadata["lora_runtime"] = copy.deepcopy(lora_runtime)
                self._track_output_stages(payload.get("prompt") or {})
                for key in ("progress_stage", "progress_stage_label", "failed_stage", "failed_stage_label"):
                    self.state.pop(key, None)
                self.state["preview_status"] = "waiting"
                # Dynamic bindings, reference uploads and the renderer can change the
                # graph after admission. Check the actual object headed to /prompt.
                checked, resource_versions = {}, {}
                get_version = getattr(self.comfy, "classification_generation", None)
                if self.resource_resolver is not None:
                    checked = await self.resource_resolver(
                        effective_settings, refresh=True, submission=payload,
                        **({"model_load": protected} if protected else {}),
                        frozen_spectrum=spectrum_inputs if spectrum_inputs is not None else frozen,
                    )
                    if get_version:
                        kinds = {item["kind"] for item in checked.get("resources", [])
                                 if item.get("kind") in ("models", "loras") and item.get("fingerprint")}
                        resource_versions = {kind: get_version(kind) for kind in kinds}
                    previous_files = (resource_resolution or {}).get("resources", [])
                    if replacement:
                        # Automatic LoRAs first become known at dispatch. Keep
                        # their original file evidence across a supplement.
                        previous_files = [*previous_files, *replacement["evidence"].get("resources", [])]
                    frozen_files = {"resources": [item for item in previous_files
                                                  if item.get("fingerprint") or item.get("verified_sha256")]}
                    frozen_files["resources"].extend(bindings.files)
                    changes = await compare_frozen_resources(self.comfy, frozen_files, checked)
                    if checked["issues"] or checked["replacements"] or changes:
                        detail = "；".join(item["message"] for item in checked["issues"] + changes)
                        raise WorkflowError("入队后资源已变化，请重新提交任务：" + (detail or "已冻结的模型不可用或文件已变化"))
                    if plan:
                        await recheck_model(self.comfy, plan, checked, environment_id)
                frozen_positive = (regeneration or {}).get("frozen_positive_prompt", "")
                active_pipeline = "primary"
                if single_runtime:
                    active_pipeline = (settings["single"]["dual"]["second_pipeline"]
                                       if settings.get("base_mode") == "dual_sampler"
                                       else settings["single"]["normal_pipeline"])
                recorded = {row["slot"]: row["text"] for row in encoders if row["pipeline"] == active_pipeline}
                positive = (single_runtime["effective_positive"][active_pipeline] if single_runtime
                            else frozen_positive or resolved["full_prompt"])
                history_positive = not (single_runtime or frozen_positive or resolved.get("assembly") or lora_runtime
                                        or settings["krea_cast"]["enabled"] or settings["model_profile"] == "moss_image"
                                        or "positive" in recorded)
                positive = recorded.get("positive", positive)
                negative = recorded.get("negative", (regeneration or {}).get(
                    "frozen_negative_prompt", effective_settings["negative_prompt"]))
                bound_resources = self._bound_resources(effective_settings)
                if resource_resolution:
                    # Automatic character bindings are resolved per image. The
                    # admitted batch continues to describe only its fixed inputs.
                    actual = copy.deepcopy(resource_resolution)
                    if "resources" in checked:
                        actual["resources"] = copy.deepcopy(checked["resources"])
                    bound_resources["resource_resolution"] = actual
                    metadata["resource_resolution"] = copy.deepcopy(actual)
                details = {
                    "positive_prompt": positive, "negative_prompt": negative, "resolved_prompt": positive or resolved["full_prompt"],
                    "settings": {**effective_settings, **natural_fields} if natural_fields is not None else effective_settings,
                    "resolved_selection": resolved["selected"], "bound_resources": bound_resources,
                    **({"prompt_assembly": assembly} if assembly else {}),
                    **({"single_runtime": single_runtime} if single_runtime is not None else {}),
                    **({"execution_context": execution_context} if execution_context is not None else {}),
                    **({"lora_runtime": lora_runtime} if lora_runtime else {}),
                }
                record = previous_draw if replacement else await self.requests.prepare_draw(batch_id, sequence, trial)
                proposal = await asyncio.to_thread(
                    Attempt.prepare, batch_id=batch_id, sequence=sequence, environment_id=environment_id,
                    input_digest=input_digest, sample_seed=sample_seed, prompt_seed=prompt_seed,
                    prefix=prefix, payload=payload, details=details, use_history_positive=history_positive,
                    resources=checked.get("resources", []), replacement_for=replacing,
                    attempt_id=protected.attempt_id if protected else None,
                )
                if self.stop_requested or self._run_epoch != self.switch.epoch:
                    break
                await self._verify_environment(environment_id)
                if replacing and await self.resume_service.check_attempt(replacing, replacing=True):
                    self.state.update(**await self.requests._call(counts, self.history.connection, batch_id))
                    break

                async def grant():
                    nonlocal attempt, draw_session, previous_draw, stage
                    async with self._dispatch_lock:
                        if (self.stop_requested or self.shutting_down or self._run_epoch != self.switch.epoch
                                or self.state.get("id") != batch_id
                                or self.state.get("status") != "running"):
                            return False
                        if getattr(self.comfy, "environment_id", environment_id) != environment_id:
                            raise ComfyError("生成环境在派发前已变化")
                        if any(get_version(kind) != stamp for kind, stamp in resource_versions.items()):
                            raise WorkflowError("生成资源已刷新，原检查结果过期，请重新核对")
                        await self.attempts.grant(proposal, record, previous_draw, replacement_for=replacing)
                        attempt, draw_session, previous_draw = proposal, trial, record
                        stage = "sending"
                        self.state.update(attempt_id=attempt.attempt_id, attempt_status=stage, generation_phase="submitting")
                        return True

                if not await finish_mutation(grant()):
                    break
                if isinstance(payload.get("extra_data"), dict):
                    payload["extra_data"]["atelier_attempt_id"] = attempt.attempt_id
                    png = payload["extra_data"].get("extra_pnginfo", {}).get("anima_random_webui")
                    if isinstance(png, dict):
                        png.update(batch_id=batch_id, attempt_id=attempt.attempt_id, sequence=sequence,
                                   sample_seed=sample_seed, prompt_seed=prompt_seed, positive_prompt=positive,
                                   negative_prompt=negative, resolved_selection=resolved["selected"],
                                   bound_resources=bound_resources)
                self._ensure_monitor()
                prompt_id = await self.comfy.submit(payload)
                if not valid_prompt_id(prompt_id):
                    raise BatchConflict("远端未返回有效任务编号，结果待核对")
                self.state["prompt_id"] = prompt_id
                await finish_mutation(self.attempts.acknowledge(attempt.attempt_id, prompt_id))
                stage = self.state["attempt_status"] = "submitted"
                self.state["generation_phase"] = "waiting"
                if self.stop_requested:
                    await self._interrupt_current()
                entry = await self.comfy.wait_for_history(prompt_id, should_abort=lambda: self.stop_requested)
                stage = self.state["generation_phase"] = "saving"

                async def record_outputs():
                    nonlocal attempt, stage
                    progress = await self.outputs.receive(
                        attempt.attempt_id, prompt_id, entry, current_client=self.comfy,
                    )
                    attempt = None
                    stage = "preparing"
                    self.state.update(**progress, attempt_status="completed")

                await finish_mutation(record_outputs())
                if self.stop_requested:
                    break

            await self._finish_batch(batch_id, "completed")
        except (ComfyAborted, asyncio.CancelledError):
            if attempt is not None:
                await self._interrupt_current()
                if self.state.get("cancel_state") != "confirmed" or stage == "saving":
                    error = self.state.get("cancel_warning") or "派发后中断，结果待核对"
                    await self._finish_batch(batch_id, "unknown", error, attempt)
                else:
                    await self._finish_batch(batch_id, "stopped", "", attempt)
            else:
                await self._finish_batch(batch_id, "stopped")
        except Exception as error:
            logger.warning("批次 %s 在 %s 阶段出错 (%s)", batch_id, stage, type(error).__name__)
            error_text = str(error)
            failed_stage = self._submitted_node_stages.get(str(getattr(error, "node_id", "")))
            if failed_stage:
                self.state["failed_stage"], self.state["failed_stage_label"] = failed_stage
                error_text = f"{failed_stage[1]}失败：{error_text}"
            # Older adapters report execution failures on the base exception with a concrete node.
            definite = (isinstance(error, ComfyExecutionError)
                        or (type(error) is ComfyError and bool(error.node_id) and stage == "submitted")
                        or (stage == "sending" and isinstance(error, ComfyHTTPError)
                            and error.status in {400, 401, 403, 404, 422}))
            status = "unknown" if attempt is not None and not definite else "error"
            if status == "unknown":
                error_text = "远端结果待核对，未重新派发：" + error_text
            blocked = (replacing is not None and not self.state.get("attempt_id")
                       and isinstance(error, (WorkflowError, ComfyError)))
            await self._finish_batch(batch_id, status, error_text, attempt, supplement_blocked=blocked)
        finally:
            try:
                if not replacement and self.draw_store and draw_session and (updates := draw_session.recent_updates()):
                    await self.draw_store.merge(updates)
            finally:
                await self._advance_queue()

    async def _finish_batch(self, batch_id: str, status: str, error: str = "", attempt: Attempt | None = None,
                            *, supplement_blocked: bool = False) -> None:
        async with self._dispatch_lock:
            if (status == "completed" or supplement_blocked) and self.stop_requested:
                status = "stopped"
            elif (status == "error" and attempt is None and not self.stop_requested
                  and self._run_epoch != self.switch.epoch and self.state["completed"] < self.state["total"]):
                # Review may fail as the old peer disappears. Keep that
                # diagnostic and retain the unsent positions for a fresh review.
                status, error = "paused", error or PAUSE_REASON
            elif supplement_blocked and self.state["unknown_count"]:
                status, error = "unknown", f"补图未派发，原序号仍待核对。{error}。修正后请手动继续或补图。"
            elif status == "completed" and self.state["unknown_count"]:
                status, error = "unknown", "仍有先前派发的序号待核对，未重新派发"
            elif status == "completed" and self.state["completed"] < self.state["total"]:
                position, *_ = await self.requests._call(self.requests._read_progress, batch_id)
                if position < self.state["total"]:
                    if self._run_epoch != self.switch.epoch:
                        status, error = "paused", PAUSE_REASON
                    else:
                        status, error = "interrupted", "尚有未开始的序号"
                else:
                    status, error = "error", "已派发的序号中存在明确失败，未重复派发"
            if attempt is not None:
                result = {"unknown": "unknown", "stopped": "cancelled", "error": "failed"}[status]
                await self.attempts.settle(attempt.attempt_id, result, error, prompt_id=self.state.get("prompt_id") or None)
                self.state["attempt_status"] = result
                if result == "unknown":
                    self.state.update(**await self.requests._call(counts, self.history.connection, batch_id))
            self.state.update(status=status, generation_phase=status, error=error)
        # The terminal decision excludes further grants and interrupts. A late
        # stop can still clear waiting jobs while storage acknowledges it. This
        # task remains active until the write completes and _advance_queue runs.
        await self.history.update_batch(batch_id, completed=self.state["completed"], status=status, error=error)
        if status == "completed":
            await self.requests.release_completed(batch_id)
        if status in ("unknown", "interrupted", "paused") or self.state["unknown_count"]:
            await self.resume_service.refresh()

    async def _advance_queue(self) -> None:
        """Only a still-present queue head can start after a slow restore or environment check."""
        self._clear_preview()
        self._wake_prompt_cache()
        async with self._start_lock:
            await self._release_stopped_memory()
            if self.stop_requested and self.state and self.state.get("status") == "unknown":
                ids = [row["id"] for row in self.queue if row["kind"] == "generation"]
                if ids:
                    await self.requests.remove(ids, pause=True)
                    self.queue[:] = [row for row in self.queue if row["kind"] != "generation"]
                    await self.resume_service.refresh()

        while True:
            async with self._start_lock:
                if self.shutting_down or not self.queue:
                    self._stop_monitor()
                    return
                head = self.queue[0]
                if head.get("kind") == "prompt_preview":
                    # Leave the profile visible to the independent vision scheduler until takeover.
                    try:
                        job = await self.prompt_jobs.get(head["job_id"])
                    except Exception as error:
                        await self.prompt_jobs.update(head["job_id"], status="error", error=str(error))
                        self.queue.pop(0)
                        continue
                    self.queue.pop(0)
                    if job["status"] == "cancelled":
                        continue
                    if head.get("environment_id"):
                        job["environment_id"] = head["environment_id"]
                    await self._begin_prompt_preview(job)
                    return

            failure = None
            try:
                entry = await self.requests.waiting_input(head)
                await self._verify_environment(entry["environment_id"])
            except Exception as error:
                failure = error
            async with self._start_lock:
                if self.shutting_down or not self.queue or self.queue[0] is not head:
                    continue
                try:
                    if failure is not None:
                        raise failure
                    folder = self._random_folder() if entry["settings"]["workbench"] == "random" else None
                    entry["output_folder"] = await self.requests.begin(entry, folder)
                except Exception as error:
                    logger.warning("队列任务启动失败: %s", error)
                    try:
                        await self.history.update_batch(head["id"], status="paused", error=str(error))
                        await self.resume_service.refresh()
                    except Exception as problem:
                        logger.error("等待批次状态保存失败，停止派发: %s", problem)
                        self._stop_monitor()
                        return
                    self.queue.pop(0)
                    continue
                self.queue.pop(0)
                self._begin_batch(entry)
                return

    async def _release_stopped_memory(self) -> None:
        """Finish manual-stop cleanup under _start_lock before any new dispatch.

        This stays in the runner's finally path, never in a detached task. The
        lock orders our requests. The extension also holds ComfyUI's queue lock
        until the lightweight cleanup finishes; only its response confirms it.
        """
        state = self.state
        if not state or state.get("memory_release") != "pending":
            return

        def outcome(value: str, message: str) -> None:
            state.update(memory_release=value, memory_release_message=message)

        if self.shutting_down or state.get("status") != "stopped":
            outcome("skipped", "任务未完成停止收尾或服务正在关闭，已跳过清缓存与垃圾回收")
            return
        if self.queue:
            outcome("skipped", "还有本地任务等待执行，已跳过清缓存与垃圾回收")
            return
        if state.get("prompt_id") and state.get("cancel_state") != "confirmed":
            outcome("skipped", "ComfyUI 尚未确认任务停止，已跳过清缓存与垃圾回收")
            return
        queue_idle = getattr(self.comfy, "queue_idle", None)
        cleanup_memory = getattr(self.comfy, "cleanup_memory", None)
        if queue_idle is None or cleanup_memory is None:
            outcome("skipped", "当前客户端不支持确认空闲并清缓存与垃圾回收")
            return
        release_started = False
        try:
            async with asyncio.timeout(MEMORY_RELEASE_TIMEOUT):
                idle = await queue_idle()
                if idle is not True:
                    outcome("skipped", "ComfyUI 队列仍有任务，已跳过清缓存与垃圾回收" if idle is False
                            else "无法确认 ComfyUI 队列空闲，已跳过清缓存与垃圾回收")
                    return
                release_started = True
                state["memory_release_message"] = "正在清缓存与垃圾回收…"
                await cleanup_memory()
            outcome("completed", "清缓存与垃圾回收已完成")
        except ComfyCleanupSkipped as error:
            outcome("skipped", str(error))
        except asyncio.CancelledError:
            outcome("failed" if release_started else "skipped",
                    "清理等待已中断，清缓存与垃圾回收完成情况未确认" if release_started
                    else "清理收尾已中断，已跳过清缓存与垃圾回收")
            raise
        except Exception:
            # A failed/uncertain cleanup never changes the stopped batch result,
            # retries later, or exposes a transport exception in the UI.
            outcome("failed" if release_started else "skipped",
                    "任务已停止，清理请求失败或超时，清缓存与垃圾回收完成情况未确认" if release_started
                    else "无法确认 ComfyUI 队列空闲，已跳过清缓存与垃圾回收")
            logger.warning("批次 %s 清缓存与垃圾回收未确认: %s", state.get("id"), state["memory_release_message"])

    def _ensure_monitor(self) -> None:
        if self._monitor_task and not self._monitor_task.done():
            return
        stream = getattr(self.comfy, "progress_stream", None)
        if stream is None:
            return
        self._monitor_task = asyncio.create_task(self._monitor_progress())
        self._monitor_tasks.add(self._monitor_task)
        self._monitor_task.add_done_callback(self._monitor_finished)

    def _monitor_finished(self, task: asyncio.Task[None]) -> None:
        self._monitor_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def _stop_monitor(self) -> None:
        if self._monitor_task and not self._monitor_task.done():
            self._monitor_task.cancel()
        self._monitor_task = None

    def _track_output_stages(self, graph: dict) -> None:
        self._submitted_node_stages = {}
        self._submitted_node_phases = {}
        for node_id, node in graph.items():
            if not isinstance(node, dict):
                continue
            key = str(node_id)
            meta = node.get("_meta")
            if isinstance(meta, dict) and meta.get("pipeline_stage"):
                stage = str(meta["pipeline_stage"])
                self._submitted_node_stages[key] = (stage, STAGE_LABELS.get(stage, str(meta.get("title") or stage)))
            kind = node.get("class_type")
            if kind in ("VAEDecode", "VAEDecodeTiled"):
                self._submitted_node_phases[key] = "decoding"
            elif kind in ("KSampler", "KSamplerAdvanced", "SamplerCustom", "SamplerCustomAdvanced"):
                self._submitted_node_phases[key] = "sampling"

    def _clear_preview(self) -> None:
        """Drop all ownership when a prompt, batch or processing stage changes."""
        self._advance_preview_epoch()
        self._preview_context = None
        self._preview_execution = None

    def _advance_preview_epoch(self) -> None:
        """Invalidate in-flight image reads, even when the next node has the same id."""
        self._preview_epoch += 1
        self.preview = None
        self.preview_metadata = None
        if self.state is not None:
            self.state["preview_epoch"] = self._preview_epoch
            for key in ("preview_id", "preview_prompt_id", "preview_node", "preview_status", "progress", "progress_node"):
                self.state.pop(key, None)

    def _reset_preview_connection(self) -> None:
        execution = self._preview_execution
        self._clear_preview()
        if execution and not execution[2]:
            self._preview_execution = execution

    def _consume_progress(self, item: dict[str, Any]) -> None:
        state = self.state
        if not state or state.get("status") not in ("running", "stopping"):
            return
        # LLM prompt processing can have its own progress stream; it must never
        # be mistaken for a frame from the subsequent image-generation prompt.
        if state.get("kind") != "generation" or state.get("stage") != "generating":
            return
        batch_id, prompt_id = state["id"], state.get("prompt_id")
        if not prompt_id:
            return
        context = self._preview_context
        context_matches = bool(context and context[:2] == (batch_id, prompt_id))
        execution = self._preview_execution
        execution_matches = bool(execution and execution[:2] == (batch_id, prompt_id))
        if item.get("kind") == "event":
            payload = item.get("payload")
            if not isinstance(payload, dict) or payload.get("type") not in ("progress", "executing"):
                return
            data = payload.get("data")
            if not isinstance(data, dict):
                return
            event_prompt = data.get("prompt_id")
            if event_prompt and event_prompt != prompt_id:
                # Old binary packets carry no identity. A foreign execution
                # event invalidates their inferred owner until ours is seen.
                self._preview_context = None
                return
            if not event_prompt and not context_matches:
                return
            node = str(data.get("node") or "")
            if payload["type"] == "executing":
                self._advance_preview_epoch()
                state["progress_node"] = node
                state["preview_status"] = "waiting"
                self._preview_execution = (batch_id, prompt_id, node)
                self._preview_context = (batch_id, prompt_id, node)
            else:
                try:
                    value, maximum = int(data.get("value") or 0), int(data.get("max") or 0)
                except (ValueError, TypeError, OverflowError):
                    return
                if value < 0 or maximum <= 0:
                    return
                node = node or (context[2] if context_matches else "")
                if not node:
                    return
                # Progress cannot reopen a completed execution or move back to
                # an earlier node after an executing event has advanced it.
                if execution_matches and node != execution[2]:
                    return
                if not execution_matches:
                    self._preview_execution = (batch_id, prompt_id, node)
                self._preview_context = (batch_id, prompt_id, node)
                state.setdefault("preview_epoch", self._preview_epoch)
                state["progress_node"] = node
                state["progress"] = {"value": min(value, maximum), "max": maximum}
            if state.get("generation_phase") != "saving":
                state["generation_phase"] = self._submitted_node_phases.get(node, "waiting")
            progress_stage = self._submitted_node_stages.get(node)
            if progress_stage:
                state["progress_stage"], state["progress_stage_label"] = progress_stage
            else:
                state.pop("progress_stage", None)
                state.pop("progress_stage_label", None)
            if state.get("preview_status") == "disconnected":
                state["preview_status"] = "live" if self.preview else "waiting"
            return
        if item.get("kind") != "preview":
            return
        frame_prompt, node = item.get("prompt_id"), item.get("node_id")
        if frame_prompt:
            if frame_prompt != prompt_id or not isinstance(node, str) or not node:
                return
            if execution_matches:
                node_ids = (node, item.get("display_node_id"), item.get("parent_node_id"))
                if not execution[2] or execution[2] not in node_ids:
                    return
        else:
            # Legacy frames are accepted only after an identified execution or
            # progress event on this connection and for this exact prompt.
            if not context_matches or not context[2]:
                return
            node = context[2]
        body, image_format = item.get("bytes"), item.get("format")
        if not isinstance(body, bytes) or not body or image_format not in ("jpeg", "png"):
            return
        # ComfyUI's metadata preview arrives before its progress event. It can
        # establish initial ownership after reconnect without accepting an
        # unidentified legacy frame from the previous connection.
        if not execution_matches:
            self._preview_execution = (batch_id, prompt_id, node)
        self._preview_seq += 1
        self.preview = (self._preview_seq, f"image/{image_format}", body)
        self.preview_metadata = {"batch_id": batch_id, "prompt_id": prompt_id, "node_id": node, "epoch": self._preview_epoch}
        state.update(preview_id=self._preview_seq, preview_prompt_id=prompt_id,
                     preview_node=node, preview_epoch=self._preview_epoch, preview_status="live")

    async def _monitor_progress(self) -> None:
        """通过 ComfyUI websocket 更新采样进度与实时预览。

        尽力而为:连接失败或断开只影响进度展示,不影响批次本身
        (批次完成仍由 wait_for_history 轮询判定)。
        """
        while self.active():
            # Never infer legacy-frame ownership from events before reconnect.
            self._reset_preview_connection()
            try:
                async for item in self.comfy.progress_stream(self.client_id):
                    self._consume_progress(item)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.debug("进度 websocket 中断,稍后重连: %s", error)
            self._preview_context = None
            self._advance_preview_epoch()
            if self.state and self.state.get("status") in ("running", "stopping") and self.state.get("stage") == "generating":
                self.state["preview_status"] = "disconnected"
            if not self.active():
                break
            await asyncio.sleep(2.0)

    async def _interrupt_current(self, *, wait: bool = True) -> None:
        """Share cancellation and queue confirmation for one owned prompt."""
        state = self.state
        if state is None:
            return
        prompt_id = state.get("prompt_id")
        if not prompt_id:
            state["cancel_state"] = "not_requested"
            return
        key = (str(state.get("id", "")), prompt_id)
        task = self._cancel_tasks.get(key)
        if task is None:
            state["cancel_state"] = "pending"
            job_id = key[0] if state.get("kind") == "prompt_preview" else None
            if job_id is not None:
                self._prompt_cancel_states[job_id] = {"prompt_id": prompt_id, "cancel_state": "pending"}
            task = asyncio.create_task(self._cancel_prompt_for_state(state, prompt_id, job_id))
            self._cancel_tasks[key] = task
        if wait:
            await asyncio.shield(task)

    async def _cancel_prompt_for_state(self, state: dict[str, Any], prompt_id: str,
                                     job_id: str | None = None) -> None:
        warning = ""
        try:
            async with asyncio.timeout(CANCEL_PROMPT_TIMEOUT):
                if state.get("environment_id"):
                    await self._verify_environment(state["environment_id"])
                await self._cancel_current_prompt(prompt_id, state.get("kind", "generation"))
        except (ComfyError, OSError, asyncio.TimeoutError) as error:
            warning = "取消请求未确认，远端任务可能继续执行；请在 ComfyUI 中检查"
            if "不支持" in str(error):
                warning = "当前环境不支持安全的定向取消。" + warning
            logger.warning("ComfyUI 任务取消未确认；本地任务将继续收尾: %s", warning)
        outcome = {"cancel_state": "unconfirmed" if warning else "confirmed"}
        if warning:
            outcome["cancel_warning"] = warning
        if (job_id is not None
                and self._prompt_cancel_states.get(job_id, {}).get("prompt_id") == prompt_id):
            self._prompt_cancel_states[job_id] = {"prompt_id": prompt_id, **outcome}
        if self.state is state and state.get("prompt_id") == prompt_id:
            state.update(outcome)
            if not warning:
                state.pop("cancel_warning", None)

    async def _cancel_current_prompt(self, prompt_id: str, kind: str) -> None:
        cancel = getattr(self.comfy, "cancel_prompt", None)
        if cancel is not None:
            await cancel(prompt_id)
        else:
            # A legacy global interrupt could stop someone else's active task.
            raise ComfyError("当前客户端不支持按任务取消，远端正在执行的任务可能继续")
        queued = getattr(self.comfy, "prompt_queued", None)
        if queued is None:
            raise ComfyError("当前客户端不能确认 ComfyUI 队列状态")
        for _ in range(40):
            present = await queued(prompt_id)
            if present is False:
                return
            if present is not True:
                raise ComfyError("当前客户端返回了无效的队列确认结果")
            await asyncio.sleep(0.1)
        raise ComfyError("取消请求后任务仍在 ComfyUI 队列中")

    def _resolve_regeneration(
        self,
        settings: dict[str, Any],
        prompt_seed: int,
        regeneration: dict[str, Any],
        *,
        draw_session: DrawSession | None = None,
        rules: PromptRuleStore | None = None, defer_compilation: bool = False, catalog=None,
    ) -> dict[str, Any]:
        catalog = self.catalog if catalog is None else catalog
        mode = regeneration["mode"]
        fixed_selection = copy.deepcopy(regeneration.get("fixed_selection") or {})
        if mode in {"replay", "prompt_variant"}:
            positive = regeneration["frozen_positive_prompt"]
            return {
                "composer_prompt": positive,
                "full_prompt": positive,
                "selected": fixed_selection,
                **({"assembly": regeneration["prompt_assembly"]} if "fragments" in (regeneration.get("prompt_assembly") or {}) else {}),
            }
        if mode == "settings_reroll":
            return self._resolve_prompt(settings, prompt_seed, draw_session=draw_session, rules=rules, defer_compilation=defer_compilation, catalog=catalog)
        if is_krea_random(settings):
            raise WorkflowError("当前随机提示词来源仅支持按配置整组重抽")
        if not catalog:
            raise WorkflowError("当前提示词目录不可用，无法重新抽取内容")
        restored, issues = resolve_history_selection(fixed_selection, settings, catalog)
        for section in fixed_selection:
            if section in issues:
                raise WorkflowError(issues[section])
        fixed_selection = restored
        redraw_settings = copy.deepcopy(settings)
        redraw_sections = regeneration["redraw_sections"]
        previous_orders = _redraw_orders(regeneration)
        if isinstance(catalog, PromptCatalog):
            return catalog.resolve_prompt(
                settings, prompt_seed, draw_session=draw_session, rules=rules, preserved=fixed_selection,
                previous_orders=previous_orders, previous_assembly=regeneration.get("prompt_assembly"), defer_compilation=defer_compilation,
            )
        for section in sections_for(settings):
            if section not in redraw_sections:
                redraw_settings[f"random_{section}"] = False
        moss_draw = uses_moss_tag_pool(settings) and settings["random_character"]
        for section, entries in fixed_selection.items():
            if moss_draw:
                for entry in entries:
                    entry["prompt"] = ", ".join(part for part in split_prompt(entry["prompt"])
                                                if normalize_text(part) not in MOSS_PERSON_TAGS)
            redraw_settings[f"fixed_{section}"] = ", ".join(item["prompt"] for item in entries)
        resolved = catalog.resolve_prompt(redraw_settings, prompt_seed, draw_session=draw_session,
                                               previous_orders=previous_orders,
                                               **({"preserved_characters": fixed_selection["character"]}
                                                  if moss_draw and "character" in fixed_selection else {}))
        merged = copy.deepcopy(resolved["selected"])
        for section, entries in fixed_selection.items():
            merged[section] = copy.deepcopy(entries)
        changed = any(
            [item.get("id") for item in merged.get(section, [])] != previous_orders[section]
            for section in redraw_sections
        )
        if not changed:
            raise WorkflowError("所选维度无可用替代组合")
        return {**resolved, "selected": merged}
