"""Offline casting for Krea's natural-language random workbench."""
from __future__ import annotations

import copy
import math
import random
import re
from collections import Counter
from dataclasses import replace
from functools import lru_cache
from typing import Any

from .catalog import split_prompt
from .character_clothing_tags import is_character_clothing_tag
from .draw import DrawPolicy, DrawSession, derive_seed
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
REDRAW_TOKEN = re.compile(r"cast\.(character|outfit)\.(0|[1-9][0-9]*)\Z")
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
COLOR = re.compile(r"^(?:aqua|amber|black|blond[e]?|blue|brown|gold(?:en)?|gr[ae]y|green|heterochromi[ac]|orange|pink|purple|red|silver|teal|violet|white|yellow) (hair|eyes)$", re.I)
NON_GARMENT = re.compile(r"^(?:\d+(?:girls?|boys?|others?)|solo|looking at viewer|standing|smile|full body|upper body|portrait|masterpiece|best quality)$", re.I)
NUMERALS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")
HORIZONTAL_ORDER = re.compile(r"\b(?:left[ -]+to[ -]+right|single row|horizontal row|side[ -]+by[ -]+side|shoulder[ -]+to[ -]+shoulder|in a row)\b|从左[到至]右|一字排开|并排", re.I)
LABELS = {"character": "人物", "clothing": "服装", "motif": "母题"}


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
    try:
        _check_recipe(recipe)
    except WorkflowError:
        return {}
    first = recipe["actors"][0]
    return {"krea_cast.character": first["character"]["id"], "krea_cast.clothing": first["outfit"]["id"],
            "krea_cast.motif": recipe["motif"]["id"]}


def _check_recipe(recipe: dict) -> None:
    actors, motif = recipe.get("actors"), recipe.get("motif")
    if (recipe.get("version") != 1 or not isinstance(actors, list) or not actors
            or not isinstance(motif, dict) or not motif.get("id") or not isinstance(motif.get("text"), str)
            or recipe.get("outfit_mode") not in ("pool", "original") or not isinstance(recipe.get("extra_prompt"), str)):
        raise WorkflowError("历史记录缺少可用的人物搭配快照")
    for actor in actors:
        person = actor.get("character") if isinstance(actor, dict) else None
        outfit = actor.get("outfit") if isinstance(actor, dict) else None
        if (not isinstance(person, dict) or not all(isinstance(person.get(k), str) and person[k] for k in ("id", "name", "text"))
                or not isinstance(outfit, dict) or not outfit.get("id") or not isinstance(outfit.get("text"), str)
                or not isinstance(outfit.get("zones"), dict)):
            raise WorkflowError("历史搭配缺少人物身份或穿着片段，无法单项重抽")


def _redraw_spec(recipe: dict, token: str) -> tuple[str, int | None]:
    if token == "cast.motif":
        return "motif", None
    match = REDRAW_TOKEN.fullmatch(token)
    if not match or len(match[2]) > 12 or int(match[2]) >= len(recipe["actors"]):
        raise WorkflowError("历史单项重抽的位置无效")
    axis, index = match[1], int(match[2])
    if axis == "outfit" and recipe.get("outfit_mode") == "original":
        raise WorkflowError("角色原装没有独立服装池可重抽")
    return ("clothing" if axis == "outfit" else "character"), index


def _alternatives(recipe: dict, section: str, index: int | None, items: list[dict]) -> list[dict]:
    if section == "motif":
        used = {recipe["motif"]["id"]}
    elif section == "character":
        used = {actor["character"]["id"] for actor in recipe["actors"]}
    else:
        used = {recipe["actors"][index]["outfit"]["id"]}
    result = [item for item in items if item["id"] not in used]
    if not result:
        raise WorkflowError(f"{LABELS[section]}池没有可替换的候选")
    if section == "clothing":
        occupied = {actor["outfit"]["id"] for actor in recipe["actors"]}
        return [item for item in result if item["id"] not in occupied] or result
    return result


