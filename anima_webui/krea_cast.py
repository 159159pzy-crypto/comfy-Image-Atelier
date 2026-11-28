"""Offline casting for Krea's natural-language random workbench."""
from __future__ import annotations

import copy
import math
import re
from collections import Counter
from functools import lru_cache
from typing import Any

from .catalog import split_prompt
from .character_clothing_tags import is_character_clothing_tag
from .draw import DrawSession
from .workflow import WorkflowError


ZONES = {
    "dress": r"dress|gown|kimono|yukata|overalls|jumpsuit|robe|cheongsam",
    "shoes": r"boots?|shoes?|heels?|sneakers?|sandals?|loafers?|footwear|slippers?",
    "legs": r"socks?|stockings?|tights|pantyhose|thighhighs?|leg warmers?|kneehighs?",
    "lower": r"skirt|pants|jeans|shorts|trousers|hakama|leggings|slacks|breeches",
    "acc": r"hat|helmet|mask|cap|beret|scarf|gloves?|bowtie|necktie|belt|satchel|bag|necklace|bracelet|earrings?|brooch|goggles|watch|ribbon|hairband|headband",
    "upper": r"shirt|blouse|sweater|cardigan|jacket|coat|raincoat|overcoat|waistcoat|greatcoat|windbreaker|vest|hoodie|cape|cloak|blazer|sleeves?|top|sweatshirt|parka|poncho|tunic|haori|armor|suit|uniform|sailor collar",
}
GARMENTS = {zone: re.compile(r"\b(?:" + names + r")s?\b", re.I) for zone, names in ZONES.items()}
SLOT = re.compile(r"\{\{([^{}]+)\}\}")
TOKENS = {"name", "aspect", "cast", "character", "outfit", "outfit:full", *("outfit:" + z for z in ZONES)}
INTERNAL = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|\b[0-9a-f]{24,}\b", re.I)
UNSUITABLE = re.compile(
    r"\b(?:nsfw|r18|nudity|topless|lingerie|underwear|panties|bra|thong|"
    r"fetish\w*|bondage|bdsm|erotic\w*|sexual\w*|sex|sexy|seductive|lewd|porn\w*|genital\w*|nipple\w*|"
    r"microbikini|micro bikini|transparent clothes|see.through|exhibitionis\w*|underboob|sideboob|pasties|"
    r"crotchless|assless|cameltoe|breasts out|bare breasts|gore|gory|dismember\w*)\b"
    r"|\b(?:nude|naked|bottomless)\s+(?:man|woman|men|women|girl|boy|figure|model|body|person|people|character)\b"
    r"|\b(?:fully|completely)\s+(?:nude|naked)\b|(?:^|[,;])\s*(?:nude|naked|bottomless)\s*(?=[,;]|$)"
    r"|色情|成人向|裸露|全裸|半裸|裸体|情趣|内衣|内裤|性暗示|性虐|走光|乳贴|乳头|私处|开裆|血腥|断肢", re.I,
)
FEATURE = re.compile(r"\b(?:hair|eyes?|horns?|ears?|wings?|tail|freckles|glasses|braid|braids|ponytail|twintails|bangs|ahoge|sideburns|antennae|fur|scales|hairclip|hairpin)\b", re.I)
TRAIT_COLOR = r"aqua|amber|black|blonde?|blue|brown|gold(?:en)?|gr[ae]y|green|orange|pink|purple|red|silver|teal|violet|white|yellow"
COLOR = re.compile(rf"^(?:{TRAIT_COLOR}|heterochromi[ac]) (hair|eyes)$", re.I)
COLOR_WORD = re.compile(rf"\b(?:{TRAIT_COLOR})\b", re.I)
TRAIT_MODIFIER = r"(?:short|long|medium(?:-length)?|shoulder-length|cropped|curly|wavy|straight|braided|tousled|thick|fine|soft|silky|messy|flowing|bright|light|dark|deep|pale|vivid|large|small|round|wide|narrow|almond-shaped|piercing)"
SINGLE_COLOR_TRAIT = re.compile(rf"^(?:{TRAIT_MODIFIER} )*(?P<color>{TRAIT_COLOR})(?: {TRAIT_MODIFIER})* (?P<kind>hair|eyes)$", re.I)
COLOR_PATTERN = re.compile(r"\b(?:multicolou?red|multi[- ]colou?r(?:ed)?|two[- ]tone[d]?|split[- ]dyed|"
                           r"ombre|gradient|streaks?|highlights?)\b|双色|多色|挑染|渐变", re.I)
COLOR_PLACEMENT = re.compile(r"\b(?:tips?|left|right|one|other)\b|左眼|右眼|发梢", re.I)
COLOR_ALIASES = {"grey": "gray", "blonde": "blond", "golden": "gold"}
NON_GARMENT = re.compile(r"^(?:\d+(?:girls?|boys?|others?)|solo|looking at viewer|standing|smile|full body|upper body|portrait|masterpiece|best quality)$", re.I)
NUMERALS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")
HORIZONTAL_ORDER = re.compile(r"\b(?:left[ -]+to[ -]+right|single row|horizontal row|side[ -]+by[ -]+side|shoulder[ -]+to[ -]+shoulder|in a row)\b|从左[到至]右|一字排开|并排", re.I)
LABELS = {"character": "人物", "clothing": "服装", "motif": "母题"}

