from __future__ import annotations

import copy
import json
import logging
import os
import uuid
from collections import Counter
from functools import cached_property
from pathlib import Path
from typing import Any, Callable, Iterable

from . import builtin_pool_loader
from .builtin_pool_loader import POSE_TIERS
from .character_clothing_tags import is_character_clothing_tag
from .character_labels import (
    CHARACTER_ZH, SERIES_ZH, character_facets, facet_value, legacy_labels, public_attributes, search_text,
)
from .draw import DrawSession
from .entry_identity import revision
from .prompt_lex import split_tags
from .five_pool_tags import MOSS_PERSON_TAGS as MOSS_PERSON_TAGS, PERSON_TAGS
from .character_classification import CHARACTER_FIELDS, CharacterClassifier, CharacterClassificationError


logger = logging.getLogger(__name__)

SECTIONS = ("character", "clothing", "pose", "background", "expression")
DATA_FILES = {
    "character": "character_data.js",
    "clothing": "clothing_data.js",
    "pose": "pose_data.js",
    "background": "background_data.js",
}
EXPRESSION_DATA = [
    {"id": "gentle-smile", "name": "Gentle Smile", "name_zh": "温柔微笑", "tags": "gentle smile, relaxed expression", "categories": ["愉悦"], "traits": ["smile", "relaxed"]},
    {"id": "bright-smile", "name": "Bright Smile", "name_zh": "灿烂笑容", "tags": "bright smile, open mouth, happy", "categories": ["愉悦"], "traits": ["smile", "happy"]},
    {"id": "laughing", "name": "Laughing", "name_zh": "开心大笑", "tags": "laughing, closed eyes, open mouth", "categories": ["愉悦"], "traits": ["laughing", "closed eyes"]},
    {"id": "shy", "name": "Shy", "name_zh": "害羞", "tags": "shy, blush, looking away", "categories": ["羞涩"], "traits": ["blush", "looking away"]},
    {"id": "embarrassed", "name": "Embarrassed", "name_zh": "窘迫", "tags": "embarrassed, deep blush, nervous smile", "categories": ["羞涩"], "traits": ["blush", "nervous"]},
    {"id": "sad", "name": "Sad", "name_zh": "悲伤", "tags": "sad, downcast eyes, frown", "categories": ["悲伤"], "traits": ["frown", "downcast eyes"]},
    {"id": "crying", "name": "Crying", "name_zh": "哭泣", "tags": "crying, tears, trembling lips", "categories": ["悲伤"], "traits": ["tears", "crying"]},
    {"id": "angry", "name": "Angry", "name_zh": "生气", "tags": "angry, furrowed brow, glaring", "categories": ["愤怒"], "traits": ["glaring", "furrowed brow"]},
    {"id": "annoyed", "name": "Annoyed", "name_zh": "不耐烦", "tags": "annoyed, half-closed eyes, pout", "categories": ["愤怒"], "traits": ["pout", "half-closed eyes"]},
    {"id": "surprised", "name": "Surprised", "name_zh": "惊讶", "tags": "surprised, wide eyes, open mouth", "categories": ["惊讶"], "traits": ["wide eyes", "open mouth"]},
    {"id": "shocked", "name": "Shocked", "name_zh": "震惊", "tags": "shocked, pupils dilated, aghast", "categories": ["惊讶"], "traits": ["wide eyes", "aghast"]},
    {"id": "nervous", "name": "Nervous", "name_zh": "紧张", "tags": "nervous, sweatdrop, uneasy smile", "categories": ["紧张"], "traits": ["sweatdrop", "uneasy"]},
    {"id": "determined", "name": "Determined", "name_zh": "坚定", "tags": "determined expression, focused eyes", "categories": ["坚定"], "traits": ["focused", "serious"]},
    {"id": "smug", "name": "Smug", "name_zh": "得意", "tags": "smug, smirk, half-closed eyes", "categories": ["个性"], "traits": ["smirk", "half-closed eyes"]},
    {"id": "playful", "name": "Playful", "name_zh": "俏皮", "tags": "playful expression, wink, tongue out", "categories": ["个性"], "traits": ["wink", "tongue out"]},
    {"id": "neutral", "name": "Neutral", "name_zh": "平静", "tags": "neutral expression, relaxed face", "categories": ["平静"], "traits": ["neutral", "relaxed"]},
]

POSE_SLOT_LABELS = {
    "hand_action": "手部动作",
    "body_pose": "整体姿态",
    "interaction": "双人互动",
}
# Packaged pose resources use distinct canonical category values for each
# source posture group.  They join the same hand/body/interaction inference as
# the plugin categories, so multi-pose draws stay conflict-free.
HAND_CATEGORIES = {
    "gestures & arms", "props & holding", "adjusting & dressing",
    "arms & upper body", "masturbation", "bondage", "oral & handjob",
}
BODY_CATEGORIES = {
    "standing & dynamic", "sitting poses", "lying & prone",
    "standing", "sitting", "lying", "kneeling", "squatting", "all fours",
    "leaning", "dynamic", "pose detail", "arms & upper body", "feet focus",
    "masturbation", "bondage", "mmf threesome", "ffm threesome", "yuri",
    "yuri group", "group sex", "missionary", "cowgirl position",
    "oral & handjob", "footjob", "standing sex", "complex position",
    "from behind", "extreme position",
}
INTERACTION_CATEGORIES = {
    "duo & interaction",
    "mmf threesome", "ffm threesome", "yuri", "yuri group", "group sex",
    "missionary", "cowgirl position", "oral & handjob", "footjob",
    "standing sex", "complex position", "from behind", "extreme position",
}
HAND_TRAITS = {
    "hand", "hands", "arm", "arms", "finger", "fingers", "holding", "hold",
    "grab", "grabbing", "fist", "palm", "thumb", "thumbs", "pointing", "salute",
}
BODY_TRAITS = {
    "standing", "sitting", "lying", "kneeling", "crouching", "squatting", "walking",
    "running", "jumping", "leg", "legs", "knee", "knees", "prone", "straddle",
}
INTERACTION_TRAITS = {
    "hug", "hugging", "kiss", "kissing", "carrying", "feeding", "another", "duo",
}
ANIMA_CATEGORY_ORDER = {
    "clothing": [
        "Dress & Gown", "Casual & Daily", "Uniform & Suit",
        "Swimsuit & Lingerie", "Fantasy & Cosplay", "Revealing",
    ],
    "pose": [
        "Gestures & Arms", "Standing & Dynamic", "Sitting Poses", "Lying & Prone",
        "Adjusting & Dressing", "Props & Holding", "Duo & Interaction", "Daily & Miscellaneous",
    ],
    "background": [
        "Nature & Outdoors", "Urban & Daily", "Fantasy & Sci-Fi", "Minimalist & Abstract",
    ],
    "expression": ["愉悦", "羞涩", "悲伤", "愤怒", "惊讶", "紧张", "坚定", "个性", "平静"],
}