def redraw_reasons(settings: dict, catalog: Any, motifs: Any, recipe: dict) -> dict[str, str]:
    _check_recipe(recipe)
    actors = recipe["actors"]
    people = {actor["character"]["id"] for actor in actors}
    current_people = {item["id"] for item in _axis_records("character", settings, catalog, motifs)}
    try:
        current_motifs = {item["id"] for item in _axis_records("motif", settings, catalog, motifs)}
        motif_reason = "" if current_motifs - {recipe["motif"]["id"]} else "母题池没有可替换的候选"
    except WorkflowError as error:
        motif_reason = str(error)
    clothing = (_axis_records("clothing", settings, catalog, motifs) if recipe["outfit_mode"] == "pool" else [])
    clothing_ids = {item["id"] for item in clothing}
    reasons = {"cast.motif": motif_reason}
    person_reason = "" if current_people - people else "人物池没有可替换的候选"
    for index, actor in enumerate(actors):
        reasons[f"cast.character.{index}"] = person_reason
        if recipe["outfit_mode"] == "original":
            reason = "角色原装没有独立服装池可重抽"
        else:
            old_id = actor["outfit"]["id"]
            reason = "" if len(clothing_ids) > int(old_id in clothing_ids) else "服装池没有可替换的候选"
        reasons[f"cast.outfit.{index}"] = reason
    return reasons


def prepare_sources(settings: dict, catalog: Any, motifs: Any, regeneration: dict | None = None) -> dict[str, list] | None:
    mode = (regeneration or {}).get("mode")
    cast = settings.get("krea_cast") or {}
    if not cast.get("enabled") or mode in {"replay", "prompt_variant"}:
        return None
    if mode == "content_redraw":
        sections = regeneration["redraw_sections"]
        if len(sections) != 1:
            raise WorkflowError("每次请选择一个人物、服装或母题重抽")
        recipe = _recipe(regeneration.get("original_selection"))
        _check_recipe(recipe)
        section, index = _redraw_spec(recipe, sections[0])
        records = _axis_records(section, settings, catalog, motifs)
        return {section: _alternatives(recipe, section, index, records)}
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
        effective, _ = rules.normalize_text(item["text"], "positive", model_profile="krea2", protected_lora_words=protected)
        normalized.append({**item, "effective_text": validate_template(effective)})
    sources["motif"] = normalized


def _draw(section: str, records: list[dict], count: int, settings: dict, seed: int,
          session: DrawSession, scope_suffix: str = "") -> tuple[list[dict], dict]:
    scope = "krea_cast." + section + scope_suffix
    pool = settings["krea_cast"][section + "_pool"]
    policy = DrawPolicy.parse(pool["draw"], path=scope, default_mode="bag")
    if policy.mode == "uniform":
        rng = random.Random(derive_seed(seed, scope, 0))
        result = []
        while len(result) < count:
            result.extend(rng.sample(records, min(len(records), count - len(result))))
        return result, {"mode": "uniform", "seed": seed}
    weights = {item["id"]: item["weight"] for item in records if item.get("weight", 1) != 1}
    policy = replace(policy, weights=weights)

    def pick_group() -> list[dict]:
        chosen = []
        while len(chosen) < count:
            chosen.extend(session.take(records, min(len(records), count - len(chosen)),
                                       key=lambda item: item["id"], policy=policy, scope=scope))
        return chosen

    result = session.repeat_selection(records, key=lambda item: item["id"], scope=scope,
                                      repeat_seed=seed, choose=pick_group)
    return result, {**(session.last_draw(scope) or {"mode": "bag"}), "session_seed": session.session_seed}


def _motif(item: dict) -> dict:
    return {"id": item["id"], "title": item["title"], "text": validate_template(item["text"]),
            "effective_text": item.get("effective_text", item["text"]), "weight": item.get("weight", 1)}


def _aspect(settings: dict) -> str:
    width, height = settings["width"], settings["height"]
    ratio = math.gcd(width, height)
    orientation = "horizontal" if width > height else "vertical" if height > width else "square"
    return f"{orientation} {width // ratio}:{height // ratio}"


