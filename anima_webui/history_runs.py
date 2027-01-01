"""One server-owned decision for inspecting and starting historical runs.

The browser can choose a mode, count and sections. Resource identities, the
original text, recorded bindings and replay seeds come from the selected work.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from .catalog import CatalogError, resolve_history_selection
from .pool_definitions import BUILTINS, is_custom_id, pool_name, sections_for
from .comfy import ComfyError
from .five_pool import has_empty_snapshot, recover_legacy
from .history_changes import AuxiliaryConsent, describe_changes, require_confirmation
from .history_models import HistoryOrigin
from .lora_binding import frozen_adapters, manual_settings, validate_frozen_resources
from .regeneration import is_krea_random, retired_pool_in_history
from .resource_resolution import resources_changed
from .resource_service import compare_frozen_resources
from .runner import REGENERATION_MODES, validate_seeds
from .workflow import CURRENT_PIPELINE_VERSION, RETIRED_KREA_POOL, WorkflowError, validate_settings

FROZEN = ("replay", "prompt_variant")
_REPLAY_WARNING = "复现沿用已记录的提示词与采样条件，硬件、节点版本和后处理可能影响最终像素。"


def requested_mode(body: dict) -> str:
    unknown = set(body) - {"mode", "count", "sections", "artwork", "resource_confirmation"}
    if unknown:
        raise WorkflowError(f"再生成请求包含未知参数: {', '.join(sorted(unknown))}")
    mode = body.get("mode")
    if not isinstance(mode, str) or mode not in REGENERATION_MODES:
        raise WorkflowError("mode 无效")
    return mode


def _count(body: dict) -> int:
    if body["mode"] == "replay":
        if "count" in body or "sections" in body:
            raise WorkflowError("replay 不接受 count 或 sections")
        return 1
    if "sections" in body and body["mode"] != "content_redraw":
        raise WorkflowError(f"{body['mode']} 不接受 sections")
    count = body.get("count", 4)
    if type(count) is not int or not 1 <= count <= 100:
        raise WorkflowError("count 必须是 1-100 之间的整数")
    return count


def _validate_sections(sections) -> None:
    if not isinstance(sections, list) or not sections:
        raise WorkflowError("content_redraw 至少选择一个重抽维度")
    if any(not isinstance(section, str) for section in sections):
        raise WorkflowError("sections 必须是字符串数组")
    if len(sections) != len(set(sections)):
        raise WorkflowError("重抽维度不能重复")
    invalid = {s for s in sections if s not in BUILTINS and not is_custom_id(s)}
    if invalid:
        raise WorkflowError(f"不支持的重抽维度: {', '.join(sorted(invalid))}")


def _selected_sections(sections, choices: dict) -> list[str]:
    if set(sections) - choices.keys():
        raise WorkflowError("所选维度不在原作品的池列表中")
    disabled = [choices[s]["label"] for s in sections if not choices[s]["random"]]
    if disabled:
        raise WorkflowError(f"这些维度在历史设置中不是随机池: {', '.join(disabled)}")
    missing = [f"{s if s in BUILTINS else c['label']}: {c['preserveReason']}" for s, c in choices.items()
               if c["random"] and s not in sections and not c["canPreserve"]]
    if missing:
        raise WorkflowError("无法可靠保留历史内容，请同时重抽: " + "；".join(missing))
    unavailable = [choices[s]["label"] for s in sections if not choices[s]["hasAlternative"]]
    if unavailable:
        raise WorkflowError("所选维度无可用替代组合: " + "、".join(unavailable))
    return sections


@dataclass(frozen=True)
class RecordedPrompts:
    positive: str
    negative: str
    assembly: dict
    selected: dict
    retired: bool

    @classmethod
    def read(cls, item: dict) -> RecordedPrompts:
        settings = item["settings"]
        assembly = item.get("prompt_assembly") or {}
        selected = item.get("resolved_selection")
        selected = selected if isinstance(selected, dict) else {}
        retired = retired_pool_in_history(settings, selected)
        if retired and "krea_prompt_pool" not in selected:
            selected = {**selected, "krea_prompt_pool": []}
        positive = next((text for text in (item.get("positive_prompt"), item.get("resolved_prompt"))
                         if isinstance(text, str) and text.strip()), "")
        saved = item.get("negative_prompt")
        recorded = next((row["text"] for row in assembly.get("encoder_inputs", [])
                         if row.get("slot") == "negative" and isinstance(row.get("text"), str)), None)
        if recorded is not None:
            negative = recorded
        elif isinstance(saved, str):
            # An empty encoder input is distinct from a missing historical field.
            negative = saved
        else:
            negative = settings.get("negative_prompt") or ""
        return cls(positive, negative, assembly, selected, retired)

    def missing(self) -> bool:
        return not self.positive and not has_empty_snapshot(self.assembly)


def _issues(entries) -> list[dict]:
    return [{**row, "type": row["code"], "label": row["module"], "name": row["message"]} for row in entries]


@dataclass(frozen=True)
class ReviewedAction:
    resolution: dict
    issues: list[dict]
    requirements: list[str]
    confirmation: dict | None = None

    @property
    def reasons(self) -> list[str]:
        return [f"{item['label']} 不可用: {item['name']}" for item in self.issues] + self.requirements

    def public(self) -> dict:
        replacements = self.resolution["replacements"]
        return {"available": not self.reasons, "reasons": self.reasons, "resourceIssues": self.issues,
                "replacements": replacements, "resourceChanged": resources_changed(replacements),
                **({"confirmation": self.confirmation} if self.confirmation else {})}

    def require_available(self) -> None:
        if self.reasons:
            raise WorkflowError("历史资源不可用: " + "；".join(self.reasons) + "。可载入设置后继续编辑。")


@dataclass(frozen=True)
class HistoryReview:
    item: dict
    origin: HistoryOrigin
    prompts: RecordedPrompts
    runtime: dict
    actions: dict[str, ReviewedAction]
    sections: dict
    restored: dict
    assembly: dict

    def public(self) -> dict:
        warnings = [_REPLAY_WARNING]
        if self.prompts.missing():
            warnings.append("历史记录缺少最终正向提示词，无法可靠回放。")
        default = self.actions.get("settings_reroll", self.actions["replay"])
        return {"artwork_ref": self.item["artwork_ref"], "sections": self.sections, "warnings": warnings,
                "resourceIssues": default.issues, "modes": {k: v.public() for k, v in self.actions.items()}}

    def prepare(self, body: dict) -> dict:
        mode = requested_mode(body)
        action = self.actions[mode]
        if action.issues:
            action.require_available()
        count = _count(body)
        if mode == "content_redraw":
            _validate_sections(body.get("sections"))
        action.require_available()
        require_confirmation(body, action.confirmation)
        prompts = self.prompts
        resolution = action.resolution
        settings = deepcopy(resolution["effective_settings"])
        settings["count"] = count
        seeds = None
        regeneration = {"mode": mode}
        if mode in FROZEN:
            settings["negative_prompt"] = prompts.negative
            regeneration.update(frozen_positive_prompt=prompts.positive, frozen_negative_prompt=prompts.negative,
                                fixed_selection=prompts.selected)
            if mode == "replay":
                seeds = {key: self.item[key] for key in ("sample_seed", "prompt_seed")}
                context = self.item.get("execution_context") or {}
                if "post_sampler_seed" in context:
                    regeneration["frozen_post_sampler_seed"] = context["post_sampler_seed"]
            else:
                regeneration["prompt_seed"] = self.item["prompt_seed"]
            if settings.get("spectrum_enabled") and (spectrum := _spectrum(self.item)) is not None:
                regeneration["frozen_spectrum"] = spectrum
            if settings.get("workbench") == "single":
                runtime = self.item.get("single_runtime") or {}
                if not runtime.get("effective_positive"):
                    runtime = {"positive": prompts.positive, "negative": prompts.negative,
                               "effective_positive": {"primary": prompts.positive, "secondary": prompts.positive}}
                regeneration["single_runtime"] = runtime
        else:
            regeneration["original_selection"] = prompts.selected
            if mode == "content_redraw":
                selected = _selected_sections(body.get("sections"), self.sections)
                fixed = {s: self.restored.get(s, []) for s, choice in self.sections.items()
                         if choice["random"] and s not in selected}
                if self.runtime and "character" not in selected:
                    resolution = self.actions["replay"].resolution
                    frozen = resolution["effective_settings"]
                    settings["loras"] = deepcopy(frozen["loras"])
                    settings["lora_managed_triggers"] = deepcopy(frozen.get("lora_managed_triggers", []))
                regeneration.update(frozen_negative_prompt=prompts.negative, redraw_sections=selected, fixed_selection=fixed)
            else:
                authored = prompts.assembly.get("authored_fields") or {}
                for key in ("negative_prompt", "extra_prompt", "manual_artist", "lora_managed_triggers"):
                    if key in authored:
                        settings[key] = deepcopy(authored[key])
        if self.assembly and mode != "settings_reroll":
            regeneration["prompt_assembly"] = self.assembly
        if self.runtime:
            regeneration["lora_runtime"] = self.runtime
        return {"overrides": settings, "seeds": seeds, "regeneration": regeneration,
                "resource_resolution": resolution, "origin": self.origin}


def _spectrum(item: dict):
    return (item.get("execution_context") or {}).get("moss_sampling", {}).get("spectrum")


async def _auxiliary_changes(manager, item: dict, resolution: dict, *, replacing=()) -> list[dict]:
    recorded = (item.get("bound_resources") or {}).get("resource_resolution") or {}
    # Current bindings replace the historical automatic stack, never manual
    # LoRAs or secondary pipeline files. Only that old stack can be absent.
    automatic = {entry["filename"].replace("\\", "/").casefold() for entry in replacing}
    dependencies = {"resources": [
        row for row in recorded.get("resources", [])
        if row["field"] != "model_name" and not (
            row["field"].startswith("loras.") and row["name"].replace("\\", "/").casefold() in automatic)
    ]}
    changes = await compare_frozen_resources(manager.comfy, dependencies, resolution)
    for change in resolution.get("replacements", []):
        if (change["field"] != "model_name" and change["reason"] != "path_normalized"
                and not any(entry["field"] == change["field"] for entry in changes)):
            changes.append({**change, "code": "historical_resource_changed",
                            "message": f"历史文件需要更换：{change['from']} → {change['to']}"})
    return _issues(changes)


def _redraw_choices(catalog, prompts, settings, effective, runtime, lora_lost):
    restored, problems = resolve_history_selection(prompts.selected, settings, catalog, prompts.positive)
    assembly = prompts.assembly
    if not isinstance(assembly.get("fragments"), list):
        assembly, ambiguous = recover_legacy(settings, restored, prompts.positive, runtime.get("automatic_trigger_words", []))
        problems.update(ambiguous)
    if lora_lost:
        problems["character"] = "历史人物 LoRA 已失效，请同时重抽人物以使用当前绑定"
    choices = {}
    for section in sections_for(settings):
        random = bool(settings.get(f"random_{section}"))
        entries = prompts.selected.get(section)
        entries = entries if isinstance(entries, list) else []
        prior = restored.get(section) or entries
        ids = [entry.get("id") for entry in prior if isinstance(entry, dict)]
        alternative = random and catalog.redraw_alternative(effective, section, ids)
        choices[section] = {
            "label": pool_name(settings, section),
            "random": random, "hasSnapshot": bool(entries), "canRedraw": alternative, "hasAlternative": alternative,
            "canPreserve": section not in problems, "preserveReason": problems.get(section, ""),
        }
    return choices, restored, assembly


def _replay_requirements(prompts, item, read_only):
    reasons = list(read_only)
    if prompts.missing():
        reasons.append("历史记录缺少可回放的最终正向提示词")
    try:
        validate_seeds({key: item.get(key) for key in ("sample_seed", "prompt_seed")})
    except WorkflowError as error:
        reasons.append(f"历史种子不可用，{error}")
    return reasons


@dataclass(frozen=True)
class UnsupportedHistory:
    """Keep the original work readable. No execution plan can be built for these settings."""
    item: dict
    reason: str

    def action(self) -> ReviewedAction:
        issues = _issues([{"module": "历史设置", "field": "", "code": "unsupported_history_settings",
                           "message": self.reason}])
        return ReviewedAction({"replacements": []}, issues, [])

    def public(self) -> dict:
        settings = self.item["settings"]
        modes = list(FROZEN)
        if settings.get("workbench", "random") == "random":
            modes.append("settings_reroll")
            # Some old rows have no explicit profile. Don't infer a draw
            # source from a record the legacy reader itself cannot interpret.
            try:
                cards = is_krea_random(settings)
            except WorkflowError:
                cards = None
            if cards is False:
                modes.append("content_redraw")
        blocked = self.action()
        return {"artwork_ref": self.item["artwork_ref"], "sections": {}, "warnings": [],
                "resourceIssues": blocked.issues, "modes": {name: blocked.public() for name in modes}}

    def prepare(self, body: dict) -> dict:
        raise WorkflowError(self.action().reasons[0])


async def review_history(manager, item: dict, consent: AuxiliaryConsent, *,
                         mode: str | None = None) -> HistoryReview | UnsupportedHistory:
    """Recompute eligibility for every request. Frozen executions never consult live pools."""
    settings = {k: v for k, v in item["settings"].items() if k != "krea_prompt_pool"}
    try:
        return await _review(manager, item, settings, consent, mode)
    except WorkflowError:
        # Only project a refusal for an unsupported stored snapshot. Keep
        # request errors and failures of the current resolver distinct.
        try:
            validate_settings(settings)
        except WorkflowError as invalid:
            version = settings.get("pipeline_version")
            detail = (f"本版不支持记录中的流程版本 {version}" if type(version) is int
                      and not 2 <= version <= CURRENT_PIPELINE_VERSION else str(invalid))
            return UnsupportedHistory(item, detail + "。可查看原记录，或复制提示词另作新图。")
        raise


async def _review(manager, item: dict, settings: dict, consent: AuxiliaryConsent, mode: str | None) -> HistoryReview:
    prompts = RecordedPrompts.read(item)
    single = settings.get("workbench") == "single"
    cards = is_krea_random(settings)
    if single and mode and mode not in FROZEN:
        raise WorkflowError("单图作品只支持复现此图和同提示词变体，请载入设置后另作新图")
    if mode == "content_redraw" and cards:
        raise WorkflowError("当前随机提示词来源仅支持按配置整组重抽")

    origin = HistoryOrigin.from_image(item)
    read_only = [manager.history.read_only_reason] if manager.history.read_only_reason else []
    spectrum = _spectrum(item)
    frozen = await manager.resource_resolver(settings, refresh=True, frozen_spectrum=spectrum, origin=origin)
    auxiliary = await _auxiliary_changes(manager, item, frozen)
    issues = _issues(frozen["issues"])
    runtime = item.get("lora_runtime") or {}
    if not isinstance(runtime, dict) or runtime.get("version") != 1 or not isinstance(runtime.get("manual_loras"), list):
        runtime = {}
    if runtime and not issues:
        try:
            expected = frozen_adapters(frozen["effective_settings"], runtime)
            inventory = await manager.lora_library.available_bindings(expected)
            validate_frozen_resources(frozen["effective_settings"], runtime, inventory)
        except (WorkflowError, ComfyError) as error:
            issues.append({"code": "historical_lora_unavailable", "type": "lora", "name": str(error), "label": "历史 LoRA"})
    frozen, _, _ = describe_changes(item, frozen, auxiliary)
    frozen_issues = issues + auxiliary
    replay = ReviewedAction(frozen, frozen_issues, _replay_requirements(prompts, item, read_only))
    actions = {name: replay for name in FROZEN}
    if single or mode in FROZEN:
        return HistoryReview(item, origin, prompts, runtime, actions, {}, {}, prompts.assembly)

    # New draws use manual inputs. Historical automatic bindings only apply
    # if the selected characters are preserved.
    current = frozen
    if runtime or spectrum is not None:
        current = await manager.resource_resolver(manual_settings(settings, runtime), origin=origin)
        auxiliary = await _auxiliary_changes(manager, item, current, replacing=runtime.get("applied", []))
    current_issues = _issues(current["issues"])
    if (settings.get("krea_cast") or {}).get("enabled"):
        try:
            manager.prepare_cast_sources(current["effective_settings"])
        except WorkflowError as error:
            current_issues.append({"type": "krea_cast", "label": "三池配置", "name": str(error)})
    elif prompts.retired:
        current_issues.append({"type": "retired_prompt_pool", "label": "旧提示词池", "name": RETIRED_KREA_POOL})
    reviewed, blocked, changes = describe_changes(item, current, auxiliary)
    reroll_issues = current_issues + blocked
    if not cards:
        try:
            manager.catalog.validate_settings(current["effective_settings"])
        except CatalogError as error:
            reroll_issues.append({"type": "pool_unavailable", "label": "历史词池", "name": str(error)})
    confirmation = None
    if changes and not reroll_issues and not read_only:
        confirmation = consent.challenge(manager.switch.epoch, reviewed, changes)
    actions["settings_reroll"] = ReviewedAction(reviewed, reroll_issues, read_only, confirmation)
    if cards:
        return HistoryReview(item, origin, prompts, runtime, actions, {}, {}, prompts.assembly)

    lora_lost = runtime and any(x["type"] == "lora" or x["label"] == "loras" for x in frozen_issues)
    sections, restored, assembly = _redraw_choices(manager.catalog, prompts, settings, current["effective_settings"],
                                                    runtime, lora_lost)
    reasons = list(read_only)
    if any(row.get("unresolved_fixed") for row in assembly.get("fragments", [])):
        reasons.append("旧提示词中的随机片段与固定文字归属不清，无法保留原文。请按配置再抽或载入设置。")
    if not any(c["random"] for c in sections.values()):
        reasons.append("历史设置没有可重新抽取的随机维度")
    elif not any(c["hasAlternative"] for c in sections.values()):
        reasons.append("所选维度无可用替代组合")
    for choice in sections.values():
        if choice["random"] and not choice["canPreserve"] and not choice["canRedraw"]:
            reasons.append(f"{choice['label']} 无可用替代，无法同时重抽。{choice['preserveReason']}")
    actions["content_redraw"] = ReviewedAction(reviewed, current_issues + auxiliary, reasons)
    return HistoryReview(item, origin, prompts, runtime, actions, sections, restored, assembly)
