"""Property-style checks: brute force vs the arc-consistency solver.

The scene is ≤ 8 shots × ≤ 3 takes with ≤ 3 props, so an exhaustive search is
cheap.  Any disagreement between brute force and :func:`continuity.solve`
would mean the service can wrongly report "无解" or wrongly claim feasibility.
"""

from __future__ import annotations

import itertools
import random

from app import continuity


def brute_force(scene: continuity.SceneData) -> bool:
    """True iff some take per shot satisfies every cut and every lock."""
    if not scene.shots:
        return False
    domains = []
    for shot in scene.shots:
        candidates = [
            take
            for take in shot.takes
            if take.within_take_consistent
            and (shot.locked_take_id is None or take.id == shot.locked_take_id)
        ]
        if not candidates:
            return False
        domains.append(candidates)
    for combo in itertools.product(*domains):
        if all(
            not continuity.cut_mismatches(left, right, scene.prop_order)
            for left, right in zip(combo, combo[1:])
        ):
            return True
    return False


def random_take(rng, take_id, labels):
    records = []
    for index, name in enumerate(labels):
        if rng.random() < 0.2:
            continue  # no record row == blank/blank
        changeable = rng.random() < 0.3
        if changeable:
            head, tail = rng.choice(["桌上", "手里", "空"]), rng.choice(["桌上", "手里", "空"])
        else:
            head = tail = rng.choice(["桌上", "手里", None])
        records.append(
            continuity.PropRecord(index + 1, name, head, tail, changeable)
        )
    return continuity.TakeData(take_id, 1, f"T{take_id}", tuple(records))


def random_scene(rng) -> continuity.SceneData:
    prop_names = ["杯子", "帽子", "钥匙"][: rng.randint(1, 3)]
    shot_count = rng.randint(1, 6)
    shots = []
    take_id = 1
    for shot_index in range(shot_count):
        takes = [random_take(rng, take_id + i, prop_names) for i in range(rng.randint(1, 3))]
        take_id += len(takes)
        locked = None
        if rng.random() < 0.4:
            locked = rng.choice(takes).id
        shots.append(
            continuity.ShotData(
                id=shot_index + 1,
                position=shot_index + 1,
                label=f"S{shot_index + 1}",
                takes=tuple(takes),
                locked_take_id=locked,
            )
        )
    return continuity.SceneData(name="random", prop_order=prop_names, shots=shots)


def test_solver_matches_brute_force():
    rng = random.Random(20261129)
    for _ in range(3000):
        scene = random_scene(rng)
        expected = brute_force(scene)
        plan = continuity.solve(scene)
        assert plan.feasible is expected, (scene, plan)
        if expected:
            # Guards: every lock honoured and every cut matches.
            assert len(plan.selection) == len(scene.shots)
            for shot, taken in zip(scene.shots, plan.selection):
                if shot.locked_take_id is not None:
                    assert taken.id == shot.locked_take_id
            for left, right in zip(plan.selection, plan.selection[1:]):
                assert not continuity.cut_mismatches(left, right, scene.prop_order)


def test_selection_respects_within_take_rule():
    rng = random.Random(7)
    for _ in range(500):
        scene = random_scene(rng)
        plan = continuity.solve(scene)
        if plan.feasible:
            for take in plan.selection:
                assert take.within_take_consistent


def test_blank_is_distinct_from_value():
    left = continuity.TakeData(
        1, 1, "1A", (continuity.PropRecord(1, "杯子", None, None, False),)
    )
    right = continuity.TakeData(
        2, 1, "2A", (continuity.PropRecord(1, "杯子", "桌上", "桌上", False),)
    )
    assert continuity.cut_mismatches(left, right, ["杯子"]) == [("杯子", None, "桌上")]
