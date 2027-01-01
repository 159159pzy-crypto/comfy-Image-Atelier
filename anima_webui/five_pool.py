"""Compile fixed and sampled five-pool content into the exact encoder text."""
from __future__ import annotations

import copy
from collections import Counter, defaultdict

from .pool_definitions import BUILTINS, LEGACY_SECTIONS, sections_for
from .catalog import compose_people_tags, moss_character_tags, normalize_text, split_prompt
from .character_classification import comparison_key
from .model_profiles import uses_moss_tag_pool
from .prompt_lex import artist_tags, prefixed_artist, tag_spans
from .five_pool_tags import annotated_people, is_person_tag, known_slot, moss_parts

MOSS_ORDER = ("quality", "score", "meta", "year", "character", "series", "artist", "general")


def _slot(source, raw, moss, identity):
    if not moss:
        return source
    if identity:
        return identity
    return "artist" if source == "artist" else known_slot(raw) or "general"


def has_empty_snapshot(assembly):
    return (isinstance(assembly, dict) and assembly.get("version") == 1 and
            isinstance(assembly.get("fragments"), list) and not any(
                row.get("emitted") and row.get("text") for row in assembly["fragments"] if isinstance(row, dict)))


def render(assembly):
    parts = []
    for row in assembly["fragments"]:
        if row["emitted"]:
            if parts:
                parts.append(row.get("leading", assembly.get("separator", ", ")))
            parts.append(row["text"])
    return assembly.get("prefix", "") + "".join(parts) + assembly.get("suffix", "")


def recover_legacy(settings, restored, positive, lora_words=()):
    """Attribute only verifiable tokens. Unclaimed literals retain their exact positions."""
    if not positive:
        return {}, {}
    owners = defaultdict(set)
    claimed = Counter()
    for section, entries in restored.items():
        for item in entries:
            for tag in split_prompt(item.get("prompt")):
                owners[normalize_text(tag)].add(section)
                claimed[normalize_text(tag)] += 1
    for source, field in [("artist", "manual_artist"), ("quality", "quality_prompt"), ("extra", "extra_prompt"),
                          *((key, "fixed_" + key) for key in sections_for(settings) if not settings.get("random_" + key))]:
        for tag in split_prompt(settings.get(field)):
            owners[normalize_text(tag)].add(source)
    for tag in lora_words:
        owners[normalize_text(tag)].add("lora")
    moss = uses_moss_tag_pool(settings)
    counts = (moss_character_tags(restored.get("character", [])) if moss else
              compose_people_tags(settings.get("female_count", 0), settings.get("male_count", 0)))
    for tag in counts:
        owners[normalize_text(tag)].add("people")
    spans = tag_spans(positive)
    occurrences = Counter(normalize_text(positive[start:end]) for start, end in spans)
    found = set()
    fragments = []
    issues = {}
    for n, (start, end) in enumerate(spans):
        text = positive[start:end]
        key = normalize_text(text)
        sources = owners.get(key, set())
        extra_occurrence = occurrences[key] > max(1, claimed[key])
        drawn = {s for s in sources.intersection(restored) if settings.get("random_" + s)}
        if len(sources) > 1 or extra_occurrence:
            for section in sorted(drawn):
                issues[section] = "旧提示词有相同片段，无法确认此维度的归属，请同时重抽此维度"
        found.add(key)
        source = next(iter(sorted(sources)), "extra")
        if not sources and moss and settings.get("random_character") and is_person_tag(text, True):
            source = "people"
        row = {"source": source, "slot": _slot(source, text, moss, None), "raw": text,
               "text": text, "emitted": True, "legacy_position": n}
        if len(drawn) > 1:
            row["shared_sources"] = sorted(drawn)
        if drawn and (sources - drawn or extra_occurrence):
            # At least one possible owner cannot be redrawn. Retaining or
            # removing the entire literal could silently alter fixed input.
            row["unresolved_fixed"] = True
        if n:
            row["leading"] = positive[spans[n - 1][1]:start]
        fragments.append(row)
    for key, sources in owners.items():
        if key not in found:
            for section in sources.intersection(restored):
                issues[section] = "此维度的旧快照与实际提示词不一致，请同时重抽此维度"
    assembly = {"version": 1, "model_profile": settings.get("model_profile", "anima"), "rule_revision": "",
                "legacy_order": True, "fragments": fragments, "separator": ", ",
                "prefix": positive[:spans[0][0]] if spans else "", "suffix": positive[spans[-1][1]:] if spans else ""}
    return assembly, issues


def _source_order(sections):
    return ("quality", "artist", "people", *sections, "extra", "lora")


