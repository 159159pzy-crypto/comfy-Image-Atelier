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


def _key(value):
    return " ".join(value.strip().lower().replace("_", " ").split())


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