# Classify authored clothing phrases conservatively. A mention in a scene or
# an action involving another person is not evidence that this person wears it.
CHINESE_GARMENTS = {
    "upper": "夹克|大衣|外套|风衣|上衣|衬衫|毛衣|卫衣|马甲|西装|制服|披风|针织衫|T恤|[红白黑蓝绿青紫]衣",
    "lower": "长裤|短裤|牛仔裤|半身裙|百褶裙|长裙|短裙|裙子|裤子",
    "dress": "连衣裙|礼服|旗袍|长袍", "legs": "长袜|短袜|袜子",
    "shoes": "靴子|长靴|短靴|运动鞋|皮鞋|凉鞋|鞋子", "acc": "围巾|手套|腰带|背包|帽子",
}
GARMENT_END = re.compile(r"\b(?:" + "|".join(ZONES.values()) + r")s?$", re.I)
CN_GARMENT_END = re.compile("(?:" + "|".join(CHINESE_GARMENTS.values()) + ")$")
PHRASE_BREAK = re.compile(r"[,，;；、]")
EN_OWNER = re.compile(r"^(?:(?P<who>[A-Z][\w'-]*(?: [A-Z][\w'-]*){0,2})\s+)?"
                      r"(?:(?:is )?wearing|wears|dressed in|clad in|in)\s+(?P<rest>.+)$")
EN_OWNER_DETAIL = re.compile(r"^(?P<who>(?:[A-Z][\w'-]*(?: [A-Z][\w'-]*){0,2}|"
                             r"(?:[Aa]n?|[Tt]he) (?:woman|man|person|artist|musician|botanist))"
                             r" with (?:[\w'-]+ ){0,4}(?:hair|eyes|freckles|glasses))"
                             r" (?:wearing|dressed in|clad in)\s+(?P<rest>.+)$")
CN_OWNER = re.compile(r"^(?P<who>[\u4e00-\u9fff]{0,4}?)(?:身穿|身着|穿着|穿上|穿|戴着)(?P<rest>.+)$")
CN_GARMENT_PHRASE = re.compile("^(?P<clothes>.*?(?:" + "|".join(CHINESE_GARMENTS.values()) +
                               "))(?P<action>的.+|(?:站|走|坐|微笑|望|挥手|拿着|看向|转身|倚|靠).*)?$")
IDENTITY_ACCESSORY = re.compile(r"\b(?:glasses|goggles|hairbands?|headbands?|hairpins?|earrings?|necklaces?|"
                                r"bracelets?|brooch(?:es)?|hair ribbons?|hair clips?)\b|眼镜|发夹|发箍|耳环", re.I)
ACTION = re.compile(r"\s+(?:stands?|walks?|waves?|holds?|carries|smiles?|looks?|sits?|leans?|turns?)\b"
                    r"|站在|走向|坐在|微笑|望向|挥手|拿着|看向|转身|倚在|靠着")
EN_ADJECTIVES = re.compile(r"(?:(?:a|an|the|her|his|their|my|dark|light|pale|deep|bright|navy|red|blue|green|yellow|"
                           r"white|black|grey|gray|purple|pink|orange|brown|tan|teal|amber|gold|silver|cream|beige|"
                           r"wool(?:len)?|cotton|leather|silk|denim|canvas|linen|knit(?:ted)?|velvet|formal|and|"
                           r"plain|striped|long|short|hooded|oversized|tailored|pleated|vintage|winter|rain|school|"
                           r"button-down|double-breasted|knee-length)\s+)*", re.I)
CN_ADJECTIVES = re.compile(r"(?:(?:一件|一条|一双|一套|一顶|一个|一袭|深|浅|淡|亮|藏青|蓝|红|黑|白|绿|黄|紫|粉|青|灰|"
                           r"橙|棕|金|银|米|色|的|和|长款|短款|宽松|修身|羊毛|棉质|亚麻|牛仔|针织|条纹|格纹|带帽))*")


def _clothes_phrase(value: str) -> bool:
    if IDENTITY_ACCESSORY.search(value):
        return False
    if is_character_clothing_tag(value):
        return True
    garment = GARMENT_END.search(value)
    if garment:
        return bool(EN_ADJECTIVES.fullmatch(value[:garment.start()]))
    garment = CN_GARMENT_END.search(value)
    return bool(garment and CN_ADJECTIVES.fullmatch(value[:garment.start()]))


