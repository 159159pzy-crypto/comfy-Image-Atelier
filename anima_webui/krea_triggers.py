"""Trigger provenance for natural-language cards. Offsets are Unicode code points."""
from __future__ import annotations

import re


def occurrence(text: str, word: str) -> int:
    """Find one literal word, never a substring of a different identifier."""
    start = 0
    while word:
        pos = text.find(word, start)
        if pos < 0:
            break
        end = pos + len(word)
        if ((not pos or not (text[pos - 1].isalnum() or text[pos - 1] == "_"))
                and (end == len(text) or not (text[end].isalnum() or text[end] == "_"))):
            return pos
        start = pos + 1
    return -1


def substitute_declared(value: str, words: list[str], replacements: list[str]) -> str:
    """Only in the same card's adaptation. Replacement output is never looked up again."""
    if words == replacements:
        return value
    mapping = dict(zip(words, replacements, strict=True))
    alternatives = "|".join(re.escape(word) for word in sorted(mapping, key=len, reverse=True) if word in value)
    if not alternatives:
        return value
    return re.sub(r"(?<!\w)(?:" + alternatives + r")(?!\w)", lambda match: mapping[match[0]], value)


def extra_parts(text: str, managed) -> list[tuple[str, str]]:
    """The card editor appends managed words on individual lines after the author's prose."""
    remaining = set(managed)
    lines = text.split("\n")
    positions = set()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i] in remaining:
            positions.add(i)
            remaining.remove(lines[i])
    if not positions:
        return [("manual", text)]
    result = []
    start = 0
    for i in sorted(positions):
        if i > start:
            result.append(("manual", "\n".join(lines[start:i])))
        result.append(("lora", lines[i]))
        start = i + 1
    if start < len(lines):
        result.append(("manual", "\n".join(lines[start:])))
    return result


def render_extra(text: str, managed, profile: str, rules=None) -> tuple[str, set[str], list[dict]]:
    """Transform each source at most once, retaining its range even for multiline replacements."""
    used, pieces, rows = set(), [], []
    offset = 0
    for source, word in extra_parts(text, managed):
        value = word
        if rules:
            value, changed = rules.literal_replacement(word, "lora" if source == "lora" else "positive", profile)
            used.update(changed)
        pieces.append(value)
        if value:
            rows.append({"source": source, "raw": word, "text": value, "start": offset, "end": offset + len(value)})
        offset += len(value) + 1
    return "\n".join(pieces), used, rows


def record_extra(recipe: dict, authored: dict, profile: str, rules) -> None:
    extra = recipe["extra_prompt"]
    if not extra:
        return
    managed = authored.get("lora_managed_triggers", [])
    # The outer trim is part of the card recipe even with whitespace cleanup disabled.
    raw = authored.get("extra_prompt", extra).strip()
    if rules:
        expected, _, rows = rules.card_extra(raw, managed, profile)
    else:
        expected, _, rows = render_extra(raw, managed, profile)
    if expected != extra:
        # An external caller may supply already-processed text without its authored inputs.
        return
    offset = len(recipe["final_prompt"]) - len(extra)
    for row in rows:
        row["start"] += offset
        row["end"] += offset
    recipe["trigger_sources"].extend(rows)


def entry_sources(actors: list[dict]):
    for index, actor in enumerate(actors, 1):
        for source, field in (("character", "character"), ("clothing", "outfit")):
            item = actor[field]
            if source == "clothing" and (item.get("original") or not actor.get("wardrobe", {}).get("used_clothing")):
                continue
            for raw, text in zip(item.get("confirmed_triggers", ()), item.get("effective_triggers", ()), strict=True):
                if text:
                    yield {"source": source, "actor": index, "entry_id": item.get("id"), "raw": raw, "text": text}


def supplement(recipe: dict, body: str, extra: str) -> str:
    """Use the actual projection for each actor. Share a single supplemental word across actors."""
    rows = list(entry_sources(recipe["actors"]))
    words = dict.fromkeys(row["text"] for row in rows)
    missing = dict.fromkeys(word for word in words if occurrence(body, word) < 0 and occurrence(extra, word) < 0)
    text = "\n".join(filter(None, (body, ", ".join(missing), extra)))
    positions = {word: occurrence(text, word) for word in words}
    for row in rows:
        start = positions[row["text"]]
        row.update(start=start, end=start + len(row["text"]), supplemented=row["text"] in missing)
    recipe["trigger_sources"] = rows
    return text