def _order_rows(fragments, moss, sections):
    sources = {name: i for i, name in enumerate(_source_order(sections))}
    slots = {name: i for i, name in enumerate(MOSS_ORDER)} if moss else sources
    fragments.sort(key=lambda row: (slots[row["slot"]], sources[row["source"]]))


def append_loras(resolved, words, rules, *, automatic=False, frozen_words=None):
    assembly = resolved["assembly"]
    profile = assembly["model_profile"]
    moss = profile == "moss_image"
    fragments = assembly["fragments"]
    seen = {word.casefold() for row in fragments if row["emitted"] for word in
            ([row["text"], *split_prompt(row["text"])] if row.get("verbatim") else [row["text"]])}
    count_from_draw = moss and any(row["source"] == "people" and row["emitted"] for row in fragments)
    pairs = frozen_words if frozen_words is not None else [
        {"raw": word, "text": rules.normalize_text(word, "lora", model_profile=profile)[0] if rules else word}
        for word in words]
    assembly["automatic_lora_words" if automatic else "manual_lora_words"] = copy.deepcopy(pairs)
    for pair in pairs:
        word, text = pair["raw"], pair["text"]
        if text and text.casefold() not in seen and not (count_from_draw and is_person_tag(text, moss)):
            seen.add(text.casefold())
            fragments.append({"source": "lora", "slot": _slot("lora", text, moss, None), "scope": "lora",
                              "automatic": automatic, "raw": word, "text": text, "emitted": True})
    if pairs and not assembly.get("legacy_order"):
        _order_rows(fragments, moss, assembly.get("pool_order", LEGACY_SECTIONS))
    resolved["full_prompt"] = resolved["composer_prompt"] = render(assembly)


def _anima_people(settings, characters):
    female, male = settings.get("female_count", 0), settings.get("male_count", 0)
    if female or male:
        return compose_people_tags(female, male), {
            "source": "manual", "count": female + male, "female": female, "male": male}
    if not settings.get("random_character") or not characters:
        if settings.get("fixed_character", "").strip():
            return [], {"source": "fixed", "reason": "固定角色文本未自动补人数"}
        return [], {"source": "none"}
    total = 0
    for item in characters:
        annotation = annotated_people(item.get("gender"), split_prompt(item.get("tags")))
        if annotation is None:
            return [], {"source": "unknown", "reason": "角色人数标注不足或冲突，未自动补人数"}
        count, women, men = annotation
        total += count
        female += women
        male += men
    summary = {"source": "draw", "count": total}
    if total != female + male:
        return ["1 person" if total == 1 else f"{total} people"], summary
    return compose_people_tags(female, male), {**summary, "female": female, "male": male}