def _owned_clothes(clause: str, owner: str = "") -> tuple[str, list[str]]:
    """Return the identity/action portion and wardrobe owned by this subject."""
    if _clothes_phrase(clause):
        return "", [clause]
    match = EN_OWNER.fullmatch(clause) or EN_OWNER_DETAIL.fullmatch(clause) or CN_OWNER.fullmatch(clause)
    if not match:
        return clause, []
    who = match["who"] or ""
    if (owner and who and who.casefold() != owner.casefold()) or re.search(r"看|望|向|对|着|随|见|跟|扶|抱|背", who):
        return clause, []
    rest = match["rest"]
    if match.re is not CN_OWNER:
        action = ACTION.search(rest)
        clothing = rest[:action.start()].removesuffix(" and") if action else rest
        garments = [clothing] if _clothes_phrase(clothing) else re.split(r"\s+and\s+", clothing)
        if all(_clothes_phrase(segment) for segment in garments):
            return " ".join(filter(None, (who, rest[action.start():].strip() if action else ""))), garments
    else:
        phrase = CN_GARMENT_PHRASE.fullmatch(rest)
        if phrase and _clothes_phrase(phrase["clothes"]):
            return who + (phrase["action"] or "").removeprefix("的"), [phrase["clothes"]]
    return clause, []


def _project_clothing(text: str) -> dict[str, list[str]]:
    zones: dict[str, list[str]] = {}
    for clause in PHRASE_BREAK.split(text):
        pieces = re.split(r"(\s+(?:and|with)\s+|搭配|配上|和)", clause.strip(), flags=re.I)
        phrase = pieces[0]
        visible = _clothing_zones(phrase)
        pending = []
        for connector, piece in zip(pieces[1::2], pieces[2::2]):
            piece_zones = _clothing_zones(piece)
            if not piece_zones:
                pending.append((connector, piece))
                continue
            if visible:
                # "coat with brass buttons and blue and white shoes": the
                # attached buttons belong on the coat, paired colors on the shoes.
                cut = len(pending)
                while cut and (EN_ADJECTIVES.fullmatch(pending[cut - 1][1].strip() + " ")
                               or CN_ADJECTIVES.fullmatch(pending[cut - 1][1].strip())):
                    cut -= 1
                phrase += "".join(joiner + word for joiner, word in pending[:cut])
                if len(visible) == 1:
                    zones.setdefault(visible[0], []).append(phrase.strip())
                if cut < len(pending):
                    phrase = pending[cut][1] + "".join(joiner + word for joiner, word in pending[cut + 1:]) + connector + piece
                else:
                    phrase = piece
            else:
                phrase += "".join(joiner + word for joiner, word in pending) + connector + piece
            visible = piece_zones
            pending.clear()
        phrase += "".join(joiner + word for joiner, word in pending)
        if len(visible) == 1:
            zones.setdefault(visible[0], []).append(phrase.strip())
    return zones


def _clothing_zones(phrase: str) -> list[str]:
    return [zone for zone, pattern in GARMENTS.items()
            if pattern.search(phrase) or re.search(CHINESE_GARMENTS[zone], phrase)]


def _fixed_name(text: str) -> str:
    first = re.split(r"[,，;；、.!?。！？]", text, maxsplit=1)[0].strip()
    # Unpunctuated Chinese names are accepted before a recognizable action.
    # An uncertain description is still written in full in the character slot.
    chinese = re.fullmatch(r"([\u3400-\u9fff]{2,4}?)(?:读书|阅读|正在|站在|走向|坐在|拿着|看向|身穿|穿着|微笑|挥手|转身|倚在|靠着).*", first)
    if chinese:
        first = chinese[1]
    if re.fullmatch(r"[\u3400-\u9fff]{2,4}", first) and not re.search(r"人|者|员|师|士|孩|的|一个|一名|一位|这位|她|他", first):
        return first
    words = []
    for word in first.split():
        if not word[0].isupper() or not all(c.isalpha() or c in "-'’" for c in word):
            break
        words.append(word)
    if not words or words[0].casefold() in {
        "a", "an", "the", "one", "two", "she", "he", "they", "in", "with", "portrait",
        "young", "old", "elderly", "tall", "short", "artist", "painter", "person", "woman", "man",
    }:
        return ""
    return " ".join(words)


def _fixed_person(line: str) -> dict:
    core, garments = [], []
    owner = ""
    separator = ""
    for index, raw in enumerate(re.split(r"([,，;；、])", line)):
        if index % 2:
            separator = raw
            continue
        clause = raw.strip().rstrip(".。")
        kept, removed = _owned_clothes(clause, owner)
        if index == 0 and not kept:
            # The first phrase can be an alias that happens to name a garment.
            kept, removed = clause, []
        if kept:
            owner = owner or kept
            core.append((separator if core else "") + (raw.replace(clause, kept, 1) if removed else raw))
        garments.extend(removed)
    text = "".join(core).strip() or line
    outfit_text = _join(garments)
    name = _fixed_name(text)
    return {"title": name or text, "name": name, "text": text, "source_text": line, "source": "fixed",
            "original_outfit": {"title": "角色原装", "text": outfit_text, "zones": _project_clothing(outfit_text),
                               "source_text": outfit_text, "original": True}}


