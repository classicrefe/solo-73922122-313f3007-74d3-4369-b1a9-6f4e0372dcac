"""End-to-end API tests against a throwaway database."""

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


def set_records(c, shot_id, take_id, records):
    for prop_id, head, tail, changeable in records:
        r = c.put(
            f"/api/shots/{shot_id}/takes/{take_id}/props/{prop_id}",
            json={"head": head, "tail": tail, "changeable": changeable},
        )
        assert r.status_code == 200, r.text
    return r


# --------------------------------------------------------------------------
def test_limits_and_scene_defaults(client):
    scene = client.get("/api/scene").json()
    assert scene["limits"] == {"max_props": 3, "max_shots": 8, "max_takes_per_shot": 3}
    assert scene["plan"]["feasible"] is False

    for name in ("杯子", "帽子", "钥匙"):
        make_prop(client, name)
    r = client.post("/api/props", json={"name": "多余的"})
    assert r.status_code == 409, r.text

    for _ in range(8):
        make_shot(client)
    r = client.post("/api/shots", json={})
    assert r.status_code == 409, r.text

    shot_id = client.get("/api/scene").json()["shots"][0]["id"]
    for _ in range(3):
        make_take(client, shot_id)
    r = client.post(f"/api/shots/{shot_id}/takes", json={})
    assert r.status_code == 409, r.text


def test_blank_is_a_state_and_cut_must_match(client):
    cup = make_prop(client, "杯子")
    s1, s2 = make_shot(client), make_shot(client)
    t1, t2 = make_take(client, s1), make_take(client, s2)

    # Shot 1: cup head=空 tail=桌上, changeable=False -> within-take violation.
    set_records(client, s1, t1, [(cup, None, "桌上", False)])
    scene = client.get("/api/scene").json()
    take = next(t for t in scene["shots"][0]["takes"] if t["id"] == t1)
    assert take["consistent"] is False
    assert scene["plan"]["feasible"] is False
    assert any(r["code"] == "NO_VALID_TAKE" for r in scene["plan"]["reasons"])

    # Marking it changeable repairs the take.
    set_records(client, s1, t1, [(cup, None, "桌上", True)])
    scene = client.get("/api/scene").json()
    take = next(t for t in scene["shots"][0]["takes"] if t["id"] == t1)
    assert take["consistent"] is True

    # Shot 2 has no record -> blank head. Left tail is 桌上 -> mismatch.
    scene = client.get("/api/scene").json()
    assert scene["plan"]["feasible"] is False
    assert any(r["code"] == "CUT_STATE_MISMATCH" for r in scene["plan"]["reasons"])

    # Record blank on shot 2 as well; but this changes tail to blank -> if not
    # changeable it violates within-take.  Use changeable to make the pair work.
    set_records(client, s2, t2, [(cup, None, None, False)])
    scene = client.get("/api/scene").json()
    assert scene["plan"]["feasible"] is False  # still tails 桌上 vs 未入镜 at cut

    # Now make shot 1 tail blank as well.
    set_records(client, s1, t1, [(cup, None, None, False)])
    scene = client.get("/api/scene").json()
    assert scene["plan"]["feasible"] is True
    selection = scene["plan"]["selection"]
    assert len(selection) == 2


def test_changeable_prop_allows_within_take_change_but_cut_still_checked(client):
    cup = make_prop(client, "杯子")
    s1, s2 = make_shot(client), make_shot(client)
    t1, t2 = make_take(client, s1), make_take(client, s2)
    set_records(client, s1, t1, [(cup, "空", "满", True)])
    set_records(client, s2, t2, [(cup, "满", "满", False)])
    scene = client.get("/api/scene").json()
    assert scene["plan"]["feasible"] is True

    # s2 still has a blank-record take available: add a second take mismatching.
    t3 = make_take(client, s2)
    set_records(client, s2, t3, [(cup, "空", "空", False)])
    scene = client.get("/api/scene").json()
    # s1 must end at 满; t2 starts at 满 (ok), t3 starts at 空 (bad) -> t2 chosen.
    assert scene["plan"]["feasible"] is True
    assert scene["plan"]["selection"][1]["take_id"] == t2


