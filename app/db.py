"""SQLite storage for the single scene.

The whole service owns exactly one scene row (id = 1).  Deleting the scene
removes every prop, shot, take, take-prop record and lock through the foreign
key cascades defined below.
"""

from __future__ import annotations

import contextlib
import sqlite3
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS scene (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    name        TEXT    NOT NULL DEFAULT '',
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS props (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scene_id    INTEGER NOT NULL REFERENCES scene(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL CHECK (position BETWEEN 1 AND 3),
    name        TEXT    NOT NULL,
    UNIQUE (scene_id, position),
    UNIQUE (scene_id, name)
);

CREATE TABLE IF NOT EXISTS shots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scene_id    INTEGER NOT NULL REFERENCES scene(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL CHECK (position BETWEEN 1 AND 8),
    label       TEXT    NOT NULL,
    UNIQUE (scene_id, position)
);

CREATE TABLE IF NOT EXISTS takes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    shot_id     INTEGER NOT NULL REFERENCES shots(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL CHECK (position BETWEEN 1 AND 3),
    label       TEXT    NOT NULL,
    UNIQUE (shot_id, position)
);

CREATE TABLE IF NOT EXISTS take_props (
    take_id     INTEGER NOT NULL REFERENCES takes(id) ON DELETE CASCADE,
    prop_id     INTEGER NOT NULL REFERENCES props(id) ON DELETE CASCADE,
    head_state  TEXT,                 -- NULL means "not in frame"
    tail_state  TEXT,                 -- NULL means "not in frame"
    changeable  INTEGER NOT NULL DEFAULT 0 CHECK (changeable IN (0, 1)),
    PRIMARY KEY (take_id, prop_id)
);

CREATE TABLE IF NOT EXISTS locks (
    shot_id     INTEGER PRIMARY KEY REFERENCES shots(id) ON DELETE CASCADE,
    take_id     INTEGER NOT NULL REFERENCES takes(id) ON DELETE CASCADE,
    locked_at   TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_takes_shot ON takes(shot_id);
CREATE INDEX IF NOT EXISTS idx_take_props_take ON take_props(take_id);
"""


class Database:
    """Tiny connection factory.  One connection per request."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._memory = self.path == ":memory:"
        self._keepalive: sqlite3.Connection | None = None
        if self._memory:
            # A named shared-cache memory database survives per-request
            # connections and is ideal for tests.  A unique name keeps separate
            # app instances isolated from each other.
            self._dsn = f"file:continuity_memdb_{uuid.uuid4().hex}?mode=memory&cache=shared"
        else:
            Path(self.path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            self._dsn = self.path
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        if self._memory:
            if self._keepalive is None:
                self._keepalive = self._open(uri=True)
            return self._open(uri=True)
        return self._open(uri=False)

    def _open(self, uri: bool) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._dsn,
            timeout=15,
            isolation_level=None,  # explicit transactions below
            uri=uri,
            # Each request uses one connection but FastAPI may run the
            # dependency teardown on a different worker thread.
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    def init_schema(self) -> None:
        conn = self._open(uri=self._memory)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(SCHEMA)
        finally:
            if not self._memory:
                conn.close()


@contextlib.contextmanager
def write_transaction(conn: sqlite3.Connection):
    """Serialise writers so lock validation and lock persistence are atomic."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
