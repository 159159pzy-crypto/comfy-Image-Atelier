from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .pool_definitions import is_custom_id
from .prompt_lex import artist_tags, prefixed_artist, split_tags
from .five_pool_tags import moss_parts
from .krea_triggers import render_extra
from .async_utils import serialized_mutation
from .model_profiles import MODEL_PROFILE_IDS, ModelProfileError, normalize_model_profile, normalize_profile_map
from .persistence import StorageProtection, backup_for_migration
from .workflow import WorkflowError


SCOPES = ("positive", "negative", "lora")
MAX_CUSTOM_RULES = 512
MAX_RULE_TEXT = 500

FIELD_SCOPES = {
    "single_positive_prompt": "positive",
    "single_prefix": "positive",
    "single_suffix": "positive",
    "quality_prompt": "positive",
    "manual_artist": "positive",
    "fixed_character": "positive",
    "fixed_clothing": "positive",
    "fixed_pose": "positive",
    "fixed_background": "positive",
    "fixed_expression": "positive",
    "extra_prompt": "positive",
    "negative_prompt": "negative",
    "custom_prompt": "positive",
    "resolved_prompt": "positive",
    "lora_trigger": "lora",
}

BUILTIN_RULES = (
    ("format-separators", "规范分隔符", "统一换行、全角逗号、空项与逗号空格"),
    ("lowercase-tags", "Tag 转小写", "仅转换可安全识别的 tag，不改自然语言句子"),
    ("underscores-to-spaces", "下划线转空格", "普通 tag 使用空格，score_* 保留下划线"),
    (
        "score-format",
        "规范分数 Tag",
        "把 score 9、score 8 up 等形式转换为 score_9、score_8_up",
    ),
    ("year-format", "规范年份 Tag", "把独立年份转换为 year YYYY"),
    ("artist-prefix", "规范画师 Tag", "画师字段统一为 @artist"),
    ("deduplicate", "移除重复 Tag", "大小写不敏感并保留首次出现位置"),
)
BUILTIN_IDS = {item[0] for item in BUILTIN_RULES}
KREA_BUILTIN_RULES = (
    ("natural-whitespace", "整理自然语言空白", "仅清理首尾、行尾空白并统一换行，保留原文表达"),
)


def _profile(value: Any) -> str:
    try:
        return normalize_model_profile(value)
    except ValueError as error:
        raise WorkflowError(str(error)) from error


