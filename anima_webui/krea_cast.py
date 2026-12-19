"""Offline casting for Krea's natural-language random workbench."""
from __future__ import annotations

import copy
import math
import re
from collections import Counter
from functools import lru_cache
from typing import Any

from .catalog import clothing_triggers, split_prompt
from .character_clothing_tags import is_character_clothing_tag
from .draw import DrawSession
from . import krea_combinations as combos
from . import krea_triggers
from . import krea_wardrobe as wardrobe
from .workflow import WorkflowError, wardrobe_mode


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
ZONE_LABELS = {"upper": "上装", "lower": "下装", "dress": "连身装", "legs": "腿部", "shoes": "鞋", "acc": "配饰"}

# Classify authored clothing phrases conservatively. A mention in a scene or
# an action involving another person is not evidence that this person wears it.
CHINESE_GARMENTS = {
    "upper": "夹克|大衣|外套|风衣|上衣|衬衫|毛衣|卫衣|马甲|西装|制服|披风|针织衫|T恤|[红白黑蓝绿青紫]衣",
    "lower": "长裤|短裤|牛仔裤|半身裙|百褶裙|长裙|短裙|裙子|裤子",
    "dress": "连衣裙|礼服|旗袍|长袍", "legs": "长袜|短袜|袜子",
    "shoes": "长靴|短靴|靴子?|运动鞋|皮鞋|凉鞋|鞋子?", "acc": "围巾|手套|腰带|背包|帽子",
}
GARMENT_END = re.compile(r"\b(?:" + "|".join(ZONES.values()) + r")s?$", re.I)
CN_GARMENT_END = re.compile("(?:" + "|".join(CHINESE_GARMENTS.values()) + ")$")
OUTFIT_BREAK = re.compile(r"[,，;；、。！？\n]|(?<!\d)\.(?=\s|$)")
OTHER_GARMENT = re.compile(r"\b(?:sees?|watches|holds?|carries|beside|next to|on (?:a|the) (?:rack|shelf))\b"
                           r"|看见|看到|拿着|扶着|望向|衣架上|橱窗里", re.I)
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
                                r"bracelets?|brooch(?:es)?|hair bows?|hair ribbons?|hair clips?|hair ornaments?)\b"
                                r"|眼镜|发夹|发簪|发箍|发带|耳环|项链|胸针|手镯|头饰", re.I)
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


def _worn_phrase(value: str) -> bool:
    # A compound construction can belong to this person even though it
    # cannot be split safely for a crop ("coat stitched to black boots").
    if _clothes_phrase(value):
        return True
    if OTHER_GARMENT.search(value) or IDENTITY_ACCESSORY.search(value):
        return False
    basic = re.sub(r"\s+with\s+(?:[\w-]+\s+){0,3}(?:buttons|pockets|zippers?|trim)(?=\s+and\s+|$)",
                   "", value.removesuffix("连成一体"), flags=re.I)
    if basic != value and _clothes_phrase(basic):
        return True
    parts = re.split(r"\s+(?:stitched to|joined to|attached to|combined with|over|under|with|and)\s+"
                     r"|连着|连成一体的|配上|搭配|和", basic, flags=re.I)
    return len(parts) > 1 and all(_clothes_phrase(part) for part in parts)


def _owned_clothes(clause: str, owner: str = "") -> tuple[str, list[str]]:
    """Return the identity/action portion and wardrobe owned by this subject."""
    if _worn_phrase(clause):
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
        garments = [clothing] if _worn_phrase(clothing) else re.split(r"\s+and\s+", clothing)
        if all(_worn_phrase(segment) for segment in garments):
            return " ".join(filter(None, (who, rest[action.start():].strip() if action else ""))), garments
    else:
        phrase = CN_GARMENT_PHRASE.fullmatch(rest)
        if phrase and _worn_phrase(phrase["clothes"]):
            return who + (phrase["action"] or "").removeprefix("的"), [phrase["clothes"]]
    return clause, []


def _garment_pieces(text: str):
    for clause in OUTFIT_BREAK.split(text):
        clause = clause.strip().removeprefix("and ")
        if not clause:
            continue
        if OTHER_GARMENT.search(clause):
            yield clause, []
            continue
        if clause.endswith("连成一体"):
            yield clause, _clothing_zones(clause)
            continue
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
                yield phrase.strip(), visible
                if cut < len(pending):
                    phrase = pending[cut][1] + "".join(joiner + word for joiner, word in pending[cut + 1:]) + connector + piece
                else:
                    phrase = piece
            else:
                phrase += "".join(joiner + word for joiner, word in pending) + connector + piece
            visible = piece_zones
            pending.clear()
        phrase += "".join(joiner + word for joiner, word in pending)
        yield phrase.strip(), visible


def _projection(text: str, *, triggers=()) -> dict:
    zones = {}
    inseparable = set()
    for phrase, parts in _garment_pieces(text):
        if phrase in triggers:
            continue
        if len(parts) == 1:
            zones.setdefault(parts[0], []).append(phrase)
        else:
            inseparable.update(parts)
    return {"zones": zones, "inseparable_zones": sorted(inseparable)}


def _original_outfit(garments: list[str]) -> dict:
    # Conjunctions inserted for natural reading are not garment boundaries.
    # Keep each source clause for all later replacement and crop decisions.
    return {"text": _join(garments), "clauses": garments, **_projection("; ".join(garments))}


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


