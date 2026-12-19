"""Recognize explicit semantic tags without interpreting the surrounding prose."""
import re

from .prompt_lex import split_tags, tag_spans

PERSON_TAGS = {
    "1girl", "2girls", "3girls", "4girls", "5girls", "multiple girls",
    "1boy", "2boys", "3boys", "4boys", "5boys", "multiple boys",
    "1other", "2others", "multiple people", "multiple persons", "solo",
    "no humans", "no human",
}
MOSS_PERSON_TAGS = PERSON_TAGS | {"1 person", "one person", *(f"{n} people" for n in range(2, 6)),
                                "1person", *(f"{n}people" for n in range(2, 6))}
QUALITY = {"masterpiece", "best quality", "great quality", "high quality", "normal quality", "low quality", "worst quality"}
META = {"highres", "absurdres", "lowres", "newest", "recent", "old", "safe", "general", "sensitive"}
PERSON_COUNT = re.compile(r"(?:\d+\+?|one|two|three|four|five|six|seven|eight|nine|ten|single|multiple|several|many)"
                          r"\s*(?:girls?|boys?|others?|people|persons?|men|women|adults?|children|humans?)")
_ANNOTATED_COUNT = re.compile(r"([1-9][0-9]?)\s*(girls?|boys?|others?|people|persons?|humans?)")


def _key(value):
    return " ".join(value.strip().lower().replace("_", " ").split())


def annotated_people(gender: str | None, tags: list[str]) -> tuple[int, int, int] | None:
    """Read only exact catalog annotations. Free text, character names and the
    number of selected IDs are not reliable evidence of a head count.
    """
    gender = _key(gender) if isinstance(gender, str) else ""
    known = {"1girl": "girl", "female": "girl", "1boy": "boy", "male": "boy"}.get(gender)
    counts = {}
    multiple = False
    values = tags if known else [*tags, gender]
    for value in values:
        tag = _key(value)
        if tag in {"no humans", "no human"}:
            return None
        if tag in {"solo", "one person", "single person"}:
            kind, count = "total", 1
        elif match := _ANNOTATED_COUNT.fullmatch(tag):
            label = match[2].removesuffix("s")
            kind = label if label in {"girl", "boy", "other"} else "total"
            count = int(match[1])
        elif tag.startswith("multiple ") and tag in PERSON_TAGS:
            multiple = True
            continue
        else:
            continue
        if counts.setdefault(kind, count) != count:
            return None
    if known and not any(key in counts for key in ("girl", "boy", "other")):
        counts[known] = 1
    female, male = counts.get("girl", 0), counts.get("boy", 0)
    labeled = female + male + counts.get("other", 0)
    total = counts.get("total", labeled)
    if not total or total < labeled or (multiple and total < 2) or (known and total == 1 and known not in counts):
        return None
    return total, female, male


def known_slot(raw):
    weighted = re.fullmatch(r"\(([^(),]+):[+-]?(?:\d+(?:\.\d*)?|\.\d+)\)", raw)
    if weighted:
        raw = weighted[1].strip()
    if re.fullmatch(r"@[\w\- ]+", raw):
        return "artist"
    tag = _key(raw)
    if tag in QUALITY:
        return "quality"
    if re.fullmatch(r"score[ -]?[1-9](?:[ -]up)?", tag):
        return "score"
    if tag in META or re.fullmatch(r"rating:\s*(?:general|safe|sensitive|questionable|explicit)", tag):
        return "meta"
    if re.fullmatch(r"(?:year )?(?:19|20)\d{2}", tag):
        return "year"
    return None


def is_person_tag(text, moss):
    normalized = _key(text)
    weight = re.fullmatch(r"\(([^(),]+):[+-]?(?:\d+(?:\.\d*)?|\.\d+)\)", normalized)
    count_tag = weight[1].strip() if weight else normalized
    return count_tag in (MOSS_PERSON_TAGS if moss else PERSON_TAGS) or bool(moss and PERSON_COUNT.fullmatch(count_tag))


def moss_parts(value: str, fixed_character: bool = False) -> list[str]:
    if not value:
        return []
    if fixed_character:
        return [value]
    if not re.search(r"""[.!?。！？]["'”’」』)]*[ \t\r]*$""", value, re.MULTILINE):
        return split_tags(value)
    # A recognized tag on a separate line is unambiguous. Keep all other
    # contiguous prose intact, including its internal commas and line breaks.
    result = []
    start = 0
    for left, right in tag_spans(value, "\r\n"):
        line = value[left:right]
        tags = split_tags(line)
        if tags and all(known_slot(tag) or is_person_tag(tag, True) for tag in tags):
            prose = value[start:left].strip()
            if prose:
                result.append(prose)
            result.extend(tags)
            start = right
    if not result:
        return [value]
    tail = value[start:].strip()
    if tail:
        result.append(tail)
    return result
