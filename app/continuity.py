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
Arc consistency is therefore complete on the chain: if no domain empties a
full selection exists and can be extended greedily.  That makes "无解" an
exact answer, not a depth-limited guess, while staying trivial for the caps
(≤ 8 shots × ≤ 3 takes, ≤ 3 props).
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


def solve(scene: SceneData) -> Plan:
    """Find a full selection containing every locked take, or explain why not.

    ``selection`` has one take per shot in editing order.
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

    # ---- arc consistency along the chain ---------------------------------
    def support(left: TakeData, right: TakeData) -> bool:
        """True when ``right`` can follow ``left`` at a cut."""
        return not cut_mismatches(left, right, props)

    def explain(i: int, j: int, value: TakeData, neighbour: Sequence[TakeData]) -> list[dict]:
        """Reasons why ``value`` has no support among ``neighbour`` values."""
        options = list(neighbour)
        if i < j:
            pairs = [(value, other) for other in options]
        else:
            pairs = [(other, value) for other in options]
        best_pair = min(
            pairs,
            key=lambda pair: len(cut_mismatches(pair[0], pair[1], props)),
            default=None,
        )
        if best_pair is None:  # pragma: no cover - defensive
            return []
        left, right = best_pair
        mismatches = cut_mismatches(left, right, props)
        if not mismatches:  # pragma: no cover - no support implies mismatch
            return []
        if i < j:
            left_shot, right_shot = scene.shots[i], scene.shots[j]
        else:
            left_shot, right_shot = scene.shots[j], scene.shots[i]
        return [
            cut_reason(
                left_shot,
                right_shot,
                left,
                right,
                mismatches,
                note="（该镜头的其余候选素材同样接不上）",
            )
        ]

    def revise(i: int, j: int) -> tuple[bool, list[dict]]:
        """Remove values of domain i that have no support in domain j."""
        changed = False
        reasons: list[dict] = []
        for value in list(domains[i]):
            if i < j:
                has_support = any(support(value, other) for other in domains[j])
            else:
                has_support = any(support(other, value) for other in domains[j])
            if has_support:
                continue
            reasons.extend(explain(i, j, value, domains[j] or [value]))
            domains[i].remove(value)
            changed = True
        return changed, reasons

    forward = [(i, i + 1) for i in range(len(scene.shots) - 1)]
    queue: list[tuple[int, int]] = forward + [(j, i) for (i, j) in forward]
    while queue:
        i, j = queue.pop()
        changed, reasons = revise(i, j)
        if not changed:
            continue
        if not domains[i]:
            shot = scene.shots[i]
            locked_note = "（该镜头已锁定，锁片与相邻镜头接不上）" if shot.locked_take_id else ""
            if locked_note and reasons:
                first = reasons[0]
                reasons = [
                    {
                        **first,
                        "message": first["message"] + locked_note,
                    }
                ]
            reasons.append(
                _reason(
                    "NO_SUPPORTING_TAKE",
                    f"镜头 {shot.position}「{shot.label}」没有能与相邻镜头接上的素材，整场无解"
                    + locked_note,
                    shot_id=shot.id,
                    shot_position=shot.position,
                )
            )
            return Plan(feasible=False, reasons=reasons)
        for k in (i - 1, i + 1):
            if 0 <= k < len(scene.shots):
                queue.append((k, i))

    # Arc consistency on a path guarantees a complete assignment.  Build it
    # greedily; every chosen value keeps a support in the next domain.
    selection: list[TakeData] = []
    for index, domain in enumerate(domains):
        chosen: Optional[TakeData] = None
        for take in domain:
            if index == 0 or support(selection[-1], take):
                chosen = take
                break
        if chosen is None:  # pragma: no cover - impossible after AC on a path
            return Plan(
                feasible=False,
                reasons=[_reason("NO_SELECTION", "在全部素材组合中找不到能接上的选法")],
            )
        selection.append(chosen)

    return Plan(feasible=True, selection=selection)