def _subject_anchor(text: str, name: str) -> tuple[int, int] | None:
    """Only a leading subject, optionally after a short scene-setting phrase."""
    if not name:
        return None
    intro = re.match(r"^(?:(?:at|in|on|under|near|beside|across)\s+[^,.!?\n]{1,100},\s*|在[^，。！？\n]{1,50}，\s*)", text, re.I)
    start = intro.end() if intro else 0
    if text[start:start + len(name)].casefold() != name.casefold():
        return None
    end = start + len(name)
    tail = text[end:]
    if not tail or tail[0] in ",，.。!?！？;；:：、—":
        return start, end
    if re.match(r"\s+[a-z]", tail) or re.match(r"(?:正在|身穿|站|坐|读|走|是|有|留|穿|戴|微笑|望|看|挥|转|拿|倚|靠|注视)", tail):
        return start, end
    return None


def _description_fields(parts: list[str], name: str = "") -> tuple[list[str], list[str]]:
    appearance, accessories = [], []
    for part in parts:
        part = part.strip()
        if not part or (name and part.casefold() == name.casefold()):
            continue
        anchor = _subject_anchor(part, name)
        if anchor and anchor[0] == 0:
            part = part[anchor[1]:].lstrip(" ,，—")
        # An accessory embedded in a character clause may be independently
        # classified when its connector makes the boundary explicit.
        phrases = re.split(r"\s+(?:with|and)\s+|(?:佩戴着?|戴着|以及)", part, flags=re.I)
        if (not any(IDENTITY_ACCESSORY.search(phrase) for phrase in phrases)
                or not all(IDENTITY_ACCESSORY.search(phrase) or FEATURE.search(phrase) for phrase in phrases)):
            phrases = [part]
        for phrase in phrases:
            phrase = phrase.strip()
            if phrase:
                (accessories if IDENTITY_ACCESSORY.search(phrase) else appearance).append(phrase)
    return list(dict.fromkeys(appearance)), list(dict.fromkeys(accessories))


def _fixed_person(line: str) -> dict:
    core, garments = [], []
    uncertain_zones = []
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
            if not IDENTITY_ACCESSORY.search(kept):
                uncertain_zones.extend(_clothing_zones(kept))
            owner = owner or kept
            core.append((separator if core else "") + (raw.replace(clause, kept, 1) if removed else raw))
        garments.extend(removed)
    text = "".join(core).strip() or line
    outfit = _original_outfit(garments)
    name = _fixed_name(text)
    appearance, signatures = _description_fields(OUTFIT_BREAK.split(text), name)
    return {"title": name or text, "name": name, "text": text, "source_text": line, "source": "fixed",
            "confirmed_triggers": [], "effective_triggers": [], "appearance": appearance, "signature_accessories": signatures,
            "uncertain_wardrobe_zones": list(dict.fromkeys(uncertain_zones)),
            "original_outfit": {"title": "角色原装", **outfit, "source_text": outfit["text"], "original": True}}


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
    fields = [item.get(key) or "" for key in ("title", "subtitle", "prompt", "text", "natural_text")]
    fields.extend(item.get("categories") or [])
    fields.extend(item.get("traits") or [])
    fields.extend(item.get("tags") or [])
    if section == "clothing":
        fields.extend(clothing_triggers(item.get("trigger", [])))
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


def _parts(item: dict, *, triggers=()) -> list[str]:
    return list(dict.fromkeys(part for raw in split_prompt(item.get("tags") or item.get("prompt"))
                              if raw not in triggers and (part := _words(raw))))


def _garments(parts: list[str]) -> dict[str, list[str]]:
    zones: dict[str, list[str]] = {}
    for part in parts:
        for zone, pattern in GARMENTS.items():
            if pattern.search(part):
                zones.setdefault(zone, []).append(part)
                break
    return zones


def _effective_field(value: str, settings: dict | None, rules: Any) -> str:
    if not rules or not value:
        return value
    effective, used = rules.normalize_text(value, "positive", model_profile=settings["model_profile"])
    if not used.difference({"natural-whitespace"}):
        return value
    if not _suitable(effective) or INTERNAL.search(effective) or "{{" in effective or "}}" in effective:
        raise WorkflowError("替换后的卡片内容包含内部 ID、占位符或不适用的内容")
    return effective


def _entry_words(words, settings, rules):
    result = []
    for word in words:
        value = rules.literal_replacement(word, "positive", settings["model_profile"])[0] if rules else word
        if not _suitable(value) or INTERNAL.search(value) or "{{" in value or "}}" in value:
            raise WorkflowError("词条触发词包含内部 ID、占位符或不适用的内容")
        result.append(value)
    return result