class CatalogError(ValueError):
    pass


def clothing_triggers(value) -> list[str]:
    """The dedicated field is not derived from the description or clothing tags."""
    if isinstance(value, str):
        value = value.split("|") if value.strip() else []
    if (not isinstance(value, list) or len(value) > 128
            or any(not isinstance(word, str) or not word.strip() or len(word) > 1000 for word in value)):
        raise CatalogError("服装触发词应为文本或非空文本数组")
    return list(dict.fromkeys(word.strip() for word in value))


class CharacterReviewRequired(CatalogError):
    def __init__(self, items: Iterable[dict[str, Any]]):
        self.pending = [{"id": item.get("id", ""), "title": item.get("title", "")} for item in items]
        names = "、".join(str(item["title"] or item["id"]) for item in self.pending[:8])
        suffix = f"等 {len(self.pending)} 个角色" if len(self.pending) > 8 else ""
        super().__init__(f"角色标签分类待确认：{names}{suffix}。请先完成确认，或使用“触发词 + 特征”模式。")


def normalize_text(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().replace("_", " ").split())


def split_prompt(value: Any) -> list[str]:
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            parts.extend(split_prompt(item))
        return parts
    return [part for token in split_tags(str(value or ""))
            if (part := token.removeprefix("_raw_:").strip())]



def _read_js_array(path: Path) -> list[dict[str, Any]]:
    content = path.read_text(encoding="utf-8")
    start = content.find("[")
    end = content.rfind("]")
    if start < 0 or end <= start:
        raise CatalogError(f"数据文件格式无效: {path.name}")
    try:
        data = json.loads(content[start : end + 1])
    except json.JSONDecodeError as error:
        raise CatalogError(f"数据文件无法解析: {path.name}") from error
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def discover_tools(app_dir: str | Path, override: str | Path | None = None) -> dict[str, Any]:
    """Inspect only known custom_nodes roots; never silently replace an explicit path."""
    source = "argument" if override else "auto"
    explicit = override
    if not explicit:
        for key in ("ANIMA_TOOLS_DIR", "COMFYUI_ANIMA_TOOLS"):
            if os.environ.get(key, "").strip():
                explicit, source = os.environ[key], key
                break
    result: dict[str, Any] = {
        "status": "missing", "source": source, "path": "", "candidates": [],
        "missing_files": [], "message": "未安装 Anima Tools；可指定 --anima-tools-dir，或安装到 ComfyUI/custom_nodes 后重启。",
    }

    def missing(path: Path) -> list[str]:
        return [f"js/{name}" for name in DATA_FILES.values() if not (path / "js" / name).is_file()]

    if explicit:
        path = Path(explicit).expanduser().resolve()
        absent = missing(path)
        result.update(path=str(path), candidates=[str(path)], missing_files=absent)
        if absent:
            result.update(status="invalid", message=f"Anima Tools 路径无效: {path}；缺少: {', '.join(absent)}。请修正指定路径并重启。")
        else:
            result.update(status="available", message="")
        return result
    root = Path(app_dir).resolve()
    parents = [root.parent / "comfyui" / "custom_nodes", root / "custom_nodes", root.parent / "custom_nodes"]
    valid: dict[str, Path] = {}
    incomplete: dict[str, Path] = {}
    scan_errors: list[str] = []
    for parent in parents:
        if not parent.is_dir():
            continue
        try:
            children = list(parent.iterdir())
        except OSError as error:
            scan_errors.append(f"{parent}: {error}")
            continue
        for candidate in children:
            name = candidate.name.casefold()
            if not candidate.is_dir() or name.startswith(".") or any(name.endswith(suffix) for suffix in (".disabled", ".anima-installing", ".extracting")):
                continue
            physical = candidate.resolve()
            key = os.path.normcase(str(physical))
            if not missing(candidate):
                valid[key] = physical
            elif name in {"comfyui-anima-tools", "comfyui-anima-tools-main", "comfyui-anima-tools-master"} or any((candidate / "js" / file).is_file() for file in DATA_FILES.values()):
                incomplete[key] = physical
    paths = sorted(str(path) for path in valid.values())
    result["candidates"] = paths
    if len(paths) > 1:
        result.update(status="ambiguous", message="发现多个 Anima Tools 目录，请用 --anima-tools-dir 显式指定并重启: " + "；".join(paths))
    elif paths:
        result.update(status="available", path=paths[0], message="")
    elif incomplete:
        paths = sorted(str(path) for path in incomplete.values())
        result.update(status="incomplete", candidates=paths, message="Anima Tools 安装不完整，请修复已有目录后重启: " + "；".join(f"{path} (缺少 {', '.join(missing(Path(path)))})" for path in paths))
    elif scan_errors:
        result.update(status="unreadable", message="无法扫描 Anima Tools 目录: " + "；".join(scan_errors))
    return result


def discover_tools_dir(app_dir: str | Path, override: str | Path | None = None) -> Path | None:
    result = discover_tools(app_dir, override)
    if result["status"] not in {"available", "missing"}:
        raise CatalogError(result["message"])
    return Path(result["path"]) if result["status"] == "available" else None


def _character_key(item: dict[str, Any]) -> str:
    return f"character:{normalize_text(item.get('name'))}||{normalize_text(item.get('copyright'))}"


def _simple_key(section: str, item: dict[str, Any]) -> str:
    item_id = str(item.get("id") or item.get("name") or "").strip()
    return f"{section}:{item_id}"


def _category_english(value: Any) -> str:
    text = str(value or "")
    if "(" in text and ")" in text:
        text = text.rsplit("(", 1)[1].split(")", 1)[0]
    return normalize_text(text)


def anima_category_value(value: Any) -> str:
    text = str(value or "").strip()
    if text.endswith(")") and "(" in text:
        return text.rsplit("(", 1)[1][:-1].strip()
    return text


