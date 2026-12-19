"""Deterministic, batch-local draws from pools identified by stable item IDs."""

from __future__ import annotations

import hashlib
import json
import random
import copy
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TypeVar


MAX_AVOID_RECENT = 500
MAX_BAG_WINDOW = 5
DRAW_ALGORITHM = 1
T = TypeVar("T")


def recent_window_size(candidate_count: int) -> int:
    return 0 if candidate_count <= 1 else max(1, min(MAX_BAG_WINDOW, candidate_count // 5))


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
    candidates: Sequence[T], *, key: Callable[[T], str], weights: Mapping[str, int] | None = None,
    session_seed: int, signature: str, round_index: int, scope: str = "",
) -> list[T]:
    ordered = sorted(candidates, key=key)
    rng = random.Random(derive_seed(session_seed, f"{scope}|{signature}", round_index))
    if weights and any(weights.get(key(item), 1) != 1 for item in ordered):
        ordered.sort(key=lambda item: rng.random() ** (1 / weights.get(key(item), 1)), reverse=True)
    else:
        rng.shuffle(ordered)
    return ordered


@dataclass
class _Bag:
    signature: str
    recent: deque[str]
    order: list[str] = field(default_factory=list)
    cursor: int = 0
    round: int = 0
    last_id: str | None = None


def _counter(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("抽取位置无效")
    return value


def _ids(values: list) -> list[str]:
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        raise ValueError("抽取标识无效")
    return list(values)


def _window(value: dict) -> deque[str]:
    size = _counter(value["window"])
    ids = _ids(value["ids"])
    if len(ids) > size or size > MAX_AVOID_RECENT:
        raise ValueError("避重窗口无效")
    return deque(ids, maxlen=size)


class DrawSession:
    def __init__(
        self, *, session_seed: int, recent: Mapping[str, Sequence[str]] | None = None,
        previous_ids: Mapping[str, str] | None = None,
    ) -> None:
        self.session_seed = session_seed
        self._initial_recent = recent or {}
        self._previous_ids = dict(previous_ids or {})
        self._updates: dict[str, deque[str]] = {}
        self._states: dict[str, _Bag] = {}
        self._last_draw: dict[str, dict] = {}

    def _state(self, scope: str, ids: Sequence[str], weights: Mapping[str, int] | None) -> _Bag:
        signature = stable_signature(ids, weights)
        state = self._states.get(scope)
        if state is None or state.signature != signature:
            state_key = f"{scope}|{signature}"
            recent = deque(self._initial_recent.get(state_key, ()), maxlen=recent_window_size(len(ids)))
            recent.extend(self._updates.get(state_key, ()))
            # A history reroll should start with a different item when its source is still eligible.
            last_id = self._previous_ids.pop(scope, None) or (recent[-1] if recent else None)
            state = _Bag(signature, recent, last_id=last_id)
            self._states[scope] = state
        return state

    def _start_round(self, scope: str, state: _Bag, ids: Sequence[str], weights: Mapping[str, int] | None) -> None:
        if state.order:
            return
        order = ordered_items(
            ids, key=str, weights=weights, session_seed=self.session_seed,
            signature=state.signature, round_index=state.round, scope=scope,
        )
        # Defer recent IDs until they expire, retaining the complete round for larger group picks.
        if state.recent:
            last_position = {item: index for index, item in enumerate(state.recent)}
            order.sort(key=lambda item: last_position.get(item, -1))
        if len(order) > 1 and order[0] == state.last_id:
            order[0], order[1] = order[1], order[0]
        state.order = order

    def pick(
        self, candidates: Sequence[T], *, key: Callable[[T], str], scope: str = "",
        weights: Mapping[str, int] | None = None,
    ) -> T:
        if not candidates:
            raise ValueError("抽选候选不能为空")
        return self.take(candidates, 1, key=key, scope=scope, weights=weights)[0]

    def take(
        self, candidates: Sequence[T], count: int, *, key: Callable[[T], str],
        weights: Mapping[str, int] | None = None, scope: str = "", previous_order: Sequence[str] | None = None,
    ) -> list[T]:
        by_id = {key(item): item for item in candidates}
        if not 0 <= count <= len(by_id):
            raise ValueError("抽取数量超出候选范围")
        ids = list(by_id)
        state = self._state(scope, ids, weights)
        chosen: list[str] = []
        previous = list(previous_order) if previous_order is not None else []
        while len(chosen) < count:
            if not state.order:
                self._start_round(scope, state, ids, weights)
                if chosen:
                    # Crossing a round inside one image: defer IDs already used by that image.
                    state.order.sort(key=set(chosen).__contains__)
            length = min(count - len(chosen), len(state.order) - state.cursor)
            if len(previous) == count and len(ids) > 1:
                prospective = chosen + state.order[state.cursor:state.cursor + length]
                # When drawing the whole pool, the last unused ID is already determined even across rounds.
                forced_last = (len(ids) == count and len(prospective) == count - 1
                               and prospective == previous[:-1]
                               and previous[-1] in by_id and previous[-1] not in prospective)
                if prospective == previous or forced_last:
                    if state.cursor + 1 == len(state.order):
                        # This tail cannot supply a different order. Consume it without recording a selection.
                        self.advance(scope, 1, selected_ids=[])
                        continue
                    index = state.cursor + max(0, length - 2)
                    state.order[index], state.order[index + 1] = state.order[index + 1], state.order[index]
            chosen.extend(state.order[state.cursor:state.cursor + length])
            self.advance(scope, length)
        return [by_id[item] for item in chosen]

    def permutation(
        self, candidates: Sequence[T], *, key: Callable[[T], str], scope: str = "",
        weights: Mapping[str, int] | None = None,
    ) -> list[T]:
        by_id = {key(item): item for item in candidates}
        ids = list(by_id)
        state = self._state(scope, ids, weights)
        self._start_round(scope, state, ids, weights)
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
                self._updates.setdefault(store_key, deque(maxlen=state.recent.maxlen)).extend(selected)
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

    def checkpoint(self) -> dict:
        """Save the inspected prefix as well as winners. A seed and count cannot reconstruct it."""
        def window(values):
            return {"window": values.maxlen, "ids": list(values)}

        return {
            "algorithm": DRAW_ALGORITHM, "seed": self.session_seed,
            "initial": {key: list(values) for key, values in self._initial_recent.items()},
            "previous": dict(self._previous_ids),
            "updates": {key: window(values) for key, values in self._updates.items()},
            "last": copy.deepcopy(self._last_draw),
            "bags": {scope: {
                "signature": state.signature, "round": state.round, "cursor": state.cursor,
                "order": list(state.order), "last_id": state.last_id, "recent": window(state.recent),
            } for scope, state in self._states.items()},
        }

    @classmethod
    def restore(cls, checkpoint: dict) -> DrawSession:
        try:
            if _counter(checkpoint["algorithm"]) != DRAW_ALGORITHM:
                raise ValueError("抽取算法版本不支持，无法可靠续抽")
            initial = {key: _ids(ids) for key, ids in checkpoint["initial"].items()}
            previous = checkpoint["previous"]
            if not all(isinstance(item, str) for item in previous.values()):
                raise ValueError("历史抽取标识无效")
            session = cls(session_seed=_counter(checkpoint["seed"]), recent=initial, previous_ids=previous)
            session._updates = {key: _window(values) for key, values in checkpoint["updates"].items()}
            for scope, bag in checkpoint["bags"].items():
                order = _ids(bag["order"])
                cursor = _counter(bag["cursor"])
                last_id = bag["last_id"]
                signature = bag["signature"]
                if (not isinstance(signature, str) or len(signature) != 16
                        or not (last_id is None or isinstance(last_id, str))
                        or len(order) != len(set(order)) or cursor >= max(1, len(order))):
                    raise ValueError("抽取排列或游标无效")
                session._states[scope] = _Bag(signature, _window(bag["recent"]), order, cursor,
                                               _counter(bag["round"]), last_id)
            for scope, last in checkpoint["last"].items():
                if scope not in session._states or last["mode"] != "bag":
                    raise ValueError("抽取状态缺少对应排列")
                session._last_draw[scope] = {"mode": "bag", "round": _counter(last["round"]),
                                             "index": _counter(last["index"])}
            return session
        except (TypeError, KeyError, AttributeError) as error:
            raise ValueError("抽取进度格式无效，无法可靠续抽") from error

    def fork(self) -> DrawSession:
        """Try one recipe without consuming the batch's bags or recent history."""
        child = copy.copy(self)
        child._previous_ids = dict(self._previous_ids)
        # IDs are immutable. Copy just the containers this trial can change.
        child._states = {scope: _Bag(state.signature, state.recent.copy(), state.order.copy(),
                                     state.cursor, state.round, state.last_id)
                         for scope, state in self._states.items()}
        child._updates = {scope: values.copy() for scope, values in self._updates.items()}
        child._last_draw = dict(self._last_draw)
        return child

    def accept(self, child: DrawSession) -> None:
        self._states = child._states
        self._updates = child._updates
        self._last_draw = child._last_draw
        self._previous_ids = child._previous_ids

    def prefer_offset(self, scope: str, ids: Sequence[str], weights: Mapping[str, int], offset: int) -> None:
        """Offer a different unconsumed item, preserving the remainder of the weighted round."""
        if not offset or len(ids) < 2:
            return
        state = self._state(scope, ids, weights)
        self._start_round(scope, state, ids, weights)
        index = state.cursor + offset % (len(state.order) - state.cursor)
        state.order[state.cursor], state.order[index] = state.order[index], state.order[state.cursor]

    def recent_combinations(self, key: str, window: int) -> list[str]:
        previous = self._previous_ids.get("krea_cast.combination")
        values = [*self._initial_recent.get(key, ()), *self._updates.get(key, ())]
        if previous:
            values.insert(len(self._initial_recent.get(key, ())), previous)
        return values[-window:]

    def record_combination(self, key: str, signature: str, window: int) -> None:
        self._updates.setdefault(key, deque(maxlen=window)).append(signature)
