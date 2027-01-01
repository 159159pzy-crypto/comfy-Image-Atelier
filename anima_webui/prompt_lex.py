"""Token boundaries in authored tag lists. All offsets refer to the original string."""
import re
from collections.abc import Iterable

PAIRS = {"(": ")", "[": "]", "{": "}"}
QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』"}
DELIMITERS = frozenset(",，､\r\n")


def tag_spans(value: str, delimiters=DELIMITERS) -> list[tuple[int, int]]:
    spans = []
    stack = []
    escaped = False
    quote_end = -1
    start = 0
    for i, char in enumerate(value):
        if i <= quote_end:
            continue
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char in QUOTES and not (
            char == "'" and i and (value[i - 1].isalnum() or value[i - 1] == "_")
        ):
            j = i + 1
            while j < len(value):
                if value[j] == "\\":
                    j += 2
                    continue
                if value[j] == QUOTES[char]:
                    quote_end = j
                    break
                j += 1
        if char in PAIRS:
            stack.append(PAIRS[char])
        elif stack and char == stack[-1]:
            stack.pop()
        elif not stack and char in delimiters:
            spans.append((start, i))
            start = i + 1
    spans.append((start, len(value)))
    trimmed = []
    for start, end in spans:
        while start < end and value[start].isspace():
            start += 1
        while start < end and value[end - 1].isspace():
            end -= 1
        if start < end:
            trimmed.append((start, end))
    return trimmed


def split_tags(value: str) -> list[str]:
    return [value[start:end] for start, end in tag_spans(value)]


_artist_triggers: frozenset[str] = frozenset()


def register_artist_triggers(triggers: Iterable[str]) -> None:
    """Protect the current directory's literal @ signs from legacy adjacency splitting."""
    global _artist_triggers
    _artist_triggers = frozenset(name.casefold() for name in triggers if "@" in name)


def prefixed_artist(token: str) -> str:
    weight = re.fullmatch(r"\((.*):(-?\d+(?:\.\d+)?)\)", token, re.DOTALL)
    if weight:
        return f"({prefixed_artist(weight[1].strip())}:{weight[2]})"
    if token.startswith("@"):
        token = token[1:].strip()
    elif token.lower().startswith("by "):
        token = token[3:].strip()
    return "@" + token if token else ""


def artist_tags(value: str) -> list[str]:
    """Accept the artist field's adjacent @names, without splitting expressions."""
    result = []
    known = _artist_triggers
    for token in split_tags(value):
        if any(char in token for char in (*PAIRS, *PAIRS.values(), *QUOTES, *QUOTES.values(), "\\")):
            result.append(token)
        else:
            start = 0
            for match in re.finditer(r"\s+(?=@)|(?<=\w)(?=@)", token):
                if match.start() <= start:
                    continue
                # Check complete triggers first, including one followed by an
                # adjacent legacy tag. Never trim the second @ of e.g. @@est@.
                offset = start + (1 if token[start] == "@" else
                                  3 if token[start:start+3].lower() == "by " else 0)
                if any(offset + len(name) > match.start()
                       and token[offset:offset+len(name)].casefold() == name
                       and (offset + len(name) == len(token) or token[offset+len(name)] in "@ \t")
                       for name in known):
                    continue
                result.append(token[start:match.start()])
                start = match.end()
            result.append(token[start:])
    return result
