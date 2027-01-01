"""Build the packaged built-in pose pool resources.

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
    POSE_SECTION,
    POSE_TIERS,
)
from anima_webui.catalog import split_prompt  # noqa: E402

SOURCE_DIR = ROOT / "sources" / "pool_defaults"
TARGET_DIR = ROOT / "anima_webui" / "pool_defaults"
POSE_SOURCE = "pose-expansion-all-634.json"

POSE_POOL_PREFIX = "atelier-pose-"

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


def _render(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build_all() -> dict[str, Any]:
    pose, _ = build_pose(SOURCE_DIR / POSE_SOURCE)
    return pose


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只校验已提交资源与源文件一致，不写文件")
    parser.add_argument("--report", type=Path, help="另外输出数据准备报告 (Markdown)")
    args = parser.parse_args(argv)
    try:
        pose = build_all()
    except BuildError as error:
        print(f"构建失败: {error}", file=sys.stderr)
        return 2
    outputs = {
        TARGET_DIR / "pose.json": _render(pose),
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
              f"pose.json {len(pose['items'])} 条。")
        return 0
    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    for path, content in outputs.items():
        path.write_bytes(content)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        summary = ["# 随包姿势资源", "", f"来源 {POSE_SOURCE}", "", f"共 {len(pose['items'])} 条。", ""]
        summary.extend(f"- {tier} · {count}" for tier, count in Counter(
            item["tier"] for item in pose["items"]).items())
        args.report.write_text("\n".join(summary) + "\n", encoding="utf-8")
        print(f"报告已写入 {args.report}")
    print("已生成内置池资源："
          f"{TARGET_DIR.relative_to(ROOT) / 'pose.json'} ({len(pose['items'])} 条)。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
