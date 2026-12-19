"""Local wardrobe changes. Plan over garment categories, never pairs of catalog entries."""
from __future__ import annotations

from collections import Counter, defaultdict
from typing import NamedTuple

from .krea_combinations import ZONE_BITS, zone_mask


_BODY = ZONE_BITS["upper"] | ZONE_BITS["lower"]
_DRESS = ZONE_BITS["dress"]


def visible(mask: int) -> int:
    return mask | _BODY if mask & _DRESS else mask


def direct(outfit: dict) -> int:
    return zone_mask(zone for zone, values in outfit["zones"].items() if values)


class Layer(NamedTuple):
    """An indivisible clause can displace a zone without supplying an isolated crop of it."""
    supplied: int
    replaced: int

    def coverage(self, original: int) -> int:
        return visible((original & ~self.replaced) | self.supplied)


def layer(outfit: dict) -> Layer:
    mask = direct(outfit)
    claimed = visible(mask | zone_mask(outfit.get("inseparable_zones", [])))
    return Layer(mask, claimed | _DRESS if claimed & _BODY else claimed)


class Placement(NamedTuple):
    index: int
    person: int
    outfit: Layer


def plan(required: int, people: list[int], outfits: list[Layer], count: int, *,
         fixed_people: bool, fixed_clothes: bool) -> tuple[Placement, ...] | None:
    """Find at most six witnesses. Every remaining position accepts any unused source.

    Track fixed line positions and the per-round clothing supply separately. Taking
    a new jacket from the pool can remove an old dress *and its lower half*, so an
    independent union of the two pools would admit impossible combinations.
    """
    if fixed_people and fixed_clothes:
        for index, person in enumerate(people):
            required &= ~outfits[index % len(outfits)].coverage(person)
        return None if required else ()

    # Equivalent slots and records are interchangeable. Character IDs never
    # repeat. Clothes can repeat only after all candidates have been worn.
    slots = defaultdict(list)
    for index in range(count):
        group = (0 if fixed_clothes else index // len(outfits),
                 people[index] if fixed_people else None,
                 outfits[index % len(outfits)] if fixed_clothes else None)
        slots[group].append(index)
    population = Counter(people)
    clothes = Counter(outfits)
    used = Counter()
    options = defaultdict(list)
    for group in slots:
        _, person, garment = group
        for p in ([person] if fixed_people else sorted(population)):
            for outfit in ([garment] if fixed_clothes else sorted(clothes)):
                covers = outfit.coverage(p) & required
                for bit in ZONE_BITS.values():
                    if covers & bit:
                        options[bit].append((group, p, outfit, covers))
    for choices in options.values():
        choices.sort(key=lambda item: -item[-1].bit_count())

    def search(need: int, remaining: int):
        if not need:
            return ()
        if not remaining:
            return None
        # Prefer the rarest required part. Every decision removes at least one bit.
        bit = min((b for b in ZONE_BITS.values() if need & b), key=lambda b: len(options[b]))
        for group, person, outfit, covers in options[bit]:
            stock = (group[0], outfit)
            if (not slots[group] or (not fixed_people and not population[person])
                    or (not fixed_clothes and used[stock] >= clothes[outfit])):
                continue
            index = slots[group].pop()
            population[person] -= 1
            used[stock] += 1
            rest = search(need & ~covers, remaining - 1)
            if rest is not None:
                return (Placement(index, person, outfit), *rest)
            used[stock] -= 1
            population[person] += 1
            slots[group].append(index)
        return None

    return search(required, count)
