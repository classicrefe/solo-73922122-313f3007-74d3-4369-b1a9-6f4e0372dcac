"""HTTP API for the single-scene continuity board."""

from __future__ import annotations

import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import continuity
from .continuity import SceneData
from .db import Database, write_transaction
from .models import (
    CorrectionResultOut,
    HealthOut,
    LimitsOut,
    LockOut,
    LockRequest,
    LockResultOut,
    PlanOut,
    PlanReasonOut,
    PropCreate,
    PropOut,
    PropRecordOut,
    PropUpdate,
    RecordDeleteResultOut,
    ResetResultOut,
    SceneOut,
    SceneUpdate,
    SceneUpdateOut,
    SelectionItemOut,
    ShotCreate,
    ShotOut,
    ShotUpdate,
    TakeCreate,
    TakeOut,
    TakePropInput,
    TakePropUpdate,
    TakeUpdate,
    UnlockResultOut,
)

MAX_PROPS = 3
MAX_SHOTS = 8
MAX_TAKES_PER_SHOT = 3
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _conn(request: Request):
    conn = request.app.state.db.connect()
    try:
        yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Row helpers
# --------------------------------------------------------------------------
def _require_scene(conn: sqlite3.Connection) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM scene WHERE id = 1").fetchone()
    if row is None:
        raise HTTPException(status_code=409, detail="场次尚未创建，请先 PUT /api/scene")
    return row