def _outfit(item: dict, *, original: bool = False, settings: dict | None = None, rules: Any = None) -> dict:
    confirmed = [] if original else clothing_triggers(item.get("trigger", []))
    mapped = _entry_words(confirmed, settings, rules)
    parts = _parts(item, triggers=confirmed)
    zones = _garments(parts)
    if original:
        parts = [part for part in parts if is_character_clothing_tag(part) or any(part in values for values in zones.values())]
    else:
        # The full wardrobe is authored content. Zone detection is only a projection for close-ups.
        parts = [part for part in parts if not NON_GARMENT.fullmatch(part) and not COLOR.fullmatch(part)]
    source = item.get("prompt", "")
    text = _join(parts)
    triggers = {}
    if not original:
        triggers.update(confirmed_triggers=confirmed, effective_triggers=mapped)
        natural = item.get("natural_text", "")
        effective = _effective_field(natural or source, settings, rules)
        if natural or effective != source:
            text = effective
            if natural and natural == effective:
                text = krea_triggers.substitute_declared(text, confirmed, mapped)
        elif rules:
            text = _join([_effective_field(part, settings, rules) for part in parts])
        if not text and mapped and source:
            text = _join(mapped)
    return {"id": item["id"], "title": "角色原装" if original else item["title"], "source_text": source,
            **({"natural_text": natural} if not original and natural else {}),
            "text": text, "original": original, **triggers,
            **(_projection(text, triggers=mapped) if not original and (settings or natural) else {"zones": zones})}


