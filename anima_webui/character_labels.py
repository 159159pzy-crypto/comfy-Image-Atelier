"""Read-only character labels and search data. Never replace a prompt or identity."""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import sqlite3
from collections import Counter
from contextlib import closing
from functools import cache, lru_cache
from pathlib import Path


def _read_labels(filename):
    try:
        return json.loads(Path(__file__).with_name(filename).read_text("utf-8"))
    except (OSError, ValueError):
        return {}


_names = _read_labels("zh_names.json")
CHARACTER_ZH = {key.casefold(): str(value) for key, value in _names.get("characters", {}).items()}
SERIES_ZH = {key.casefold(): str(value) for key, value in _names.get("series", {}).items()}
# Keep catalog corrections out of the original plugin record (part of its identity).
_corrections = _read_labels("character_names.json")
GENDERS = {
    "1girl": ("Female", "女性"), "1boy": ("Male", "男性"), "1other": ("Other", "其他"),
    "no humans": ("No humans", "无人"), "unknown": ("Unspecified", "未标注"),
}
LENGTHS = {
    "very short hair": "超短发", "short hair": "短发", "medium hair": "中长发",
    "long hair": "长发", "very long hair": "超长发", "absurdly long hair": "极长发",
}
_COLORS = {
    "black": "黑", "white": "白", "grey": "灰", "silver": "银", "brown": "棕", "blonde": "金",
    "red": "红", "pink": "粉", "blue": "蓝", "aqua": "水蓝", "green": "绿", "purple": "紫",
    "yellow": "黄", "orange": "橙", "gold": "金", "multicolored": "多色", "two-tone": "双色",
    "rainbow": "彩虹", "gradient": "渐变", "platinum blonde": "白金",
}
_COLORS.update({f"{shade} {color}": prefix + _COLORS[color]
                for shade, prefix in (("light", "浅"), ("dark", "深"))
                for color in ("brown", "blue", "green", "purple", "red", "pink", "grey")})
ATTRIBUTES = {
    "gender": {key: label for key, (_, label) in GENDERS.items()},
    "hair": {f"{color} hair": label + "发" for color, label in _COLORS.items()},
    "hair_length": LENGTHS,
    "eye": {f"{color} eyes": label + "瞳" for color, label in _COLORS.items()},
}
ATTRIBUTES["hair"].update({"streaked hair": "挑染发", "split-color hair": "分色发",
                           "colored inner hair": "内层染发", "striped hair": "条纹发"})
ATTRIBUTES["eye"]["heterochromia"] = "异色瞳"
_TAG_FIELD = {tag: field for field, values in ATTRIBUTES.items() for tag in values}


def character_attributes(tags):
    """An arbitrary phrase ending in 'eyes' or 'hair' need not describe a color."""
    found = {}
    for tag in tags:
        key = tag.casefold().strip().replace("_", " ")
        if field := _TAG_FIELD.get(key):
            found.setdefault(field, key)
    return {field: found.get(field, "unknown" if field == "gender" else "") for field in ATTRIBUTES}


@lru_cache(maxsize=16384)
def facet_value(field, value):
    key = " ".join((value or "").casefold().replace("_", " ").split())
    if field == "series":
        return key.replace(" ", "_")
    if field == "gender":
        return {"female": "1girl", "male": "1boy", "other": "1other"}.get(key, key or "unknown")
    if field in ("hair", "eye"):
        key = key.replace("gray", "grey")
        if key in _COLORS:
            key += " hair" if field == "hair" else " eyes"
    return key


@cache
def _bundled_names():
    """Load exact names and unique aliases once. Do not access the user's completion history."""
    assets = Path(__file__).with_name("prompt_editor_assets")
    try:
        manifest = json.loads((assets / "manifest.json").read_text("utf-8"))
        with gzip.open(assets / "tags.sqlite.gz", "rb") as source:
            data = source.read()
        if hashlib.sha256(data).hexdigest() != manifest["sqlite_sha256"]:
            raise ValueError("提示词字典校验失败")
        names, aliases = {3: {}, 4: {}}, {3: {}, 4: {}}
        with closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(data)
            del data
            for category, key, zh, raw in db.execute(
                    "SELECT category,name,zh,aliases FROM tags WHERE category IN (3,4) AND zh<>''"):
                words = (key, *json.loads(raw))
                names[category][key] = (zh.replace("_", " "), words)
                for alias in words[1:]:
                    if aliases[category].setdefault(alias, key) != key:
                        aliases[category][alias] = None
        for category in aliases:
            for alias, key in aliases[category].items():
                if key:
                    names[category].setdefault(alias, names[category][key])
        return names
    except (OSError, KeyError, ValueError, sqlite3.Error, AttributeError):
        logging.getLogger(__name__).warning("无法加载角色补充词典，继续使用本地译名和原名", exc_info=True)
        return {3: {}, 4: {}}