def validate_template(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise WorkflowError("母题正文不能为空")
    text = text.strip()
    if len(text) > 20_000:
        raise WorkflowError("母题正文不能超过 20000 个字符")
    if UNSUITABLE.search(text.replace("_", " ")):
        raise WorkflowError("母题含有不适用于此创作台的内容")
    if INTERNAL.search(text):
        raise WorkflowError("母题正文不可包含内部素材 ID")
    remaining = SLOT.sub("", text)
    if "{{" in remaining or "}}" in remaining:
        raise WorkflowError("母题占位符的双花括号不完整")
    slots = Counter(SLOT.findall(text))
    for name, count in slots.items():
        if name not in TOKENS:
            raise WorkflowError("母题包含未知占位符：{{" + name + "}}")
        if count > 1 and name not in {"name", "aspect"}:
            raise WorkflowError("母题占位符只能使用一次：{{" + name + "}}")
    clothing = {key for key in slots if key.startswith("outfit")}
    if "cast" in slots and ("character" in slots or clothing):
        raise WorkflowError("{{cast}} 不能与人物或服装占位符混用")
    if len(clothing) > 1 and clothing.intersection({"outfit", "outfit:full"}):
        raise WorkflowError("整套服装不能与局部服装占位符混用")
    return text


@lru_cache(maxsize=24000)
def _suitable(text: str) -> bool:
    return UNSUITABLE.search(text.replace("_", " ")) is None


def eligible_item(section: str, item: dict) -> bool:
    if section not in {"character", "clothing", "motif"} or not item.get("id"):
        return False
    fields = [item.get(key) or "" for key in ("title", "subtitle", "prompt", "text")]
    fields.extend(item.get("categories") or [])
    fields.extend(item.get("traits") or [])
    fields.extend(item.get("tags") or [])
    combined = ", ".join(str(field) for field in fields)
    if section == "clothing" and re.search(r"\b(?:naked|bottomless)\b", combined.replace("_", " "), re.I):
        return False
    return _suitable(combined)


def _words(text: Any) -> str:
    value = " ".join(str(text or "").replace("_", " ").replace(r"\(", "(").replace(r"\)", ")").split()).strip(",. ")
    value = re.sub(r"^\(+(.+?):[\d.]+\)+$", r"\1", value).strip()
    return "" if INTERNAL.search(value) or re.match(r"^(?:custom|character|clothing|motif):\S", value, re.I) or not _suitable(value) else value


def _join(values: list[str]) -> str:
    if len(values) <= 1:
        return "".join(values)
    return ", ".join(values[:-1]) + (" and " if len(values) == 2 else ", and ") + values[-1]


def _parts(item: dict) -> list[str]:
    return list(dict.fromkeys(part for raw in split_prompt(item.get("tags") or item.get("prompt")) if (part := _words(raw))))


def _garments(parts: list[str]) -> dict[str, list[str]]:
    zones: dict[str, list[str]] = {}
    for part in parts:
        for zone, pattern in GARMENTS.items():
            if pattern.search(part):
                zones.setdefault(zone, []).append(part)
                break
    return zones


def _outfit(item: dict, *, original: bool = False) -> dict:
    parts = _parts(item)
    zones = _garments(parts)
    if original:
        parts = [part for part in parts if is_character_clothing_tag(part) or any(part in values for values in zones.values())]
    else:
        # The full wardrobe is authored content. Zone detection is only a projection for close-ups.
        parts = [part for part in parts if not NON_GARMENT.fullmatch(part) and not COLOR.fullmatch(part)]
    return {"id": item["id"], "title": "角色原装" if original else item["title"], "source_text": item.get("prompt", ""),
            "text": _join(parts), "zones": zones, "original": original}


def _character(item: dict) -> dict:
    triggers = [] if item.get("character_no_trigger") else split_prompt(item.get("trigger"))
    names = [*triggers, item.get("raw_id") if item.get("builtin") else "", item.get("title"), item.get("title_zh")]
    name = next((clean for value in names if (clean := _words(value))), "the featured subject")
    work = _words(item.get("copyright"))
    if work.casefold() in {"unknown", "original"}:
        work = ""
    if work and name.endswith(")") and " (" in name:
        name = name.rsplit(" (", 1)[0]
    name = name.title() if name.isascii() and name == name.lower() else name
    work = work.title() if work.isascii() and work == work.lower() else work
    features = [part for part in _parts(item)
                if FEATURE.search(part) and not is_character_clothing_tag(part) and part.casefold() != name.casefold()]
    preferred = {key: _words(item.get(field)) for key, field in (("hair", "hair"), ("eyes", "eye"))}
    canonical = {key: f"{value} {key}" for key, value in preferred.items() if value and value != "unknown"}
    kept = []
    for feature in features:
        match = COLOR.fullmatch(feature)
        if match:
            key = match[1].lower()
            canonical.setdefault(key, feature)
            continue
        kept.append(feature)
    features = list(dict.fromkeys([*canonical.values(), *kept]))
    identity = name + (" from " + work if work and work.casefold() != name.casefold() else "")
    text = identity + (", with " + _join(features[:10]) if features else "")
    return {"id": item["id"], "title": item.get("title_zh") or item["title"], "name": name, "text": text,
            "source_text": item.get("prompt", ""), "original_outfit": _outfit(item, original=True)}


def _merge_trait_color(features: list[str], kind: str, color: str) -> list[str]:
    if not color or color.casefold() == "unknown":
        return features
    trait = re.compile(r"\bhair\b|[头长短]发|发色" if kind == "hair" else r"\beyes?\b|眼|瞳", re.I)
    detailed = [part for part in features if trait.search(part)]
    # One structured color cannot describe highlights, differently colored eyes,
    # or an authored clause about multiple people. Keep their original wording.
    if kind == "eyes" and any(re.search(r"heterochrom|异色?瞳", part, re.I) for part in features):
        return features
    if any(COLOR_PATTERN.search(part) or len(COLOR_WORD.findall(part)) > 1
           or (COLOR_PLACEMENT.search(part) and COLOR_WORD.search(part)) for part in detailed):
        return features
    if not COLOR_WORD.fullmatch(color):
        label = f"{color} {kind}"
        return features if any(label.casefold() == part.casefold() for part in features) else [*features, label]
    canonical = COLOR_ALIASES.get(color.casefold(), color.casefold())
    kept = []
    has_description = False
    for part in features:
        match = SINGLE_COLOR_TRAIT.fullmatch(part)
        if not match or match["kind"].casefold() != kind:
            kept.append(part)
        elif not COLOR.fullmatch(part):
            existing = match["color"].casefold()
            if COLOR_ALIASES.get(existing, existing) != canonical:
                part = part[:match.start("color")] + color + part[match.end("color"):]
            kept.append(part)
            has_description = True
    if not has_description:
        kept.append(f"{color} {kind}")
    return kept


def _pool_person(item: dict) -> dict:
    person = _character(item)
    identity = person["text"].partition(", with ")[0]
    triggers = []
    features = []
    garments = []
    parts = item.get("character_parts") or []
    if parts and item.get("character_status") == "ready":
        # Explicitly confirmed triggers can themselves contain a garment name.
        # Only the feature portions of the card are eligible for garment removal.
        triggers = [_words(part["text"]) for part in parts if part["role"] == "trigger"]
        triggers = [t for t in triggers if t and t.casefold() != person["name"].casefold()]
        raw = [_words(part["text"]) for part in parts if part["role"] == "feature"]
    else:
        raw = _parts(item)
    for part in raw:
        if not part or part.casefold() == person["name"].casefold() or re.fullmatch(r"\d+(?:girls?|boys?|others?)|solo", part, re.I):
            continue
        keep, removed = _owned_clothes(part, person["name"])
        garments.extend(removed)
        if keep:
            features.append(keep)
    for key, field in (("hair", "hair"), ("eyes", "eye")):
        features = _merge_trait_color(features, key, _words(item.get(field)))
    person["text"] = ", ".join(dict.fromkeys([identity, *triggers, *features]))
    original = _join(list(dict.fromkeys(garments)))
    person["original_outfit"].update(text=original, zones=_project_clothing(original))
    person["source"] = "pool"
    return person


def _axis_records(section: str, settings: dict, catalog: Any, motifs: Any) -> list[dict]:
    pool = settings["krea_cast"][section + "_pool"]
    excluded = set(pool["excluded_ids"])
    if section == "motif":
        if getattr(motifs, "read_only_reason", None):
            raise WorkflowError("母题库不可用：" + motifs.read_only_reason)
        items = motifs.resolve_records() if motifs is not None else []
        if pool["mode"] == "include":
            selected = set(pool["ids"])
            items = [item for item in items if item["id"] in selected]
    else:
        items = catalog.selected_records(section, pool) if catalog is not None else []
    return sorted((item for item in items if item["id"] not in excluded and eligible_item(section, item)),
                  key=lambda item: item["id"])


def _no_candidate(section: str) -> WorkflowError:
    return WorkflowError(f"{LABELS[section]}池没有可用的适龄候选，请调整选择或排除项")


def _recipe(selection: Any) -> dict:
    entries = selection.get("krea_cast", []) if isinstance(selection, dict) else []
    if isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict):
        return entries[0]
    return {}