def _confirmed_triggers(item: dict) -> list[str]:
    if item.get("character_no_trigger"):
        return []
    if item.get("character_status") == "ready" and item.get("character_parts"):
        return [part["text"] for part in item["character_parts"] if part["role"] == "trigger"]
    return split_prompt(item.get("trigger")) if item.get("builtin") else []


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
    appearance, signatures = _description_fields(features)
    confirmed = _confirmed_triggers(item)
    return {"id": item["id"], "title": item.get("title_zh") or item["title"], "name": name, "text": text,
            "confirmed_triggers": confirmed, "effective_triggers": list(confirmed), "appearance": appearance,
            "signature_accessories": signatures,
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


def _pool_person(item: dict, settings: dict | None = None, rules: Any = None) -> dict:
    person = _character(item)
    identity = person["text"].partition(", with ")[0]
    name = person["name"]
    confirmed = person["confirmed_triggers"]
    effective_triggers = _entry_words(confirmed, settings, rules)
    named = confirmed and _words(confirmed[0]).casefold() == name.casefold()
    new_name = effective_triggers[0] if named else _effective_field(name, settings, rules)
    work = identity[len(name):].removeprefix(" from ")
    work = _effective_field(work, settings, rules)
    identity = new_name + (" from " + work if work else "")
    person["name"] = new_name
    triggers = effective_triggers[1:] if named else effective_triggers
    features = []
    garments = []
    parts = item.get("character_parts") or []
    if parts and item.get("character_status") == "ready":
        # Explicitly confirmed triggers can themselves contain a garment name.
        # Only the feature portions of the card are eligible for garment removal.
        raw = [_words(part["text"]) for part in parts if part["role"] == "feature"]
    else:
        raw = _parts(item)
    trigger_keys = {_words(trigger).casefold() for trigger in confirmed}
    uncertain_zones = []
    for part in raw:
        if (not part or part.casefold() == name.casefold() or part.casefold() in trigger_keys
                or re.fullmatch(r"\d+(?:girls?|boys?|others?)|solo", part, re.I)):
            continue
        keep, removed = _owned_clothes(part, name)
        garments.extend(_effective_field(piece, settings, rules) for piece in removed)
        if keep:
            features.append(keep)
            if not IDENTITY_ACCESSORY.search(keep):
                uncertain_zones.extend(_clothing_zones(keep))
    for key, field in (("hair", "hair"), ("eyes", "eye")):
        features = _merge_trait_color(features, key, _words(item.get(field)))
    features = [_effective_field(part, settings, rules) for part in features]
    appearance, signatures = _description_fields(features)
    natural = item.get("natural_text", "")
    if natural:
        body = _fixed_person(_effective_field(natural, settings, rules))
        description = body["text"]
        # Other people, quotations and objects may legitimately mention the old
        # name. Only synchronize the adapter's identifiable subject with the card.
        old_anchor = _subject_anchor(description, name)
        if named and not old_anchor:
            old_anchor = _subject_anchor(description, confirmed[0])
        if new_name != name and old_anchor:
            start, end = old_anchor
            description = description[:start] + new_name + description[end:]
        mentioned = _subject_anchor(description, new_name)
        appearance, adapted_signatures = _description_fields(OUTFIT_BREAK.split(description), new_name)
        signatures = list(dict.fromkeys([*signatures, *adapted_signatures]))
        if not mentioned:
            description = identity + ". " + description
        elif work and work.casefold() not in description.casefold():
            end = mentioned[1]
            description = description[:end] + " from " + work + description[end:]
        additional = [part for part in dict.fromkeys([*triggers, *signatures])
                      if part.casefold() not in description.casefold()]
        if additional:
            end = " " if description.endswith((".", "!", "?", "。", "！", "？")) else ". "
            description += end + "Identifying details include " + _join(additional) + "."
        person["text"] = description
        person["natural_text"] = natural
        uncertain_zones = body["uncertain_wardrobe_zones"]
        if body["original_outfit"]["text"]:
            garments = body["original_outfit"]["clauses"]
    else:
        person["text"] = ", ".join(dict.fromkeys([identity, *triggers, *features]))
    person["original_outfit"].update(_original_outfit(list(dict.fromkeys(garments))))
    person.update(appearance=appearance, signature_accessories=signatures, effective_triggers=effective_triggers,
                  uncertain_wardrobe_zones=list(dict.fromkeys(uncertain_zones)))
    person["source"] = "pool"
    return person


def materialize_card(section: str, item: dict, settings: dict, rules: Any = None) -> dict:
    """Compile one shared or fixed source before filtering by its effective clothing."""
    if item.get("source") == "fixed":
        raw = item["source_text"]
        effective = _effective_field(raw, settings, rules)
        if section == "character" and effective != raw:
            card = {**_fixed_person(effective), "effective_text": effective, "source_text": raw}
        elif section == "clothing" and effective != raw:
            card = {**item, "effective_text": effective, "text": effective, **_projection(effective)}
        else:
            card = dict(item)
    elif section == "character":
        card = _pool_person(item, settings, rules)
    else:
        card = _outfit(item, settings=settings, rules=rules)
    return card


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


def previous_combination(selection: Any) -> str | None:
    recipe = _recipe(selection)
    actors = recipe.get("actors")
    if not isinstance(actors, list) or not isinstance(recipe.get("motif"), dict):
        return None
    if any(not isinstance(actor, dict) or not all(isinstance(actor.get(key), dict) for key in ("character", "outfit"))
           for actor in actors):
        return None
    return combos.combination_signature(recipe)


def _fixed_lines(cast: dict, section: str) -> list[str]:
    lines = [line.strip() for line in cast[section + "_fixed"].splitlines() if line.strip()]
    if not lines:
        raise WorkflowError(f"请填写固定{LABELS[section]}")
    for i, line in enumerate(lines, 1):
        if not _suitable(line) or INTERNAL.search(line):
            raise WorkflowError(f"固定{LABELS[section]}第 {i} 行包含内部 ID 或不适用的内容")
    return lines


def _card_modes(cast: dict) -> dict:
    if cast.get("version") == 2:
        return cast
    return {**cast, "character_mode": "pool", "motif_mode": "pool",
            "clothing_mode": "pool" if cast["outfit_mode"] == "pool" else "off",
            "strip_character_clothing": True}


class CardSources(dict):
    """One immutable input catalog per queued batch, including its zone coverage index."""

    def __init__(self):
        super().__init__()
        self.report = {"eligible": 0, "total": 0, "reasons": {}, "error": ""}
        self.plans = {}
        self.masks = {}
        self.projected = {}
        self.motifs = []
        self.cache_key = ""
        self.rules = None


def _project(axis, item, settings, rules):
    if settings["krea_cast"].get("version") == 2 or item.get("natural_text"):
        return materialize_card(axis, item, settings, rules)
    if axis == "clothing":
        return _outfit(item, settings=settings, rules=rules)
    return _legacy_person(item, settings, rules)


def _zone_plans(sources, settings, cast, count, requirements, rules):
    if not requirements:
        return {}
    fixed = 0
    mask_types = {"character": set(), "clothing": set()}
    for axis in mask_types:
        if axis == "character" and cast["clothing_mode"] != "off" and wardrobe_mode(cast) == "replace":
            continue
        if axis not in sources:
            continue
        projections, masks = {}, {}
        for item in sources[axis]:
            key = combos.item_identity(item)
            card = _project(axis, item, settings, rules)
            mask = combos.outfit_mask(card["original_outfit"] if axis == "character" else card)
            projections[key] = card
            masks[key] = mask
            if cast[axis + "_mode"] == "fixed":
                fixed |= mask
            else:
                mask_types[axis].add(mask)
        sources.projected[axis] = projections
        sources.masks[axis] = masks
    if cast["clothing_mode"] != "off" and wardrobe_mode(cast) == "partial":
        def projections_for(axis):
            return [sources.projected[axis][combos.item_identity(item)] for item in sources[axis]]
        people = [wardrobe.direct(card["original_outfit"]) for card in projections_for("character")]
        outfits = [wardrobe.layer(card) for card in projections_for("clothing")]
        return {need: wardrobe.plan(need, people, outfits, count, fixed_people=cast["character_mode"] == "fixed",
                                     fixed_clothes=cast["clothing_mode"] == "fixed") for need in requirements}
    return {need: combos.coverage_plan(need, fixed, mask_types["character"], mask_types["clothing"], count)
            for need in requirements}


def _active_body(item, enabled):
    original = item.get("text", "")
    if not enabled:
        return "text", original
    if "composition_text" in item:
        return "composition_text", item["composition_text"]
    return "composition_text", original if SLOT.search(original) else ""


def _filter_motifs(sources, settings, rules):
    cast = _card_modes(settings["krea_cast"])
    enabled = cast["character_mode"] != "off"
    count = (len(sources.get("character", [])) if cast["character_mode"] == "fixed" else cast["people_count"])
    orientation = _aspect(settings).split()[0]
    candidates = []
    reasons = Counter()
    for item in sources.motifs:
        body_field, body = _active_body(item, enabled)
        if not body.strip():
            reasons["缺少组合正文" if enabled else "缺少原始正文"] += 1
            continue
        if item.get("aspects") and orientation not in item["aspects"]:
            reasons["画幅不符"] += 1
            continue
        if enabled and ((item.get("people_min") or 0) > count or
                        (item.get("people_max") is not None and item["people_max"] < count)):
            reasons["人数不符"] += 1
            continue
        effective = body
        if rules:
            effective, _ = rules.normalize_text(body, "positive", model_profile=settings["model_profile"])
        try:
            validate_template(effective)
        except WorkflowError as error:
            reasons[str(error)] += 1
            continue
        if not enabled and not re.search(r"[^\W_]", SLOT.sub("", effective)):
            reasons["人物关闭后，母题展开没有可生成的正文"] += 1
            continue
        version = item.get("composition_version", 2 if "composition_text" in item else 1)
        candidate = {**item, "body_field": body_field, "composition_version": version, "effective_text": effective}
        if enabled:
            candidate["composition_text"] = body
        candidates.append(candidate)
    sources.projected.clear()
    sources.masks.clear()
    requirements = {combos.zone_mask(item["required_zones"]) for item in candidates if enabled and item.get("required_zones")}
    sources.plans = _zone_plans(sources, settings, cast, count, requirements, rules)
    available_zones = 0
    for masks in sources.masks.values():
        for mask in masks.values():
            available_zones |= mask
    usable = []
    for item in candidates:
        need = combos.zone_mask(item.get("required_zones", ())) if enabled else 0
        if need and sources.plans[need] is None:
            missing = [ZONE_LABELS[zone] for zone in item["required_zones"] if not available_zones & combos.ZONE_BITS[zone]]
            if missing:
                reasons["服装部位不足（缺少" + "、".join(missing) + "）"] += 1
            else:
                zones = "、".join(ZONE_LABELS[zone] for zone in item["required_zones"])
                reasons[f"当前 {count} 人的穿搭无法同时提供{zones}"] += 1
        else:
            usable.append(item)
    report = sources.report
    report.update(total=len(sources.motifs), eligible=len(usable), reasons=dict(reasons), error="")
    if not usable and cast["motif_mode"] != "off":
        detail = "；".join(f"{reason} {n} 项" for reason, n in reasons.items())
        report["error"] = "没有兼容的母题候选：" + (detail or "请调整勾选或排除项")
        raise WorkflowError(report["error"])
    if cast["motif_mode"] != "off":
        sources["motif"] = usable
    sources.rules = rules
    context = []
    for axis in LABELS:
        if axis in sources:
            candidates = sorted((combos.item_identity(item), item.get("weight", 1)) for item in sources[axis])
            context.append([axis, cast[axis + "_mode"], candidates])
    policy = wardrobe_mode(cast) if enabled and cast["clothing_mode"] != "off" else "overlay"
    # Keep the existing recent-combination windows for previously saved rules.
    key = "partial" if policy == "partial" else policy == "replace"
    sources.cache_key = "krea_cast.combination|" + combos.digest([context, count if enabled else 0, key])


def _prepare_cards(settings: dict, catalog: Any, motifs: Any, sources: CardSources, rules=None) -> CardSources:
    cast = _card_modes(settings["krea_cast"])
    people_mode = cast["character_mode"]
    if people_mode == "off" and cast["motif_mode"] == "off":
        raise WorkflowError("请开启人物或母题，当前所有有效池均已关闭")
    count = cast["people_count"]
    # Count the user's selected motifs even when the cast or wardrobe makes the whole selection infeasible.
    for axis in ("motif", "character", "clothing"):
        mode = cast[axis + "_mode"]
        if mode == "off" or (axis == "clothing" and people_mode == "off"):
            continue
        if mode == "pool":
            records = _axis_records(axis, settings, catalog, motifs)
            if axis == "motif":
                sources.report["total"] = len(records)
            if axis == "character" and len(records) < count:
                raise WorkflowError(f"人物池需要 {count} 位，当前可用 {len(records)} 位")
            if not records:
                raise _no_candidate(axis)
        elif axis == "motif":
            sources.report["total"] = 1
            fixed = {"title": "固定母题", "text": cast["motif_fixed"]}
            if "motif_composition_fixed" in cast:
                fixed.update(composition_text=cast["motif_composition_fixed"],
                             composition_version=cast.get("motif_composition_version", 2))
            _, active = _active_body(fixed, people_mode != "off")
            if active.strip():
                validate_template(active)
            records = [fixed]
        else:
            lines = _fixed_lines(cast, axis)
            if axis == "character":
                count = len(lines)
                records = [_fixed_person(line) for line in lines]
            else:
                if len(lines) not in (1, count):
                    raise WorkflowError(f"固定服装需要 1 行或 {count} 行，当前有 {len(lines)} 行")
                records = [{"title": line, "text": line, "source_text": line, **_projection(line),
                            "original": False, "source": "fixed"} for line in lines]
        sources[axis] = records
    sources.motifs = sources.get("motif", [])
    _filter_motifs(sources, settings, rules)
    return sources


def prepare_sources(settings: dict, catalog: Any, motifs: Any, regeneration: dict | None = None, *, rules=None) -> CardSources | None:
    mode = (regeneration or {}).get("mode")
    cast = settings.get("krea_cast") or {}
    if not cast.get("enabled") or mode in {"replay", "prompt_variant"}:
        return None
    if mode == "content_redraw":
        raise WorkflowError("Krea 随机台不支持单项重抽")
    return _prepare_cards(settings, catalog, motifs, CardSources(), rules)


def restore_sources(records: dict, settings: dict, rules: Any) -> CardSources:
    """Rebuild the derived coverage and combination indexes from admitted records only."""
    sources = CardSources()
    sources.update(records)
    sources.motifs = sources.get("motif", [])
    _filter_motifs(sources, settings, rules)
    return sources


def compatibility_report(settings: dict, catalog: Any, motifs: Any, *, rules=None) -> dict:
    sources = CardSources()
    if settings.get("krea_cast", {}).get("enabled"):
        try:
            _prepare_cards(settings, catalog, motifs, sources, rules)
        except WorkflowError as error:
            sources.report["error"] = str(error)
    return sources.report


def validate_sources(settings: dict, catalog: Any, motifs: Any, regeneration: dict | None = None) -> None:
    prepare_sources(settings, catalog, motifs, regeneration)


def apply_motif_rules(sources: dict[str, list] | None, settings: dict, rules: Any) -> None:
    if sources is not None and rules is not sources.rules:
        _filter_motifs(sources, settings, rules)


def _draw(section: str, records: list[dict], count: int, session: DrawSession, offset: int = 0) -> tuple[list[dict], dict]:
    scope = "krea_cast." + section
    weights = {item["id"]: item["weight"] for item in records if item.get("weight", 1) != 1}
    if offset:
        session.prefer_offset(scope, [item["id"] for item in records], weights, offset)
    result = []
    while len(result) < count:
        # When clothes are shared, exhaust the available wardrobe before repeating an outfit.
        result.extend(session.take(records, min(len(records), count - len(result)),
                                   key=lambda item: item["id"], weights=weights, scope=scope))
    return result, {**(session.last_draw(scope) or {"mode": "bag"}), "session_seed": session.session_seed}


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


def _wardrobe_record(actor: dict, mode: str) -> dict:
    original = actor["character"]["original_outfit"]
    selected = actor["outfit"]
    discarded, retained, unsplit = [], [], []
    replaced = wardrobe.layer(selected).replaced
    clauses = original.get("clauses", [original["text"]])
    for phrase, parts in _garment_pieces("; ".join(clauses)):
        if mode == "replace" or (mode == "partial" and combos.zone_mask(parts) & replaced):
            discarded.append(phrase)
            if mode == "partial" and (len(parts) > 1 or wardrobe.visible(combos.zone_mask(parts)) & ~replaced):
                unsplit.append(phrase)
        else:
            retained.append(phrase)
    return {"retained": retained, "discarded": discarded, "inseparable": unsplit, "used_clothing": False}


def _assemble(recipe: dict, settings: dict, *, rules=None) -> dict:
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
    modern = (recipe["motif"].get("body_field") == "composition_text"
              and recipe["motif"].get("composition_version") == 2)
    mode = ("off" if recipe.get("clothing_mode") == "off" else wardrobe_mode(recipe)) if cards else "replace"
    keep_original = mode in ("off", "overlay")
    characters = []
    embedded_original = []
    retained_outfits = []
    for index, actor in enumerate(actors):
        person = actor["character"]
        if cards or actor["outfit"].get("confirmed_triggers"):
            record = actor["wardrobe"] = _wardrobe_record(actor, mode)
            if record["inseparable"]:
                warnings.append(f"第 {index + 1} 位人物的原衣物无法安全拆分，已由新衣替换：" + "、".join(record["inseparable"]))
            if mode == "partial":
                retained_outfits.append(_original_outfit(record["retained"]))
            else:
                retained_outfits.append(person["original_outfit"])
        use_raw = not modern and keep_original and not clothing_slots and (
            person.get("source") == "fixed" or "effective_text" in person)
        identity = person.get("effective_text", person["source_text"]) if use_raw else person["text"]
        if cards or modern:
            actor["written"] = {"character": identity, "clothing": {}}
        separator = " — " if person.get("source") == "fixed" else " is "
        characters.append(anchors[index] + separator + identity)
        embedded_original.append(use_raw)
        if cards and person.get("uncertain_wardrobe_zones"):
            zones = "、".join(ZONE_LABELS[zone] for zone in person["uncertain_wardrobe_zones"])
            warnings.append(f"第 {index + 1} 位人物的衣物归属不明确（{zones}），已保留原文")
        chosen = actor["outfit"]
        if cards and chosen.get("text") and not chosen.get("original") and not chosen.get("zones"):
            warnings.append(f"第 {index + 1} 位人物的服装无法可靠识别部位，整套使用时保留完整描述")

    def garment_text(entry: dict, zone: str) -> str:
        if zone == "full":
            return entry["text"]
        zones = entry["zones"]
        parts = list(zones.get(zone, []))
        include_dress = not modern or ("outfit:dress" not in slots and
                                       not (zone == "lower" and "outfit:upper" in slots))
        if zone in {"upper", "lower"} and include_dress:
            parts.extend(zones.get("dress", []))
        return _join(list(dict.fromkeys(parts)))

    def outfit(index: int, zone: str = "full") -> str:
        actor = actors[index]
        entry = actor["outfit"]
        phrase = garment_text(entry, zone)
        if "wardrobe" in actor and phrase and not entry.get("original") and mode != "off":
            actor["wardrobe"]["used_clothing"] = True
        if embedded_original[index] and entry.get("original"):
            phrase = ""
        elif cards and mode in ("overlay", "partial") and not embedded_original[index] and not entry.get("original"):
            original = garment_text(retained_outfits[index], zone)
            phrase = _join(list(dict.fromkeys(filter(None, (original, phrase)))))
        if not phrase and (not cards or zone != "full"):
            label = ZONE_LABELS.get(zone, zone) if modern else zone
            warning = f"第 {index + 1} 位人物没有可写的服装部位（{label}），已略过"
            if warning not in warnings:
                warnings.append(warning)
        if cards or modern:
            actor["written"]["clothing"][zone] = phrase
        return phrase

    def dressed_character(index: int, clothing: str) -> str:
        description = characters[index]
        if cards and description.endswith((".", "!", "?", "。", "！", "？")):
            return description + (f" {anchors[index]} wears {clothing}." if clothing else "")
        return description + (", wearing " + clothing if clothing else "") + "."

    def render(token: str) -> str:
        if token == "cast" or (not modern and token == "character" and not clothing_slots):
            return "\n".join(dressed_character(i, outfit(i)) for i in range(count))
        if token == "character":
            return "\n".join(dressed_character(index, "") for index in range(count))
        if token == "name":
            return _join([actor["character"]["name"] or anchors[i].lower() for i, actor in enumerate(actors)])
        if token == "aspect":
            return _aspect(settings)
        zone = token.partition(":")[2] or "full"
        clothes = [outfit(i, zone) for i in range(count)]
        if not modern and "character" not in slots and not clothing_slots.intersection(fragments):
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
    elif modern and "cast" not in slots:
        if "character" not in slots:
            fragments["character"] = render("character")
            output = fragments["character"] + "\n\n" + output
        elif not clothing_slots:
            fragments["outfit"] = render("outfit")
            if fragments["outfit"]:
                output = output.rstrip() + "\n\n" + fragments["outfit"]
    if actors:
        fragments["headcount"] = header
        output = header + "\n\n" + output.strip()
    if rules:
        # Compute word offsets only after the encoder's whitespace cleanup.
        # Card and motif replacements have already been applied at their source.
        output, _ = rules.normalize_text(output, "positive", model_profile=settings["model_profile"], apply_custom=False)
    output = krea_triggers.supplement(recipe, output.strip(), recipe["extra_prompt"])
    recipe.update(fragments=fragments, warnings=warnings, final_prompt=output)
    return {"composer_prompt": output, "full_prompt": output, "selected": {"krea_cast": [recipe]}}


def _guided_draw(axis, sources, count, masks, session, offset):
    """Use a preflight witness only when the normal bag proposal misses a required zone."""
    records = sources[axis]
    # A whole round already covers every witness. Keep that bag intact when clothes are shared.
    if count >= len(records):
        return _draw(axis, records, count, session, offset)
    drawn = []
    seen = set()
    for mask in masks:
        eligible = [row for row in records if row["id"] not in seen and
                    sources.masks[axis][combos.item_identity(row)] == mask]
        chosen, meta = _draw(f"{axis}.zones.{mask}", eligible, 1, session, offset)
        drawn.extend(chosen)
        seen.add(chosen[0]["id"])
    if len(drawn) < count:
        remaining = [row for row in records if row["id"] not in seen]
        fill, meta = _draw(axis, remaining, count - len(drawn), session, offset)
        drawn.extend(fill)
    return drawn, meta


def _paired_draw(axis, sources, count, placements, session, offset):
    """Reserve only the necessary positions. Fill every other slot from the ordinary bag."""
    records = sources[axis]
    clothes = axis == "clothing"
    reserved = {step.index: step.outfit if clothes else step.person for step in placements}
    groups = {}
    for item in records:
        card = sources.projected[axis][combos.item_identity(item)]
        shape = wardrobe.layer(card) if clothes else wardrobe.direct(card["original_outfit"])
        groups.setdefault(shape, []).append(item)
    drawn = [None] * count
    for start in range(0, count, len(records)):
        stop = min(count, start + len(records))
        used = set()
        for index, shape in reserved.items():
            if start <= index < stop:
                rows = [row for row in groups[shape] if row["id"] not in used]
                code = f"{shape.supplied}.{shape.replaced}" if clothes else str(shape)
                selected, meta = _draw(f"{axis}.wardrobe.{code}", rows, 1, session, offset)
                drawn[index] = selected[0]
                used.add(selected[0]["id"])
        if len(used) < stop - start:
            remaining = [row for row in records if row["id"] not in used]
            selected, meta = _draw(axis, remaining, stop - start - len(used), session, offset)
            empty = (index for index in range(start, stop) if drawn[index] is None)
            for index, row in zip(empty, selected, strict=True):
                drawn[index] = row
    return drawn, meta


def _card_recipe(cast, sources, session, settings, offsets):
    draws = {}
    motif = {"title": "关闭", "text": ""}
    if cast["motif_mode"] != "off":
        motifs = sources["motif"]
        if cast["motif_mode"] == "pool":
            motifs, draws["motif"] = _draw("motif", motifs, 1, session, offsets.get("motif", 0))
        item = motifs[0]
        motif = {key: value for key, value in item.items() if key in {
            "id", "title", "text", "composition_text", "composition_version", "effective_text", "body_field",
            "people_min", "people_max", "required_zones", "aspects"}}
        motif["weight"] = item.get("weight", 1)

    need = combos.zone_mask(motif.get("required_zones", [])) if cast["character_mode"] != "off" else 0
    local = cast["clothing_mode"] != "off" and wardrobe_mode(cast) == "partial"

    def pick_actors(trial, witnesses=None):
        cards = {}
        mask = 0
        count = cast["people_count"]
        for index, axis in enumerate(("character", "clothing")):
            records = sources.get(axis, [])
            if records and cast[axis + "_mode"] == "pool":
                offset = offsets.get(axis, 0)
                if local and witnesses:
                    records, draws[axis] = _paired_draw(axis, sources, count, witnesses, trial, offset)
                elif witnesses and witnesses[index]:
                    records, draws[axis] = _guided_draw(axis, sources, count, witnesses[index], trial, offset)
                else:
                    records, draws[axis] = _draw(axis, records, count, trial, offset)
            entries = []
            for item in records:
                key = combos.item_identity(item)
                card = sources.projected.get(axis, {}).get(key)
                entries.append(card if card is not None else _project(axis, item, settings, sources.rules))
                mask |= sources.masks.get(axis, {}).get(key, 0)
            cards[axis] = entries
            if axis == "character":
                count = len(entries)
        people, outfits = cards["character"], cards["clothing"]
        actors = []
        if local:
            mask = 0
        for i, person in enumerate(people):
            original = person["original_outfit"]
            chosen = outfits[i % len(outfits)] if outfits else original
            if local:
                mask |= wardrobe.layer(chosen).coverage(wardrobe.direct(original))
            actors.append({"character": copy.deepcopy(person), "outfit": copy.deepcopy(chosen)})
        return actors, mask

    if need:
        trial = session.fork()
        actors, mask = pick_actors(trial)
        if mask & need == need:
            session.accept(trial)
        else:
            actors, mask = pick_actors(session, sources.plans[need])
            if mask & need != need:
                raise WorkflowError("当前搭配无法满足母题所需服装部位")
    else:
        actors, _ = pick_actors(session)
    recipe = {"version": 2 if cast.get("version") == 2 else 1, "people_count": len(actors),
              "actors": actors, "motif": motif, "draw": draws, "extra_prompt": str(settings.get("extra_prompt") or "").strip()}
    if recipe["version"] == 2:
        recipe.update(character_mode=cast["character_mode"], clothing_mode=cast["clothing_mode"],
                      motif_source_mode=cast["motif_mode"])
        key = "wardrobe_mode" if "wardrobe_mode" in cast else "strip_character_clothing"
        recipe[key] = cast[key]
    else:
        recipe["outfit_mode"] = cast["outfit_mode"]
    return recipe


def _legacy_person(item: dict, settings: dict, rules: Any) -> dict:
    person = _character(item)
    # Preserve the legacy description's ordering and its known wardrobe.
    name = person["name"]
    confirmed = person["confirmed_triggers"]
    effective = person["effective_triggers"] = _entry_words(confirmed, settings, rules)
    named = confirmed and _words(confirmed[0]).casefold() == name.casefold()
    person["name"] = effective[0] if named else _effective_field(name, settings, rules)
    text = person["text"] if named else _effective_field(person["text"], settings, rules)
    if name and text.startswith(name) and name != person["name"]:
        text = person["name"] + text[len(name):]
    person["text"] = text
    original = person["original_outfit"]
    effective = _effective_field(original["text"], settings, rules)
    if effective != original["text"]:
        original.update(text=effective, **_projection(effective))
    return person


def resolve(settings: dict, seed: int, sources: dict[str, list], session: DrawSession | None = None,
            regeneration: dict | None = None, *, rules: Any = None, authored_fields: dict | None = None) -> dict:
    session = session or DrawSession(session_seed=seed)
    cast = _card_modes(settings["krea_cast"])
    if (regeneration or {}).get("mode") == "content_redraw":
        raise WorkflowError("Krea 随机台不支持单项重抽")
    if rules is not None and rules is not sources.rules:
        apply_motif_rules(sources, settings, rules)
    recent = session.recent_combinations(sources.cache_key, combos.COMBINATION_WINDOW)
    movable = [axis for axis in LABELS if cast[axis + "_mode"] == "pool" and len(sources.get(axis, ())) > 1]
    retry = bool(recent and movable)
    best, best_age = None, -1
    for attempt in range(combos.MAX_ATTEMPTS if retry else 1):
        trial = session.fork() if retry else session
        offsets = {}
        if attempt:
            axis = movable[(attempt - 1) % len(movable)]
            offsets[axis] = 1 + (attempt - 1) // len(movable)
        recipe = _card_recipe(cast, sources, trial, settings, offsets)
        signature = combos.combination_signature(recipe)
        age = next((index for index, item in enumerate(reversed(recent)) if item == signature), len(recent))
        if age > best_age:
            best, best_age = (trial, recipe, signature), age
        if age == len(recent):
            break
    accepted, recipe, signature = best
    recipe.update(prompt_seed=seed, combination_signature=signature)
    resolved = _assemble(recipe, settings, rules=sources.rules)
    krea_triggers.record_extra(recipe, authored_fields or settings, settings["model_profile"], sources.rules)
    if accepted is not session:
        session.accept(accepted)
    if recipe["draw"]:
        session.record_combination(sources.cache_key, signature, combos.COMBINATION_WINDOW)
    return resolved