def _assemble(recipe: dict, settings: dict) -> dict:
    actors = recipe["actors"]
    text = recipe["motif"].get("effective_text", recipe["motif"]["text"])
    slots = set(SLOT.findall(text))
    fragments = {}
    warnings = []
    names = [actor["character"]["name"] for actor in actors]
    count = len(actors)
    number = NUMERALS[count] if count < len(NUMERALS) else str(count)
    header = f"Exactly {number} {'person appears' if count == 1 else 'people appear'} in this frame."
    horizontal = HORIZONTAL_ORDER.search(text) is not None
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
    characters = [f"{anchors[i]} is {actor['character']['text']}" for i, actor in enumerate(actors)]
    clothing_slots = {name for name in slots if name.startswith("outfit")}

    def outfit(index: int, zone: str = "full") -> str:
        entry = actors[index]["outfit"]
        if zone == "full":
            phrase = entry["text"]
        else:
            zones = entry["zones"]
            parts = [*zones.get(zone, [])]
            if zone in {"upper", "lower"}:
                parts.extend(zones.get("dress", []))
            phrase = _join(parts[:12])
        if not phrase:
            warning = f"第 {index + 1} 位人物没有可写的服装部位（{zone}），已略过"
            if warning not in warnings:
                warnings.append(warning)
            return ""
        return phrase

    def dressed_character(index: int, clothing: str) -> str:
        return characters[index] + (", wearing " + clothing if clothing else "") + "."

    def render(token: str) -> str:
        if token == "cast" or (token == "character" and not clothing_slots):
            return "\n".join(dressed_character(i, outfit(i)) for i in range(count))
        if token == "character":
            return "\n".join(character + "." for character in characters)
        if token == "name":
            return _join(names)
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
    if not slots.difference({"name", "aspect"}):
        recipe["motif_mode"] = "prepend"
        fragments["cast"] = render("cast")
        output = fragments["cast"] + "\n\n" + output
        warnings.append("母题没有人物或服装槽位，已将人物搭配写在正文前面")
    extra = recipe["extra_prompt"]
    if extra:
        output += "\n" + extra
    fragments["headcount"] = header
    output = header + "\n\n" + output.strip()
    recipe.update(fragments=fragments, warnings=warnings, final_prompt=output)
    return {"composer_prompt": output, "full_prompt": output, "selected": {"krea_cast": [recipe]}}


def resolve(settings: dict, seed: int, sources: dict[str, list], session: DrawSession | None = None,
            regeneration: dict | None = None) -> dict:
    session = session or DrawSession(session_seed=seed)
    cast = settings["krea_cast"]
    if (regeneration or {}).get("mode") == "content_redraw":
        recipe = copy.deepcopy(_recipe(regeneration["original_selection"]))
        token = regeneration["redraw_sections"][0]
        section, index = _redraw_spec(recipe, token)
        chosen, metadata = _draw(section, sources[section], 1, settings, seed, session, "." + token)
        if section == "motif":
            recipe["motif"] = _motif(chosen[0])
        elif section == "character":
            recipe["actors"][index]["character"] = _character(chosen[0])
        else:
            recipe["actors"][index]["outfit"] = _outfit(chosen[0])
        recipe.setdefault("draw", {})[token] = metadata
    else:
        count = cast["people_count"]
        people, character_draw = _draw("character", sources["character"], count, settings, seed, session)
        motifs, motif_draw = _draw("motif", sources["motif"], 1, settings, seed, session)
        draw = {"character": character_draw, "motif": motif_draw}
        outfits = []
        if cast["outfit_mode"] == "pool":
            items, draw["clothing"] = _draw("clothing", sources["clothing"], count, settings, seed, session)
            outfits = [_outfit(item) for item in items]
        actors = []
        for i, item in enumerate(people):
            person = _character(item)
            actors.append({"character": person, "outfit": outfits[i] if outfits else copy.deepcopy(person["original_outfit"])})
        recipe = {"version": 1, "people_count": count, "outfit_mode": cast["outfit_mode"],
                  "actors": actors, "motif": _motif(motifs[0]), "draw": draw,
                  "extra_prompt": str(settings.get("extra_prompt") or "").strip()}
    recipe["prompt_seed"] = seed
    return _assemble(recipe, settings)
