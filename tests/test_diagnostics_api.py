"""API tests for the corrected no-solution explanation and lock diagnostics."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client():
    app = create_app(":memory:")
    with TestClient(app) as test_client:
        yield test_client


def make_prop(c, name):
    r = c.post("/api/props", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def make_shot(c, label=None):
    r = c.post("/api/shots", json={"label": label})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def make_take(c, shot_id, label=None):
    r = c.post(f"/api/shots/{shot_id}/takes", json={"label": label})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def set_record(c, shot_id, take_id, prop_id, head, tail, changeable=False):
    r = c.put(
        f"/api/shots/{shot_id}/takes/{take_id}/props/{prop_id}",
        json={"head": head, "tail": tail, "changeable": changeable},
    )
    assert r.status_code == 200, r.text
    return r


def _build_conflict_scene(client):
    """3 shots: cut 1→2 connects on 桌上, cut 2→3 connects on 手里."""
    cup = make_prop(client, "杯子")
    s1, s2, s3 = make_shot(client), make_shot(client), make_shot(client)
    t1 = make_take(client, s1)
    t2, t3 = make_take(client, s2), make_take(client, s2)
    t4 = make_take(client, s3)
    set_record(client, s1, t1, cup, "桌上", "桌上")
    set_record(client, s2, t2, cup, "桌上", "桌上")
    set_record(client, s2, t3, cup, "手里", "手里")
    set_record(client, s3, t4, cup, "手里", "手里")
    return cup, (s1, s2, s3), (t1, t2, t3, t4)


def test_get_scene_explains_global_conflict_with_witness(client):
    cup, (s1, s2, s3), (t1, t2, t3, t4) = _build_conflict_scene(client)
    scene = client.get("/api/scene").json()
    plan = scene["plan"]
    assert plan["feasible"] is False
    assert plan["selection"] is None
    reason = next(r for r in plan["reasons"] if r["code"] == "NO_GLOBAL_SELECTION")
    witness = reason["segment_witness"]
    assert (witness["start_position"], witness["end_position"]) == (1, 3)
    assert witness["middle_shot_position"] == 2

    left_labels = {o["middle_take"]["take_label"] for o in witness["left_finishing_takes"]}
    right_labels = {o["middle_take"]["take_label"] for o in witness["right_finishing_takes"]}
    assert left_labels == {"2A"}
    assert right_labels == {"2B"}
    assert left_labels.isdisjoint(right_labels)

    # Each side carries a full side-run selection including the middle shot.
    for option in witness["left_finishing_takes"]:
        assert [i["shot_position"] for i in option["selection"]] == [1, 2]
        chain = option["selection"]
        for a, b in zip(chain, chain[1:]):
            assert a["tail_states"] == b["head_states"]
    for option in witness["right_finishing_takes"]:
        assert [i["shot_position"] for i in option["selection"]] == [2, 3]
        chain = option["selection"]
        for a, b in zip(chain, chain[1:]):
            assert a["tail_states"] == b["head_states"]


def test_rejected_lock_diagnoses_with_candidate_and_keeps_scene_unchanged(client):
    cup, (s1, s2, s3), (t1, t2, t3, t4) = _build_conflict_scene(client)

    # No lock can be accepted inside an intrinsically unsolvable scene, so
    # the first attempt is already rejected — but the payload must still name
    # the trial take and return the kept (empty-lock) whole-scene plan.
    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2})
    assert r.status_code == 409, r.text
    payload = r.json()
    assert payload["changed"] is False
    reason = payload["reason"]
    assert reason["code"] == "LOCK_WOULD_BREAK_SCENE"
    assert reason["candidate_take_id"] == t2
    trial = reason["trial_locks"]
    assert len(trial) == 1
    assert trial[0]["take_id"] == t2
    assert trial[0]["is_trial_candidate"] is True

    codes = {x["code"] for x in reason["reasons"]}
    # With shot 2 fixed on 2A (ends 桌上), cut 2→3 has no connectable pair.
    assert "CUT_STATE_MISMATCH" in codes
    assert "NO_SUPPORTING_TAKE" in codes

    assert payload["kept_lock"] is None
    assert payload["plan"]["feasible"] is False
    assert client.get("/api/scene").json()["locks"] == []


def test_correction_is_saved_lock_retained_and_recheck_uses_new_record(client):
    cup, (s1, s2, s3), (t1, t2, t3, t4) = _build_conflict_scene(client)

    # First make the scene solvable with a lock on shot 2: shot 3 starts 桌上.
    set_record(client, s3, t4, cup, "桌上", "桌上")
    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2})
    assert r.status_code == 200, r.text

    # Scribe corrects shot 3 back to 手里-only.  The saved lock on shot 2
    # (2A, ends 桌上) now makes cut 2→3 a cut with no connectable pair.
    # The correction must save anyway and the lock must be retained.
    r = set_record(client, s3, t4, cup, "手里", "手里")
    payload = r.json()
    assert payload["saved"] is True
    assert payload["shot_id"] == s3
    assert payload["lock"] is None  # the corrected shot itself was never locked
    plan = payload["plan"]
    assert plan["feasible"] is False
    codes = {x["code"] for x in plan["reasons"]}
    assert "CUT_STATE_MISMATCH" in codes
    assert "NO_SUPPORTING_TAKE" in codes

    # Recheck (a fresh GET) uses the new record and the still-present lock.
    scene = client.get("/api/scene").json()
    assert scene["locks"][0]["take_id"] == t2  # lock on shot 2 retained
    take4 = next(t for t in scene["shots"][2]["takes"] if t["id"] == t4)
    rec = next(x for x in take4["prop_records"] if x["prop_name"] == "杯子")
    assert rec["head"] == "手里"
    assert scene["plan"]["feasible"] is False

    # Unlocking shot 2 removes the lock.  The corrected records still make
    # the scene unsolvable, but now both cuts have a connectable pair again
    # (1→2 on 桌上, 2→3 on 手里): it is the global-conflict classification,
    # computed against the unlocked, corrected records.
    r = client.delete(f"/api/shots/{s2}/lock")
    assert r.status_code == 200
    unlocked_plan = r.json()["plan"]
    assert unlocked_plan["feasible"] is False
    unlocked_codes = {x["code"] for x in unlocked_plan["reasons"]}
    assert unlocked_codes == {"NO_GLOBAL_SELECTION"}
    witness = unlocked_plan["reasons"][0]["segment_witness"]
    assert witness["middle_shot_position"] == 2

    # Correct shot 3 back so one chain covers the whole scene: feasibility
    # returns and the recheck follows the newest record, not the old one.
    set_record(client, s3, t4, cup, "桌上", "桌上")
    scene = client.get("/api/scene").json()
    assert scene["plan"]["feasible"] is True
    assert [item["take_label"] for item in scene["plan"]["selection"]] == [
        "1A", "2A", "3A"
    ]


def test_relock_rejected_against_existing_locks_keeps_original_lock(client):
    # Start from a fully solvable 3-shot chain so a lock can be established,
    # then add a diverging take and fail a relock while the first lock stays.
    cup = make_prop(client, "杯子")
    s1, s2, s3 = make_shot(client), make_shot(client), make_shot(client)
    t1 = make_take(client, s1)
    t2 = make_take(client, s2)
    t3 = make_take(client, s3)
    set_record(client, s1, t1, cup, "桌上", "桌上")
    set_record(client, s2, t2, cup, "桌上", "桌上")
    set_record(client, s3, t3, cup, "桌上", "桌上")
    r = client.post(f"/api/shots/{s1}/lock", json={"take_id": t1})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/shots/{s3}/lock", json={"take_id": t3})
    assert r.status_code == 200, r.text

    # A new take on shot 2 starts/ends 手里.  Choosing it breaks both cuts
    # against the locked neighbours; the rejection must cite the candidate
    # together with both pre-existing locks, and both locks must survive.
    t2b = make_take(client, s2)
    set_record(client, s2, t2b, cup, "手里", "手里")
    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2b})
    assert r.status_code == 409, r.text
    payload = r.json()
    assert payload["changed"] is False
    trial = {
        (item["take_id"], item["is_trial_candidate"])
        for item in payload["reason"]["trial_locks"]
    }
    assert (t2b, True) in trial       # candidate take for shot 2
    assert (t1, False) in trial       # other already-locked take
    assert (t3, False) in trial       # other already-locked take
    codes = {x["code"] for x in payload["reason"]["reasons"]}
    assert "CUT_STATE_MISMATCH" in codes
    assert "NO_SUPPORTING_TAKE" in codes
    assert payload["kept_lock"] is None  # shot 2 itself had no prior lock

    locks = client.get("/api/scene").json()["locks"]
    assert {x["take_id"] for x in locks} == {t1, t3}
    # The kept whole-scene plan reflects exactly those two surviving locks.
    assert {x["take_id"] for x in payload["plan"]["locked_takes"]} == {t1, t3}


def test_locked_take_mismatch_diagnoses_against_other_locks(client):
    cup = make_prop(client, "杯子")
    s1, s2 = make_shot(client), make_shot(client)
    t1 = make_take(client, s1)
    t2, t2b = make_take(client, s2), make_take(client, s2)
    set_record(client, s1, t1, cup, "桌上", "桌上")
    set_record(client, s2, t2, cup, "桌上", "桌上")
    set_record(client, s2, t2b, cup, "空", "空")

    r = client.post(f"/api/shots/{s1}/lock", json={"take_id": t1})
    assert r.status_code == 200
    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2b})
    assert r.status_code == 409
    payload = r.json()
    # Both the candidate and the pre-existing lock participate in the trial.
    assert {i["take_id"] for i in payload["reason"]["trial_locks"]} == {t1, t2b}
    assert any(x["code"] == "CUT_STATE_MISMATCH" for x in payload["reason"]["reasons"])
    assert payload["kept_lock"] is None