def anima_category_label_zh(value: Any) -> str:
    """从「中文 (English)」双语分类里取中文部分;纯文本(纯中文或纯英文)原样返回。"""
    text = str(value or "").strip()
    if text.endswith(")") and "(" in text:
        chinese = text.rsplit("(", 1)[0].strip()
        if chinese:
            return chinese
    return text


def pose_conflict_slots(item: dict[str, Any]) -> list[str]:
    categories = {_category_english(value) for value in item.get("categories") or []}
    traits = {normalize_text(value) for value in item.get("traits") or []}
    slots: list[str] = []
    if categories & HAND_CATEGORIES or ("daily & miscellaneous" in categories and traits & HAND_TRAITS):
        slots.append("hand_action")
    if categories & BODY_CATEGORIES or ("daily & miscellaneous" in categories and traits & BODY_TRAITS):
        slots.append("body_pose")
    if categories & INTERACTION_CATEGORIES or ("daily & miscellaneous" in categories and traits & INTERACTION_TRAITS):
        slots.append("interaction")
    return slots


def resolve_history_selection(
    selected: dict[str, Any],
    settings: dict[str, Any],
    catalog: "PromptCatalog | None" = None,
    positive_prompt: str = "",
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """Restore usable snapshots without changing persisted history.

    Return restored sections and per-section reasons that prevent keeping a
    section fixed during content redraw. Replay uses its frozen full prompt
    and does not need this recovery path.
    """
    restored: dict[str, list[dict[str, Any]]] = {}
    issues: dict[str, str] = {}
    for section in SECTIONS:
        entries = selected.get(section) if isinstance(selected, dict) else None
        if not isinstance(entries, list) or not entries:
            if settings.get(f"random_{section}"):
                issues[section] = "缺少历史实际抽取结果，请同时重抽此维度"
            continue
        snapshots = []
        for entry in entries:
            try:
                snapshots.append(_restore_history_item(entry, section, settings, catalog, positive_prompt))
            except CatalogError as error:
                issues[section] = str(error)
                break
        if section not in issues:
            restored[section] = snapshots
    return restored, issues


def _restore_history_item(
    entry: Any, section: str, settings: dict[str, Any],
    catalog: "PromptCatalog | None", positive_prompt: str,
) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise CatalogError("历史抽取结果无效，请同时重抽此维度")
    snapshot = copy.deepcopy(entry)
    prompt = split_prompt(entry.get("prompt"))
    effective_snapshot = entry.get("snapshot_version") == 2 and isinstance(entry.get("prompt"), str)
    custom = entry.get("builtin") is False or str(entry.get("id", "")).startswith("custom:")
    if effective_snapshot:
        # An empty effective prompt can be intentional after removing person tags.
        parts = prompt
    elif section != "character" or custom:
        parts = prompt or split_prompt(entry.get("tags"))
        if not parts:
            raise CatalogError("历史提示词快照为空，请同时重抽此维度")
    else:
        tags = split_prompt(entry.get("tags"))
        trigger = split_prompt(entry.get("trigger"))
        if not trigger and prompt:
            if not tags:
                trigger = prompt
            elif len(prompt) > len(tags) and prompt[-len(tags):] == tags:
                # v1 built-in snapshots were stored as trigger + tags.
                trigger = prompt[:-len(tags)]
        if not trigger and catalog is not None:
            current = catalog.get(str(entry.get("id") or ""))
            candidate = split_prompt((current or {}).get("trigger"))
            historical_tokens = {normalize_text(value) for value in prompt}
            if candidate and all(normalize_text(value) in historical_tokens for value in candidate):
                trigger = candidate
        if not trigger:
            raise CatalogError("旧记录无法可靠保留角色，请同时重抽角色，或使用同提示词变体")
        snapshot["trigger"] = trigger
        # Legacy snapshots contain historical tags, not fresh catalog output.
        # Never apply today's clothing dictionary while preserving a character.
        detail = settings.get("character_detail", "trigger_tags")
        parts = trigger + (tags if detail in {"trigger_tags", "trigger_tags_no_clothing"} else [])
        if settings.get("female_count") or settings.get("male_count"):
            parts = [part for part in parts if normalize_text(part) not in PERSON_TAGS]
    if section == "character":
        effective_tokens = {normalize_text(value) for value in parts}
        identity = [] if custom else split_prompt(snapshot.get("trigger"))
        identity = [value for value in identity if normalize_text(value) in effective_tokens] or parts
        final_tokens = {normalize_text(value) for value in split_prompt(positive_prompt)}
        if final_tokens and not all(normalize_text(value) in final_tokens for value in identity):
            raise CatalogError("历史角色与最终提示词不一致，请同时重抽角色，或使用同提示词变体")
    if effective_snapshot:
        return snapshot
    snapshot["prompt"] = ", ".join(parts)
    snapshot["snapshot_version"] = 2
    return snapshot


class _CharacterPages:
    """Derived data for one immutable list of visible characters, in source order."""

    def __init__(self, items: list[dict[str, Any]]):
        self.items = items
        self.version = uuid.uuid4().hex
        self._last_match = None

    @cached_property
    def search_index(self):
        return {item["id"]: search_text(item) for item in self.items}

    @cached_property
    def facets(self):
        return character_facets(self.items)

    @cached_property
    def categories(self):
        return sorted({value for item in self.items for value in item.get("categories") or []})

    def matching(self, query, filters, *, popularity):
        # Keep only the latest filter. Favorites, group membership and selection
        # are applied separately to avoid reusing another request's live state.
        key = (query, filters, popularity)
        last = self._last_match
        if last is not None and last[0] == key:
            return last[1]
        entries = self.items
        if query:
            index = self.search_index
            entries = [item for item in entries if query in index.get(item["id"], "")]
        for field, selected in filters:
            if selected:
                column = "copyright" if field == "series" else field
                value = facet_value(field, selected)
                entries = [item for item in entries if facet_value(field, item.get(column)) == value]
        if popularity:
            entries = sorted(entries, key=lambda item: (-int(item.get("post_count") or 0), normalize_text(item.get("title"))))
        self._last_match = key, entries
        return entries


class PromptCatalog:
    def __init__(self, app_dir: str | Path, tools_dir: str | Path | None = None,
                 *, character_tagger_paths: Iterable[str | Path] | None = None,
                 builtin_pools: bool = True, discover_plugins: bool = True):
        self.app_dir = Path(app_dir)
        self.discovery = (discover_tools(self.app_dir, tools_dir) if discover_plugins else
                          {"status": "missing", "source": "offline", "path": "", "message": ""})
        self.tools_dir = Path(self.discovery["path"]) if self.discovery["status"] == "available" else None
        self.load_warnings: list[str] = []
        self._items: dict[str, list[dict[str, Any]]] = {section: [] for section in SECTIONS}
        self._by_id: dict[str, dict[str, Any]] = {}
        self.plugin_source_id = ""
        self.ambiguous_ids: set[str] = set()
        self._official: dict[str, Any] = {}
        self._natural_overrides: dict[str, str] = {}
        self._load_builtin_pools = bool(builtin_pools)
        self._character_tagger_paths = list(character_tagger_paths) if character_tagger_paths is not None else None
        self._character_classifier: CharacterClassifier | None = None
        self.reload()

    @property
    def available(self) -> bool:
        return self.tools_dir is not None

    def reload(self) -> None:
        self._character_classifier = None
        self.load_warnings = [self.discovery["message"]] if self.discovery["message"] else []
        self._items = {section: [] for section in SECTIONS}
        self._by_id = {}
        self._official = {}
        packaged = self._read_packaged_pools()
        expression: list[dict[str, Any]] = []
        for item in EXPRESSION_DATA:
            entry = self._to_entry("expression", item)
            if entry:
                expression.append(entry)
        self._items["expression"] = self._merge_packaged_entries(
            "expression", expression, packaged["expression"],
        )
        if not self.tools_dir:
            self._items["pose"] = self._merge_packaged_entries("pose", [], packaged["pose"])
            self._rebuild_index()
            return
        js_dir = self.tools_dir / "js"
        official_path = js_dir / "character_official_data.json"
        if official_path.is_file():
            try:
                payload = json.loads(official_path.read_text(encoding="utf-8"))
                self._official = payload if isinstance(payload, dict) else {}
            except (OSError, ValueError) as error:
                logger.warning("角色官方数据无法解析,已忽略: %s", error)
                self.load_warnings.append(f"角色官方数据无法读取: {official_path}: {error}")
                self._official = {}
        for section, filename in DATA_FILES.items():
            try:
                source = _read_js_array(js_dir / filename)
            except (OSError, CatalogError) as error:
                logger.warning("提示词数据文件 %s 无法读取,按空池处理: %s", filename, error)
                self.load_warnings.append(f"提示词数据文件无法读取: {js_dir / filename}: {error}")
                source = []
            entries = [self._to_entry(section, item) for item in source]
            for raw, entry in zip(source, entries):
                if entry:
                    entry["origin"] = "plugin"
                    entry["_native_id"] = bool(raw.get("id"))
            entries = [item for item in entries if item]
            if section == "pose":
                entries = self._merge_packaged_entries("pose", entries, packaged["pose"])
            self._items[section] = entries
        self._rebuild_index()
        self.apply_natural_overrides(self._natural_overrides)

    def use_animadex_characters(
        self, items: Iterable[dict[str, Any]], retained_legacy: Iterable[dict[str, Any]] = (),
    ) -> None:
        """Replace only the built-in character source, retaining local custom and unmatched legacy entries."""
        custom = [item for item in self._items["character"] if item.get("origin") == "custom"]
        remote = [copy.deepcopy(item) for item in items]
        remote_ids = {item.get("id") for item in remote}
        legacy = [copy.deepcopy(item) for item in retained_legacy
                  if item.get("id") not in remote_ids]
        characters = [*remote, *legacy, *custom]
        # Build the lookup tables alongside the snapshot, off the UI request path.
        pages = _CharacterPages(characters)
        _ = pages.search_index, pages.facets
        self._items["character"] = characters
        self._rebuild_index()
        self._character_pages = pages
        self._character_classifier = None
        self.apply_natural_overrides(self._natural_overrides)

    def _read_packaged_pools(self) -> dict[str, list[dict[str, Any]]]:
        """Load the packaged pose/expression resources independently of the plugin.

        A missing or invalid resource is skipped as a whole and reported through
        ``load_warnings``; the other pool, the plugin catalog and user data stay
        available.
        """
        packaged: dict[str, list[dict[str, Any]]] = {"pose": [], "expression": []}
        if not self._load_builtin_pools:
            return packaged
        for section in (builtin_pool_loader.POSE_SECTION, builtin_pool_loader.EXPRESSION_SECTION):
            entries, warning = builtin_pool_loader.load_pool_default(section)
            if warning:
                self.load_warnings.append(warning)
            packaged[section] = entries
        return packaged

    def _merge_packaged_entries(
        self, section: str, existing: list[dict[str, Any]], rows: Iterable[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Append packaged entries after the existing (plugin / legacy) ones.

        The first definition of an ID wins; a collision is reported instead of
        silently replacing a plugin or user-visible entry.
        """
        merged = list(existing)
        by_id = {item["id"]: item for item in merged}
        for row in rows:
            entry = self._to_entry(section, row)
            if not entry:
                self.load_warnings.append(f"内置{section}池资源条目缺少可显示标题，已跳过: {row.get('id', '')}")
                continue
            if entry["id"] in by_id:
                self.load_warnings.append(f"内置{section}池资源 ID 冲突，保留原条目: {entry['id']}")
                continue
            by_id[entry["id"]] = entry
            merged.append(entry)
        return merged

    def _rebuild_index(self) -> None:
        # Search metadata is not part of a prompt, entry revision, or saved selection.
        self._character_pages = None
        self._character_view = None
        self._by_id = {
            item["id"]: item
            for section in SECTIONS
            for item in self._items[section]
        }

    def apply_natural_overrides(self, values: dict[str, str], epochs: dict[str, str] | None = None) -> None:
        """Replace catalog records so a queued batch keeps its original sources."""
        if epochs is not None:
            self._natural_epochs = epochs
        epochs = getattr(self, "_natural_epochs", {})
        for key in ("character", "clothing"):
            updated = []
            changed = False
            for item in self._items[key]:
                value = values.get(item["id"], "")
                epoch = epochs.get(item["id"], "")
                if item.get("builtin") and (item.get("natural_text", "") != value
                                             or item.get("_entry_epoch", "") != epoch):
                    item = {**item, "natural_text": value, "_entry_epoch": epoch}
                    self._by_id[item["id"]] = item
                    changed = True
                updated.append(item)
            if changed:
                self._items[key] = updated
                if key == "character":
                    self._character_pages = None
                    self._character_view = None
        self._natural_overrides = values

    def _to_entry(self, section: str, item: dict[str, Any]) -> dict[str, Any] | None:
        name = str(item.get("name_zh") or item.get("name") or "").strip()
        if not name:
            return None
        if section == "character":
            item_id = _character_key(item)
            raw_name = str(item.get("name") or "").strip()
            copyright_name = str(item.get("copyright") or "").strip()
            official_key = f"{normalize_text(raw_name)}||{normalize_text(copyright_name)}"
            official = self._official.get(official_key) or {}
            trigger = official.get("trigger") or raw_name
            tags = split_prompt(official.get("tags"))
            if not tags:
                tags = [str(item.get("gender"))] if item.get("gender") else []
            title_zh = CHARACTER_ZH.get(raw_name.casefold(), "")
            subtitle_zh = SERIES_ZH.get(copyright_name.casefold(), "")
            return {
                "id": item_id,
                "origin": "builtin", "source_id": "atelier",
                "raw_id": raw_name,
                "favorite_key": raw_name,
                "section": section,
                "title": name,
                "title_zh": title_zh,
                "subtitle": copyright_name,
                "subtitle_zh": subtitle_zh,
                "copyright": copyright_name,
                "prompt": ", ".join(split_prompt(trigger) + tags),
                "trigger": split_prompt(trigger),
                "tags": tags,
                "gender": str(item.get("gender") or "unknown"),
                "hair": str(item.get("hair") or ""),
                "eye": str(item.get("eye") or ""),
                "post_count": int(item.get("post_count") or 0),
                "preview": f"https://blobs.animadex.net/Outputs/thumbs/{_quote_path(_character_raw_name(item))}.webp",
                "source": "内置角色",
                "builtin": True,
            }
        raw_id = str(item.get("id") or item.get("name") or "").strip()
        categories = [str(value) for value in item.get("categories") or [] if str(value).strip()]
        traits = [str(value) for value in item.get("traits") or [] if str(value).strip()]
        entry = {
            "id": _simple_key(section, item),
            "origin": "builtin", "source_id": "atelier", "_native_id": bool(item.get("id")),
            "raw_id": raw_id,
            "favorite_key": raw_id,
            "section": section,
            "title": name,
            "subtitle": str(item.get("name") or ""),
            "prompt": ", ".join(split_prompt(item.get("tags"))),
            "tags": split_prompt(item.get("tags")),
            "preview": str(item.get("preview") or ""),
            "categories": categories,
            "traits": traits,
            "source": "内置词库",
            "builtin": True,
        }
        if section == "clothing" and "trigger" in item:
            try:
                entry["trigger"] = clothing_triggers(item["trigger"])
            except CatalogError as error:
                self.load_warnings.append(f"服装条目 {name} 保留原标签，触发词未载入：{error}")
        if section == "pose":
            tier = str(item.get("tier") or "").strip()
            if tier:
                entry["tier"] = tier
            entry["conflict_slots"] = pose_conflict_slots(entry)
        return entry

    def all_items(self, section: str) -> list[dict[str, Any]]:
        self._check_section(section)
        return [copy.deepcopy(item) for item in self._items[section]]

    def count(self, section: str) -> int:
        self._check_section(section)
        return len(self._items[section])

    def add_custom(self, item: dict[str, Any]) -> dict[str, Any]:
        section = str(item.get("section") or "")
        self._check_section(section)
        title = str(item.get("title") or "").strip()
        analyzed = self.analyze_character(item) if section == "character" else None
        prompt = analyzed["prompt"] if analyzed is not None else str(item.get("prompt") or "").strip()
        if not title or not prompt:
            raise CatalogError("自定义项需要名称和提示词")
        categories = [str(value) for value in item.get("categories") or [] if str(value).strip()]
        traits = [str(value) for value in item.get("traits") or [] if str(value).strip()]
        entry = {
            "id": str(item.get("id") or ""),
            "origin": "custom", "source_id": "local",
            **({"_entry_epoch": item["_entry_epoch"]} if "_entry_epoch" in item else {}),
            "raw_id": str(item.get("id") or ""),
            "favorite_key": str(item.get("id") or ""),
            "section": section,
            "title": title,
            "subtitle": str(item.get("subtitle") or "").strip(),
            "prompt": prompt,
            "tags": split_prompt(prompt),
            "gender": str(item.get("gender") or "unknown"),
            "hair": str(item.get("hair") or ""),
            "eye": str(item.get("eye") or ""),
            "copyright": str(item.get("copyright") or ""),
            "post_count": 0,
            "categories": categories,
            "traits": traits,
            "preview": str(item.get("preview") or ""),
            "source": "自定义",
            "builtin": False,
            "group_ids": list(item.get("groupIds") or []),
        }
        if section in {"character", "clothing"} and item.get("natural_text"):
            entry["natural_text"] = item["natural_text"]
        if section == "clothing" and item.get("trigger"):
            entry["trigger"] = list(item["trigger"])
        if section == "pose":
            entry["conflict_slots"] = pose_conflict_slots(entry)
        elif section == "character":
            entry.update({key: analyzed[key] for key in CHARACTER_FIELDS})
        return entry

    def analyze_character(self, payload: dict[str, Any], *, previous: dict[str, Any] | None = None,
                          reanalyze: bool = False) -> dict[str, Any]:
        if self._character_classifier is None:
            paths = self._character_tagger_paths
            if paths is None:
                paths = []
                # Only inspect the selected Anima Tools installation's local ComfyUI root.
                # Fake test installations and unavailable remote roots do not probe other machines.
                if self.tools_dir is not None and self.tools_dir.parent.name.casefold() == "custom_nodes":
                    root = self.tools_dir.parent.parent / "models" / "wd_taggers"
                    if root.is_dir():
                        try:
                            paths = sorted(root.glob("pixai*/selected_tags.csv"))
                        except OSError:
                            paths = []
            self._character_classifier = CharacterClassifier(
                (item for item in self._items["character"] if item.get("builtin")),
                [Path(path) for path in paths],
            )
        try:
            return self._character_classifier.analyze(payload, previous=previous, reanalyze=reanalyze)
        except CharacterClassificationError as error:
            raise CatalogError(str(error)) from error

    def set_custom_items(self, items: Iterable[dict[str, Any]]) -> None:
        for section in SECTIONS:
            self._items[section] = [item for item in self._items[section] if item.get("builtin")]
        for raw in items:
            item = self.add_custom(raw)
            if not item["id"].startswith("custom:"):
                raise CatalogError("自定义项 ID 无效")
            self._items[item["section"]].append(item)
        self._rebuild_index()

    def _pages_for(self, items):
        cached = self._character_pages
        if cached is None or cached.items is not items:
            cached = _CharacterPages(items)
            if items is self._items["character"]:
                self._character_pages = cached
        return cached

    def character_view(self, predicate: Callable[[dict[str, Any]], bool]) -> "PromptCatalog":
        """Read-only character view for a fixed model rule. Arbitrary predicates use search()."""
        while True:
            source = self._items["character"]
            cached = self._character_view
            if cached and cached[0] is source and cached[1] is predicate:
                return cached[2]
            view = copy.copy(self)
            view._items = {**self._items, "character": [item for item in source if predicate(item)]}
            view._rebuild_index()
            pages = view._pages_for(view._items["character"])
            # Only visible records are searched, so their text can share the
            # source index. Counts and category names must use the subset.
            pages.search_index = self._pages_for(source).search_index
            _ = pages.facets, pages.categories
            # A background directory sync can finish during the eligibility scan.
            if self._items["character"] is source:
                self._character_view = source, predicate, view
                return view

    def search(
        self,
        section: str,
        query: str = "",
        category: str | Iterable[str] = "",
        categories: Iterable[str] | None = None,
        traits: Iterable[str] | None = None,
        gender: str = "",
        hair: str = "",
        hair_length: str = "",
        eye: str = "",
        series: str = "",
        tier: str = "",
        custom_group: str | Iterable[str] = "",
        favorite_keys: set[str] | None = None,
        favorites_only: bool = False,
        sort: str = "",
        page: int = 1,
        limit: int = 48,
        selection: dict[str, Any] | None = None,
        selection_state: dict[str, Any] | None = None,
        ids_only: bool = False,
        *, predicate: Callable[[dict[str, Any]], bool] | None = None, facets_version: str | None = None,
    ) -> dict[str, Any]:
        self._check_section(section)
        category_values = list(categories or ([] if not category else ([category] if isinstance(category, str) else category)))
        trait_values = [normalize_text(value) for value in (traits or []) if normalize_text(value)]
        source = self._items[section]
        universe = source
        if predicate:
            universe = [item for item in universe if predicate(item)]
        entries = universe
        query_text = normalize_text(query)
        character_pages = self._pages_for(universe) if section == "character" else None
        if character_pages:
            filters = (("gender", gender), ("series", series), ("hair", hair),
                       ("hair_length", hair_length), ("eye", eye))
            entries = character_pages.matching(query_text.casefold(), filters, popularity=sort != "favorite-first")
        if custom_group:
            custom_group_ids = (
                {custom_group}
                if isinstance(custom_group, str)
                else {str(value) for value in custom_group if str(value)}
            )
            entries = [
                item
                for item in entries
                if not item.get("builtin")
                and custom_group_ids.intersection(item.get("group_ids") or [])
            ]
        if query_text and section != "character":
            entries = [item for item in entries if query_text in normalize_text(" ".join([
                item.get("title", ""), item.get("title_zh", ""),
                item.get("subtitle", ""), item.get("subtitle_zh", ""),
                item.get("prompt", ""),
                " ".join(item.get("traits") or []),
            ]))]
        if section != "character":
            normalized_categories = {normalize_text(anima_category_value(value)) for value in category_values if normalize_text(anima_category_value(value))}
            if normalized_categories:
                entries = [item for item in entries if normalized_categories & {normalize_text(anima_category_value(value)) for value in item.get("categories") or []}]
            if trait_values:
                entries = [item for item in entries if set(trait_values).issubset({normalize_text(value) for value in item.get("traits") or []})]
            if tier:
                entries = [item for item in entries if item.get("tier") == tier]
        if favorites_only and favorite_keys is not None:
            entries = [item for item in entries if item.get("favorite_key") in favorite_keys]
        if selection is not None:
            mode = str(selection.get("mode") or "include")
            ids = {str(value) for value in selection.get("ids") or []}
            excluded_ids = {str(value) for value in selection.get("excluded_ids") or []}
            if mode == "all":
                entries = [item for item in entries if item["id"] not in excluded_ids]
            else:
                ids.difference_update(excluded_ids)
                entries = [item for item in entries if item["id"] in ids]
        favorite_keys_for_sort = favorite_keys or set()
        if sort == "favorite-first":
            entries = sorted(entries, key=lambda item: (item.get("favorite_key") not in favorite_keys_for_sort, normalize_text(item.get("title"))))
        totals = {"total": len(entries), "pool_total": len(universe)}
        if selection_state is not None:
            selected_ids = {item["id"] for item in self._selection_candidates(section, selection_state)}
            if predicate:
                selected_ids.intersection_update(item["id"] for item in universe)
            totals["selected_total"] = len(selected_ids)
            totals["matched_selected_total"] = len(selected_ids.intersection(item["id"] for item in entries))
        if ids_only:
            return {"ids": [item["id"] for item in entries], **totals}
        page = max(1, int(page or 1))
        limit = min(100, max(1, int(limit or 48)))
        total = len(entries)
        pages = max(1, (total + limit - 1) // limit)
        page = min(page, pages)
        offset = (page - 1) * limit
        result = {
            "items": [self.public_item(item) for item in entries[offset : offset + limit]],
            "page": page,
            "pages": pages,
            "limit": limit,
            **totals,
        }
        if character_pages:
            result["facets_version"] = character_pages.version
            if character_pages.version == facets_version:
                return result
            result["categories"] = character_pages.categories
            result["facets"] = character_pages.facets
        else:
            result["categories"] = sorted({value for item in universe for value in item.get("categories") or []})
            result["facets"] = self.facets(section, values=universe)
        return result

    def facets(self, section: str, *, values: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
        self._check_section(section)
        if values is None:
            values = self._items[section]

        def counted(field: str, *, limit: int | None = None, normalize_category: bool = False) -> list[dict[str, Any]]:
            counts: Counter[str] = Counter()
            zh_labels: dict[str, str] = {}
            for item in values:
                raw = item.get(field)
                items = raw if isinstance(raw, list) else [raw]
                for value in items:
                    if value not in (None, "", "unknown"):
                        key = anima_category_value(value) if normalize_category else str(value)
                        counts[key] += 1
                        # 双语分类「中文 (English)」的中文半边随 facet 一起返回,
                        # 由前端按「中文优先/英文优先」选择展示;筛选值仍用英文规范值。
                        if normalize_category and key not in zh_labels:
                            zh_labels[key] = anima_category_label_zh(value)
            pairs = counts.most_common(limit) if limit else sorted(counts.items(), key=lambda pair: pair[0].lower())
            return [
                {"value": value, "label": value, "label_zh": zh_labels.get(value, value), "count": count}
                for value, count in pairs
            ]

        if section == "character":
            return self._pages_for(values).facets
        categories = counted("categories", normalize_category=True)
        order = {value: index for index, value in enumerate(ANIMA_CATEGORY_ORDER.get(section, []))}
        categories.sort(key=lambda item: (order.get(item["value"], len(order)), item["value"].lower()))
        facets: dict[str, list[dict[str, Any]]] = {
            "categories": categories,
            "traits": counted("traits", limit=len(values) * 128),
        }
        if section == "pose":
            counts = Counter(str(item["tier"]) for item in values if item.get("tier"))
            facets["tiers"] = [
                {"value": tier, "label": tier, "label_zh": tier, "count": counts[tier]}
                for tier in POSE_TIERS if counts.get(tier)
            ]
        return facets

    def resolve_selection(
        self, section: str, selection: dict[str, Any], count: int, *, draw_session: DrawSession,
        previous_order: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        self._check_section(section)
        candidates = self._selection_candidates(section, selection)
        if count < 1:
            return []
        if not candidates:
            raise CatalogError(f"{section} 随机池为空")
        if count > len(candidates):
            raise CatalogError(f"{section} 可用条目只有 {len(candidates)} 项，无法抽取 {count} 项")
        if section == "pose" and count > 1:
            resolved = self._pose_bag_sample(candidates, count, session=draw_session, previous_order=previous_order)
        else:
            resolved = draw_session.take(candidates, count, key=lambda item: item["id"], scope=section,
                                         previous_order=previous_order)
        return [copy.deepcopy(item) for item in resolved]

    def redraw_alternative(self, settings: dict[str, Any], section: str, previous_ids: list[str]) -> bool:
        """Whether this dimension can produce a different ordered selection."""
        if not settings.get(f"random_{section}"):
            return False
        candidates = self._selection_candidates(section, settings.get("pools", {}).get(section, {}))
        count = settings.get(f"random_{section}_count", 1)
        if count < 1 or count > len(candidates):
            return False
        if section == "character" and settings.get("character_detail", "trigger_tags") != "trigger_tags":
            if any(item.get("builtin") is False and item.get("character_status") != "ready" for item in candidates):
                return False
        # Two distinct entries already provide two different orders of the same compatible group.
        if section == "pose" and count > 1 and self._compatible_pose_sample(candidates, count) is None:
            return False
        return len(candidates) > 1 or [candidates[0]["id"]] != previous_ids

    def prompt_parts(
        self,
        item: dict[str, Any],
        section: str,
        character_detail: str = "trigger_tags",
        strip_person_tags: bool = False,
        person_tags: set[str] = PERSON_TAGS,
    ) -> list[str]:
        if section == "character" and item.get("builtin") is False and "character_parts" in item:
            if character_detail != "trigger_tags" and item.get("character_status") != "ready":
                raise CharacterReviewRequired([item])
            parts = item["character_parts"]
            values = [
                part["text"] for part in parts
                if (character_detail != "trigger" or part["role"] == "trigger")
                and (character_detail != "trigger_tags_no_clothing" or part["role"] != "feature"
                     or not is_character_clothing_tag(part["text"]))
            ]
        elif section == "character" and item.get("trigger"):
            values = split_prompt(item.get("trigger"))
            if character_detail in {"trigger_tags", "trigger_tags_no_clothing"}:
                tags = split_prompt(item.get("tags"))
                if character_detail == "trigger_tags_no_clothing" and item.get("builtin") is True:
                    tags = [tag for tag in tags if not is_character_clothing_tag(tag)]
                values.extend(tags)
        else:
            values = split_prompt(item.get("tags") or item.get("prompt"))
        if strip_person_tags:
            values = [value for value in values if normalize_text(value) not in person_tags]
        return values

    def validate_settings(self, settings: dict[str, Any], *, previous_orders: dict[str, list[str]] | None = None) -> None:
        can_change = False
        for section in SECTIONS:
            if not settings.get(f"random_{section}"):
                continue
            selection = settings.get("pools", {}).get(section, {})
            count = int(settings.get(f"random_{section}_count", 1))
            available = self._selection_candidates(section, selection)
            if not available:
                raise CatalogError(f"{section} 随机池为空，请先选择候选项")
            if count > len(available):
                raise CatalogError(f"{section} 可用条目只有 {len(available)} 项，无法抽取 {count} 项")
            if section == "character" and settings.get("character_detail", "trigger_tags") != "trigger_tags":
                pending = [item for item in available if item.get("builtin") is False
                           and item.get("character_status") != "ready"]
                if pending:
                    raise CharacterReviewRequired(pending)
            if section == "pose" and self._compatible_pose_sample(available, count) is None:
                raise CatalogError(self._pose_conflict_error(available, count))
            if previous_orders is not None and section in previous_orders:
                if len(available) == 1 and [available[0]["id"]] == previous_orders[section]:
                    raise CatalogError(f"{section} 无可用替代组合")
                can_change = True
        if previous_orders is not None and not can_change:
            raise CatalogError("所选维度无可用替代组合")

    def resolve_prompt(
        self, settings: dict[str, Any], prompt_seed: int, *, draw_session: DrawSession | None = None,
        previous_orders: dict[str, list[str]] | None = None, preserved_characters: list[dict] | None = None,
        rules=None, preserved: dict[str, list[dict]] | None = None, previous_assembly: dict | None = None,
        defer_compilation: bool = False,
    ) -> dict[str, Any]:
        from .five_pool import compile_selection
        preserved = dict(preserved or {})
        if preserved_characters is not None:
            preserved["character"] = preserved_characters
        if previous_orders is not None:
            drawing = {**settings, **{f"random_{section}": False for section in preserved}}
            self.validate_settings(drawing, previous_orders=previous_orders)
        session = draw_session or DrawSession(session_seed=prompt_seed)
        selected = {}
        for section in SECTIONS:
            if section in preserved:
                selected[section] = preserved[section]
            elif settings.get(f"random_{section}"):
                selected[section] = self.resolve_selection(
                    section, settings.get("pools", {}).get(section, {}), settings.get(f"random_{section}_count", 1),
                    draw_session=session, previous_order=(previous_orders or {}).get(section),
                )
            else:
                selected[section] = []
        if defer_compilation:
            return {"selected": selected, "compile_five_pool": {
                "preserved": preserved, "previous": previous_assembly, "redraw": previous_orders or {},
            }}
        return compile_selection(self, settings, selected, rules, preserved, previous_assembly, previous_orders or ())

    @staticmethod
    def public_item(item: dict[str, Any]) -> dict[str, Any]:
        keys = (
            "id", "raw_id", "favorite_key", "section", "title", "title_zh", "subtitle", "subtitle_zh",
            "prompt", "gender",
            "hair", "eye", "copyright", "post_count", "preview", "categories", "traits",
            "conflict_slots", "tier", "source", "builtin",
            "group_ids", "origin", "source_id", "retained",
        )
        result = {key: item.get(key) for key in keys}
        if item.get("section") == "character":
            if item.get("origin") == "legacy":
                result["title_zh"], result["subtitle_zh"] = legacy_labels(item)
            result["attributes"] = public_attributes(item)
            result["hair_length"] = item.get("hair_length", "")
            result["image_version"] = item.get("image_version", 0)
        result["entry_revision"] = revision(item)
        result["tags"] = item.get("tags") or []
        result["trigger"] = item.get("trigger") or []
        if item.get("section") in {"character", "clothing"}:
            result["natural_text"] = item.get("natural_text", "")
        for key in ("character_parts", "character_no_trigger", "character_status"):
            if key in item:
                result[key] = copy.deepcopy(item[key])
        return result

    def get(self, item_id: str) -> dict[str, Any] | None:
        item = self._by_id.get(item_id)
        return copy.deepcopy(item) if item else None

    def selected_records(self, section: str, pool: dict[str, Any]) -> list[dict[str, Any]]:
        """Read-only candidate references. Catalog reloads replace the source records."""
        self._check_section(section)
        return self._selection_candidates(section, pool)

    def snapshot_for_selection(self) -> "PromptCatalog":
        """Share immutable entries while isolating queries from live catalog index updates."""
        snapshot = copy.copy(self)
        snapshot._by_id = self._by_id.copy()
        snapshot._items = self._items.copy()
        return snapshot

    @staticmethod
    def _check_section(section: str) -> None:
        if section not in SECTIONS:
            raise CatalogError(f"不支持的随机池: {section}")

    def _selection_candidates(self, section: str, selection: dict[str, Any]) -> list[dict[str, Any]]:
        mode = selection.get("mode", "include") if isinstance(selection, dict) else "include"
        # 保留用户勾选的先后顺序。洗牌袋会按 ID 排序后再洗牌。
        ids = list(dict.fromkeys(str(value) for value in selection.get("ids", []))) if isinstance(selection, dict) else []
        excluded = {str(value) for value in selection.get("excluded_ids", [])} if isinstance(selection, dict) else set()
        if mode == "all":
            return [item for item in self._items[section] if item["id"] not in excluded]
        return [self._by_id[item_id] for item_id in ids if item_id not in excluded
                and item_id in self._by_id and self._by_id[item_id]["section"] == section]

    def _pose_bag_sample(
        self, candidates: list[dict[str, Any]], count: int, *, session: DrawSession, previous_order: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        # If this round's tail cannot satisfy the count, try one complete round.
        while True:
            order = session.permutation(candidates, key=lambda item: item["id"], scope="pose")
            chosen = self._compatible_pose_sample(order, count)
            if chosen is not None:
                inspected = order.index(chosen[-1]) + 1
                if previous_order == [item["id"] for item in chosen]:
                    # These poses are mutually compatible in either order.
                    chosen[-2], chosen[-1] = chosen[-1], chosen[-2]
                session.advance("pose", inspected, selected_ids=[item["id"] for item in chosen])
                return chosen
            session.advance("pose", len(order), selected_ids=[])
            if len(order) == len(candidates):
                raise CatalogError(self._pose_conflict_error(candidates, count))

    @staticmethod
    def _compatible_pose_sample(candidates: list[dict[str, Any]], count: int) -> list[dict[str, Any]] | None:
        def choose(start: int, picked: list[dict[str, Any]], used: set[str]) -> list[dict[str, Any]] | None:
            if len(picked) == count:
                return picked
            if len(candidates) - start < count - len(picked):
                return None
            for index in range(start, len(candidates)):
                item = candidates[index]
                slots = set(item.get("conflict_slots") or [])
                if slots & used:
                    continue
                result = choose(index + 1, [*picked, item], used | slots)
                if result is not None:
                    return result
            return None

        return choose(0, [], set())

    @staticmethod
    def _pose_conflict_error(candidates: list[dict[str, Any]], count: int) -> str:
        groups: dict[str, list[str]] = {}
        for item in candidates:
            for slot in item.get("conflict_slots") or []:
                groups.setdefault(slot, []).append(str(item.get("title") or item.get("id")))
        details = []
        for slot, names in groups.items():
            if len(names) > 1:
                details.append(f"{POSE_SLOT_LABELS.get(slot, slot)}: {'、'.join(names[:4])}")
        suffix = f"（{'；'.join(details)}）" if details else ""
        return f"姿势池无法抽取 {count} 个互不冲突的姿势，请减少抽取数量或调整候选项{suffix}"


def compose_people_tags(female_count: int, male_count: int) -> list[str]:
    parts: list[str] = []
    if female_count > 0:
        parts.append("1girl" if female_count == 1 else f"{female_count}girls")
    if male_count > 0:
        parts.append("1boy" if male_count == 1 else f"{male_count}boys")
    return parts


def moss_character_tags(characters: list[dict]) -> list[str]:
    women = sum(item.get("gender") == "1girl" for item in characters)
    men = sum(item.get("gender") == "1boy" for item in characters)
    count = len(characters)
    if count == women + men:
        return compose_people_tags(women, men)
    return ["1 person" if count == 1 else f"{count} people"]


def _quote_path(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def _character_raw_name(item: dict[str, Any]) -> str:
    name = str(item.get("name") or "")
    copyright_name = str(item.get("copyright") or "")
    return f"{name}, {copyright_name}" if copyright_name else name
