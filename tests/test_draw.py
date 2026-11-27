import random

import pytest

from anima_webui.draw import DrawPolicy, DrawSession, ordered_items, stable_signature


BAG = DrawPolicy(mode="bag")
POOL = list("ABCDEFGHIJ")


def picks(session, pool=POOL, count=10, policy=BAG):
    return [session.pick(pool, key=str, policy=policy, scope="test") for _ in range(count)]


def test_bag_covers_every_candidate_once_per_round():
    for seed in range(40):
        result = picks(DrawSession(session_seed=seed), count=22)
        assert set(result[:10]) == set(result[10:20]) == set(POOL)
        assert result[9] != result[10] and result[19] != result[20]
        assert len(set(result[20:])) == 2


def test_bag_is_stable_for_same_seed_and_signature():
    assert picks(DrawSession(session_seed=42), count=31) == picks(DrawSession(session_seed=42), count=31)


def test_bag_ignores_candidate_input_order():
    original = picks(DrawSession(session_seed=42), count=22)
    for pool in (POOL[::-1], random.Random(1).sample(POOL, len(POOL))):
        assert picks(DrawSession(session_seed=42), pool, count=22) == original


def test_pool_change_rebuilds_and_never_crashes():
    session = DrawSession(session_seed=7)
    picks(session, count=3)
    assert set(picks(session, POOL + ["K"], 11)) == set(POOL + ["K"])
    assert set(picks(session, ["one"], 4)) == {"one"}


def test_repeat_seed_returns_same_item_without_advancing():
    pool = [{"id": id_, "text": id_.lower()} for id_ in POOL]
    session = DrawSession(session_seed=3)
    kwargs = {"key": lambda x: x["id"], "policy": BAG, "scope": "test"}
    first = session.pick(pool, repeat_seed=7, **kwargs)
    edited = [{**item, "text": "编辑"} for item in pool]
    for _ in range(5):
        assert session.pick(edited, repeat_seed=7, **kwargs) == {**first, "text": "编辑"}
        assert session.last_draw("test") == {"mode": "bag", "round": 0, "index": 0}
    assert session.pick(pool, repeat_seed=8, **kwargs)["id"] != first["id"]
    assert session.last_draw("test")["index"] == 1
    edited = [item for item in edited if item["id"] != first["id"]]
    assert session.pick(edited, repeat_seed=7, **kwargs) in edited


def test_avoid_recent_skips_recent_and_falls_back_when_all_recent():
    pool = POOL[:5]
    for size in (2, 5, 500):
        policy = DrawPolicy(mode="bag", avoid_recent=size)
        result = picks(DrawSession(session_seed=0), pool, count=10, policy=policy)
        assert set(result[:5]) == set(result[5:]) == set(pool)
        if size == 2:
            assert set(result[3:5]).isdisjoint(result[5:8])


def test_take_never_returns_duplicates_within_one_call():
    for avoid in (0, 1, 3, 500):
        session = DrawSession(session_seed=19)
        for count in (5, 5, 4, 3, 5, 2, 3, 5):
            taken = session.take(POOL[:5], count, key=str, policy=DrawPolicy("bag", avoid))
            assert len(taken) == len(set(taken)) == count


def test_avoid_recent_large_window_expires_in_draw_order():
    pool = POOL[:5]
    for seed in range(20):
        result = picks(DrawSession(session_seed=seed), pool, count=30, policy=DrawPolicy("bag", 4))
        for index, chosen in enumerate(result):
            assert chosen not in result[max(0, index - 4):index]


def test_signature_is_stable_across_processes():
    assert stable_signature(list("EDCBA")) == "28eaa03fd4aebf05"
    assert stable_signature(POOL, {"C": 3, "A": 2}) == stable_signature(POOL[::-1], {"A": 2, "C": 3})
    assert stable_signature(POOL, {"A": 2}) != stable_signature(POOL)


@pytest.mark.parametrize(("value", "word"), [
    ([], "参数"), ({"mode": "x"}, "必须是 bag 或 uniform"), ({"avoid_recent": -1}, "0-500"),
    ({"avoid_recent": True}, "0-500"), ({"avoid_recent": 501}, "0-500"),
    ({"weights": {}}, "未知参数"), ({"other": 1}, "未知参数"),
])
def test_policy_parse_rejects_bad_values(value, word):
    with pytest.raises(ValueError, match=word):
        DrawPolicy.parse(value, path="pools.character.draw")
    assert DrawPolicy.parse(None, path="pool.draw", default_mode="bag") == BAG


def test_permutation_only_advances_checked_prefix_and_tracks_chosen_items():
    session = DrawSession(session_seed=4)
    kwargs = {"key": str, "policy": DrawPolicy("bag", 3), "scope": "pose", "minimum_eligible": 2}
    order = session.permutation(POOL, **kwargs)
    assert session.permutation(POOL[::-1], **kwargs) == order
    session.advance("pose", 4, selected_ids=[order[0], order[3]])
    assert session.permutation(POOL, **kwargs) == order[4:]
    assert session.recent_for("pose", stable_signature(POOL)) == [order[0], order[3]]
    session.advance("pose", 6, selected_ids=[])
    assert set(session.permutation(POOL, **kwargs)) == set(POOL)


def test_recent_state_only_exports_new_draws_for_merge():
    pool = POOL[:5]
    signature = stable_signature(pool)
    store_key = f"test|{signature}"
    imported = {store_key: ["A", "C", "B"]}
    session = DrawSession(session_seed=1, recent=imported)
    assert session.recent_updates() == {}
    result = picks(session, pool, count=1, policy=DrawPolicy("bag", 3))
    assert result[0] not in imported[store_key]
    assert session.recent_for("test", signature) == ["C", "B", *result]
    assert session.recent_updates() == {store_key: result}


def test_larger_window_in_next_batch_uses_actual_last_draws():
    pool = POOL[:5]
    session = DrawSession(session_seed=1)
    first = picks(session, pool, count=4, policy=DrawPolicy("bag", 1))
    next_batch = DrawSession(session_seed=1, recent=session.recent_updates())
    assert picks(next_batch, pool, count=1, policy=DrawPolicy("bag", 4))[0] not in first


def test_repeat_selection_returns_current_objects_and_preserves_cursor():
    session = DrawSession(session_seed=2)
    pool = [{"id": n} for n in POOL]
    def resolve(items):
        return session.repeat_selection(
            items, key=lambda item: item["id"], scope="test", repeat_seed=5,
            choose=lambda: session.take(items, 3, key=lambda item: item["id"], scope="test", policy=BAG),
        )
    initial = resolve(pool)
    assert resolve([{**item, "changed": True} for item in pool]) == [{**item, "changed": True} for item in initial]
    assert session.last_draw("test")["index"] == 2


def test_weights_prioritize_early_positions_and_preserve_coverage():
    pool = POOL[:3]
    weights = {"A": 8}
    signature = stable_signature(pool, weights)
    policy = DrawPolicy("bag", weights=weights)
    firsts = []
    for seed in range(100):
        order = ordered_items(pool, key=str, policy=policy, session_seed=seed, signature=signature, round_index=0)
        assert set(order) == set(pool)
        firsts.append(order[0])
    assert firsts.count("A") > 60
