import json
import sqlite3
import threading
import time
import uuid
from typing import Any, Iterable

from podcast_generation.settings import APP_DB_PATH

_SCHEMA = """
CREATE TABLE IF NOT EXISTS notebooks (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    slug        TEXT PRIMARY KEY,
    notebook_id TEXT,                     -- the notebook this source belongs to
    title       TEXT NOT NULL,
    filename    TEXT NOT NULL,
    pdf_path    TEXT NOT NULL,
    pages       INTEGER NOT NULL,
    status      TEXT NOT NULL,            -- processing | ready | failed
    stage       TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'pdf',  -- pdf | youtube
    url         TEXT NOT NULL DEFAULT '',     -- youtube: the video's link
    author      TEXT NOT NULL DEFAULT '',     -- youtube: the channel
    duration    INTEGER NOT NULL DEFAULT 0,   -- youtube: length in seconds
    indexed     INTEGER NOT NULL DEFAULT 1    -- 0 for a short transcript the model reads whole (no chunks, no digest)
);
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    notebook_id TEXT,
    title       TEXT NOT NULL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    llm_cost    REAL NOT NULL DEFAULT 0   -- USD the model calls of this chat have cost
);
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    notebook_id TEXT,
    kind        TEXT NOT NULL,            -- generate
    slug        TEXT NOT NULL,
    status      TEXT NOT NULL,            -- running | awaiting_approval | done | failed
    stage       TEXT NOT NULL DEFAULT '', -- content | production
    gate        TEXT,                     -- JSON: what the user is being asked to approve
    result      TEXT,                     -- JSON
    error       TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    llm_cost    REAL NOT NULL DEFAULT 0   -- USD the model calls of this episode run have cost
);
CREATE TABLE IF NOT EXISTS episodes (
    id              TEXT PRIMARY KEY,
    notebook_id     TEXT,
    slug            TEXT NOT NULL,
    title           TEXT NOT NULL,
    audio_path      TEXT NOT NULL,
    script_path     TEXT NOT NULL,
    job_id          TEXT NOT NULL,
    created_at      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
    id              TEXT PRIMARY KEY,
    notebook_id     TEXT,
    title           TEXT NOT NULL,
    format          TEXT NOT NULL,
    source_slugs    TEXT NOT NULL,
    status          TEXT NOT NULL,
    content         TEXT NOT NULL,
    error           TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL,
    llm_cost        REAL NOT NULL DEFAULT 0   -- USD the model calls of this report have cost
);
CREATE TABLE IF NOT EXISTS infographics (
    id              TEXT PRIMARY KEY,
    notebook_id     TEXT,
    title           TEXT NOT NULL,
    source_slugs    TEXT NOT NULL,
    status          TEXT NOT NULL,
    img_path        TEXT NOT NULL DEFAULT '',  -- path in the data store, set when the image is done
    aspect_ratio    TEXT NOT NULL,
    instruction     TEXT NOT NULL DEFAULT '',  -- the user's steering for the prompt writer
    stage           TEXT NOT NULL DEFAULT '',  -- what the run is doing now, for the Studio panel
    review          TEXT,                      -- JSON: the critic's scores for the shipped image
    brief           TEXT,                      -- JSON: the facts the image carries (title, summary, sections)
    drawing_prompt  TEXT NOT NULL DEFAULT '',  -- the prompt the image was drawn from, kept for redraws and edits
    error           TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL,
    llm_cost        REAL NOT NULL DEFAULT 0   -- USD the model calls of this infographic have cost
);
CREATE TABLE IF NOT EXISTS figures (
    id              TEXT PRIMARY KEY,
    notebook_id     TEXT,
    session_id      TEXT NOT NULL,
    kind            TEXT NOT NULL, -- svg or demo
    title           TEXT NOT NULL,
    prompt          TEXT NOT NULL,
    stage           TEXT NOT NULL DEFAULT '',
    notes           TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL,
    content         TEXT NOT NULL DEFAULT '',
    error           TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL,
    delivered_at    REAL                      -- when the result was sent to the chat agent, NULL until then
);
"""

_PREFERENCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS preferences (
    id            TEXT PRIMARY KEY,
    scope         TEXT NOT NULL CHECK (scope IN ('global','notebook')),
    notebook_id   TEXT,                      -- NULL if global
    attribute     TEXT NOT NULL,             -- from a fixed vocabulary
    value         TEXT NOT NULL,
    signal        TEXT NOT NULL CHECK (signal IN ('explicit','implicit')),
    evidence      TEXT NOT NULL DEFAULT '',  -- the user's own words that justified it
    session_id    TEXT,                      -- provenance
    hits          INTEGER NOT NULL DEFAULT 1,-- implicit: times observed
    status        TEXT NOT NULL CHECK (status IN ('active','superseded','retracted')),
    superseded_by TEXT,                      -- nullable
    created_at    REAL NOT NULL,
    CHECK ((scope = 'global') = (notebook_id IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_pref
    ON preferences(scope, COALESCE(notebook_id,''), attribute) WHERE status = 'active';
"""

# Tables whose rows belong to a notebook.
_NOTEBOOK_TABLES = ("sources", "sessions", "jobs", "episodes")
DEFAULT_NOTEBOOK_TITLE = "My notebook"

# Columns `sources` gained after the first release, for databases that lack them.
_SOURCE_COLUMNS = {
    "kind": "TEXT NOT NULL DEFAULT 'pdf'",
    "url": "TEXT NOT NULL DEFAULT ''",
    "author": "TEXT NOT NULL DEFAULT ''",
    "duration": "INTEGER NOT NULL DEFAULT 0",
    "indexed": "INTEGER NOT NULL DEFAULT 1",
}

# Columns `infographics` gained while it was being built, for databases that lack them.
_INFOGRAPHIC_COLUMNS = {
    "instruction": "TEXT NOT NULL DEFAULT ''",
    "stage": "TEXT NOT NULL DEFAULT ''",
    "review": "TEXT",
    "brief": "TEXT",
    "drawing_prompt": "TEXT NOT NULL DEFAULT ''",
}

# Tables that keep what their model calls cost (see services/llm_usage.py).
COST_TABLES = ("sessions", "jobs", "reports", "infographics")

_JSON_COLUMNS = {"gate", "result", "source_slugs", "review", "brief"}
_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def init(path=None) -> None:
    """(Re)open the database and create the tables. Safe to call more than once."""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = sqlite3.connect(path or APP_DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")  # the API and the worker process both write this database
        _conn.executescript(_SCHEMA)
        _conn.executescript(_PREFERENCES_SCHEMA)
        _migrate(_conn)
        _conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring a database created before notebooks existed up to date.

    Adds the `notebook_id` columns and moves every existing source, chat, job and episode into one
    default notebook, so nothing the user already has disappears. Does nothing on a current database.
    """
    for table in _NOTEBOOK_TABLES:
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "notebook_id" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN notebook_id TEXT")

    # Sources made before videos existed are all indexed PDFs, which is what these defaults say.
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(sources)")}
    for name, definition in _SOURCE_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE sources ADD COLUMN {name} {definition}")

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(infographics)")}
    for name, definition in _INFOGRAPHIC_COLUMNS.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE infographics ADD COLUMN {name} {definition}")

    for table in COST_TABLES:  # rows from before costs were tracked start at 0
        columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if "llm_cost" not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN llm_cost REAL NOT NULL DEFAULT 0")

    orphans = sum(
        conn.execute(f"SELECT COUNT(*) FROM {table} WHERE notebook_id IS NULL").fetchone()[0] for table in _NOTEBOOK_TABLES
    )
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(preferences)")}
    if "signal" not in columns and conn.execute("SELECT COUNT(*) FROM preferences").fetchone()[0] == 0:
        conn.execute("DROP TABLE preferences")  # the first draft of the table, never filled: recreate it in its final shape
        conn.executescript(_PREFERENCES_SCHEMA)
    if not orphans:
        return
    row = conn.execute("SELECT id FROM notebooks ORDER BY created_at LIMIT 1").fetchone()
    if row:
        notebook_id = row["id"]
    else:
        notebook_id, ts = new_id(), now()
        conn.execute(
            "INSERT INTO notebooks (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            [notebook_id, DEFAULT_NOTEBOOK_TITLE, ts, ts],
        )
    for table in ("sources", "sessions"):
        conn.execute(f"UPDATE {table} SET notebook_id = ? WHERE notebook_id IS NULL", [notebook_id])
    for table in ("jobs", "episodes"):  # follow their source; fall back for ones whose source was deleted
        conn.execute(
            f"UPDATE {table} SET notebook_id = (SELECT notebook_id FROM sources WHERE sources.slug = {table}.slug) "
            "WHERE notebook_id IS NULL"
        )
        conn.execute(f"UPDATE {table} SET notebook_id = ? WHERE notebook_id IS NULL", [notebook_id])


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def now() -> float:
    return time.time()


def _decode(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    for key in _JSON_COLUMNS & out.keys():
        out[key] = json.loads(out[key]) if out[key] else None
    return out


def _encode(values: dict[str, Any]) -> dict[str, Any]:
    return {k: (json.dumps(v) if k in _JSON_COLUMNS and v is not None else v) for k, v in values.items()}


def query(sql: str, params: Iterable = ()) -> list[dict]:
    with _lock:
        assert _conn is not None, "db.init() has not been called"
        return [_decode(r) for r in _conn.execute(sql, tuple(params)).fetchall()]


def one(sql: str, params: Iterable = ()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: Iterable = ()) -> int:
    """Run one statement and commit it. Returns the number of changed rows, which shows whether a conditional UPDATE won a claim."""
    with _lock:
        assert _conn is not None, "db.init() has not been called"
        changed = _conn.execute(sql, tuple(params)).rowcount
        _conn.commit()
        return changed

def execute_many(statements: list[tuple[str, Iterable]]) -> None:
    """Run several statements as one unit: all are saved, or none are."""
    with _lock:
        assert _conn is not None, "db.init() has not been called"
        try:
            for sql, params in statements:
                _conn.execute(sql, tuple(params))
            _conn.commit()
        except Exception:
            _conn.rollback()
            raise


def insert(table: str, values: dict[str, Any]) -> None:
    values = _encode(values)
    cols = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", values.values())


def update(table: str, key_col: str, key: str, **values: Any) -> None:
    values = _encode(values)
    sets = ", ".join(f"{c} = ?" for c in values)
    execute(f"UPDATE {table} SET {sets} WHERE {key_col} = ?", [*values.values(), key])