def _touch_scene(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE scene SET updated_at = ? WHERE id = 1", (now_iso(),))


def _require_shot(conn: sqlite3.Connection, shot_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM shots WHERE id = ? AND scene_id = 1", (shot_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"镜头 {shot_id} 不存在")
    return row


def _require_take(conn: sqlite3.Connection, shot_id: int, take_id: int) -> sqlite3.Row:
    shot = _require_shot(conn, shot_id)
    row = conn.execute(
        "SELECT * FROM takes WHERE id = ? AND shot_id = ?", (take_id, shot["id"])
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"镜头 {shot['position']} 下没有素材 {take_id}")
    return row


def _require_prop(conn: sqlite3.Connection, prop_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM props WHERE id = ? AND scene_id = 1", (prop_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"道具 {prop_id} 不存在")
    return row


def _lock_rows(conn: sqlite3.Connection) -> list[LockOut]:
    rows = conn.execute(
        """
        SELECT l.shot_id, s.position AS shot_position, s.label AS shot_label,
               l.take_id, t.position AS take_position, t.label AS take_label,
               l.locked_at
        FROM locks l
        JOIN shots s ON s.id = l.shot_id
        JOIN takes t ON t.id = l.take_id
        ORDER BY s.position
        """
    ).fetchall()
    return [
        LockOut(
            shot_id=row["shot_id"],
            shot_position=row["shot_position"],
            shot_label=row["shot_label"],
            take_id=row["take_id"],
            take_position=row["take_position"],
            take_label=row["take_label"],
            locked_at=row["locked_at"],
        )
        for row in rows
    ]


def _record_out(
    conn: sqlite3.Connection, take_id: int, prop: sqlite3.Row
) -> PropRecordOut:
    record = conn.execute(
        "SELECT * FROM take_props WHERE take_id = ? AND prop_id = ?",
        (take_id, prop["id"]),
    ).fetchone()
    if record is None:
        return PropRecordOut(
            prop_id=prop["id"],
            prop_name=prop["name"],
            head=None,
            tail=None,
            changeable=False,
            recorded=False,
            within_take_consistent=True,
        )
    head, tail = record["head_state"], record["tail_state"]
    changeable = bool(record["changeable"])
    return PropRecordOut(
        prop_id=prop["id"],
        prop_name=prop["name"],
        head=head,
        tail=tail,
        changeable=changeable,
        recorded=True,
        within_take_consistent=changeable or head == tail,
    )


def _scene_out(conn: sqlite3.Connection) -> SceneOut:
    scene = _require_scene(conn)
    props = conn.execute(
        "SELECT * FROM props WHERE scene_id = 1 ORDER BY position"
    ).fetchall()
    prop_rows = [PropOut(id=p["id"], position=p["position"], name=p["name"]) for p in props]
    shots = conn.execute(
        "SELECT * FROM shots WHERE scene_id = 1 ORDER BY position"
    ).fetchall()
    locks_by_shot = {lock.shot_id: lock for lock in _lock_rows(conn)}

    shot_outs: list[ShotOut] = []
    for shot in shots:
        takes = conn.execute(
            "SELECT * FROM takes WHERE shot_id = ? ORDER BY position", (shot["id"],)
        ).fetchall()
        take_outs = []
        for take in takes:
            records = [_record_out(conn, take["id"], prop) for prop in props]
            take_outs.append(
                TakeOut(
                    id=take["id"],
                    position=take["position"],
                    label=take["label"],
                    locked=locks_by_shot.get(shot["id"]) is not None
                    and locks_by_shot[shot["id"]].take_id == take["id"],
                    consistent=all(record.within_take_consistent for record in records),
                    prop_records=records,
                )
            )
        lock = locks_by_shot.get(shot["id"])
        shot_outs.append(
            ShotOut(
                id=shot["id"],
                position=shot["position"],
                label=shot["label"],
                locked_take_id=lock.take_id if lock else None,
                takes=take_outs,
            )
        )

    locked_list = list(locks_by_shot.values())
    plan = _plan_out(conn, locked_list)

    return SceneOut(
        id=scene["id"],
        name=scene["name"],
        created_at=scene["created_at"],
        updated_at=scene["updated_at"],
        limits=LimitsOut(),
        props=prop_rows,
        shots=shot_outs,
        locks=locked_list,
        plan=plan,
    )


def _plan_out(conn: sqlite3.Connection, locks: list[LockOut]) -> PlanOut:
    scene_data = continuity.load_scene(conn)
    if scene_data is None:
        return PlanOut(
            feasible=False,
            locked_takes=locks,
            selection=None,
            reasons=[
                PlanReasonOut(code="NO_SCENE", message="场次尚未创建")
            ],
        )
    plan = continuity.solve(scene_data)
    selection = None
    if plan.feasible:
        selection = [
            SelectionItemOut(
                shot_id=shot.id,
                shot_position=shot.position,
                shot_label=shot.label,
                take_id=take.id,
                take_position=take.position,
                take_label=take.label,
                locked=shot.locked_take_id == take.id,
                head_states={name: take.state(name, "head") for name in scene_data.prop_order},
                tail_states={name: take.state(name, "tail") for name in scene_data.prop_order},
            )
            for shot, take in zip(scene_data.shots, plan.selection)
        ]
    return PlanOut(
        feasible=plan.feasible,
        locked_takes=locks,
        selection=selection,
        reasons=[PlanReasonOut(**reason) for reason in plan.reasons],
    )


# --------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------
def create_app(database_path: Optional[str] = None) -> FastAPI:
    db_path = database_path or os.environ.get("CONTINUITY_DB", "/data/scene.db")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db = Database(db_path)
        conn = app.state.db.connect()
        try:
            if conn.execute("SELECT * FROM scene WHERE id = 1").fetchone() is None:
                ts = now_iso()
                conn.execute(
                    "INSERT INTO scene (id, name, created_at, updated_at) VALUES (1, ?, ?, ?)",
                    ("未命名场次", ts, ts),
                )
        finally:
            conn.close()
        yield

    app = FastAPI(
        title="场记 · 剪辑连续性与选片",
        version="1.0.0",
        description=(
            "一场戏的道具连续性看板。按剪辑顺序记录至多 8 个镜头，每镜至多 3 条素材，"
            "整场跟踪至多 3 件道具。每条素材逐件记录道具的片头/片尾状态（未入镜留空），"
            "并标记该条内允许变化的道具。每镜选一条素材；相邻素材接点处的道具状态必须一致，"
            "未被标记可变的道具在单条内也须首尾一致。\n\n"
            "⚠️ 所有写操作都会重算整场；锁定/改选接不上时返回 409 并保持原锁片不变。"
        ),
        lifespan=lifespan,
    )

    # -- health ------------------------------------------------------------
    @app.get("/health", response_model=HealthOut, tags=["meta"])
    def health(request: Request):
        db: Database = request.app.state.db
        conn = db.connect()
        try:
            conn.execute("SELECT 1")
        finally:
            conn.close()
        return HealthOut(status="ok", database=db.path)

    @app.get("/docs-ui", include_in_schema=False)
    def docs_redirect():
        return HTMLResponse(
            '<meta http-equiv="refresh" content="0; url=/docs">'
            '<p>前往 <a href="/docs">/docs</a> 试选片。</p>'
        )

    @app.get("/", include_in_schema=False)
    def root():
        return HTMLResponse(
            '<h1>场记 · 剪辑连续性与选片</h1>'
            '<p><a href="/docs">打开 /docs 试选片</a> · '
            '<a href="/api/scene">查看当前整场 JSON</a></p>'
        )

    # -- scene -------------------------------------------------------------
    @app.put("/api/scene", response_model=SceneUpdateOut, tags=["scene"])
    def update_scene(
        body: SceneUpdate,
        conn: sqlite3.Connection = Depends(_conn),
    ):
        _require_scene(conn)
        with write_transaction(conn):
            conn.execute(
                "UPDATE scene SET name = ?, updated_at = ? WHERE id = 1",
                (body.name, now_iso()),
            )
        row = _require_scene(conn)
        return SceneUpdateOut(
            id=row["id"], name=row["name"], created_at=row["created_at"], updated_at=row["updated_at"]
        )

    @app.get("/api/scene", response_model=SceneOut, tags=["scene"])
    def get_scene(conn: sqlite3.Connection = Depends(_conn)):
        return _scene_out(conn)

    @app.delete("/api/scene", response_model=ResetResultOut, tags=["scene"])
    def reset_scene(conn: sqlite3.Connection = Depends(_conn)):
        with write_transaction(conn):
            ts = now_iso()
            for table in ("take_props", "locks", "takes", "shots", "props", "scene"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute(
                "INSERT INTO scene (id, name, created_at, updated_at) VALUES (1, ?, ?, ?)",
                ("未命名场次", ts, ts),
            )
        return ResetResultOut(reset=True, scene=_scene_out(conn))

    # -- props -------------------------------------------------------------
    @app.post("/api/props", response_model=PropOut, status_code=201, tags=["props"])
    def add_prop(body: PropCreate, conn: sqlite3.Connection = Depends(_conn)):
        _require_scene(conn)
        with write_transaction(conn):
            count = conn.execute("SELECT COUNT(*) FROM props WHERE scene_id = 1").fetchone()[0]
            if count >= MAX_PROPS:
                raise HTTPException(status_code=409, detail=f"整场最多跟踪 {MAX_PROPS} 件道具")
            clash = conn.execute(
                "SELECT 1 FROM props WHERE scene_id = 1 AND name = ?", (body.name,)
            ).fetchone()
            if clash:
                raise HTTPException(status_code=409, detail=f"道具「{body.name}」已存在")
            position = conn.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 AS p FROM props WHERE scene_id = 1"
            ).fetchone()["p"]
            cur = conn.execute(
                "INSERT INTO props (scene_id, position, name) VALUES (1, ?, ?)",
                (position, body.name),
            )
            _touch_scene(conn)
        return PropOut(id=cur.lastrowid, position=position, name=body.name)

    @app.patch("/api/props/{prop_id}", response_model=PropOut, tags=["props"])
    def rename_prop(prop_id: int, body: PropUpdate, conn: sqlite3.Connection = Depends(_conn)):
        prop = _require_prop(conn, prop_id)
        with write_transaction(conn):
            clash = conn.execute(
                "SELECT 1 FROM props WHERE scene_id = 1 AND name = ? AND id != ?",
                (body.name, prop_id),
            ).fetchone()
            if clash:
                raise HTTPException(status_code=409, detail=f"道具「{body.name}」已存在")
            conn.execute("UPDATE props SET name = ? WHERE id = ?", (body.name, prop_id))
            _touch_scene(conn)
        return PropOut(id=prop_id, position=prop["position"], name=body.name)

    @app.delete("/api/props/{prop_id}", response_model=SceneOut, tags=["props"])
    def delete_prop(prop_id: int, conn: sqlite3.Connection = Depends(_conn)):
        _require_prop(conn, prop_id)
        with write_transaction(conn):
            conn.execute("DELETE FROM props WHERE id = ?", (prop_id,))
            remaining = conn.execute(
                "SELECT id, position FROM props WHERE scene_id = 1 ORDER BY position"
            ).fetchall()
            for new_position, row in enumerate(remaining, start=1):
                conn.execute(
                    "UPDATE props SET position = ? WHERE id = ?", (new_position, row["id"])
                )
            _touch_scene(conn)
        return _scene_out(conn)

    # -- shots -------------------------------------------------------------
    @app.post("/api/shots", response_model=ShotOut, status_code=201, tags=["shots"])
    def add_shot(body: ShotCreate, conn: sqlite3.Connection = Depends(_conn)):
        _require_scene(conn)
        with write_transaction(conn):
            count = conn.execute("SELECT COUNT(*) FROM shots WHERE scene_id = 1").fetchone()[0]
            if count >= MAX_SHOTS:
                raise HTTPException(status_code=409, detail=f"整场最多 {MAX_SHOTS} 个镜头")
            position = count + 1
            label = (body.label or "").strip() or f"镜头 {position}"
            cur = conn.execute(
                "INSERT INTO shots (scene_id, position, label) VALUES (1, ?, ?)",
                (position, label),
            )
            _touch_scene(conn)
        return ShotOut(
            id=cur.lastrowid,
            position=position,
            label=label,
            locked_take_id=None,
            takes=[],
        )

    @app.patch("/api/shots/{shot_id}", response_model=ShotOut, tags=["shots"])
    def update_shot(shot_id: int, body: ShotUpdate, conn: sqlite3.Connection = Depends(_conn)):
        shot = _require_shot(conn, shot_id)
        label = (body.label or "").strip() or f"镜头 {shot['position']}"
        with write_transaction(conn):
            conn.execute("UPDATE shots SET label = ? WHERE id = ?", (label, shot_id))
            _touch_scene(conn)
        scene_out = _scene_out(conn)
        return next(item for item in scene_out.shots if item.id == shot_id)

    @app.delete("/api/shots/{shot_id}", response_model=SceneOut, tags=["shots"])
    def delete_shot(shot_id: int, conn: sqlite3.Connection = Depends(_conn)):
        """Remove a shot and renumber the rest, keeping editing order contiguous."""
        _require_shot(conn, shot_id)
        with write_transaction(conn):
            conn.execute("DELETE FROM shots WHERE id = ?", (shot_id,))
            remaining = conn.execute(
                "SELECT id FROM shots WHERE scene_id = 1 ORDER BY position"
            ).fetchall()
            for new_position, row in enumerate(remaining, start=1):
                conn.execute(
                    "UPDATE shots SET position = ? WHERE id = ?", (new_position, row["id"])
                )
            _touch_scene(conn)
        return _scene_out(conn)

    # -- takes -------------------------------------------------------------
    @app.post("/api/shots/{shot_id}/takes", response_model=TakeOut, status_code=201, tags=["takes"])
    def add_take(
        shot_id: int,
        body: TakeCreate,
        conn: sqlite3.Connection = Depends(_conn),
    ):
        shot = _require_shot(conn, shot_id)
        with write_transaction(conn):
            count = conn.execute(
                "SELECT COUNT(*) FROM takes WHERE shot_id = ?", (shot_id,)
            ).fetchone()[0]
            if count >= MAX_TAKES_PER_SHOT:
                raise HTTPException(status_code=409, detail=f"每个镜头最多 {MAX_TAKES_PER_SHOT} 条素材")
            position = count + 1
            label = (body.label or "").strip() or f"{shot['position']}{ALPHABET[position - 1]}"
            cur = conn.execute(
                "INSERT INTO takes (shot_id, position, label) VALUES (?, ?, ?)",
                (shot_id, position, label),
            )
            take_id = cur.lastrowid
            for item in body.props:
                _require_prop(conn, item.prop_id)
                _upsert_take_prop(conn, take_id, item)
            _touch_scene(conn)
        scene_out = _scene_out(conn)
        shot_out = next(item for item in scene_out.shots if item.id == shot_id)
        return next(item for item in shot_out.takes if item.id == take_id)

    @app.patch("/api/shots/{shot_id}/takes/{take_id}", response_model=TakeOut, tags=["takes"])
    def update_take(
        shot_id: int, take_id: int, body: TakeUpdate, conn: sqlite3.Connection = Depends(_conn)
    ):
        take = _require_take(conn, shot_id, take_id)
        label = (body.label or "").strip() or take["label"]
        with write_transaction(conn):
            conn.execute("UPDATE takes SET label = ? WHERE id = ?", (label, take_id))
            _touch_scene(conn)
        scene_out = _scene_out(conn)
        shot_out = next(item for item in scene_out.shots if item.id == shot_id)
        return next(item for item in shot_out.takes if item.id == take_id)

    @app.delete("/api/shots/{shot_id}/takes/{take_id}", response_model=SceneOut, tags=["takes"])
    def delete_take(shot_id: int, take_id: int, conn: sqlite3.Connection = Depends(_conn)):
        _require_take(conn, shot_id, take_id)
        with write_transaction(conn):
            conn.execute("DELETE FROM takes WHERE id = ?", (take_id,))
            remaining = conn.execute(
                "SELECT id FROM takes WHERE shot_id = ? ORDER BY position", (shot_id,)
            ).fetchall()
            for new_position, row in enumerate(remaining, start=1):
                conn.execute(
                    "UPDATE takes SET position = ? WHERE id = ?", (new_position, row["id"])
                )
            _touch_scene(conn)
        return _scene_out(conn)

    # -- prop records on a take -------------------------------------------
    @app.put(
        "/api/shots/{shot_id}/takes/{take_id}/props/{prop_id}",
        response_model=CorrectionResultOut,
        tags=["records"],
    )
    def set_record(
        shot_id: int,
        take_id: int,
        prop_id: int,
        body: TakePropUpdate,
        conn: sqlite3.Connection = Depends(_conn),
    ):
        """Create or correct a prop record.  Always saves; the shot's lock stays."""
        shot = _require_shot(conn, shot_id)
        _require_take(conn, shot_id, take_id)
        prop = _require_prop(conn, prop_id)
        with write_transaction(conn):
            _upsert_take_prop(conn, take_id, TakePropInput(
                prop_id=prop_id, head=body.head, tail=body.tail, changeable=body.changeable,
            ))
            _touch_scene(conn)
            lock = _lock_for_shot(conn, shot_id)
        record = _record_out(conn, take_id, prop)
        return CorrectionResultOut(
            saved=True,
            shot_id=shot_id,
            shot_position=shot["position"],
            take_id=take_id,
            take_label=next(
                row["label"]
                for row in conn.execute("SELECT label FROM takes WHERE id = ?", (take_id,)).fetchall()
            ),
            record=record,
            lock=lock,
            plan=_plan_out(conn, _lock_rows(conn)),
        )

    @app.delete(
        "/api/shots/{shot_id}/takes/{take_id}/props/{prop_id}",
        response_model=RecordDeleteResultOut,
        tags=["records"],
    )
    def delete_record(
        shot_id: int,
        take_id: int,
        prop_id: int,
        conn: sqlite3.Connection = Depends(_conn),
    ):
        """Remove a prop record (back to "not recorded" == blank/blank)."""
        _require_shot(conn, shot_id)
        _require_take(conn, shot_id, take_id)
        _require_prop(conn, prop_id)
        with write_transaction(conn):
            conn.execute(
                "DELETE FROM take_props WHERE take_id = ? AND prop_id = ?",
                (take_id, prop_id),
            )
            _touch_scene(conn)
            lock = _lock_for_shot(conn, shot_id)
        return RecordDeleteResultOut(
            deleted=True,
            shot_id=shot_id,
            take_id=take_id,
            prop_id=prop_id,
            lock=lock,
            plan=_plan_out(conn, _lock_rows(conn)),
        )

    # -- locks -------------------------------------------------------------
    @app.post(
        "/api/shots/{shot_id}/lock",
        response_model=LockResultOut,
        tags=["locks"],
    )
    def lock_take(
        shot_id: int,
        body: LockRequest,
        conn: sqlite3.Connection = Depends(_conn),
    ):
        """Lock or switch a shot's take after validating the whole scene.

        Returns 409 when the candidate breaks continuity.  In that case the
        previous lock (if any) is left untouched.
        """
        shot = _require_shot(conn, shot_id)
        candidate = _require_take(conn, shot_id, body.take_id)

        with write_transaction(conn):
            previous = _lock_for_shot(conn, shot_id)
            # Apply the candidate to an in-memory view first, then solve.
            trial = _load_with_override(conn, {shot_id: body.take_id})
            plan = continuity.solve(trial)
            if not plan.feasible:
                # Build the kept plan inside the transaction so the reported
                # "unchanged" state is the exact state we rolled back to.
                kept_plan = _plan_out(conn, _lock_rows(conn))
                return JSONResponse(
                    status_code=409,
                    content={
                        "changed": False,
                        "kept_lock": previous.model_dump() if previous else None,
                        "reason": _conflict_payload(
                            shot, candidate, plan, previous, trial
                        ),
                        "plan": kept_plan.model_dump(),
                    },
                )
            conn.execute(
                "INSERT INTO locks (shot_id, take_id, locked_at) VALUES (?, ?, ?) "
                "ON CONFLICT(shot_id) DO UPDATE SET take_id = excluded.take_id, "
                "locked_at = excluded.locked_at",
                (shot_id, body.take_id, now_iso()),
            )
            _touch_scene(conn)
            lock = _lock_for_shot(conn, shot_id)

        return LockResultOut(
            changed=(previous is None) or previous.take_id != body.take_id,
            lock=lock,
            plan=_plan_out(conn, _lock_rows(conn)),
        )

    @app.delete(
        "/api/shots/{shot_id}/lock",
        response_model=UnlockResultOut,
        tags=["locks"],
    )
    def unlock_take(shot_id: int, conn: sqlite3.Connection = Depends(_conn)):
        _require_shot(conn, shot_id)
        with write_transaction(conn):
            changed = conn.execute("DELETE FROM locks WHERE shot_id = ?", (shot_id,)).rowcount > 0
            _touch_scene(conn)
        return UnlockResultOut(changed=changed, plan=_plan_out(conn, _lock_rows(conn)))

    return app


# --------------------------------------------------------------------------
# Internal helpers for lock validation
# --------------------------------------------------------------------------
def _lock_for_shot(conn: sqlite3.Connection, shot_id: int) -> Optional[LockOut]:
    for lock in _lock_rows(conn):
        if lock.shot_id == shot_id:
            return lock
    return None


def _conflict_payload(
    shot: sqlite3.Row,
    candidate: sqlite3.Row,
    plan: continuity.Plan,
    previous: Optional[LockOut],
    trial_scene: SceneData,
) -> dict:
    """Diagnose a rejected lock using the candidate take plus every other lock.

    The returned ``trial_locks`` lists exactly which takes were treated as
    locked while solving: the candidate for the target shot and the untouched
    locks on every other shot.  ``plan`` is the whole-scene result computed
    under that trial view; the database keeps the previous lock and the
    caller separately returns the kept (unchanged) whole-scene plan.
    """
    shot_by_id = {item.id: item for item in trial_scene.shots}
    trial_locks = []
    for trial_shot in trial_scene.shots:
        if trial_shot.locked_take_id is None:
            continue
        take = next((t for t in trial_shot.takes if t.id == trial_shot.locked_take_id), None)
        trial_locks.append(
            {
                "shot_id": trial_shot.id,
                "shot_position": trial_shot.position,
                "shot_label": trial_shot.label,
                "take_id": trial_shot.locked_take_id,
                "take_label": take.label if take is not None else None,
                "is_trial_candidate": trial_shot.id == shot["id"],
            }
        )
    return {
        "code": "LOCK_WOULD_BREAK_SCENE",
        "message": (
            f"镜头 {shot['position']}「{shot['label']}」锁定素材「{candidate['label']}」"
            "会让整场接不上，已退回；原锁片保持不变"
        ),
        "shot_id": shot["id"],
        "shot_position": shot["position"],
        "candidate_take_id": candidate["id"],
        "candidate_take_label": candidate["label"],
        "kept_lock": previous.model_dump() if previous else None,
        "trial_locks": trial_locks,
        "reasons": plan.reasons,
    }


def _load_with_override(conn: sqlite3.Connection, override: dict[int, int]) -> SceneData:
    """Load the scene as if each shot's lock were the given take."""
    scene = continuity.load_scene(conn)
    if scene is None:  # pragma: no cover - scene always exists
        return SceneData(name="")
    shots = [
        continuity.ShotData(
            id=shot.id,
            position=shot.position,
            label=shot.label,
            takes=shot.takes,
            locked_take_id=override.get(shot.id, shot.locked_take_id),
        )
        for shot in scene.shots
    ]
    return SceneData(name=scene.name, prop_order=scene.prop_order, shots=shots)


def _upsert_take_prop(conn: sqlite3.Connection, take_id: int, item: TakePropInput) -> None:
    conn.execute(
        """
        INSERT INTO take_props (take_id, prop_id, head_state, tail_state, changeable)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(take_id, prop_id) DO UPDATE SET
            head_state = excluded.head_state,
            tail_state = excluded.tail_state,
            changeable = excluded.changeable
        """,
        (take_id, item.prop_id, item.head, item.tail, 1 if item.changeable else 0),
    )


#: Imported by /docs examples and tests.
app = create_app(
    os.environ.get("CONTINUITY_DB", str(Path(__file__).resolve().parent.parent / "data" / "scene.db"))
)
