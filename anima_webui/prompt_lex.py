"""Token boundaries in authored tag lists. All offsets refer to the original string."""
import re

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


def artist_tags(value: str) -> list[str]:
    """Accept the artist field's adjacent @names, without splitting expressions."""
    result = []
    for token in split_tags(value):
        if any(char in token for char in (*PAIRS, *PAIRS.values(), *QUOTES, *QUOTES.values(), "\\")):
            result.append(token)
        else:
            result.extend(part for part in re.split(r"\s+(?=@)|(?<=\w)(?=@)", token) if part)
    return result