def compile_selection(catalog, settings, selected, rules, preserved, previous, redraw):
    moss = uses_moss_tag_pool(settings)
    profile = "moss_image" if moss else "anima"
    composition = None
    if moss:
        people = moss_character_tags(selected["character"]) if settings.get("random_character") else []
    else:
        people, composition = _anima_people(settings, selected["character"])
    protected = settings.get("lora_managed_triggers", [])
    fragments = []
    sections = sections_for(settings)
    snapshots = {section: [] for section in sections}

    def add(source, raw, *, item=None, identity=None, authored=False, frozen=False):
        if not raw:
            return
        authored = authored or moss and len(moss_parts(raw)) == 1 and len(split_prompt(raw)) > 1
        text = raw
        if rules is not None and not frozen:
            field = "manual_artist" if source == "artist" else source
            text, _ = rules.five_pool_part(raw, field, profile, protected, verbatim=authored)
        elif moss and source == "artist" and not frozen:
            text = prefixed_artist(raw)
        count_conflict = (not authored and source != "people" and people and (moss or source == "character")
                          and is_person_tag(text, True))
        if not text or count_conflict:
            return
        row = {"source": source, "slot": _slot(source, text, moss, identity), "raw": raw, "text": text,
               "emitted": True}
        if item is not None and item.get("id"):
            row["item_id"] = item["id"]
        if authored:
            row["verbatim"] = True
        fragments.append(row)

    def parts(value):
        return moss_parts(value or "") if moss else split_prompt(value)
    for source, values in (("quality", parts(settings.get("quality_prompt"))),
                           ("artist", artist_tags(settings.get("manual_artist") or "")), ("people", people)):
        for value in values:
            add(source, value)
    for section in sections:
        if not settings.get("random_" + section):
            fixed = settings.get("fixed_" + section, "")
            verbatim = moss and section == "character"
            for value in ([fixed] if verbatim else parts(fixed)):
                add(section, value, identity="character" if verbatim else None, authored=verbatim)
            continue
        for item in selected[section]:
            frozen = section in preserved
            snapshot = copy.deepcopy(item) if frozen else catalog.public_item(item)
            snapshot["snapshot_version"] = 2
            values = (split_prompt(item.get("prompt")) if frozen else
                      catalog.prompt_parts(item, section, settings.get("character_detail", "trigger_tags")))
            if moss and not frozen and section != "character":
                # Use the original source for sentence-like catalog records too.
                original = item.get("prompt") or ""
                if len(moss_parts(original)) == 1 and len(split_prompt(original)) > 1:
                    values = [original]
            triggers = {normalize_text(token) for token in split_prompt(item.get("trigger"))}
            series = comparison_key(str(item.get("copyright") or ""))
            start = len(fragments)
            for value in values:
                key = normalize_text(value)
                identity = None
                if section == "character" and key in triggers:
                    identity = "series" if comparison_key(value) == series else "character"
                add(section, value, item=item, identity=identity, frozen=frozen)
            if not frozen:
                snapshot["prompt"] = ", ".join(row["text"] for row in fragments[start:])
                if item.get("trigger"):
                    snapshot["trigger"] = [row["text"] for row in fragments[start:]
                                           if normalize_text(row["raw"]) in triggers]
            snapshots[section].append(snapshot)
    for value in parts(settings.get("extra_prompt")):
        add("extra", value)

    # Frozen rows carry their original casing, punctuation and position.
    # Only the redrawn dimensions and their dependent people/LoRA rows are replaced.
    replaced = set(redraw)
    if "character" in replaced and (composition is None or composition["source"] != "manual"):
        replaced.add("people")
    frozen_ids = set()
    if previous:
        kept = [copy.deepcopy(row) for row in previous["fragments"] if row["source"] not in replaced
                and not ("character" in replaced and row["source"] == "lora" and row.get("automatic", True))]
        fresh = [row for row in fragments if row["source"] in replaced]
        fragments = kept + fresh
        frozen_ids = {id(row) for row in kept}
    _order_rows(fragments, moss, sections)
    if previous and previous.get("legacy_order"):
        anchors = {}
        for index, row in enumerate(previous["fragments"]):
            for source in row.get("shared_sources", [row["source"]]):
                anchors.setdefault(source, index)
        assigned = set()
        for row in fragments:
            position = row.setdefault("legacy_position", anchors.get(row["source"], len(previous["fragments"])))
            if position < len(previous["fragments"]) and position not in assigned:
                assigned.add(position)
                original = previous["fragments"][position]
                if "leading" in original:
                    row.setdefault("leading", original["leading"])
        fragments.sort(key=lambda row: row["legacy_position"])
        for index, row in enumerate(fragments):
            row["legacy_position"] = index
    dedup = not moss and (rules is None or "deduplicate" not in rules.disabled_builtins)
    seen = {row["text"].casefold() for row in fragments if id(row) in frozen_ids and row["emitted"]}
    for row in fragments:
        if id(row) in frozen_ids or row.get("verbatim"):
            continue
        key = row["text"].casefold()
        if dedup and key in seen:
            row["emitted"] = False
        seen.add(key)
    # A deduplicated frozen row can lose its only visible copy when the
    # original owner is redrawn. Restore one copy at its own saved position.
    for row in fragments:
        if id(row) in frozen_ids and not row["emitted"]:
            key = row["text"].casefold()
            if key not in seen:
                row["emitted"] = True
                seen.add(key)
    separator = "," if not moss and rules and "format-separators" in rules.disabled_builtins else ", "
    revision = rules.revision(profile) if rules else ""
    revisions = {source: revision for source in _source_order(sections)}
    if previous:
        revisions.update({source: rev for source, rev in previous.get("rules_by_source", {}).items()
                          if source not in replaced})
    assembly = {"version": 1, "model_profile": profile, "rule_revision": revision, "rules_by_source": revisions,
                "separator": previous.get("separator", separator) if previous else separator, "fragments": fragments}
    if sections != BUILTINS and sections != LEGACY_SECTIONS:
        assembly["pool_order"] = list(sections)
    if previous and previous.get("legacy_order"):
        assembly.update({key: previous[key] for key in ("legacy_order", "prefix", "suffix")})
    if moss:
        source = ("draw" if selected["character"] else "fixed" if settings.get("fixed_character", "").strip() else "none")
        snapshots["moss_people"] = [{"source": source, **({"count": len(selected["character"])} if source == "draw" else {})}]
    elif composition is not None:
        # A pose-only redraw must not infer a new count from an older character
        # snapshot, even if a current catalog entry has richer annotations.
        if previous and "character" not in replaced:
            composition = previous.get("anima_people")
        if composition:
            assembly["anima_people"] = copy.deepcopy(composition)
            snapshots["anima_people"] = [copy.deepcopy(composition)]
    text = render(assembly)
    return {"full_prompt": text, "composer_prompt": text, "selected": snapshots, "assembly": assembly}
