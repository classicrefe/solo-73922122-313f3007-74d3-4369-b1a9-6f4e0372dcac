"""Solver-level tests for the corrected no-solution classification.

The solver must distinguish three failure shapes:

1. a shot without any usable take;
2. a cut whose neighbouring shots have no connectable take pair at all;
3. every cut has a connectable pair but no chain covers the whole scene —
   reported as ``NO_GLOBAL_SELECTION`` with a middle-shot witness whose left
   and right finishing take sets never overlap.
"""

from __future__ import annotations

from app import continuity
from tests.test_solver_properties import brute_force, random_scene

import random


def _take(take_id: int, state: str) -> continuity.TakeData:
    return continuity.TakeData(
        take_id,
        1,
        f"T{take_id}",
        (continuity.PropRecord(1, "杯子", state, state, False),),
    )


def _three_shot_conflict() -> continuity.SceneData:
    s1 = continuity.ShotData(1, 1, "镜头1", (_take(1, "桌上"),), None)
    s2 = continuity.ShotData(
        2, 2, "镜头2", (_take(2, "桌上"), _take(3, "手里")), None
    )
    s3 = continuity.ShotData(3, 3, "镜头3", (_take(4, "手里"),), None)
    return continuity.SceneData(
        name="conflict", prop_order=["杯子"], shots=[s1, s2, s3]
    )


def test_global_conflict_is_not_blamed_on_a_single_cut():
    scene = _three_shot_conflict()

    # Each cut has a connectable pair: cut 1→2 via 桌上/桌上, cut 2→3 via
    # 手里/手里.  The scene is still unsolvable because shot 2 would need to be
    # both T2 and T3.
    assert continuity.cut_mismatches(_take(1, "桌上"), _take(2, "桌上"), ["杯子"]) == []
    assert continuity.cut_mismatches(_take(3, "手里"), _take(4, "手里"), ["杯子"]) == []
    assert brute_force(scene) is False

    plan = continuity.solve(scene)
    assert plan.feasible is False
    assert [r["code"] for r in plan.reasons] == ["NO_GLOBAL_SELECTION"]

    reason = plan.reasons[0]
    witness = reason["segment_witness"]
    assert witness["start_position"] == 1
    assert witness["end_position"] == 3
    assert witness["middle_shot_position"] == 2

    left_labels = {
        opt["middle_take"]["take_label"] for opt in witness["left_finishing_takes"]
    }
    right_labels = {
        opt["middle_take"]["take_label"] for opt in witness["right_finishing_takes"]
    }
    assert left_labels == {"T2"}
    assert right_labels == {"T3"}
    assert left_labels.isdisjoint(right_labels)

    # Every left option is a complete chain for the left run including the
    # middle shot, and the same property holds on the right.
    for option in witness["left_finishing_takes"]:
        chain = option["selection"]
        assert [item["shot_position"] for item in chain] == [1, 2]
        assert chain[-1]["take_label"] == option["middle_take"]["take_label"]
        for a, b in zip(chain, chain[1:]):
            assert a["tail_states"] == b["head_states"]
    for option in witness["right_finishing_takes"]:
        chain = option["selection"]
        assert [item["shot_position"] for item in chain] == [2, 3]
        assert chain[0]["take_label"] == option["middle_take"]["take_label"]
        for a, b in zip(chain, chain[1:]):
            assert a["tail_states"] == b["head_states"]


def test_dead_cut_still_reports_no_pair_and_supporting_take():
    # Cut 1→2 has no connectable pair at all -> case 2, not case 3.
    s1 = continuity.ShotData(1, 1, "镜头1", (_take(1, "桌上"),), None)
    s2 = continuity.ShotData(2, 2, "镜头2", (_take(2, "手里"),), None)
    scene = continuity.SceneData(name="dead", prop_order=["杯子"], shots=[s1, s2])

    plan = continuity.solve(scene)
    assert plan.feasible is False
    codes = {r["code"] for r in plan.reasons}
    assert codes == {"CUT_STATE_MISMATCH", "NO_SUPPORTING_TAKE"}
    assert all(r["segment_witness"] is None for r in plan.reasons)


def test_shot_without_take_is_reported_as_case_one():
    s1 = continuity.ShotData(1, 1, "镜头1", (_take(1, "桌上"),), None)
    s2 = continuity.ShotData(2, 2, "镜头2", (), None)
    scene = continuity.SceneData(name="empty", prop_order=["杯子"], shots=[s1, s2])
    plan = continuity.solve(scene)
    assert plan.feasible is False
    assert [r["code"] for r in plan.reasons] == ["SHOT_WITHOUT_TAKES"]


def test_four_shot_chain_witness_uses_subrun_reachability():
    # Minimal unsolvable run covers all four shots and no interior shot is
    # both left- and right-reachable over the *whole* scene.  The witness must
    # still be built from the two sub-runs instead of falling back to the
    # generic NO_SELECTION reason.
    t1 = _take(1, "X")
    t2x, t2y = _take(2, "X"), _take(3, "Y")
    t3y, t3z = _take(4, "Y"), _take(5, "Z")
    t4 = _take(6, "Z")
    scene = continuity.SceneData(
        name="four",
        prop_order=["杯子"],
        shots=[
            continuity.ShotData(1, 1, "镜头1", (t1,), None),
            continuity.ShotData(2, 2, "镜头2", (t2x, t2y), None),
            continuity.ShotData(3, 3, "镜头3", (t3y, t3z), None),
            continuity.ShotData(4, 4, "镜头4", (t4,), None),
        ],
    )
    assert brute_force(scene) is False
    plan = continuity.solve(scene)
    assert plan.feasible is False
    assert [r["code"] for r in plan.reasons] == ["NO_GLOBAL_SELECTION"]
    witness = plan.reasons[0]["segment_witness"]
    assert witness["start_position"] == 1
    assert witness["end_position"] == 3  # shots 1..3 already unsolvable
    assert witness["middle_shot_position"] == 2

    left_labels = {
        opt["middle_take"]["take_label"] for opt in witness["left_finishing_takes"]
    }
    right_labels = {
        opt["middle_take"]["take_label"] for opt in witness["right_finishing_takes"]
    }
    assert left_labels == {"T2"}
    assert right_labels == {"T3"}
    for option in witness["left_finishing_takes"] + witness["right_finishing_takes"]:
        chain = option["selection"]
        for a, b in zip(chain, chain[1:]):
            assert a["tail_states"] == b["head_states"]


def test_random_scenes_never_emit_global_witness_when_feasible():
    rng = random.Random(99)
    global_conflicts = 0
    for _ in range(1000):
        scene = random_scene(rng)
        plan = continuity.solve(scene)
        assert plan.feasible is brute_force(scene)
        if not plan.feasible:
            for reason in plan.reasons:
                if reason["code"] == "NO_GLOBAL_SELECTION":
                    global_conflicts += 1
                    witness = reason["segment_witness"]
                    assert witness is not None
                    left_labels = {
                        opt["middle_take"]["take_label"]
                        for opt in witness["left_finishing_takes"]
                    }
                    right_labels = {
                        opt["middle_take"]["take_label"]
                        for opt in witness["right_finishing_takes"]
                    }
                    assert left_labels and right_labels
                    assert left_labels.isdisjoint(right_labels)
    # The random generator should produce this failure shape occasionally;
    # otherwise the witness branch would be untested by the property suite.
    assert global_conflicts > 0
