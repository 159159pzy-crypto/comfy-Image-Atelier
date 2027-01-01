"""One random editor revision includes shared choices and model-private fields."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from .model_profiles import MODEL_PROFILE_IDS
from .numeric_drafts import validate_numeric_edits
from .pool_definitions import is_custom_id
from .workflow import WorkflowError, wardrobe_mode

# An internal storage key. It cannot be confused with a single-model slot.
SCOPE = "@random"
FIVE = {"character": "人物", "clothing": "服装", "pose": "姿势", "background": "背景", "expression": "表情"}
CARDS = {"character": "人物", "clothing": "服装", "motif": "母题"}
SHARED = {"pools", "krea_cast"} | {
    field for section in FIVE for field in (f"random_{section}", f"fixed_{section}", f"random_{section}_count")}
_MODES = ("off", "pool", "fixed")
Parts = dict[str, dict[tuple[str, ...], Any]]


def _selection(value: dict) -> None:
    if not isinstance(value, dict) or value.get("mode") not in ("all", "include"):
        raise WorkflowError("随机稿候选范围无效")
    for field in ("ids", "excluded_ids"):
        ids = value.get(field, [])
        if not isinstance(ids, list) or any(not isinstance(key, str) or not key for key in ids):
            raise WorkflowError("随机稿候选标识无效")


def validate(value: dict) -> None:
    """Require a resumable editor, including disabled text and unresolved IDs.

    Generation checks (resource availability, effective counts, wardrobe) have
    no authority to trim or invalidate the stored editor.
    """
    data = value.get("settings")
    if (set(value) != {"settings"} or not isinstance(data, dict) or data.get("workbench") != "random"
            or type(data.get("version")) is not int or data["version"] != 1
            or set(data) - {"version", "workbench", "profiles", "five", "cards"}):
        raise WorkflowError("随机稿格式或版本无效")
    profiles, five, cards = (data.get(key, {}) for key in ("profiles", "five", "cards"))
    if not all(isinstance(section, dict) for section in (profiles, five, cards)):
        raise WorkflowError("随机稿的档案或共享搭配无效")
    def shared(field):
        if field in SHARED or field == "custom_pools":
            return True
        return field.startswith(("random_", "fixed_")) and is_custom_id(field.split("_", 1)[1].removesuffix("_count"))

    for profile, entry in profiles.items():
        settings = entry.get("settings") if isinstance(entry, dict) else None
        if (profile not in MODEL_PROFILE_IDS or not isinstance(settings, dict)
                or settings.get("model_profile") != profile or settings.get("workbench") != "random"
                or "single" in settings or any(map(shared, settings)) or "profileDrafts" in entry
                or not isinstance(entry.get("samplingModes", {}), dict)
                or not isinstance(entry.get("promptPreviews", {}), dict)
                or settings.get("generation_mode", "txt2img") != "txt2img"
                or not isinstance(settings.get("loras", []), list)
                or not all(isinstance(item, dict) for item in settings.get("loras", []))
                or not isinstance(settings.get("negative_prompt", ""), str)
                or not isinstance(settings.get("upscalers", {}), dict)
                or not isinstance(settings.get("extra_prompt", ""), str)):
            raise WorkflowError("随机稿的私有设置与模型档案不符")
        edits = entry.get("numericEdits")
        if isinstance(edits, dict) and ("krea_cast.people_count" in edits or any(map(shared, edits))):
            raise WorkflowError("共享搭配的数值编辑不能保存在模型档案中")
    for name, section in five.items():
        if (name not in FIVE and not is_custom_id(name) or not isinstance(section, dict) or section.get("mode") not in _MODES
                or not isinstance(section.get("fixed"), str) or type(section.get("count")) is not int):
            raise WorkflowError("提示词池设置无效")
        _selection(section.get("pool"))
        validate_numeric_edits(section, {"count"})
    validate_numeric_edits(cards, {"people_count"})
    if "clothing_count" in cards or "clothing_pool_count" in cards or "random_clothing_count" in cards:
        raise WorkflowError("三卡服装沿用实际人物数量")
    for section in CARDS:
        if (cards.get(f"{section}_mode", "pool") not in _MODES
                or not isinstance(cards.get(f"{section}_fixed", ""), str)):
            raise WorkflowError("三卡模式或固定词无效")
        if f"{section}_pool" in cards:
            _selection(cards[f"{section}_pool"])
    if (not isinstance(cards.get("motif_composition_fixed", ""), str)
            or type(cards.get("version", 1)) is not int or cards.get("version", 1) not in (1, 2)):
        raise WorkflowError("三卡母题或换装设置无效")
    wardrobe_mode(cards)


def parts(document: dict, field_groups: dict[str, str]) -> Parts:
    data = document["settings"]
    result: Parts = defaultdict(dict)
    for key in ("workbench", "version"):
        result["随机稿格式"][("settings", key)] = data[key]
    for profile, entry in data.get("profiles", {}).items():
        root = ("settings", "profiles", profile)
        for field, item in entry.items():
            nested = field in ("settings", "numericEdits")
            values = item.items() if nested else [(field, item)]
            for key, value in values:
                owner = key.split(".")[0] if field == "numericEdits" else key
                group = "额外词与 LoRA" if owner in {"extra_prompt", "loras", "lora_managed_triggers"} else (
                    field_groups.get(owner, owner))
                path = (*root, field, key) if nested else (*root, field)
                result[f"{profile} · {group}"][path] = value
    for section, choices in data.get("five", {}).items():
        for field, value in choices.items():
            label = {"pool": "范围", "fixed": "固定词", "preview": "固定词", "mode": "档位",
                     "count": "抽取数", "numericEdits": "抽取数"}.get(field, field)
            result[f"五池 · {FIVE.get(section, section)} · {label}"][("settings", "five", section, field)] = value
    for field, value in data.get("cards", {}).items():
        label = {"motif_composition_fixed": "母题组合正文", "motif_composition_version": "母题组合正文",
                 "motif_fixed": "母题原文", "people_count": "人数", "strip_character_clothing": "换装",
                 "wardrobe_mode": "换装", "numericEdits": "人数"}.get(field)
        if not label:
            axis, _, kind = field.partition("_")
            label = CARDS.get(axis, axis) + {"mode": "档位", "pool": "范围", "fixed": "固定词"}.get(kind, kind)
        result[f"三卡 · {label}"][("settings", "cards", field)] = value
    return result


def _root(fields: dict) -> tuple[str, ...]:
    path = next(iter(fields))
    return path[:3] if path[1] in ("five", "profiles") else path[:2]


def missing_defaults(saved: Parts, proposed: Parts, accepted: set[str]) -> set[str]:
    """Editing one field can introduce a new model or pool. Its unedited
    defaults are needed to reopen it, but do not claim edit clocks."""
    missing = {_root(proposed[k]) for k in accepted if k in proposed} - {_root(v) for v in saved.values()}
    return {key for key, fields in proposed.items() if _root(fields) in missing}


def replacement(target: str, document: dict, saved: Parts, proposed: Parts) -> set[str]:
    profiles = document["settings"].get("profiles", {})
    if not isinstance(target, str) or target not in profiles:
        raise WorkflowError("缺少载入设置的目标档案")
    settings = profiles[target]["settings"]
    cards = target == "krea2" or target == "moss_image" and settings.get("prompt_source") == "krea_cards"
    mode = "cards" if cards else "five"
    return {key for key, fields in (saved | proposed).items()
            if _root(fields) == ("settings", "profiles", target) or (_root(fields)[1] == mode and key in proposed)}