@lru_cache(maxsize=8192)
def series_label(key, *, bundled):
    native = key.replace("_", " ")
    if not key:
        return "", ()
    tag, aliases = _bundled_names()[3].get(key, ("", ())) if bundled else ("", ())
    old = SERIES_ZH.get(native, "")
    label = _corrections.get("series", {}).get(key) or old or tag
    return label, tuple(dict.fromkeys(word for word in (*aliases, old, tag) if word and word not in (key, label)))


_WORK_SUFFIXES = {
    "project_sekai": ("世界计划 多彩舞台！ feat. 初音未来", "世界计划 彩色舞台 feat. 初音未来"),
    "kantai_collection": ("舰队收藏",),
    "splatoon_(series)": ("喷射战士",),
    "indie_virtual_youtuber": ("虚拟主播", "VTuber"),
    "goddess_of_victory:_nikke": ("妮姬",),
    "magia_record:_mahou_shoujo_madoka_magica_gaiden": ("魔法纪录",),
    "fate/grand_order": ("Fate",),
}


@lru_cache(maxsize=8192)
def _work_names(key, label, aliases):
    names = (key, key.removesuffix("_(series)"), label, label.removesuffix("系列"),
             label.removesuffix("（系列）"), *aliases, *_WORK_SUFFIXES.get(key, ()))
    return {facet_value("series", s).replace("_", "") for s in names if s}


def translated_names(slug, title, series, legacy):
    """Use the old mapping for the same work before falling back to the bundled tag dictionary."""
    series_key = facet_value("series", series)
    work, aliases = series_label(series_key, bundled=True)
    work = _corrections.get("series", {}).get(series_key) or legacy.get("subtitle_zh") or work
    key = facet_value("series", slug)
    tag, _ = _bundled_names()[4].get(key, ("", ()))
    name = (_corrections.get("characters", {}).get(key) or legacy.get("title_zh")
            or CHARACTER_ZH.get(title.casefold().replace("_", " ")) or tag)
    # Drop only a repeated work at the end. Preserve forms such as （女） or （第二形态）.
    if name.endswith(("）", ")")):
        opening = "（" if name.endswith("）") else "("
        main, _, suffix = name[:-1].rpartition(opening)
        if main and facet_value("series", suffix).replace("_", "") in _work_names(series_key, work, aliases):
            name = main.strip()
    return name, work


def legacy_labels(item):
    title = str(item.get("title") or "")
    return translated_names(item.get("raw_id") or title, title, item.get("copyright"), item)


def _field(item, field):
    return facet_value(field, item.get("copyright" if field == "series" else field))


def _attribute_labels(field, key):
    return {"label": GENDERS[key][0] if field == "gender" and key in GENDERS else key,
            "label_zh": ATTRIBUTES[field].get(key, key)}


def public_attributes(item):
    return {field: _attribute_labels(field, key) for field in ATTRIBUTES if (key := _field(item, field))}


def search_text(item):
    work = _field(item, "series")
    words = [item.get(field) for field in ("title", "title_zh", "subtitle", "subtitle_zh", "copyright", "prompt")]
    words.extend(item.get("traits") or ())
    for field in ATTRIBUTES:
        words.extend(_attribute_labels(field, _field(item, field)).values())
    remote = item.get("origin") == "animadex"
    if item.get("origin") == "legacy":
        words.extend(legacy_labels(item))
    if remote:
        key = facet_value("series", item.get("raw_id"))
        zh, aliases = _bundled_names()[4].get(key, ("", ()))
        words.extend((key, zh, *aliases))
    label, aliases = series_label(work, bundled=remote)
    words.extend((label, *aliases))
    return " ".join(" ".join(dict.fromkeys(word for word in words if word)).casefold().replace("_", " ").split())


def character_facets(items):
    counts = {field: Counter() for field in ("gender", "series", "hair", "hair_length", "eye")}
    names = {}
    remote = False
    for item in items:
        remote |= item.get("origin") == "animadex"
        for field, count in counts.items():
            value = _field(item, field)
            if not value or (field != "series" and value not in ATTRIBUTES[field]):
                continue
            count[value] += 1
            if field == "series" and value not in names:
                label = legacy_labels(item)[1] if item.get("origin") == "legacy" else item.get("subtitle_zh")
                if label:
                    names[value] = label
    result = {}
    for field, count in counts.items():
        if field == "series":
            rows = []
            for key, n in count.most_common():
                label, aliases = series_label(key, bundled=remote)
                native = key.replace("_", " ")
                rows.append({"value": key, "label": native, "label_zh": names.get(key) or label or native,
                             "count": n, "aliases": aliases})
            result[field] = rows
        else:
            result[field] = [{"value": key, **_attribute_labels(field, key), "count": count[key]}
                             for key in ATTRIBUTES[field] if count[key]]
    return result