def previous_ids(selection: Any) -> dict[str, str]:
    recipe = _recipe(selection)
    actors = recipe.get("actors")
    first = actors[0] if isinstance(actors, list) and actors and isinstance(actors[0], dict) else {}
    axes = {"character": first.get("character"), "clothing": first.get("outfit"), "motif": recipe.get("motif")}
    return {"krea_cast." + axis: record["id"] for axis, record in axes.items()
            if isinstance(record, dict) and isinstance(record.get("id"), str) and not record.get("original")}


def _fixed_lines(cast: dict, section: str) -> list[str]:
    lines = [line.strip() for line in cast[section + "_fixed"].splitlines() if line.strip()]
    if not lines:
        raise WorkflowError(f"请填写固定{LABELS[section]}")
    for i, line in enumerate(lines, 1):
        if not _suitable(line) or INTERNAL.search(line):
            raise WorkflowError(f"固定{LABELS[section]}第 {i} 行包含内部 ID 或不适用的内容")
    return lines


def _usable_motifs(items: list[dict], cast: dict) -> list[dict]:
    if cast["character_mode"] == "off":
        items = [item for item in items if re.search(r"[^\W_]", SLOT.sub("", item.get("effective_text", item["text"])))]
        if not items:
            raise WorkflowError("人物关闭后，母题展开没有可生成的正文，请填写场景或更换母题")
    return items


