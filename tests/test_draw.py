import random

import pytest

from anima_webui.draw import DrawSession, ordered_items, recent_window_size, stable_signature


POOL = list("ABCDEFGHIJ")


def picks(session, pool=POOL, count=10, scope="test"):
    return [session.pick(pool, key=str, scope=scope) for _ in range(count)]


def test_bag_covers_every_candidate_once_per_round():
    for seed in range(40):
        result = picks(DrawSession(session_seed=seed), count=22)
        assert set(result[:10]) == set(result[10:20]) == set(POOL)
        assert result[9] != result[10] and result[19] != result[20]
        assert len(set(result[20:])) == 2


def test_bag_ignores_candidate_input_order_and_reproduces_sequence():
    original = picks(DrawSession(session_seed=42), count=22)
    for pool in (POOL, POOL[::-1], random.Random(1).sample(POOL, len(POOL))):
        assert picks(DrawSession(session_seed=42), pool, count=22) == original


def test_scopes_with_identical_candidates_have_independent_reproducible_orders():
    def both(seed):
        session = DrawSession(session_seed=seed)
        return picks(session, scope="a"), picks(session, scope="b")
    sequences = [both(seed) for seed in range(10)]
    assert sequences == [both(seed) for seed in range(10)]
    assert any(first != second for first, second in sequences)
    # Advancing an unrelated scope never changes this one's cursor.
    assert sequences[0][1] == picks(DrawSession(session_seed=0), scope="b")


def test_pool_change_rebuilds_and_rehydrates_current_objects():
    session = DrawSession(session_seed=7)
    picks(session, count=3)
    assert set(picks(session, POOL + ["K"], 11)) == set(POOL + ["K"])
    for text in ("原文", "更新正文"):
        item = session.pick([{"id": "one", "text": text}], key=lambda row: row["id"], scope="test")
        assert item["text"] == text


@pytest.mark.parametrize(("count", "expected"), [
    (0, 0), (1, 0), (2, 1), (5, 1), (9, 1), (10, 2),
    (15, 3), (20, 4), (24, 4), (25, 5), (50000, 5),
])
def test_auto_window_counts_distinct_eligible_items(count, expected):
    assert recent_window_size(count) == expected
    if count:
        pool = [str(i) for i in range(count)]
        session = DrawSession(session_seed=2)
        # Duplicate copies must not widen either the window or the bag.
        session.take(pool * 2, min(6, count), key=str, scope="test")
        recent = session.recent_for("test", stable_signature(pool))
        assert len(recent) == len(set(recent)) == expected


def test_larger_window_expires_in_draw_order():
    pool = [str(i) for i in range(25)]
    for seed in range(10):
        result = picks(DrawSession(session_seed=seed), pool, count=75)
        for index, chosen in enumerate(result):
            assert chosen not in result[max(0, index - 5):index]


def test_take_never_returns_duplicates_within_one_call():
    session = DrawSession(session_seed=19)
    for count in (5, 5, 4, 3, 5, 2, 3, 5):
        taken = session.take(POOL[:5], count, key=str)
        assert len(taken) == len(set(taken)) == count


@pytest.mark.parametrize(("pool_size", "count", "offset"), [(2, 2, 0), (2, 2, 1), (3, 2, 2), (5, 5, 1), (10, 3, 8)])
def test_ordered_redraw_changes_only_a_complete_historical_match(pool_size, count, offset):
    pool = POOL[:pool_size]
    def draw(previous):
        session = DrawSession(session_seed=1)
        earlier = session.take(pool, offset, key=str, scope="test")
        chosen = session.take(pool, count, key=str, scope="test", previous_order=previous)
        window = recent_window_size(pool_size)
        assert session.recent_updates() == {f"test|{stable_signature(pool)}": (earlier + chosen)[-window:]}
        return chosen

    native = draw(None)
    assert draw(native) != native
    assert draw([*native[:-1], "deleted"]) == native


def test_signature_is_stable_across_processes():
    assert stable_signature(list("EDCBA")) == "28eaa03fd4aebf05"
    assert stable_signature(POOL, {"C": 3, "A": 2}) == stable_signature(POOL[::-1], {"A": 2, "C": 3})
    assert stable_signature(POOL, {"A": 2}) != stable_signature(POOL)


def test_permutation_only_advances_checked_prefix_and_tracks_chosen_items():
    session = DrawSession(session_seed=4)
    kwargs = {"key": str, "scope": "pose"}
    order = session.permutation(POOL, **kwargs)
    assert session.permutation(POOL[::-1], **kwargs) == order
    session.advance("pose", 4, selected_ids=[order[0], order[3]])
    assert session.permutation(POOL, **kwargs) == order[4:]
    assert session.recent_for("pose", stable_signature(POOL)) == [order[0], order[3]]
    session.advance("pose", 6, selected_ids=[])
    assert set(session.permutation(POOL, **kwargs)) == set(POOL)


def test_recent_persists_across_batches_and_uses_last_automatic_window():
    signature = stable_signature(POOL)
    store_key = f"test|{signature}"
    session = DrawSession(session_seed=1, recent={store_key: POOL})
    assert session.recent_updates() == {}
    actual = picks(session, count=4)
    assert set(actual).isdisjoint(POOL[-2:])
    assert session.recent_updates() == {store_key: actual[-2:]}
    next_session = DrawSession(session_seed=2, recent=session.recent_updates())
    assert set(picks(next_session, count=8)).isdisjoint(actual[-2:])


def test_reroll_previous_is_deferred_even_after_candidates_change():
    for seed in range(20):
        session = DrawSession(session_seed=seed, previous_ids={"test": "A"})
        assert picks(session, ["A", "B"], count=2) == ["B", "A"]
        single = DrawSession(session_seed=seed, previous_ids={"test": "A"})
        assert picks(single, ["A"], count=2) == ["A", "A"]


def test_weights_prioritize_early_positions_and_preserve_coverage():
    pool = POOL[:3]
    weights = {"A": 8}
    signature = stable_signature(pool, weights)
    firsts = []
    for seed in range(100):
        order = ordered_items(pool, key=str, weights=weights, session_seed=seed, signature=signature, round_index=0)
        assert set(order) == set(pool)
        firsts.append(order[0])
    assert firsts.count("A") > 60
