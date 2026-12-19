"""Private generation inputs. Reopening a batch never opens today's catalog or rule files."""
from __future__ import annotations

import copy
import json

from . import krea_cast
from .catalog import PromptCatalog, SECTIONS, resolve_history_selection
from .draw import MAX_BAG_WINDOW, recent_window_size, stable_signature
from .entry_identity import digest
from .krea_combinations import COMBINATION_WINDOW
from .prompt_rules import PromptRuleStore
from .workflow import WorkflowError


class BatchCatalog(PromptCatalog):
    """Only the selection and assembly API of PromptCatalog, with no live files."""

    def __init__(self, records: dict[str, list[dict]]):
        self._items = {section: records.get(section, []) for section in SECTIONS}
        self._rebuild_index()


class BatchRules(PromptRuleStore):
    """A reopened batch has no writable rule store."""

    def __init__(self, profiles: dict):
        self.profiles = profiles
        for values in profiles.values():
            values["disabledBuiltins"] = set(values["disabledBuiltins"])


def freeze_candidates(catalog: PromptCatalog, settings: dict, regeneration: dict | None) -> dict:
    preserved = {}
    if (regeneration or {}).get("mode") == "content_redraw":
        # Resolve legacy trigger evidence once. A deleted live character must
        # never change a dimension the user elected to keep.
        fixed = regeneration.get("fixed_selection", {})
        preserved, issues = resolve_history_selection(fixed, settings, catalog)
        for section in fixed:
            if section in issues:
                raise WorkflowError(issues[section])
        regeneration["fixed_selection"] = preserved
    records = {}
    for section in SECTIONS:
        if section in preserved or not settings.get(f"random_{section}"):
            continue
        pool = settings.get("pools", {}).get(section, {})
        records[section] = [copy.deepcopy({key: value for key, value in item.items()
                                          if key not in ("cover", "preview")})
                            for item in catalog.selected_records(section, pool)]
    return records


def relevant_recent(recent: dict[str, list[str]], candidates: dict | None, cards) -> dict[str, list[str]]:
    """Avoid writing the global 512-pool cache into every image's durable progress."""
    if candidates is not None:
        selected = {}
        for section, rows in candidates.items():
            size = recent_window_size(len(rows))
            if size:
                key = section + "|" + stable_signature([row["id"] for row in rows])
                if key in recent:
                    selected[key] = recent[key][-size:]
        return selected
    if cards is None:
        return recent
    # Guided clothing draws may use a changing subset of this card pool.
    # Their bag windows are bounded by the same limit as the ordinary draw.
    selected = {key: values[-MAX_BAG_WINDOW:] for key, values in recent.items()
                if key.startswith("krea_cast.") and not key.startswith("krea_cast.combination|")}
    if cards.cache_key in recent:
        selected[cards.cache_key] = recent[cards.cache_key][-COMBINATION_WINDOW:]
    return selected


def encode(entry: dict, expected: dict[str, str]) -> tuple[str, str]:
    rules = entry["rules"]
    inputs = {name: entry[name] for name in ("settings", "seeds", "regeneration", "binding_snapshot",
                                             "cast_sources", "candidates", "resource_resolution")}
    settings = inputs["settings"]
    profile = settings["model_profile"]
    if rules is None:
        inputs["rules"] = None
    else:
        values = rules.profiles[profile]
        inputs["rules"] = {profile: {**values, "disabledBuiltins": sorted(values["disabledBuiltins"])}}
    inputs["input_revision"] = {
        "entries": expected,
        "candidates": digest([inputs["candidates"], inputs["cast_sources"]]),
        "rules": rules.revision(profile) if rules else None,
        "bindings": (inputs["binding_snapshot"] or {}).get("revision"),
    }
    refs = []
    if settings.get("workbench") == "single" and settings.get("generation_mode") == "img2img":
        refs.append(["input", settings["single"]["input_image_id"]])
    return (json.dumps(inputs, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            json.dumps(refs, separators=(",", ":")))


def decode(encoded: str) -> dict:
    inputs = json.loads(encoded)
    if inputs["rules"] is not None:
        inputs["rules"] = BatchRules(inputs["rules"])
    if inputs["cast_sources"] is not None:
        inputs["cast_sources"] = krea_cast.restore_sources(
            inputs["cast_sources"], inputs["settings"], inputs["rules"])
    return inputs
