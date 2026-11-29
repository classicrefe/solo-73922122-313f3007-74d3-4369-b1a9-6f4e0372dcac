"""Continuity rules and a complete search for a full selection.

Rules implemented here
----------------------
* Within one take, a prop that is *not* flagged changeable must have the same
  head and tail state.  This holds even when the prop is never in frame at
  either end (blank == blank).  A blank (``None``) means "not in frame"; a
  missing record row is the same as blank on both ends.
* At every cut (between shot N and shot N + 1) the tail state of the chosen
  take on the left must equal the head state of the chosen take on the right
  for every tracked prop.  Blank is a state like any other, so a cut from
  blank to a value (or the reverse) fails.
* A shot with no takes can never be part of a selection, so the scene is
  unsolvable while such a shot exists.

The scene is a chain of variables (shots) with binary constraints (cuts).
The caps (≤ 8 shots × ≤ 3 takes, ≤ 3 props) keep the joint search space under
3**8 = 6 561 combinations, so feasibility is decided exactly with dynamic
programming along the chain.  A failure is always classified into one of:

* a shot that has no usable take at all (no takes / only self-inconsistent
  takes / a lock pointing at a missing take);
* a cut for which *no* pair of takes from the two neighbouring shots can ever
  connect (surfaced as ``CUT_STATE_MISMATCH`` + ``NO_SUPPORTING_TAKE``);
* every cut has some connectable pair yet no single take chain covers the
  whole scene.  In that case the smallest conflicting shot run is reported,
  with one middle shot whose takes can finish the left part on their own and
  the right part on their own, but never with the same take
  (``NO_GLOBAL_SELECTION``).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Optional, Sequence

# --------------------------------------------------------------------------
# Data transfer structures
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class PropRecord:
    prop_id: int
    prop_name: str
    head: Optional[str]
    tail: Optional[str]
    changeable: bool

    @property
    def within_take_consistent(self) -> bool:
        return self.changeable or self.head == self.tail


@dataclass(frozen=True)
class TakeData:
    id: int
    position: int
    label: str
    records: tuple[PropRecord, ...]  # ordered by prop position

    def state(self, prop_name: str, side: str) -> Optional[str]:
        for record in self.records:
            if record.prop_name == prop_name:
                return record.head if side == "head" else record.tail
        # A prop with no row for this take is not in frame on either side.
        return None

    @property
    def within_take_consistent(self) -> bool:
        return all(record.within_take_consistent for record in self.records)


@dataclass(frozen=True)
class ShotData:
    id: int
    position: int
    label: str
    takes: tuple[TakeData, ...]
    locked_take_id: Optional[int]


@dataclass
class SceneData:
    name: str
    prop_order: list[str] = field(default_factory=list)
    shots: list[ShotData] = field(default_factory=list)


def load_scene(conn: sqlite3.Connection) -> Optional[SceneData]:
    """Read the scene and its takes/props into plain data structures."""
    scene = conn.execute("SELECT * FROM scene WHERE id = 1").fetchone()
    if scene is None:
        return None

    props = conn.execute(
        "SELECT id, name FROM props WHERE scene_id = 1 ORDER BY position"
    ).fetchall()
    data = SceneData(name=scene["name"], prop_order=[row["name"] for row in props])

    shots = conn.execute(
        "SELECT id, position, label FROM shots WHERE scene_id = 1 ORDER BY position"
    ).fetchall()
    locks = {
        row["shot_id"]: row["take_id"]
        for row in conn.execute("SELECT shot_id, take_id FROM locks").fetchall()
    }

    for shot_row in shots:
        takes = conn.execute(
            "SELECT id, position, label FROM takes WHERE shot_id = ? ORDER BY position",
            (shot_row["id"],),
        ).fetchall()
        take_data: list[TakeData] = []
        for take_row in takes:
            record_rows = conn.execute(
                """
                SELECT tp.prop_id, p.name AS prop_name, tp.head_state, tp.tail_state,
                       tp.changeable
                FROM take_props tp
                JOIN props p ON p.id = tp.prop_id
                WHERE tp.take_id = ?
                ORDER BY p.position
                """,
                (take_row["id"],),
            ).fetchall()
            records = tuple(
                PropRecord(
                    prop_id=row["prop_id"],
                    prop_name=row["prop_name"],
                    head=row["head_state"],
                    tail=row["tail_state"],
                    changeable=bool(row["changeable"]),
                )
                for row in record_rows
            )
            take_data.append(
                TakeData(
                    id=take_row["id"],
                    position=take_row["position"],
                    label=take_row["label"],
                    records=records,
                )
            )
        data.shots.append(
            ShotData(
                id=shot_row["id"],
                position=shot_row["position"],
                label=shot_row["label"],
                takes=tuple(take_data),
                locked_take_id=locks.get(shot_row["id"]),
            )
        )
    return data


# --------------------------------------------------------------------------
# Reason helpers
# --------------------------------------------------------------------------
def _show(state: Optional[str]) -> str:
    return "未入镜" if state is None else state


def _reason(code: str, message: str, **kwargs) -> dict:
    base = {
        "code": code,
        "message": message,
        "shot_id": None,
        "shot_position": None,
        "take_id": None,
        "take_label": None,
        "cut_position": None,
        "prop_name": None,
        "left_state": None,
        "right_state": None,
        "segment_witness": None,
    }
    base.update(kwargs)
    return base


def take_reasons(shot: ShotData, take: TakeData) -> list[dict]:
    """Reasons why a single take breaks the within-take rule."""
    reasons = []
    for record in take.records:
        if record.within_take_consistent:
            continue
        reasons.append(
            _reason(
                "WITHIN_TAKE_INCONSISTENT",
                (
                    f"素材「{take.label}」里道具「{record.prop_name}」未标记可变，"
                    f"片头「{_show(record.head)}」与片尾「{_show(record.tail)}」不一致"
                ),
                shot_id=shot.id,
                shot_position=shot.position,
                take_id=take.id,
                take_label=take.label,
                prop_name=record.prop_name,
                left_state=record.head,
                right_state=record.tail,
            )
        )
    return reasons


def cut_mismatches(
    left: TakeData, right: TakeData, prop_names: Sequence[str]
) -> list[tuple[str, Optional[str], Optional[str]]]:
    """Props whose tail-on-the-left != head-on-the-right."""
    return [
        (name, left.state(name, "tail"), right.state(name, "head"))
        for name in prop_names
        if left.state(name, "tail") != right.state(name, "head")
    ]


def cut_reason(
    left_shot: ShotData,
    right_shot: ShotData,
    left: TakeData,
    right: TakeData,
    mismatches: Sequence[tuple[str, Optional[str], Optional[str]]],
    note: str = "",
) -> dict:
    prop_name, left_state, right_state = mismatches[0]
    extra = f"，另有 {len(mismatches) - 1} 件道具不一致" if len(mismatches) > 1 else ""
    return _reason(
        "CUT_STATE_MISMATCH",
        (
            f"接点 {left_shot.position}→{right_shot.position} 上"
            f"素材「{left.label}」与素材「{right.label}」接不上："
            f"道具「{prop_name}」左条片尾「{_show(left_state)}」，"
            f"右条片头「{_show(right_state)}」{extra}{note}"
        ),
        shot_id=right_shot.id,
        shot_position=right_shot.position,
        take_id=right.id,
        take_label=right.label,
        cut_position=left_shot.position,
        prop_name=prop_name,
        left_state=left_state,
        right_state=right_state,
    )


# --------------------------------------------------------------------------
# Solver
# --------------------------------------------------------------------------
@dataclass
class Plan:
    feasible: bool
    selection: list[TakeData] = field(default_factory=list)
    reasons: list[dict] = field(default_factory=list)


def _structural_problems(scene: SceneData) -> list[dict]:
    problems: list[dict] = []
    for shot in scene.shots:
        if not shot.takes:
            problems.append(
                _reason(
                    "SHOT_WITHOUT_TAKES",
                    f"镜头 {shot.position}「{shot.label}」没有素材，整场无解",
                    shot_id=shot.id,
                    shot_position=shot.position,
                )
            )
        if shot.locked_take_id is not None and all(
            take.id != shot.locked_take_id for take in shot.takes
        ):
            problems.append(
                _reason(
                    "LOCKED_TAKE_MISSING",
                    f"镜头 {shot.position}「{shot.label}」的锁片已不存在，整场无解",
                    shot_id=shot.id,
                    shot_position=shot.position,
                )
            )
    return problems


def _reachable(domains: Sequence[Sequence[TakeData]], props: Sequence[str]):
    """DP along the chain.

    ``left[i][j]`` says take ``domains[i][j]`` can end a valid chain covering
    shots 0..i; ``right[i][j]`` says it can start a valid chain covering
    shots i..n-1.  A full scene selection exists iff the last ``left`` row
    contains a reachable take.
    """
    n = len(domains)
    left = [[True] * len(domain) for domain in domains]
    for i in range(1, n):
        left[i] = [
            any(
                left[i - 1][k] and not cut_mismatches(prev, take, props)
                for k, prev in enumerate(domains[i - 1])
            )
            for take in domains[i]
        ]
    right = [[True] * len(domain) for domain in domains]
    for i in range(n - 2, -1, -1):
        right[i] = [
            any(
                right[i + 1][k] and not cut_mismatches(take, nxt, props)
                for k, nxt in enumerate(domains[i + 1])
            )
            for take in domains[i]
        ]
    return left, right


def solve(scene: SceneData) -> Plan:
    """Find a full selection containing every locked take, or explain why not.

    ``selection`` has one take per shot in editing order.  When no selection
    exists the reasons distinguish:

    1. a shot without any usable take;
    2. a cut whose two shots have no connectable take pair;
    3. every cut has a connectable pair but no chain covers the whole scene —
       the smallest conflicting run and a middle shot with left/right
       witnesses are returned instead of blaming a single cut.
    """
    props = scene.prop_order

    if not scene.shots:
        return Plan(
            feasible=False,
            reasons=[_reason("EMPTY_SCENE", "整场还没有镜头，无法给出选法")],
        )

    structural = _structural_problems(scene)
    if structural:
        return Plan(feasible=False, reasons=structural)

    # ---- within-take consistency -----------------------------------------
    # Self-inconsistent takes can never be selected.  A locked one makes the
    # scene immediately unsolvable and explains itself; unlocked ones are
    # pruned from their domain.
    inconsistent_notes: list[dict] = []
    for shot in scene.shots:
        for take in shot.takes:
            if take.within_take_consistent:
                continue
            if shot.locked_take_id == take.id:
                return Plan(feasible=False, reasons=take_reasons(shot, take))
            inconsistent_notes.extend(take_reasons(shot, take))

    domains: list[list[TakeData]] = []
    for shot in scene.shots:
        if shot.locked_take_id is not None:
            domain = [t for t in shot.takes if t.id == shot.locked_take_id]
        else:
            domain = [t for t in shot.takes if t.within_take_consistent]
        domains.append(domain)

    for index, shot in enumerate(scene.shots):
        if not domains[index]:
            # All takes here are self-inconsistent (a locked one returned above).
            reasons = [
                reason
                for reason in inconsistent_notes
                if reason["shot_id"] == shot.id
            ]
            reasons.append(
                _reason(
                    "NO_VALID_TAKE",
                    f"镜头 {shot.position}「{shot.label}」没有自身首尾一致的素材，整场无解",
                    shot_id=shot.id,
                    shot_position=shot.position,
                )
            )
            return Plan(feasible=False, reasons=reasons)

    # ---- cuts that have no connectable pair at all ------------------------
    dead_cut_reasons: list[dict] = []
    for i in range(len(scene.shots) - 1):
        if any(
            not cut_mismatches(left, right, props)
            for left in domains[i]
            for right in domains[i + 1]
        ):
            continue
        dead_cut_reasons.extend(_dead_cut_reasons(scene, domains, i, props))
    if dead_cut_reasons:
        return Plan(feasible=False, reasons=dead_cut_reasons)

    # ---- exact reachability along the whole chain -------------------------
    left, right = _reachable(domains, props)
    if any(left[-1]):
        selection = _greedy_from_left(domains, left, props)
        return Plan(feasible=True, selection=selection)

    # Every cut has a connectable pair but the full scene has no chain.
    return Plan(
        feasible=False,
        reasons=[_global_conflict_reason(scene, domains, left, right, props)],
    )


# --------------------------------------------------------------------------
# Failure explanation
# --------------------------------------------------------------------------
def _dead_cut_reasons(
    scene: SceneData,
    domains: Sequence[Sequence[TakeData]],
    cut_index: int,
    props: Sequence[str],
) -> list[dict]:
    """Explain a cut where no take pair can ever connect."""
    left_shot, right_shot = scene.shots[cut_index], scene.shots[cut_index + 1]
    best_pair = min(
        (
            (left, right)
            for left in domains[cut_index]
            for right in domains[cut_index + 1]
        ),
        key=lambda pair: len(cut_mismatches(pair[0], pair[1], props)),
    )
    left, right = best_pair
    mismatches = cut_mismatches(left, right, props)
    note = "（两侧镜头的全部素材组合都在此接点接不上）"
    reasons = [cut_reason(left_shot, right_shot, left, right, mismatches, note=note)]

    locked_note = "（该镜头已锁定，锁片与相邻镜头接不上）" if right_shot.locked_take_id else ""
    reasons.append(
        _reason(
            "NO_SUPPORTING_TAKE",
            f"接点 {left_shot.position}→{right_shot.position} 没有任何可接的素材组合，整场无解"
            + locked_note,
            shot_id=right_shot.id,
            shot_position=right_shot.position,
            cut_position=left_shot.position,
        )
    )
    return reasons


def _greedy_from_left(
    domains: Sequence[Sequence[TakeData]],
    left: Sequence[Sequence[bool]],
    props: Sequence[str],
) -> list[TakeData]:
    """Build one complete chain by backtracking the left-reachability DP."""
    n = len(domains)
    chosen: list[Optional[TakeData]] = [None] * n
    chosen[n - 1] = next(take for j, take in enumerate(domains[n - 1]) if left[n - 1][j])
    for i in range(n - 2, -1, -1):
        chosen[i] = next(
            take
            for j, take in enumerate(domains[i])
            if left[i][j] and not cut_mismatches(take, chosen[i + 1], props)
        )
    return chosen  # type: ignore[return-value]


def _global_conflict_reason(
    scene: SceneData,
    domains: Sequence[Sequence[TakeData]],
    left: Sequence[Sequence[bool]],
    right: Sequence[Sequence[bool]],
    props: Sequence[str],
) -> dict:
    """Explain the "pairs exist locally but no whole chain" failure.

    Finds the smallest contiguous run of shots that is itself unsolvable and
    picks an interior shot of that run.  Recomputing reachability on the two
    sub-runs gives the takes that finish the left part and those that finish
    the right part.  Both sets are non-empty (otherwise a shorter run would
    be unsolvable) and never overlap, so no single middle take covers the
    whole scene.
    """
    n = len(scene.shots)
    start = end = middle_rel = None
    sub_left = sub_right = None
    for length in range(2, n + 1):
        for a in range(0, n - length + 1):
            b = a + length - 1
            candidate_left, candidate_right = _reachable(domains[a : b + 1], props)
            if any(candidate_left[-1]):
                continue
            start, end = a, b
            sub_left, sub_right = candidate_left, candidate_right
            middle_rel = next(
                (
                    offset
                    for offset in range(1, length - 1)
                    if any(sub_left[offset]) and any(sub_right[offset])
                ),
                None,
            )
            break
        if start is not None:
            break

    if start is None or end is None or middle_rel is None or sub_left is None or sub_right is None:  # pragma: no cover
        return _reason(
            "NO_SELECTION",
            "在全部素材组合中找不到能接完一整场的选法",
        )

    middle = start + middle_rel
    mid_shot = scene.shots[middle]

    def item(i: int, take: TakeData) -> dict:
        shot = scene.shots[i]
        return {
            "shot_id": shot.id,
            "shot_position": shot.position,
            "shot_label": shot.label,
            "take_id": take.id,
            "take_position": take.position,
            "take_label": take.label,
            "locked": shot.locked_take_id == take.id,
            "head_states": {name: take.state(name, "head") for name in props},
            "tail_states": {name: take.state(name, "tail") for name in props},
        }

    def left_chain(take: TakeData) -> list[dict]:
        """A valid chain over shots start..middle ending on ``take``."""
        chain: list[Optional[TakeData]] = [None] * (middle_rel + 1)
        chain[-1] = take
        for offset in range(middle_rel - 1, -1, -1):
            global_i = start + offset
            chain[offset] = next(
                candidate
                for candidate in domains[global_i]
                if not cut_mismatches(candidate, chain[offset + 1], props)
            )
        return [item(start + k, chain[k]) for k in range(len(chain))]  # type: ignore[arg-type]

    def right_chain(take: TakeData) -> list[dict]:
        """A valid chain over shots middle..end starting on ``take``."""
        span = end - middle
        chain: list[Optional[TakeData]] = [None] * (span + 1)
        chain[0] = take
        for offset in range(1, span + 1):
            global_i = middle + offset
            chain[offset] = next(
                candidate
                for candidate in domains[global_i]
                if not cut_mismatches(chain[offset - 1], candidate, props)
            )
        return [item(middle + k, chain[k]) for k in range(len(chain))]  # type: ignore[arg-type]

    # Reachable sets are taken from the sub-run DP: a take "finishes the left
    # part" exactly when sub_left marks it, regardless of whether it also
    # reaches the scene's absolute first shot.
    left_options = [
        {"middle_take": item(middle, take), "selection": left_chain(take)}
        for j, take in enumerate(domains[middle])
        if sub_left[middle_rel][j]
    ]
    right_options = [
        {"middle_take": item(middle, take), "selection": right_chain(take)}
        for j, take in enumerate(domains[middle])
        if sub_right[middle_rel][j]
    ]

    if not left_options or not right_options:  # pragma: no cover - defensive
        return _reason(
            "NO_SELECTION",
            "在全部素材组合中找不到能接完一整场的选法",
        )

    left_labels = [opt["middle_take"]["take_label"] for opt in left_options]
    right_labels = [opt["middle_take"]["take_label"] for opt in right_options]

    run_text = (
        f"镜头 {scene.shots[start].position}→{scene.shots[end].position}"
        if end > start
        else f"镜头 {scene.shots[start].position}"
    )
    message = (
        "每个接点都各自找得到可接组合，但没有一套选法能接完一整场。"
        f"最短冲突段为连续镜头 {run_text}（共 {end - start + 1} 个镜头）；"
        f"取中间镜头 {mid_shot.position}「{mid_shot.label}」来看，"
        f"素材 {'、'.join(left_labels)} 能接完它的左段，"
        f"素材 {'、'.join(right_labels)} 能接完它的右段，"
        "两组素材没有交集，因此不存在贯穿整场的同一条中间素材。"
    )
    return _reason(
        "NO_GLOBAL_SELECTION",
        message,
        shot_id=mid_shot.id,
        shot_position=mid_shot.position,
        segment_witness={
            "start_position": scene.shots[start].position,
            "end_position": scene.shots[end].position,
            "middle_shot_id": mid_shot.id,
            "middle_shot_position": mid_shot.position,
            "middle_shot_label": mid_shot.label,
            "left_finishing_takes": left_options,
            "right_finishing_takes": right_options,
        },
    )