def _natural_whitespace(value: str) -> str:
    return "\n".join(line.rstrip() for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()

_SCORE_RE = re.compile(r"^score[ _-]?([1-9])(?:[ _-]+(up))?$", re.IGNORECASE)
_NORMALIZED_SCORE_RE = re.compile(r"^score_[1-9](?:_up)?$", re.IGNORECASE)
_YEAR_RE = re.compile(r"^(?:year\s+)?((?:19|20)\d{2})$", re.IGNORECASE)
_WEIGHT_RE = re.compile(r"^\((.*):(-?\d+(?:\.\d+)?)\)$", re.DOTALL)
_TAG_SHAPE_RE = re.compile(r"^[\w@+\\/\-;' ]+$", re.UNICODE)
_SENTENCE_PUNCTUATION_RE = re.compile(r"[.!?。！？]")
_PROMPT_PARAGRAPH_BREAK_RE = re.compile(r"\r?\n(?:[ \t]*\r?\n)+")
_SENTENCE_END_RE = re.compile(r"""[.!?。！？]['"”’)\]]*\s*$""")
ANIMA_HYBRID_SEPARATOR = "\n\n"


def is_prose_paragraph(value: str) -> bool:
    return bool(_SENTENCE_END_RE.search(value) and re.search(r"\w", value))


def split_anima_hybrid(value: str) -> tuple[str, str] | None:
    """Separate the leading tag blocks from the authored prose, keeping its punctuation."""
    boundaries = list(_PROMPT_PARAGRAPH_BREAK_RE.finditer(value))
    if not boundaries:
        return None
    blocks = _PROMPT_PARAGRAPH_BREAK_RE.split(value)
    if not blocks[0].strip() or is_prose_paragraph(blocks[0]):
        return None
    first_prose = next((i for i, block in enumerate(blocks[1:], 1) if is_prose_paragraph(block)), None)
    if first_prose is None:
        return None
    tags = [value[:boundaries[first_prose - 1].start()].rstrip()]
    prose = [blocks[first_prose]]
    for index in range(first_prose + 1, len(blocks)):
        block = blocks[index]
        # Older drafts appended complete AI results as text. Move an identifiable
        # second tag block ahead of its prose without reclassifying arbitrary headings.
        if (index + 1 < len(blocks) and not is_prose_paragraph(block)
                and ("," in block or "_" in block) and is_prose_paragraph(blocks[index + 1])):
            tags.append(block.strip())
        else:
            prose.extend((boundaries[index - 1].group(), block))
    return ", ".join(tags), "".join(prose)


def _split_top_level(value: str) -> list[str]:
    return split_tags(value)


def _looks_like_tag(value: str) -> bool:
    if not value or _SENTENCE_PUNCTUATION_RE.search(value):
        return False
    if len(value.split()) > 12:
        return False
    return bool(_TAG_SHAPE_RE.fullmatch(value))


class PromptRuleStore(StorageProtection):
    store_name = "prompt_rules"

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.profiles: dict[str, dict[str, Any]] = {}
        self.load_warnings: list[str] = []
        self._lock = asyncio.Lock()
        self.reload()

    def freeze(self) -> "PromptRuleStore":
        """Queued generations read this private copy even if live rules change."""
        frozen = copy.copy(self)
        frozen.profiles = copy.deepcopy(self.profiles)
        return frozen

    def revision(self, profile: str) -> str:
        state = self.profiles[profile]
        encoded = json.dumps([sorted(state["disabledBuiltins"]), state["rules"]],
                             ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @property
    def disabled_builtins(self) -> set[str]:
        """Compatibility view for callers that predate model profiles."""
        return self.profiles["anima"]["disabledBuiltins"]

    @property
    def custom_rules(self) -> list[dict[str, Any]]:
        return self.profiles["anima"]["rules"]

    def _reset(self) -> None:
        self.profiles = {
            profile: {"disabledBuiltins": set(), "rules": []}
            for profile in MODEL_PROFILE_IDS
        }

    @staticmethod
    def _builtins(model_profile: str) -> tuple:
        return KREA_BUILTIN_RULES if model_profile in {"krea2", "moss_image"} else BUILTIN_RULES

    def reload(self) -> None:
        self.load_warnings = []
        self.read_only_reason = None
        self._reset()
        if not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("version") not in (1, 2):
                raise WorkflowError("提示词规则文件版本无效")
            legacy = payload["version"] == 1
            profiles = {normalize_model_profile(payload.get("model_profile", "anima")): payload} if legacy else payload.get("profiles")
            if not isinstance(profiles, dict):
                raise WorkflowError("提示词规则文件内容无效")
            for profile, data in normalize_profile_map(profiles).items():
                if not isinstance(data, dict):
                    raise WorkflowError("提示词规则档案内容无效")
                disabled, rules = data.get("disabledBuiltins", []), data.get("rules", [])
                if not isinstance(disabled, list) or not isinstance(rules, list):
                    raise WorkflowError("提示词规则文件内容无效")
                if len(rules) > MAX_CUSTOM_RULES:
                    raise WorkflowError(f"自定义提示词规则不能超过 {MAX_CUSTOM_RULES} 条")
                ids = {item[0] for item in self._builtins(profile)}
                self.profiles[profile] = {
                    "disabledBuiltins": {str(value) for value in disabled if str(value) in ids},
                    "rules": [self._normalize_custom(item, existing=True, model_profile=profile) for item in rules],
                }
            if legacy:
                try:
                    backup_for_migration(self.path, 1)
                    self._write_text(self._serialized())
                except OSError as error:
                    self._protect_storage(f"规则迁移无法安全写入({error})，继续使用旧规则")
        except ModelProfileError as error:
            self._protect_storage(f"提示词规则档案无法识别({error})，原文件未改动")
            self._reset()
        except (OSError, UnicodeError, json.JSONDecodeError, WorkflowError) as error:
            self._recover_load_failure(error, fallback="默认规则")
            self._reset()

    def list(self, model_profile: str = "anima") -> dict[str, Any]:
        model_profile = _profile(model_profile)
        state = self.profiles[model_profile]
        builtins = [
            {
                "id": rule_id,
                "kind": "builtin",
                "name": name,
                "description": description,
                "enabled": rule_id not in state["disabledBuiltins"],
                "model_profile": model_profile,
            }
            for rule_id, name, description in self._builtins(model_profile)
        ]
        return {
            "model_profile": model_profile,
            "items": [*builtins, *copy.deepcopy(state["rules"])],
            "count": len(builtins) + len(state["rules"]),
        }

    @serialized_mutation
    async def create(self, payload: dict[str, Any], model_profile: str = "anima") -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise WorkflowError("自定义提示词规则必须是对象")
        model_profile = _profile(payload.get("model_profile", model_profile))
        self.ensure_writable()
        rules = self.profiles[model_profile]["rules"]
        if len(rules) >= MAX_CUSTOM_RULES:
            raise WorkflowError(f"自定义提示词规则不能超过 {MAX_CUSTOM_RULES} 条")
        item = self._normalize_custom(
            {**payload, "id": f"prompt_rule_{uuid.uuid4().hex[:16]}"}, model_profile=model_profile
        )
        self._ensure_unique(item, model_profile=model_profile)
        rules.append(item)
        try:
            await self._save()
        except Exception:
            rules.pop()
            raise
        return copy.deepcopy(item)

    @serialized_mutation
    async def update(self, rule_id: str, payload: dict[str, Any], model_profile: str = "anima") -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise WorkflowError("提示词规则必须是对象")
        model_profile = _profile(payload.get("model_profile", model_profile))
        self.ensure_writable()
        state = self.profiles[model_profile]
        rules, disabled = state["rules"], state["disabledBuiltins"]
        previous = copy.deepcopy(state)
        if rule_id in {item[0] for item in self._builtins(model_profile)}:
            unknown = set(payload) - {"enabled", "model_profile"}
            if unknown or not isinstance(payload.get("enabled"), bool):
                raise WorkflowError("内置规则只能修改 enabled")
            if payload["enabled"]:
                disabled.discard(rule_id)
            else:
                disabled.add(rule_id)
            try:
                await self._save()
            except Exception:
                self.profiles[model_profile] = previous
                raise
            return next(item for item in self.list(model_profile)["items"] if item["id"] == rule_id)
        index = next(
            (index for index, item in enumerate(rules) if item["id"] == rule_id),
            None,
        )
        if index is None:
            raise KeyError(rule_id)
        item = self._normalize_custom(
            {**rules[index], **payload, "id": rule_id}, existing=True, model_profile=model_profile
        )
        self._ensure_unique(item, excluding_id=rule_id, model_profile=model_profile)
        rules[index] = item
        try:
            await self._save()
        except Exception:
            self.profiles[model_profile] = previous
            raise
        return copy.deepcopy(item)

    @serialized_mutation
    async def delete(self, rule_id: str, model_profile: str = "anima") -> bool:
        model_profile = _profile(model_profile)
        if rule_id in {item[0] for item in self._builtins(model_profile)}:
            raise WorkflowError("内置规则不能删除,可以停用")
        self.ensure_writable()
        state = self.profiles[model_profile]
        previous = state["rules"]
        state["rules"] = [item for item in previous if item["id"] != rule_id]
        if len(state["rules"]) == len(previous):
            return False
        try:
            await self._save()
        except Exception:
            state["rules"] = previous
            raise
        return True

    def literal_replacement(self, value: str, scope: str, profile: str) -> tuple[str, set[str]]:
        """A declared word belongs to its source. Match it once, character for character."""
        for rule in reversed(self.profiles[profile]["rules"]):
            if rule["enabled"] and scope in rule["scopes"] and rule["from"] == value:
                return rule["to"], {rule["id"]}
        return value, set()

    def five_pool_part(self, value, field, profile, managed, *, verbatim=False, apply_custom=True):
        if profile == "moss_image" and verbatim:
            # Preserve every character unless the author explicitly defined a whole-text replacement.
            scope = "lora" if value in managed else "positive"
            return self.literal_replacement(value, scope, profile) if apply_custom else (value, set())
        text, used = self.normalize_text(value, "positive", model_profile=profile, protected_lora_words=managed,
                                         artist_field=field == "manual_artist", apply_custom=apply_custom)
        if profile == "moss_image" and field == "manual_artist" and text:
            text = prefixed_artist(text)
        return text, used

    def card_extra(self, value, managed, profile, *, apply_custom=True):
        text = _natural_whitespace(value) if "natural-whitespace" not in self.profiles[profile]["disabledBuiltins"] else value
        result, used, rows = render_extra(text, managed, profile, self if apply_custom else None)
        if text != value:
            used.add("natural-whitespace")
        return result, used, rows

    def normalize_fields(
        self,
        fields: Any,
        managed_triggers: Any | None = None,
        *,
        model_profile: str = "anima",
        apply_custom: bool = True,
        moss_tag_pool: bool = False,
    ) -> dict[str, Any]:
        model_profile = _profile(model_profile)
        if not isinstance(fields, dict):
            raise WorkflowError("fields 必须是对象")
        custom = {key for key in fields if key.startswith("fixed_") and is_custom_id(key[6:])}
        if len(fields) - len(custom) > len(FIELD_SCOPES):
            raise WorkflowError("提示词字段过多")
        raw_managed = managed_triggers or []
        normalized_managed = self._normalize_lora_list(raw_managed, model_profile, apply_custom=apply_custom)
        protected = list(
            dict.fromkeys(
                [
                    *(item.strip() for item in raw_managed if isinstance(item, str) and item.strip()),
                    *normalized_managed,
                ]
            )
        )
        result: dict[str, str] = {}
        changes: list[dict[str, Any]] = []
        for field, raw in fields.items():
            if field not in FIELD_SCOPES and field not in custom:
                raise WorkflowError(f"不支持规范字段: {field}")
            if not isinstance(raw, str):
                raise WorkflowError(f"fields.{field} 必须是字符串")
            if len(raw) > 20000:
                raise WorkflowError(f"fields.{field} 不能超过 20000 个字符")
            if moss_tag_pool and model_profile == "moss_image" and (field in custom or field in {
                "quality_prompt", "manual_artist", "fixed_character", "fixed_clothing", "fixed_pose",
                "fixed_background", "fixed_expression", "extra_prompt",
            }):
                # Free-form character text belongs to the author, including line breaks.
                tokens = artist_tags(raw) if field == "manual_artist" else moss_parts(raw, field == "fixed_character")
                normalized_parts = []
                used = set()
                for token in tokens:
                    text, rules = self.five_pool_part(token, field, model_profile, protected, apply_custom=apply_custom,
                                                      verbatim=field == "fixed_character" or len(moss_parts(token)) == 1 and len(split_tags(token)) > 1)
                    normalized_parts.append(text)
                    used.update(rules)
                normalized = ", ".join(normalized_parts)
                result[field] = normalized
                if normalized != raw:
                    changes.append({"field": field, "before": raw, "after": normalized, "rules": sorted(used)})
                continue
            hybrid = split_anima_hybrid(raw) if model_profile == "anima" and field == "single_positive_prompt" else None
            if model_profile == "anima" and field == "single_positive_prompt" and is_prose_paragraph(_PROMPT_PARAGRAPH_BREAK_RE.split(raw, maxsplit=1)[0]):
                # A prose-only body has no tag section. Preserve its paragraph breaks and literal text.
                result[field] = raw
                continue
            if field == "extra_prompt" and model_profile in {"krea2", "moss_image"}:
                normalized, rules, _ = self.card_extra(raw, raw_managed, model_profile, apply_custom=apply_custom)
            else:
                normalized, rules = self.normalize_text(
                    hybrid[0] if hybrid else raw,
                    FIELD_SCOPES.get(field, "positive"),
                    artist_field=field == "manual_artist",
                    protected_lora_words=protected if hybrid or field in {"extra_prompt", "single_prefix"} else [],
                    model_profile=model_profile,
                    apply_custom=apply_custom,
                )
            if hybrid:
                normalized = ANIMA_HYBRID_SEPARATOR.join(filter(None, (normalized, hybrid[1])))
            result[field] = normalized
            if normalized != raw:
                changes.append(
                    {
                        "field": field,
                        "before": raw,
                        "after": normalized,
                        "rules": sorted(rules),
                    }
                )
        return {"fields": result, "changes": changes, "changed": bool(changes)}

    def normalize_settings(
        self, settings: dict[str, Any], *, model_profile: str | None = None, apply_custom: bool = True,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        model_profile = _profile(model_profile if model_profile is not None else settings.get("model_profile", "anima"))
        normalized = copy.deepcopy(settings)
        original_managed = normalized.get("lora_managed_triggers", [])
        managed = self._normalize_lora_list(original_managed, model_profile, apply_custom=apply_custom)
        normalized["lora_managed_triggers"] = managed
        fields = {
            field: normalized.get(field, "")
            for field in normalized
            if (field in FIELD_SCOPES or field.startswith("fixed_") and is_custom_id(field[6:]))
            and field not in {"custom_prompt", "resolved_prompt", "lora_trigger"}
        }
        result = self.normalize_fields(fields, original_managed, model_profile=model_profile, apply_custom=apply_custom)
        normalized.update(result["fields"])
        if managed != original_managed:
            result["changes"].append(
                {
                    "field": "lora_managed_triggers",
                    "before": original_managed,
                    "after": managed,
                    "rules": ["lora-scope"],
                }
            )
        return normalized, result["changes"]

    def normalize_text(
        self,
        value: str,
        scope: str,
        *,
        artist_field: bool = False,
        protected_lora_words: list[str] | None = None,
        model_profile: str = "anima",
        apply_custom: bool = True,
    ) -> tuple[str, set[str]]:
        model_profile = _profile(model_profile)
        if scope not in SCOPES:
            raise WorkflowError(f"无效提示词作用域: {scope}")
        if model_profile in {"krea2", "moss_image"}:
            return self._normalize_natural(value, scope, apply_custom=apply_custom,
                                           protected_lora_words=protected_lora_words, model_profile=model_profile)
        protected = {item.casefold() for item in protected_lora_words or []}
        parts = artist_tags(value) if artist_field else _split_top_level(value)
        rules_used: set[str] = set()
        result: list[str] = []
        seen: set[str] = set()
        for raw_part in parts:
            part_scope = "lora" if raw_part.casefold() in protected else scope
            part, used = self._normalize_part(raw_part, part_scope, artist_field=artist_field,
                                             apply_custom=apply_custom)
            rules_used.update(used)
            if not part:
                continue
            identity = part.casefold()
            if "deduplicate" not in self.disabled_builtins:
                if identity in seen:
                    rules_used.add("deduplicate")
                    continue
                seen.add(identity)
            result.append(part)
        separator = ", " if "format-separators" not in self.disabled_builtins else ","
        normalized = separator.join(result)
        if normalized != value and "format-separators" not in self.disabled_builtins:
            rules_used.add("format-separators")
        return normalized, rules_used

    def _normalize_natural(
        self, value: str, scope: str, *, apply_custom: bool,
        protected_lora_words: list[str] | None = None, model_profile: str,
    ) -> tuple[str, set[str]]:
        """Never tokenize prose; even commas and repeated words are authored text."""
        state = self.profiles[model_profile]
        used: set[str] = set()
        cleanup = "natural-whitespace" not in state["disabledBuiltins"]
        part = _natural_whitespace(value) if cleanup else value
        if part != value:
            used.add("natural-whitespace")
        if apply_custom:
            if part in (protected_lora_words or []):
                scope = "lora"
            part, changed = self.literal_replacement(part, scope, model_profile)
            used.update(changed)
        if cleanup:
            cleaned = _natural_whitespace(part)
            if cleaned != part:
                used.add("natural-whitespace")
            part = cleaned
        return part, used

    def _normalize_part(
        self, raw_part: str, scope: str, *, artist_field: bool = False, apply_custom: bool = True,
    ) -> tuple[str, set[str]]:
        part = raw_part.strip()
        used: set[str] = set()
        custom = next(
            (
                item
                for item in reversed(self.custom_rules)
                if apply_custom and item["enabled"]
                and scope in item["scopes"]
                and item["from"].casefold() == part.casefold()
            ),
            None,
        )
        if custom is not None:
            part = custom["to"]
            used.add(custom["id"])

        weight = _WEIGHT_RE.fullmatch(part)
        if weight:
            inner, inner_used = self._normalize_part(
                weight.group(1), scope, artist_field=artist_field,
                apply_custom=apply_custom and custom is None,
            )
            used.update(inner_used)
            return f"({inner}:{weight.group(2)})", used

        if scope == "lora":
            return part, used

        if artist_field and "artist-prefix" not in self.disabled_builtins:
            clean = part
            if clean.startswith("@"):
                clean = clean[1:].strip()
            elif clean.lower().startswith("by "):
                clean = clean[3:].strip()
            if clean:
                next_part = f"@{clean}"
                if next_part != part:
                    used.add("artist-prefix")
                part = next_part

        score = _SCORE_RE.fullmatch(part)
        if score and "score-format" not in self.disabled_builtins:
            suffix = "_up" if score.group(2) else ""
            next_part = f"score_{score.group(1)}{suffix}"
            if next_part != part:
                used.add("score-format")
            part = next_part
        else:
            year = _YEAR_RE.fullmatch(part)
            if year and "year-format" not in self.disabled_builtins:
                next_part = f"year {year.group(1)}"
                if next_part != part:
                    used.add("year-format")
                part = next_part

        if _looks_like_tag(part):
            if (
                "underscores-to-spaces" not in self.disabled_builtins
                and not _NORMALIZED_SCORE_RE.fullmatch(part)
            ):
                next_part = re.sub(r"_+", " ", part)
                if next_part != part:
                    used.add("underscores-to-spaces")
                part = next_part
            if "lowercase-tags" not in self.disabled_builtins:
                next_part = part.lower()
                if next_part != part:
                    used.add("lowercase-tags")
                part = next_part
            part = re.sub(r"\s+", " ", part).strip()
        return part, used

    def _normalize_lora_list(self, value: Any, model_profile: str = "anima", *, apply_custom: bool = True) -> list[str]:
        if not isinstance(value, list):
            raise WorkflowError("managedTriggers 必须是数组")
        if len(value) > 256:
            raise WorkflowError("managedTriggers 不能超过 256 个")
        result: list[str] = []
        seen: set[str] = set()
        for index, raw in enumerate(value):
            if not isinstance(raw, str):
                raise WorkflowError(f"managedTriggers[{index}] 必须是字符串")
            if model_profile in {"krea2", "moss_image"}:
                part, _ = self._normalize_natural(raw, "lora", apply_custom=apply_custom, model_profile=model_profile)
            else:
                part, _ = self._normalize_part(raw.strip(), "lora", apply_custom=apply_custom)
            if len(part) > MAX_RULE_TEXT:
                raise WorkflowError(f"managedTriggers[{index}] 过长")
            identity = part if model_profile in {"krea2", "moss_image"} else part.casefold()
            if part and identity not in seen:
                result.append(part)
                seen.add(identity)
        return result

    def _normalize_custom(
        self, payload: Any, existing: bool = False, *, model_profile: str = "anima",
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise WorkflowError("自定义提示词规则必须是对象")
        if "model_profile" in payload and normalize_model_profile(payload["model_profile"]) != model_profile:
            raise ModelProfileError("规则与所在档案的 model_profile 不一致")
        rule_id = str(payload.get("id") or "").strip()
        source = str(payload.get("from") or "").strip()
        target = str(payload.get("to") or "").strip()
        scopes = payload.get("scopes", ["positive", "negative"])
        enabled = payload.get("enabled", True)
        if not rule_id or not rule_id.startswith("prompt_rule_"):
            raise WorkflowError("自定义提示词规则 ID 无效")
        if not source or not target:
            raise WorkflowError("替换原词和规范词不能为空")
        if len(source) > MAX_RULE_TEXT or len(target) > MAX_RULE_TEXT:
            raise WorkflowError(f"替换词不能超过 {MAX_RULE_TEXT} 个字符")
        if model_profile in {"krea2", "moss_image"}:
            source, target = _natural_whitespace(source), _natural_whitespace(target)
        elif len(_split_top_level(source)) != 1 or len(_split_top_level(target)) != 1:
            raise WorkflowError("自定义规则只能精确替换单个 Tag")
        if not isinstance(scopes, list) or not scopes:
            raise WorkflowError("自定义规则至少需要一个作用域")
        normalized_scopes = list(dict.fromkeys(str(item) for item in scopes))
        if any(item not in SCOPES for item in normalized_scopes):
            raise WorkflowError("自定义规则作用域无效")
        if not isinstance(enabled, bool):
            raise WorkflowError("自定义规则 enabled 必须是布尔值")
        return {
            "id": rule_id,
            "kind": "custom",
            "from": source,
            "to": target,
            "scopes": normalized_scopes,
            "enabled": enabled,
            "model_profile": model_profile,
        }

    def _ensure_unique(
        self, item: dict[str, Any], excluding_id: str | None = None, *, model_profile: str = "anima",
    ) -> None:
        def identity(value: str) -> str:
            return value if model_profile in {"krea2", "moss_image"} else value.casefold()
        source = identity(item["from"])
        scopes = set(item["scopes"])
        if any(
            existing["id"] != excluding_id
            and identity(existing["from"]) == source
            and scopes.intersection(existing["scopes"])
            for existing in self.profiles[model_profile]["rules"]
        ):
            raise WorkflowError("相同作用域已经存在该原词的自定义规则")

    def _serialized(self) -> str:
        return json.dumps(
            {
                "version": 2,
                "profiles": {
                    profile: {"disabledBuiltins": sorted(state["disabledBuiltins"]), "rules": state["rules"]}
                    for profile, state in self.profiles.items()
                },
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"

    async def _save(self) -> None:
        await asyncio.to_thread(self._write_text, self._serialized())

    def _write_text(self, text: str) -> None:
        self.ensure_writable()
        fd, temp_name = tempfile.mkstemp(
            prefix="prompt-rules-", suffix=".json", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