def _prepare_cards(settings: dict, catalog: Any, motifs: Any) -> dict[str, list]:
    cast = settings["krea_cast"]
    people_mode = cast["character_mode"]
    sources = {}
    if people_mode == "off" and cast["motif_mode"] == "off":
        raise WorkflowError("请开启人物或母题，当前所有有效池均已关闭")
    count = cast["people_count"]
    for axis in LABELS:
        mode = cast[axis + "_mode"]
        if mode == "off" or (axis == "clothing" and people_mode == "off"):
            continue
        if mode == "pool":
            records = _axis_records(axis, settings, catalog, motifs)
            if axis == "character" and len(records) < count:
                raise WorkflowError(f"人物池需要 {count} 位，当前可用 {len(records)} 位")
            if not records:
                raise _no_candidate(axis)
        elif axis == "motif":
            validate_template(cast["motif_fixed"])
            records = [{"title": "固定母题", "text": cast["motif_fixed"]}]
        else:
            lines = _fixed_lines(cast, axis)
            if axis == "character":
                count = len(lines)
                records = [_fixed_person(line) for line in lines]
            else:
                if len(lines) not in (1, count):
                    raise WorkflowError(f"固定服装需要 1 行或 {count} 行，当前有 {len(lines)} 行")
                records = [{"title": line, "text": line, "source_text": line, "zones": _project_clothing(line),
                            "original": False, "source": "fixed"} for line in lines]
        sources[axis] = _usable_motifs(records, cast) if axis == "motif" else records
    return sources


def prepare_sources(settings: dict, catalog: Any, motifs: Any, regeneration: dict | None = None) -> dict[str, list] | None:
    mode = (regeneration or {}).get("mode")
    cast = settings.get("krea_cast") or {}
    if not cast.get("enabled") or mode in {"replay", "prompt_variant"}:
        return None
    if mode == "content_redraw":
        raise WorkflowError("Krea 随机台不支持单项重抽")
    if cast.get("version") == 2:
        return _prepare_cards(settings, catalog, motifs)
    sections = ["character", "motif"]
    if cast["outfit_mode"] == "pool":
        sections.append("clothing")
    sources = {key: _axis_records(key, settings, catalog, motifs) for key in sections}
    for key, records in sources.items():
        if not records:
            raise _no_candidate(key)
    if len(sources["character"]) < cast["people_count"]:
        raise WorkflowError(f"人物池只有 {len(sources['character'])} 位可用人物，无法抽取 {cast['people_count']} 位不同人物")
    return sources


def validate_sources(settings: dict, catalog: Any, motifs: Any, regeneration: dict | None = None) -> None:
    prepare_sources(settings, catalog, motifs, regeneration)


def apply_motif_rules(sources: dict[str, list] | None, settings: dict, rules: Any) -> None:
    """Freeze the effective template separately from the user's original authored prose."""
    if rules is None or not sources or "motif" not in sources:
        return
    protected = settings.get("lora_managed_triggers", [])
    normalized = []
    for item in sources["motif"]:
        effective, _ = rules.normalize_text(item["text"], "positive", model_profile=settings.get("model_profile", "krea2"),
                                            protected_lora_words=protected)
        validate_template(effective)
        normalized.append({**item, "effective_text": effective})
    cast = settings["krea_cast"]
    sources["motif"] = _usable_motifs(normalized, cast) if cast.get("version") == 2 else normalized


def _draw(section: str, records: list[dict], count: int, session: DrawSession) -> tuple[list[dict], dict]:
    scope = "krea_cast." + section
    weights = {item["id"]: item["weight"] for item in records if item.get("weight", 1) != 1}
    result = []
    while len(result) < count:
        # When clothes are shared, exhaust the available wardrobe before repeating an outfit.
        result.extend(session.take(records, min(len(records), count - len(result)),
                                   key=lambda item: item["id"], weights=weights, scope=scope))
    return result, {**(session.last_draw(scope) or {"mode": "bag"}), "session_seed": session.session_seed}


def _motif(item: dict) -> dict:
    return {"id": item["id"], "title": item["title"], "text": validate_template(item["text"]),
            "effective_text": item.get("effective_text", item["text"]), "weight": item.get("weight", 1)}


def _aspect(settings: dict) -> str:
    width, height = settings["width"], settings["height"]
    ratio = math.gcd(width, height)
    orientation = "horizontal" if width > height else "vertical" if height > width else "square"
    return f"{orientation} {width // ratio}:{height // ratio}"


