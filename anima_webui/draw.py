"""Deterministic, batch-local draws from pools identified by stable item IDs."""

from __future__ import annotations

import hashlib
import json
import random
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar


DRAW_MODES = ("bag", "uniform")
MAX_AVOID_RECENT = 500
T = TypeVar("T")


@dataclass(frozen=True)
class DrawPolicy:
    mode: str = "uniform"
    avoid_recent: int = 0
    weights: Mapping[str, int] = field(default_factory=dict)

    @classmethod
    def parse(cls, value: Any, *, path: str, default_mode: str = "uniform") -> DrawPolicy:
        if value is None:
            return cls(mode=default_mode)
        if not isinstance(value, dict):
            raise ValueError(f"{path} 参数必须是对象")
        if value.keys() - {"mode", "avoid_recent"}:
            raise ValueError(f"{path} 包含未知参数")
        mode = value.get("mode", default_mode)
        if mode not in DRAW_MODES:
            raise ValueError(f"{path}.mode 必须是 bag 或 uniform")
        avoid = value.get("avoid_recent", 0)
        if type(avoid) is not int or not 0 <= avoid <= MAX_AVOID_RECENT:
            raise ValueError(f"{path}.avoid_recent 必须在 0-{MAX_AVOID_RECENT} 之间")
        return cls(mode=mode, avoid_recent=avoid)

    def fingerprint(self) -> str:
        weights = json.dumps(self.weights, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return f"{self.mode}:{self.avoid_recent}:{weights}"


def stable_signature(ids: Sequence[str], weights: Mapping[str, int] | None = None) -> str:
    ordered = sorted(ids)
    # Escape separators so different ID collections cannot encode to identical bytes.
    payload = "\n".join(item.replace("\\", "\\\\").replace("\n", "\\n").replace("\0", "\\0") for item in ordered)
    if weights:
        effective = [(item, weights[item]) for item in ordered if weights.get(item, 1) != 1]
        if effective:
            payload += "\0" + json.dumps(effective, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def derive_seed(session_seed: int, signature: str, round_index: int) -> int:
    digest = hashlib.blake2b(f"{session_seed}:{signature}:{round_index}".encode(), digest_size=8)
    return int.from_bytes(digest.digest(), "big")


def ordered_items(
    candidates: Sequence[T], *, key: Callable[[T], str], policy: DrawPolicy,
    session_seed: int, signature: str, round_index: int,
) -> list[T]:
    if policy.mode == "uniform":
        return list(candidates)
    ordered = sorted(candidates, key=key)
    rng = random.Random(derive_seed(session_seed, signature, round_index))
    if any(policy.weights.get(key(item), 1) != 1 for item in ordered):
        ordered.sort(key=lambda item: rng.random() ** (1 / policy.weights.get(key(item), 1)), reverse=True)
    else:
        rng.shuffle(ordered)
    return ordered


@dataclass
class _Bag:
    signature: str
    fingerprint: str
    recent: deque[str]
    order: list[str] = field(default_factory=list)
    cursor: int = 0
    round: int = 0
    last_id: str | None = None


class DrawSession:
    def __init__(
        self, *, session_seed: int, recent: Mapping[str, Sequence[str]] | None = None,
        remember_repeat_seeds: bool = True, previous_ids: Mapping[str, str] | None = None,
    ) -> None:
        self.session_seed = session_seed
        self._remember_repeat_seeds = remember_repeat_seeds
        self._initial_recent = recent or {}
        self._previous_ids = dict(previous_ids or {})
        self._updates: dict[str, deque[str]] = {}
        self._states: dict[str, _Bag] = {}
        self._repeat: dict[tuple[str, int], tuple[list[str], dict | None]] = {}
        self._last_draw: dict[str, dict] = {}

    def _state(self, scope: str, ids: Sequence[str], policy: DrawPolicy) -> _Bag:
        signature = stable_signature(ids, policy.weights)
        fingerprint = policy.fingerprint()
        state = self._states.get(scope)
        if state is None or (state.signature, state.fingerprint) != (signature, fingerprint):
            state_key = f"{scope}|{signature}"
            recent = deque(self._initial_recent.get(state_key, ()), maxlen=policy.avoid_recent)
            recent.extend(self._updates.get(state_key, ()))
            # A history reroll should start with a different item when its source is still eligible.
            last_id = self._previous_ids.pop(scope, None) or (recent[-1] if recent else None)
            state = _Bag(signature, fingerprint, recent, last_id=last_id)
            self._states[scope] = state
        return state

    def _start_round(self, state: _Bag, ids: Sequence[str], policy: DrawPolicy, minimum_eligible: int) -> None:
        if state.order:
            return
        order = ordered_items(
            ids, key=str, policy=policy, session_seed=self.session_seed,
            signature=state.signature, round_index=state.round,
        )
        if policy.mode == "bag":
            # Keep every item in the round. Put recent items last when enough others remain.
            last_position = {item: index for index, item in enumerate(state.recent)}
            if last_position and sum(item not in last_position for item in order) >= minimum_eligible:
                # Older IDs leave the window first as the next round advances.
                order.sort(key=lambda item: last_position.get(item, -1))
            if len(order) > 1 and order[0] == state.last_id:
                order[0], order[1] = order[1], order[0]
        state.order = order

    def repeat_selection(
        self, candidates: Sequence[T], *, key: Callable[[T], str], scope: str,
        repeat_seed: int | None, choose: Callable[[], list[T]],
        accept_cached: Callable[[list[T]], bool] | None = None,
    ) -> list[T]:
        """Reuse a fixed seed's group while returning current candidate objects."""
        if repeat_seed is None or not self._remember_repeat_seeds:
            return choose()
        repeat_key = (scope, repeat_seed)
        previous = self._repeat.get(repeat_key)
        if previous is not None:
            ids, metadata = previous
            current = {key(item): item for item in candidates}
            if all(item in current for item in ids):
                cached = [current[item] for item in ids]
                if accept_cached is None or accept_cached(cached):
                    if metadata is not None:
                        self._last_draw[scope] = metadata
                    return cached
        chosen = choose()
        self._repeat[repeat_key] = ([key(item) for item in chosen], self._last_draw.get(scope))
        return chosen

    def pick(
        self, candidates: Sequence[T], *, key: Callable[[T], str], policy: DrawPolicy,
        scope: str = "", repeat_seed: int | None = None, minimum_eligible: int = 1,
    ) -> T:
        def choose() -> list[T]:
            by_id = {key(item): item for item in candidates}
            if not by_id:
                raise ValueError("抽选候选不能为空")
            ids = list(by_id)
            state = self._state(scope, ids, policy)
            self._start_round(state, ids, policy, minimum_eligible)
            chosen_id = state.order[state.cursor]
            self.advance(scope, 1)
            return [by_id[chosen_id]]

        return self.repeat_selection(candidates, key=key, scope=scope, repeat_seed=repeat_seed, choose=choose)[0]

    def take(
        self, candidates: Sequence[T], count: int, *, key: Callable[[T], str],
        policy: DrawPolicy, scope: str = "",
    ) -> list[T]:
        by_id = {key(item): item for item in candidates}
        if not 0 <= count <= len(by_id):
            raise ValueError("抽取数量超出候选范围")
        ids = list(by_id)
        state = self._state(scope, ids, policy)
        chosen: list[str] = []
        while len(chosen) < count:
            if not state.order:
                self._start_round(state, ids, policy, count)
                if chosen:
                    # Crossing a round inside one image: defer IDs already used by that image.
                    state.order.sort(key=set(chosen).__contains__)
            length = min(count - len(chosen), len(state.order) - state.cursor)
            chosen.extend(state.order[state.cursor:state.cursor + length])
            self.advance(scope, length)
        return [by_id[item] for item in chosen]

    def permutation(
        self, candidates: Sequence[T], *, key: Callable[[T], str], policy: DrawPolicy,
        scope: str = "", minimum_eligible: int = 1,
    ) -> list[T]:
        by_id = {key(item): item for item in candidates}
        ids = list(by_id)
        state = self._state(scope, ids, policy)
        self._start_round(state, ids, policy, minimum_eligible)
        return [by_id[item] for item in state.order[state.cursor:]]

    def advance(self, scope: str, count: int, *, selected_ids: Sequence[str] | None = None) -> None:
        """Consume the inspected prefix. Pose backtracking can omit rejected IDs from recent."""
        state = self._states[scope]
        end = state.cursor + count
        if count < 0 or end > len(state.order):
            raise ValueError("推进数量超出当前排列范围")
        selected = state.order[state.cursor:end] if selected_ids is None else selected_ids
        if selected:
            state.last_id = selected[-1]
            self._last_draw[scope] = {"mode": "bag", "round": state.round, "index": end - 1}
            if state.recent.maxlen:
                state.recent.extend(selected)
                store_key = f"{scope}|{state.signature}"
                # A later batch may choose a larger window. Keep the actual most recent draws.
                self._updates.setdefault(store_key, deque(maxlen=MAX_AVOID_RECENT)).extend(selected)
        state.cursor = end
        if end == len(state.order):
            state.round += 1
            state.cursor = 0
            state.order = []

    def last_draw(self, scope: str) -> dict | None:
        record = self._last_draw.get(scope)
        return dict(record) if record else None

    def recent_for(self, scope: str, signature: str) -> list[str]:
        state = self._states.get(scope)
        if state and state.signature == signature:
            return list(state.recent)
        return []

    def recent_updates(self) -> dict[str, list[str]]:
        return {store_key: list(ids) for store_key, ids in self._updates.items()}
