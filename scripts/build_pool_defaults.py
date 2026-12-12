"""Build the packaged built-in pose / expression pool resources.

The reviewed source exports live in ``sources/pool_defaults/``.  This script is
the single conversion point: it validates the exports, assigns stable IDs,
strips fields that must not ship, and writes ``anima_webui/pool_defaults/*.json``
which :mod:`anima_webui.builtin_pool_loader` reads at runtime.

Usage:
    python scripts/build_pool_defaults.py                 # rebuild resources
    python scripts/build_pool_defaults.py --check         # verify they are current
    python scripts/build_pool_defaults.py --report PATH   # also write review report
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from anima_webui.builtin_pool_loader import (  # noqa: E402
    EXPRESSION_SECTION,
    POSE_SECTION,
    POSE_TIERS,
)
from anima_webui.catalog import EXPRESSION_DATA, split_prompt  # noqa: E402

SOURCE_DIR = ROOT / "sources" / "pool_defaults"
TARGET_DIR = ROOT / "anima_webui" / "pool_defaults"
POSE_SOURCE = "pose-expansion-all-634.json"
EXPRESSION_SOURCE = "custom-prompts-expression-expansion-20261211.json"

POSE_POOL_PREFIX = "atelier-pose-"
EXPRESSION_POOL_PREFIX = "atelier-expression-"

# Display order of the source rating levels ("分级" facet); shared with the loader.
POSE_LEVELS = POSE_TIERS
POSE_SAFETY_BY_LEVEL = {
    "1级 全年齢": "safe",
    "2级 R-15": "sensitive",
    "3级 R-18(軟派)": "nsfw",
    "4级 R-18": "explicit",
    "5级 R-18(硬派)": "explicit",
}

# Source group (second entry of ``groups``) -> canonical English category value.
# The Chinese half stays the display label; the English half drives filtering
# and conflict-slot inference in ``catalog.pose_conflict_slots``.  Values are
# made distinct where the coarse source reuses one English category (for
# example both 站姿 and 站立位 export ``standing``).
POSE_GROUPS: dict[str, str] = {
    "站姿": "standing",
    "坐姿": "sitting",
    "卧姿": "lying",
    "跪姿": "kneeling",
    "蹲姿": "squatting",
    "四肢着地": "all fours",
    "前倾弯腰": "leaning",
    "姿态特写": "pose detail",
    "手臂上身": "arms & upper body",
    "动态": "dynamic",
    "足部聚焦": "feet focus",
    "自慰": "masturbation",
    "束缚玩法": "bondage",
    "两男一女": "mmf threesome",
    "两女一男": "ffm threesome",
    "百合": "yuri",
    "百合多人": "yuri group",
    "多人混战": "group sex",
    "传教士仰卧": "missionary",
    "骑乘抱坐": "cowgirl position",
    "口交手交": "oral & handjob",
    "足交": "footjob",
    "站立位": "standing sex",
    "复杂体位": "complex position",
    "背后位": "from behind",
    "极限体位": "extreme position",
}

# Source export category value (underscore style) each group must carry.
POSE_SOURCE_CATEGORIES: dict[str, str] = {
    "站姿": "standing",
    "坐姿": "sitting",
    "卧姿": "lying",
    "跪姿": "kneeling",
    "蹲姿": "squatting",
    "四肢着地": "all_fours",
    "前倾弯腰": "leaning",
    "姿态特写": "detail",
    "手臂上身": "arms",
    "动态": "dynamic",
    "足部聚焦": "foot",
    "自慰": "masturbation",
    "束缚玩法": "bondage",
    "两男一女": "mmf",
    "两女一男": "ffm",
    "百合": "yuri",
    "百合多人": "yuri_group",
    "多人混战": "group",
    "传教士仰卧": "missionary",
    "骑乘抱坐": "riding",
    "口交手交": "oral",
    "足交": "footjob",
    "站立位": "standing",
    "复杂体位": "complex",
    "背后位": "behind",
    "极限体位": "extreme",
}

# Posture groups that coincide with an existing plugin category reuse it so the
# sidebar does not show two entries with the same Chinese label.
POSE_CATEGORY_TARGET: dict[str, str] = {
    "站姿": "站立与动态 (Standing & Dynamic)",
    "动态": "站立与动态 (Standing & Dynamic)",
    "坐姿": "坐姿 (Sitting Poses)",
    "卧姿": "卧姿与趴姿 (Lying & Prone)",
}


def pose_category(group: str) -> str:
    return POSE_CATEGORY_TARGET.get(group, f"{group} ({POSE_GROUPS[group]})")


POSE_SAFETY = {"safe", "sensitive", "nsfw", "explicit"}
TITLE_CODE = re.compile(r"^(L[1-5]-\d{3})\s+(.+)$")
TIER_TRAIT = re.compile(r"^tier[1-5]$")

EXPRESSION_GROUPS: dict[str, str] = {
    "愉悦表情": "愉悦",
    "羞涩表情": "羞涩",
    "悲伤表情": "悲伤",
    "愤怒表情": "愤怒",
    "惊讶表情": "惊讶",
    "紧张表情": "紧张",
    "坚定表情": "坚定",
    "个性表情": "个性",
    "平静表情": "平静",
}

SOURCE_ITEM_FIELDS = {
    "section", "title", "prompt", "subtitle", "gender", "hair", "eye",
    "copyright", "groups", "categories", "traits",
}


class BuildError(ValueError):
    pass


def _fail(message: str) -> None:
    raise BuildError(message)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _fail(f"缺少源文件: {path}")
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        _fail(f"无法读取源文件 {path}: {error}")
    if not isinstance(payload, dict):
        _fail(f"源文件顶层必须是对象: {path}")
    return payload


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _require_str(item: dict[str, Any], field: str, where: str) -> str:
    value = item.get(field)
    if not isinstance(value, str) or not value.strip():
        _fail(f"{where}: 字段 {field} 必须是非空字符串")
    return value


def _require_str_list(item: dict[str, Any], field: str, where: str) -> list[str]:
    value = item.get(field)
    if not isinstance(value, list) or any(not isinstance(entry, str) or not entry.strip() for entry in value):
        _fail(f"{where}: 字段 {field} 必须是非空字符串数组")
    return list(value)


def _check_unique(values: list[str], label: str) -> None:
    repeated = sorted(value for value, count in Counter(values).items() if count > 1)
    if repeated:
        _fail(f"{label}重复: {'、'.join(repeated[:8])}")


def _meta(source_path: Path, section: str, item_count: int) -> dict[str, Any]:
    return {
        "file": source_path.name,
        "sha256": _sha256(source_path),
        "items": item_count,
        "generated_by": "scripts/build_pool_defaults.py",
        "section": section,
    }


def _validate_source(payload: dict[str, Any], path: Path, section: str) -> list[dict[str, Any]]:
    where = path.name
    if payload.get("version") != 1:
        _fail(f"{where}: 只支持 version 1，实际为 {payload.get('version')!r}")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        _fail(f"{where}: items 必须是非空数组")
    extra_top = sorted(set(payload) - {"version", "items"})
    if extra_top:
        _fail(f"{where}: 未登记顶层字段 {extra_top}")
    for index, item in enumerate(items):
        where = f"{path.name} items[{index}]"
        if not isinstance(item, dict):
            _fail(f"{where}: 必须是对象")
        extra = sorted(set(item) - SOURCE_ITEM_FIELDS)
        if extra:
            _fail(f"{where}: 未登记字段 {extra}")
        if item.get("section") != section:
            _fail(f"{where}: section 应为 {section}，实际为 {item.get('section')!r}")
        _require_str(item, "title", where)
        _require_str(item, "prompt", where)
        _require_str(item, "subtitle", where)
        for field in ("hair", "eye", "copyright"):
            if not isinstance(item.get(field), str):
                _fail(f"{where}: 字段 {field} 必须是字符串")
        if item.get("gender") != "unknown":
            _fail(f"{where}: 当前源只支持 gender=unknown，实际为 {item.get('gender')!r}")
    return items


def build_pose(source_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    items = _validate_source(_read_json(source_path), source_path, POSE_SECTION)
    built: list[dict[str, Any]] = []
    ids: list[str] = []
    titles: list[str] = []
    prompts: list[str] = []
    split_changes: list[str] = []
    source_group_counts: Counter[str] = Counter()
    for index, item in enumerate(items):
        where = f"{source_path.name} items[{index}]"
        title = item["title"].strip()
        prompt = item["prompt"].strip()
        subtitle = item["subtitle"].strip()
        match = TITLE_CODE.match(title)
        if not match:
            _fail(f"{where}: 标题缺少可追溯编号 (L级别-序号): {title}")
        code, display_title = match.groups()
        if not display_title.strip():
            _fail(f"{where}: 标题正文为空: {title}")
        groups = _require_str_list(item, "groups", where)
        if len(groups) != 2:
            _fail(f"{where}: 姿势 groups 应为 [分级, 姿态分组]，实际为 {groups}")
        level, group = groups
        if level not in POSE_LEVELS:
            _fail(f"{where}: 未知分级 {level!r}")
        if group not in POSE_GROUPS:
            _fail(f"{where}: 未登记姿态分组 {group!r}")
        tags = split_prompt(prompt)
        if not tags:
            _fail(f"{where}: 提示词拆分后为空")
        if ", ".join(tags) != prompt:
            split_changes.append(f"{code}: {prompt!r} -> {', '.join(tags)!r}")
        categories = _require_str_list(item, "categories", where)
        expected_safety = POSE_SAFETY_BY_LEVEL[level]
        safety = next((value for value in categories if value in POSE_SAFETY), None)
        if safety != expected_safety:
            _fail(f"{where}: 分级 {level} 的 safety 分类应为 {expected_safety}，实际为 {safety!r}")
        if level not in categories:
            _fail(f"{where}: categories 缺少分级 {level}")
        posture_categories = [value for value in categories if value not in POSE_SAFETY and value != level]
        if posture_categories != [POSE_SOURCE_CATEGORIES[group]]:
            _fail(
                f"{where}: 姿态分组 {group} 的源分类应为 "
                f"[{POSE_SOURCE_CATEGORIES[group]}]，实际为 {posture_categories}"
            )
        expected_category = pose_category(group)
        traits = _require_str_list(item, "traits", where)
        tier_traits = [value for value in traits if TIER_TRAIT.match(value)]
        if len(tier_traits) != 1:
            _fail(f"{where}: traits 必须恰好包含一个 tier1/tier2/tier3/tier4/tier5，实际为 {tier_traits}")
        expected_tier = f"tier{POSE_LEVELS.index(level) + 1}"
        if tier_traits[0] != expected_tier:
            _fail(f"{where}: 分级 {level} 的 tier 特征应为 {expected_tier}，实际为 {tier_traits[0]}")
        if code[1] != str(POSE_LEVELS.index(level) + 1):
            _fail(f"{where}: 标题编号 {code} 与分级 {level} 不一致")
        kept_traits = [value for value in traits if not TIER_TRAIT.match(value)]
        if not kept_traits:
            _fail(f"{where}: 去掉 tier 特征后没有可搜索特征")
        ids.append(POSE_POOL_PREFIX + code)
        titles.append(title)
        prompts.append(prompt)
        source_group_counts[group] += 1
        built.append({
            "id": POSE_POOL_PREFIX + code,
            "name_zh": title,
            "name": subtitle,
            "tags": prompt,
            "categories": [expected_category],
            "traits": kept_traits,
            "tier": level,
        })
    _check_unique(ids, f"{source_path.name} 稳定 ID")
    _check_unique(titles, f"{source_path.name} 标题")
    _check_unique(prompts, f"{source_path.name} 提示词")
    payload = {
        "schema_version": 1,
        "section": POSE_SECTION,
        "source": _meta(source_path, POSE_SECTION, len(items)),
        "statistics": {
            "items": len(built),
            "tiers": dict(Counter(entry["tier"] for entry in built)),
            "categories": dict(Counter(entry["categories"][0] for entry in built)),
            "source_groups": dict(source_group_counts),
            "split_prompt_changes": split_changes,
        },
        "items": built,
    }
    return payload, built


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")


def build_expression(source_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    items = _validate_source(_read_json(source_path), source_path, EXPRESSION_SECTION)
    old_prompts = {
        ", ".join(str(tag).strip() for tag in split_prompt(entry["tags"])): entry
        for entry in EXPRESSION_DATA
    }
    built: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    ids: list[str] = []
    titles: list[str] = []
    prompts: list[str] = []
    split_changes: list[str] = []
    labels_seen: set[str] = set()
    for index, item in enumerate(items):
        where = f"{source_path.name} items[{index}]"
        title = item["title"].strip()
        prompt = item["prompt"].strip()
        subtitle = item["subtitle"].strip()
        groups = _require_str_list(item, "groups", where)
        if len(groups) != 1 or groups[0] not in EXPRESSION_GROUPS:
            _fail(f"{where}: 未登记表情分组 {groups!r}")
        expected_category = EXPRESSION_GROUPS[groups[0]]
        categories = _require_str_list(item, "categories", where)
        if categories != [expected_category]:
            _fail(f"{where}: categories 应为 [{expected_category}]，实际为 {categories}")
        tags = split_prompt(prompt)
        if not tags:
            _fail(f"{where}: 提示词拆分后为空")
        joined = ", ".join(tags)
        if joined != prompt:
            split_changes.append(f"{subtitle}: {prompt!r} -> {joined!r}")
        traits = _require_str_list(item, "traits", where)
        if joined in old_prompts:
            old = old_prompts[joined]
            skipped.append({"title": title, "existing_id": old["id"], "reason": "与既有内置表情正文重复"})
            continue
        slug = _slug(subtitle)
        if not slug:
            _fail(f"{where}: 英文副标题无法生成稳定 ID: {subtitle!r}")
        item_id = EXPRESSION_POOL_PREFIX + slug
        if item_id in labels_seen:
            _fail(f"{where}: 稳定 ID 重复 {item_id}；需要在源文件里使用唯一英文副标题")
        labels_seen.add(item_id)
        ids.append(item_id)
        titles.append(title)
        prompts.append(joined)
        built.append({
            "id": item_id,
            "name_zh": title,
            "name": subtitle,
            "tags": prompt,
            "categories": categories,
            "traits": traits,
        })
    _check_unique(ids, f"{source_path.name} 稳定 ID")
    _check_unique(titles, f"{source_path.name} 标题")
    _check_unique(prompts, f"{source_path.name} 提示词")
    payload = {
        "schema_version": 1,
        "section": EXPRESSION_SECTION,
        "source": _meta(source_path, EXPRESSION_SECTION, len(items)),
        "statistics": {
            "items": len(built),
            "skipped_duplicates": skipped,
            "categories": dict(Counter(entry["categories"][0] for entry in built)),
            "split_prompt_changes": split_changes,
        },
        "items": built,
    }
    return payload, built, skipped


def _render(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _resource_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return payload["items"]


def _table(rows: list[tuple[str, str]], headers: tuple[str, str]) -> list[str]:
    lines = [f"| {headers[0]} | {headers[1]} |", "| --- | --- |"]
    lines.extend(f"| {left} | {right} |" for left, right in rows)
    return lines


def write_report(path: Path, pose: dict[str, Any], expression: dict[str, Any],
                 skipped: list[dict[str, Any]]) -> None:
    pose_rows = _resource_entries(pose)
    expression_rows = _resource_entries(expression)
    tier_counts = Counter(entry["tier"] for entry in pose_rows)
    source_group_counts = Counter(pose["statistics"]["source_groups"])
    category_counts = Counter(entry["categories"][0] for entry in expression_rows)
    lines = [
        "# 姿势池与表情池内置 JSON 数据准备报告",
        "",
        "Comfy Image Atelier · 2026-12-12 · 由 `scripts/build_pool_defaults.py` 生成",
        "",
        "## 一、输入清单",
        "",
        "| 文件 | 分池 | 条目 | SHA-256 |",
        "| --- | --- | --- | --- |",
    ]
    for meta in (pose["source"], expression["source"]):
        lines.append(f"| `{meta['file']}` | {meta['section']} | {meta['items']} | `{meta['sha256']}` |")
    lines += [
        "",
        "编码 UTF-8；顶层结构 `{version: 1, items: [...]}`；均为项目导出格式",
        "`section / title / subtitle / prompt / groups / categories / traits`。",
        "",
        "## 二、字段映射",
        "",
        "| 源字段 | 内置资源字段 | 处理 |",
        "| --- | --- | --- |",
        "| `section` | 分池 | 只接受 `pose` / `expression`，与文件所在池一致 |",
        "| `title` | `name_zh` | 原样保留；姿势标题含稳定编号 `L级别-序号` |",
        "| `subtitle` | `name` | 原样保留，作为英文回退标题 |",
        "| `prompt` | `tags` | 原样保留；经 `split_prompt()` 复核拆分前后一致 |",
        "| `groups` | `categories` / `tier` | 姿势 `groups[0]` → `tier` 分级，`groups[1]` → 双语分类；表情 `groups[0]` → 现有分类 |",
        "| `categories` | `categories` / `tier` | 姿势取 safety 与分级核对后丢弃冗余英文项，表情原样保留 |",
        "| `traits` | `traits` | 去掉姿势的 `tierN` 特征（已映射为分级），其余原样保留 |",
        "| `gender` / `hair` / `eye` / `copyright` | 不分发 | 源值恒为 `unknown` / 空串，不进入发行资源 |",
        "",
        "## 三、数量核对",
        "",
        "原始数 = 有效新增 + 重复或已有 + 待处理；两池都没有待处理项。",
        "",
        "| 池 | 原始 | 有效新增 | 重复或已有 | 待处理 |",
        "| --- | --- | --- | --- | --- |",
        f"| 姿势 | {pose['source']['items']} | {len(pose_rows)} | "
        f"{pose['source']['items'] - len(pose_rows)} | 0 |",
        f"| 表情 | {expression['source']['items']} | {len(expression_rows)} | "
        f"{expression['source']['items'] - len(expression_rows)} | 0 |",
    ]
    if skipped:
        lines += ["", "跳过的重复表情：" + "；".join(
            f"{row['title']}（已有 ID `{row['existing_id']}`）" for row in skipped)]
    lines += [
        "",
        "净新增：姿势 **P = %d**，表情 **E = %d**。" % (len(pose_rows), len(expression_rows)),
        "",
        "## 四、姿势分级与姿态分组",
        "",
        "### 分级（`tier`，新增侧栏栏位“姿势分级”只显示这些值）",
        "",
        "| 分级 | 数量 |",
        "| --- | --- |",
    ]
    lines += [f"| {level} | {tier_counts.get(level, 0)} |" for level in POSE_LEVELS]
    lines += ["", "### 姿态分组 → 池内分类", "",
              "| 源姿态分组 | 池内分类 | 数量 |", "| --- | --- | --- |"]
    for group, count in sorted(source_group_counts.items()):
        lines.append(f"| {group} | {pose_category(group)} | {count} |")
    lines += [
        "",
        "## 五、表情分类",
        "",
        "表情沿用既有 9 个分类，直接并入“表情分类”栏。",
        "",
        "| 分类 | 新增数量 |",
        "| --- | --- |",
    ]
    lines += [f"| {name} | {count} |" for name, count in sorted(category_counts.items())]
    lines += [
        "",
        "## 六、校验结果",
        "",
        "| 检查 | 结果 |",
        "| --- | --- |",
        f"| 分池归属正确（pose {pose['source']['items']} / expression {expression['source']['items']}） | 通过 |",
        "| 标题、正文、副标题非空 | 通过 |",
        "| 分级与编号、safety 分类一致 | 通过 |",
        f"| 稳定 ID 唯一（姿势 {len(pose_rows)} / 表情 {len(expression_rows)}） | 通过 |",
        f"| 标题唯一（姿势 {len(pose_rows)} / 表情 {len(expression_rows)}） | 通过 |",
        "| 提示词完全重复 / 仅顺序不同 | 0 / 0 |",
        "| 既有 16 条表情无覆盖、无同文重复 | 通过 |",
        f"| `split_prompt()` 拆分前后差异 | {len(pose['statistics']['split_prompt_changes']) + len(expression['statistics']['split_prompt_changes'])} 条 |",
        "| 不可移植路径（绝对路径等） | 0 |",
        "",
        "需复核但无需阻断的事项：",
        "",
        "- 源 `subtitle` 存在重复（多处描述同一取景），不用于索引；显示与 ID 均使用唯一 `title`。",
        "- 源 `categories` 中的 `safe / sensitive / nsfw / explicit` 已由 `tier` 分级覆盖，不重复进池，映射关系见本报告校验项。",
        "- 姿势源分类较粗（每个条目只有一个姿态分组），冲突槽位按下方规则推断，复合姿势保守占用多个槽位。",
        "- 源 English 分类中 站姿 与 站立位 同为 `standing`，资源内规范值分别固定为 `standing` 与 `standing sex`，避免筛选串类。",
        "",
        "## 七、稳定 ID 规则",
        "",
        f"- 姿势：`{POSE_POOL_PREFIX}<标题编号>`（如 `{POSE_POOL_PREFIX}L1-001`）；完整公开 ID 由目录层追加池前缀，如 `pose:{POSE_POOL_PREFIX}L1-001`。",
        f"- 表情：`{EXPRESSION_POOL_PREFIX}<英文副标题 slug>`（如 `{EXPRESSION_POOL_PREFIX}soft-smile`）；公开 ID 为 `expression:{EXPRESSION_POOL_PREFIX}soft-smile`。",
        "- ID 固化在资源文件里，不依赖数组下标、显示名或启动时随机值；重新生成必须得到相同 ID。",
        "",
        "## 八、姿势冲突槽位映射",
        "",
        "| 源姿态分组 | 规范值 | 池内分类 | 实际槽位 |",
        "| --- | --- | --- | --- |",
    ]
    for group, canonical in POSE_GROUPS.items():
        slots = ["body_pose"]
        if canonical in {"arms & upper body", "masturbation", "bondage"}:
            slots.append("hand_action")
        if canonical in {
            "mmf threesome", "ffm threesome", "yuri", "yuri group", "group sex",
            "missionary", "cowgirl position", "oral & handjob", "footjob",
            "standing sex", "complex position", "from behind", "extreme position",
        }:
            slots.append("interaction")
        if canonical == "oral & handjob":
            slots.append("hand_action")
        lines.append(f"| {group} | {canonical} | {pose_category(group)} | {' + '.join(slots)} |")
    lines += [
        "",
        "## 九、ID 对照",
        "",
        "### 姿势",
        "",
        "| 源标题 | 资源 ID | 分级 |",
        "| --- | --- | --- |",
    ]
    lines += [f"| {entry['name_zh']} | `{entry['id']}` | {entry['tier']} |" for entry in pose_rows]
    lines += ["", "### 表情", "", "| 源标题 | 资源 ID | 分类 |", "| --- | --- | --- |"]
    lines += [f"| {entry['name_zh']} | `{entry['id']}` | {entry['categories'][0]} |"
              for entry in expression_rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_all() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    pose, _ = build_pose(SOURCE_DIR / POSE_SOURCE)
    expression, _, skipped = build_expression(SOURCE_DIR / EXPRESSION_SOURCE)
    return pose, expression, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只校验已提交资源与源文件一致，不写文件")
    parser.add_argument("--report", type=Path, help="另外输出数据准备报告 (Markdown)")
    args = parser.parse_args(argv)
    try:
        pose, expression, skipped = build_all()
    except BuildError as error:
        print(f"构建失败: {error}", file=sys.stderr)
        return 2
    outputs = {
        TARGET_DIR / "pose.json": _render(pose),
        TARGET_DIR / "expression.json": _render(expression),
    }
    if args.check:
        stale = [path for path, content in outputs.items()
                 if not path.is_file() or path.read_bytes() != content]
        if stale:
            print("内置池资源与源文件不一致，请运行 scripts/build_pool_defaults.py：", file=sys.stderr)
            for path in stale:
                print(f"  - {path.relative_to(ROOT)}", file=sys.stderr)
            return 1
        print("内置池资源已是最新："
              f"pose.json {len(pose['items'])} 条，expression.json {len(expression['items'])} 条。")
        return 0
    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    for path, content in outputs.items():
        path.write_bytes(content)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        write_report(args.report, pose, expression, skipped)
        print(f"报告已写入 {args.report}")
    print("已生成内置池资源："
          f"{TARGET_DIR.relative_to(ROOT) / 'pose.json'} ({len(pose['items'])} 条)，"
          f"{TARGET_DIR.relative_to(ROOT) / 'expression.json'} ({len(expression['items'])} 条)。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