def _cast_in_horizontal_order(text: str, names: list[str]) -> bool:
    # Match directions about the cast, not instructions quoted on signs, a camera
    # movement, or a row of objects. Unknown scene prose keeps neutral anchors.
    narrative = re.sub(r'''"[^"]*"|“[^”]*”|「[^」]*」|『[^』]*』|(?<!\w)'[^'\n]+'(?!\w)''', "", text)
    horizontal = False
    negative = re.compile(r"\b(?:not|never|avoid|without|no|instead of|rather than)\b|n['’]t\b|不|别|勿|避免|而非|不要", re.I)
    subject = re.compile(r"(?:\b(?:people|persons?|subjects?|figures?|pair|friends|they|them|both)|"
                         r"人物|角色|两人|三人|两位|他们|她们|众人|大家)$", re.I)
    stance = re.compile(r"(?:\s+(?:stand|sit|pose|walk|are|were|lined|up|arranged|positioned|"
                        r"together|standing|seated|placed|in|a|single|straight|from))+\Z|(?:站成|站立|站着|站|坐|呈|按)$", re.I)
    named = {name.casefold() for name in names if name}
    for clause in re.split(r"[.,!?;:\n。！？，；：]|\bbut\b|而是|但是", narrative, flags=re.I):
        direction = HORIZONTAL_ORDER.search(clause)
        if not direction:
            continue
        prefix = clause[:direction.start()].strip()
        if negative.search(prefix):
            return False
        who = stance.sub("", prefix).casefold()
        if not prefix or subject.search(who) or any(who == name or who.endswith(" " + name) for name in named) or re.fullmatch(
            r"(?:from|standing|stand|posed|arranged|lined up|positioned|按|请|请按|呈|站成|让两人)", prefix, re.I
        ):
            horizontal = True
    return horizontal


def _assemble(recipe: dict, settings: dict) -> dict:
    actors = recipe["actors"]
    text = recipe["motif"].get("effective_text", recipe["motif"]["text"])
    slots = set(SLOT.findall(text))
    fragments = {}
    warnings = []
    count = len(actors)
    number = NUMERALS[count] if count < len(NUMERALS) else str(count)
    header = f"Exactly {number} {'person appears' if count == 1 else 'people appear'} in this frame."
    horizontal = count > 1 and _cast_in_horizontal_order(text, [actor["character"]["name"] for actor in actors])
    if count > 3 and horizontal:
        header += " Their positions are described from left to right."
    if count == 1:
        anchors = ["The subject"]
    elif count == 2 and horizontal:
        anchors = ["The person on the left", "The person on the right"]
    elif count == 3 and horizontal:
        anchors = ["The person on the left", "The person in the middle", "The person on the right"]
    elif count == 2:
        anchors = ["One person", "The other person"]
    else:
        anchors = [f"The {ORDINALS[i]} person" if i < len(ORDINALS) else f"Person {i + 1}" for i in range(count)]
    clothing_slots = {name for name in slots if name.startswith("outfit")}
    cards = recipe.get("version") == 2
    keep_original = cards and (recipe["clothing_mode"] == "off" or not recipe["strip_character_clothing"])
    characters = []
    embedded_original = []
    for index, actor in enumerate(actors):
        person = actor["character"]
        use_raw = keep_original and not clothing_slots and (person.get("source") == "fixed" or "effective_text" in person)
        identity = person.get("effective_text", person["source_text"]) if use_raw else person["text"]
        if cards:
            actor["written"] = {"character": identity, "clothing": {}}
        separator = " — " if person.get("source") == "fixed" else " is "
        characters.append(anchors[index] + separator + identity)
        embedded_original.append(use_raw)

    def garment_text(entry: dict, zone: str) -> str:
        if zone == "full":
            return entry["text"]
        zones = entry["zones"]
        parts = list(zones.get(zone, []))
        if zone in {"upper", "lower"}:
            parts.extend(zones.get("dress", []))
        return _join(parts)

    def outfit(index: int, zone: str = "full") -> str:
        actor = actors[index]
        entry = actor["outfit"]
        phrase = garment_text(entry, zone)
        if not phrase and (not cards or zone != "full"):
            warning = f"第 {index + 1} 位人物没有可写的服装部位（{zone}），已略过"
            if warning not in warnings:
                warnings.append(warning)
        if embedded_original[index] and entry.get("original"):
            phrase = ""
        elif keep_original and not embedded_original[index] and not entry.get("original"):
            original = garment_text(actor["character"]["original_outfit"], zone)
            phrase = _join(list(dict.fromkeys(filter(None, (original, phrase)))))
        if cards:
            actor["written"]["clothing"][zone] = phrase
        return phrase

    def dressed_character(index: int, clothing: str) -> str:
        description = characters[index]
        if cards and description.endswith((".", "!", "?", "。", "！", "？")):
            return description + (f" {anchors[index]} wears {clothing}." if clothing else "")
        return description + (", wearing " + clothing if clothing else "") + "."

    def render(token: str) -> str:
        if token == "cast" or (token == "character" and not clothing_slots):
            return "\n".join(dressed_character(i, outfit(i)) for i in range(count))
        if token == "character":
            return "\n".join(dressed_character(index, "") for index in range(count))
        if token == "name":
            return _join([actor["character"]["name"] or anchors[i].lower() for i, actor in enumerate(actors)])
        if token == "aspect":
            return _aspect(settings)
        zone = token.partition(":")[2] or "full"
        clothes = [outfit(i, zone) for i in range(count)]
        if "character" not in slots and not clothing_slots.intersection(fragments):
            return "\n".join(dressed_character(i, clothes[i]) for i in range(count))
        return "\n".join(f"{anchors[i]} wears {phrase}." for i, phrase in enumerate(clothes) if phrase)

    def fill(match: re.Match) -> str:
        key = match[1]
        if key not in fragments:
            fragments[key] = render(key)
        return fragments[key]

    output = SLOT.sub(fill, text)
    recipe["motif_mode"] = "slots"
    if not actors:
        recipe["motif_mode"] = "standalone"
    elif not slots.difference({"name", "aspect"}):
        recipe["motif_mode"] = "prepend"
        fragments["cast"] = render("cast")
        output = fragments["cast"] + "\n\n" + output
        if text:
            warnings.append("母题没有人物或服装槽位，已将人物搭配写在正文前面")
    extra = recipe["extra_prompt"]
    if extra:
        output += "\n" + extra
    if actors:
        fragments["headcount"] = header
        output = header + "\n\n" + output.strip()
    else:
        output = output.strip()
    recipe.update(fragments=fragments, warnings=warnings, final_prompt=output)
    return {"composer_prompt": output, "full_prompt": output, "selected": {"krea_cast": [recipe]}}


