"""Bounded wardrobe coverage and identity for Krea/MOSS cast recipes."""

import hashlib
import json


ZONE_BITS = {zone: 1 << index for index, zone in enumerate(("upper", "lower", "dress", "legs", "shoes", "acc"))}
COMBINATION_WINDOW = 16
MAX_ATTEMPTS = 16


def digest(value) -> str:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.blake2b(payload, digest_size=16).hexdigest()


def item_identity(item: dict) -> str:
    if item.get("original"):
        return "original"
    if item.get("id"):
        return "id:" + str(item["id"])
    body = item.get("source_text", item.get("text", ""))
    if item.get("body_field") == "composition_text":
        body = item.get("composition_text", body)
    return "fixed:" + digest(body)


def combination_signature(recipe: dict) -> str:
    pairs = sorted((item_identity(actor["character"]), item_identity(actor["outfit"])) for actor in recipe["actors"])
    motif = recipe.get("motif") or {}
    motif_id = "off" if recipe.get("motif_source_mode") == "off" else item_identity(motif)
    return digest([pairs, motif_id])


def zone_mask(zones) -> int:
    return sum(ZONE_BITS.get(zone, 0) for zone in set(zones))


def outfit_mask(outfit: dict) -> int:
    zones = {zone for zone, values in outfit.get("zones", {}).items() if values}
    if "dress" in zones:
        zones.update(("upper", "lower"))
    return zone_mask(zones)


def _cover_options(masks: set[int], required: int, count: int) -> dict[int, tuple[int, ...]]:
    # Six zones bound this table to 64 entries, regardless of catalog size.
    options = {0: ()}
    for mask in sorted(masks):
        part = mask & required
        if not part:
            continue
        for covered, witnesses in list(options.items()):
            combined = covered | part
            if len(witnesses) < count and (combined not in options or len(options[combined]) > len(witnesses) + 1):
                options[combined] = (*witnesses, mask)
    return options


def coverage_plan(required: int, fixed: int, people_masks: set[int], clothing_masks: set[int], count: int):
    """Return a feasible set of distinct source masks for each axis without enumerating outfits × people."""
    need = required & ~fixed
    if not need:
        return ((), ())
    people = _cover_options(people_masks, need, count)
    clothes = _cover_options(clothing_masks, need, count)
    matches = ((persons, outfits) for pm, persons in people.items() for om, outfits in clothes.items()
               if (pm | om) == need)
    return min(matches, key=lambda plan: len(plan[0]) + len(plan[1]), default=None)