def test_locking_valid_and_invalid(client):
    cup = make_prop(client, "杯子")
    s1, s2, s3 = make_shot(client), make_shot(client), make_shot(client)
    t1, t2, t3 = make_take(client, s1), make_take(client, s2), make_take(client, s3)
    set_records(client, s1, t1, [(cup, "桌上", "桌上", False)])
    set_records(client, s2, t2, [(cup, "桌上", "桌上", False)])
    set_records(client, s3, t3, [(cup, "桌上", "桌上", False)])

    scene = client.get("/api/scene").json()
    assert scene["plan"]["feasible"] is True

    r = client.post(f"/api/shots/{s3}/lock", json={"take_id": t3})
    assert r.status_code == 200, r.text
    assert r.json()["lock"]["take_id"] == t3

    # Add a self-consistent but unreachable take to s2 (ends 空, starts 空).
    t2b = make_take(client, s2)
    set_records(client, s2, t2b, [(cup, "空", "空", False)])
    # Locking it fails; s3 keeps its lock.
    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2b})
    assert r.status_code == 409, r.text
    payload = r.json()
    assert payload["changed"] is False
    assert payload["kept_lock"] is None
    assert payload["reason"]["code"] == "LOCK_WOULD_BREAK_SCENE"
    assert any(x["code"] == "CUT_STATE_MISMATCH" for x in payload["reason"]["reasons"])
    scene = client.get("/api/scene").json()
    assert scene["locks"][0]["shot_id"] == s3

    # A self-inconsistent take cannot be locked either.
    set_records(client, s2, t2b, [(cup, "桌上", "空", False)])
    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2b})
    assert r.status_code == 409, r.text
    assert any(
        x["code"] == "WITHIN_TAKE_INCONSISTENT" for x in r.json()["reason"]["reasons"]
    )


def test_relock_and_unlock_flow(client):
    cup = make_prop(client, "杯子")
    s1, s2 = make_shot(client), make_shot(client)
    t1 = make_take(client, s1)
    t2 = make_take(client, s2)
    t2b = make_take(client, s2)
    set_records(client, s1, t1, [(cup, "桌上", "桌上", False)])
    set_records(client, s2, t2, [(cup, "桌上", "桌上", False)])
    set_records(client, s2, t2b, [(cup, "桌上", "桌上", False)])

    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2})
    assert r.status_code == 200
    assert r.json()["changed"] is True
    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2b})
    assert r.status_code == 200
    assert r.json()["changed"] is True
    assert r.json()["lock"]["take_id"] == t2b

    r = client.delete(f"/api/shots/{s2}/lock")
    assert r.status_code == 200
    assert r.json()["changed"] is True
    assert r.json()["plan"]["feasible"] is True


def test_correction_on_locked_shot_keeps_lock_and_is_saved(client):
    cup = make_prop(client, "杯子")
    s1, s2 = make_shot(client), make_shot(client)
    t1, t2 = make_take(client, s1), make_take(client, s2)
    set_records(client, s1, t1, [(cup, "桌上", "桌上", False)])
    set_records(client, s2, t2, [(cup, "桌上", "桌上", False)])
    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2})
    assert r.status_code == 200

    # Scribe corrects head of locked take to something unreachable.
    r = client.put(
        f"/api/shots/{s2}/takes/{t2}/props/{cup}",
        json={"head": "空", "tail": "空", "changeable": False},
    )
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["saved"] is True
    assert payload["record"]["head"] == "空"
    assert payload["lock"]["take_id"] == t2
    assert payload["plan"]["feasible"] is False

    # The correction really landed and the lock is still on the take.
    scene = client.get("/api/scene").json()
    take = next(t for t in scene["shots"][1]["takes"] if t["id"] == t2)
    rec = next(r for r in take["prop_records"] if r["prop_name"] == "杯子")
    assert rec["head"] == "空"
    assert scene["locks"][0]["take_id"] == t2

    # The editor can still unlock.
    r = client.delete(f"/api/shots/{s2}/lock")
    assert r.status_code == 200