def _card_recipe(cast: dict, sources: dict[str, list], session: DrawSession, settings: dict) -> dict:
    draws = {}

    def pick(section: str, count: int) -> list[dict]:
        records = sources.get(section, [])
        if records and cast[section + "_mode"] == "pool":
            records, draws[section] = _draw(section, records, count, session)
        return records

    people = pick("character", cast["people_count"])
    if cast["character_mode"] == "pool":
        people = [_pool_person(item) for item in people]
    outfits = pick("clothing", len(people))
    if cast["clothing_mode"] == "pool":
        outfits = [_outfit(item) for item in outfits]
        for item in outfits:
            item["zones"] = _project_clothing(item["text"])
    actors = []
    for i, person in enumerate(people):
        outfit = outfits[i % len(outfits)] if outfits else person["original_outfit"]
        actors.append({"character": copy.deepcopy(person), "outfit": copy.deepcopy(outfit)})
    motifs = pick("motif", 1)
    motif = {"title": "关闭", "text": ""}
    if motifs:
        item = motifs[0]
        motif = {key: item[key] for key in ("id", "title", "text", "effective_text") if key in item}
        motif["weight"] = item.get("weight", 1)
    return {"version": 2, "people_count": len(people), "actors": actors, "motif": motif, "draw": draws,
            "character_mode": cast["character_mode"], "clothing_mode": cast["clothing_mode"],
            "motif_source_mode": cast["motif_mode"], "strip_character_clothing": cast["strip_character_clothing"],
            "extra_prompt": str(settings.get("extra_prompt") or "").strip()}


def _apply_actor_rules(actors: list[dict], settings: dict, rules: Any) -> None:
    for actor in actors:
        for axis in ("character", "outfit"):
            entry = actor[axis]
            raw = entry["source_text"]
            if entry.get("original") or not raw:
                continue
            effective, used = rules.normalize_text(raw, "positive", model_profile=settings["model_profile"],
                                                   protected_lora_words=settings.get("lora_managed_triggers", []))
            if effective == raw or not used.difference({"natural-whitespace"}):
                continue
            if not _suitable(effective) or INTERNAL.search(effective):
                raise WorkflowError("替换后的卡片内容包含内部 ID 或不适用的内容")
            entry["effective_text"] = effective
            if axis == "character":
                person = _fixed_person(effective)
                entry.update({key: person[key] for key in ("name", "text", "original_outfit")})
                if actor["outfit"].get("original"):
                    actor["outfit"] = copy.deepcopy(person["original_outfit"])
            else:
                entry.update(text=effective, zones=_project_clothing(effective))


def resolve(settings: dict, seed: int, sources: dict[str, list], session: DrawSession | None = None,
            regeneration: dict | None = None, *, rules: Any = None) -> dict:
    session = session or DrawSession(session_seed=seed)
    cast = settings["krea_cast"]
    if (regeneration or {}).get("mode") == "content_redraw":
        raise WorkflowError("Krea 随机台不支持单项重抽")
    if cast.get("version") == 2:
        recipe = _card_recipe(cast, sources, session, settings)
    else:
        count = cast["people_count"]
        people, character_draw = _draw("character", sources["character"], count, session)
        motifs, motif_draw = _draw("motif", sources["motif"], 1, session)
        draw = {"character": character_draw, "motif": motif_draw}
        outfits = []
        if cast["outfit_mode"] == "pool":
            items, draw["clothing"] = _draw("clothing", sources["clothing"], count, session)
            outfits = [_outfit(item) for item in items]
        actors = []
        for i, item in enumerate(people):
            person = _character(item)
            actors.append({"character": person, "outfit": outfits[i] if outfits else copy.deepcopy(person["original_outfit"])})
        recipe = {"version": 1, "people_count": count, "outfit_mode": cast["outfit_mode"],
                  "actors": actors, "motif": _motif(motifs[0]), "draw": draw,
                  "extra_prompt": str(settings.get("extra_prompt") or "").strip()}
    if rules:
        _apply_actor_rules(recipe["actors"], settings, rules)
    recipe["prompt_seed"] = seed
    return _assemble(recipe, settings)
