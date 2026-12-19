import json

import pytest

from anima_webui import krea_cast
from anima_webui.batch_inputs import BatchCatalog, relevant_recent
from anima_webui.draw import DrawSession, stable_signature
from test_krea_combinations import Library, config, draw


def reopen(session):
    return DrawSession.restore(json.loads(json.dumps(session.checkpoint())))


def test_skipped_first_candidate_and_inspected_positions_survive_every_reopen():
    pool = ["a", "b", "c", "d", "e", "f", "g"]
    scope = "pose"
    kwargs = {"scope": scope, "key": str}
    signature = stable_signature(pool)
    ordinary = DrawSession(session_seed=117, recent={f"{scope}|{signature}": ["a"]},
                           previous_ids={"other": "b"})
    order = ordinary.permutation(pool, **kwargs)
    ordinary.advance(scope, 3, selected_ids=order[1:3])
    resumed = reopen(ordinary)
    assert resumed.permutation(pool, **kwargs) == order[3:]
    assert order[0] not in resumed.recent_for(scope, signature)
    for index in range(25):
        trial = resumed.fork()
        assert trial.pick(pool, **kwargs) == ordinary.pick(pool, **kwargs)
        # Discard a trial and ensure the same proposal wins when the actual dispatch starts.
        assert resumed.pick(pool, **kwargs) == trial.checkpoint()["bags"][scope]["last_id"]
        assert resumed.checkpoint() == ordinary.checkpoint()
        if index % 2 == 0:
            resumed = reopen(resumed)
    assert resumed.pick(pool, key=str, scope="other") == ordinary.pick(pool, key=str, scope="other")


def test_weighted_cast_and_combination_history_survive_json_reopen():
    library = Library()
    library.people[0]["weight"] = 4
    library.motifs.append({**library.motifs[0], "id": "n", "weight": 3})
    cfg = config()
    source = krea_cast.prepare_sources(cfg, library, library)
    original = DrawSession(session_seed=0)
    resumed = reopen(original)
    for _ in range(24):
        sources = krea_cast.restore_sources(json.loads(json.dumps(source)), cfg, None)
        assert draw(cfg, source, original) == draw(cfg, sources, resumed)
        assert original.recent_updates() == resumed.recent_updates()
        resumed = reopen(resumed)


@pytest.mark.parametrize("kind", ["new_algorithm", "bad_cursor", "duplicate", "invalid_recent", "missing_bag"])
def test_corrupted_or_future_state_never_starts_a_fresh_draw(kind):
    session = DrawSession(session_seed=1)
    session.pick(list("abcdef"), key=str, scope="pose")
    checkpoint = session.checkpoint()
    bag = checkpoint["bags"]["pose"]
    if kind == "new_algorithm":
        checkpoint["algorithm"] = 999
    if kind == "bad_cursor":
        bag["cursor"] = len(bag["order"])
    if kind == "duplicate":
        bag["order"][0] = bag["order"][1]
    if kind == "invalid_recent":
        bag["recent"]["window"] = False
    if kind == "missing_bag":
        del checkpoint["bags"]["pose"]
    with pytest.raises(ValueError):
        DrawSession.restore(checkpoint)


def test_real_pose_backtracking_persists_the_inspected_prefix_not_only_selected_count():
    rows = [{"section": "pose", "id": str(index)} for index in range(8)]
    session = DrawSession(session_seed=8)
    order = session.permutation(rows, key=lambda row: row["id"], scope="pose")
    # The first candidate occupies both slots. Every other candidate needs one.
    order[0]["conflict_slots"] = ["body_pose", "hand_action"]
    for index, item in enumerate(order[1:]):
        item["conflict_slots"] = ["body_pose" if index % 2 else "hand_action"]
    catalog = BatchCatalog({"pose": rows})

    def sample(current):
        return catalog.resolve_selection("pose", {"mode": "all"}, 2, draw_session=current)

    assert sample(session) == order[1:3]
    assert session.checkpoint()["bags"]["pose"]["cursor"] == 3
    resumed = reopen(session)
    assert sample(resumed) == sample(session) == order[3:5]
    for _ in range(10):
        resumed = reopen(resumed)
        assert sample(resumed) == sample(session)


def test_progress_retains_only_the_needed_recent_window_and_no_unrelated_library_ids():
    records = [{"id": str(index)} for index in range(12)]
    key = "pose|" + stable_signature([item["id"] for item in records])
    history = {key: [str(index) for index in range(12)], "clothing|unrelated": ["irrelevant"]}
    assert relevant_recent(history, {"pose": records}, None) == {key: ["10", "11"]}