def test_delete_record_and_prop_renumbering(client):
    cup = make_prop(client, "杯子")
    s1 = make_shot(client)
    t1 = make_take(client, s1)
    set_records(client, s1, t1, [(cup, "桌上", "桌上", False)])
    r = client.delete(f"/api/shots/{s1}/takes/{t1}/props/{cup}")
    assert r.status_code == 200
    scene = client.get("/api/scene").json()
    rec = next(r for r in scene["shots"][0]["takes"][0]["prop_records"] if r["prop_name"] == "杯子")
    assert rec["recorded"] is False
    assert scene["plan"]["feasible"] is True


def test_deleting_shot_renumbers_and_drops_its_lock(client):
    cup = make_prop(client, "杯子")
    s1, s2, s3 = make_shot(client), make_shot(client), make_shot(client)
    t1 = make_take(client, s1)
    t2 = make_take(client, s2)
    t3 = make_take(client, s3)
    for shot_id, take_id in ((s1, t1), (s2, t2), (s3, t3)):
        set_records(client, shot_id, take_id, [(cup, "桌上", "桌上", False)])
    r = client.post(f"/api/shots/{s2}/lock", json={"take_id": t2})
    assert r.status_code == 200, r.text
    r = client.delete(f"/api/shots/{s1}")
    assert r.status_code == 200
    scene = r.json()
    remaining = scene["shots"]
    assert len(remaining) == 2
    assert [s["position"] for s in remaining] == [1, 2]
    assert remaining[0]["id"] == s2
    assert remaining[0]["locked_take_id"] == t2
    assert scene["locks"][0]["shot_position"] == 1
    assert scene["plan"]["feasible"] is True
    assert scene["plan"]["selection"][0]["take_id"] == t2


def test_scene_reset(client):
    cup = make_prop(client, "杯子")
    s1 = make_shot(client)
    t1 = make_take(client, s1)
    set_records(client, s1, t1, [(cup, "桌上", "桌上", False)])
    r = client.delete("/api/scene")
    assert r.status_code == 200
    scene = r.json()["scene"]
    assert scene["props"] == []
    assert scene["shots"] == []
    assert scene["plan"]["feasible"] is False


def test_validation_rejects_blank_string_and_unknown_prop(client):
    cup = make_prop(client, "杯子")
    s1 = make_shot(client)
    t1 = make_take(client, s1)
    r = client.put(
        f"/api/shots/{s1}/takes/{t1}/props/{cup}",
        json={"head": "   ", "tail": None, "changeable": False},
    )
    assert r.status_code == 422, r.text
    r = client.put(
        f"/api/shots/{s1}/takes/{t1}/props/999",
        json={"head": None, "tail": None, "changeable": False},
    )
    assert r.status_code == 404, r.text


def test_no_solution_reported_when_no_cut_possible(client):
    cup = make_prop(client, "杯子")
    s1, s2 = make_shot(client), make_shot(client)
    for shot_id in (s1, s2):
        for _ in range(3):
            make_take(client, shot_id)
    scene = client.get("/api/scene").json()
    # Every take in shot 1 ends 桌上; every take in shot 2 starts 空.
    for take in scene["shots"][0]["takes"]:
        set_records(client, s1, take["id"], [(cup, "空", "桌上", True)])
    for take in scene["shots"][1]["takes"]:
        set_records(client, s2, take["id"], [(cup, "空", "空", False)])
    scene = client.get("/api/scene").json()
    assert scene["plan"]["feasible"] is False
    codes = {r["code"] for r in scene["plan"]["reasons"]}
    assert "NO_SUPPORTING_TAKE" in codes
    assert "CUT_STATE_MISMATCH" in codes
