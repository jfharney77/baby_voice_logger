"""SQLite storage. Undo and corrections are soft deletes, so nothing is lost.

`events` holds what was logged. `extractions` holds one row per call to the model, kept
whether or not it produced events, with what produced it (provider, model, effort,
prompt version) and what it was shown. Saved events link to their row by batch_id.
"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .schema import ExtractedEvent

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      TEXT NOT NULL,
    type          TEXT NOT NULL,
    at            TEXT NOT NULL,   -- ISO 8601 in the household timezone, with offset
    at_utc        TEXT NOT NULL,   -- same instant in UTC, for sorting and range queries
    details       TEXT NOT NULL,   -- JSON object
    raw_utterance TEXT NOT NULL,
    confidence    REAL NOT NULL,
    replaces_id   INTEGER,         -- the event this one corrected, if any
    created_at    TEXT NOT NULL,
    deleted_at    TEXT,            -- set when undone or replaced by a correction
    caregiver     TEXT             -- who logged it, as the page was set; NULL when not set
);
CREATE INDEX IF NOT EXISTS events_at_utc ON events (at_utc);
CREATE INDEX IF NOT EXISTS events_batch ON events (batch_id);

CREATE TABLE IF NOT EXISTS extractions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at       TEXT NOT NULL,   -- UTC, when the call finished
    utterance        TEXT NOT NULL,   -- exactly what was sent, same as events.raw_utterance
    input_source     TEXT,            -- 'speech', 'recording', 'typed', or NULL if the page didn't say
    transcribe_model TEXT,            -- speech-to-text model, only for 'recording'
    provider         TEXT NOT NULL,
    model            TEXT NOT NULL,
    effort           TEXT NOT NULL,
    prompt_version   TEXT NOT NULL,   -- api.extract.PROMPT_VERSION
    context          TEXT,            -- the full message the model was shown
    arguments        TEXT,            -- its raw record_event arguments, JSON, when it returned any
    outcome          TEXT NOT NULL,   -- saved, no_events, invalid, extraction_error, provider_error, future_time
    error            TEXT,            -- the message the caregiver saw, for any outcome but 'saved'
    latency_ms       INTEGER NOT NULL,
    batch_id         TEXT             -- events.batch_id of what was saved; NULL unless 'saved'
);
CREATE INDEX IF NOT EXISTS extractions_batch ON extractions (batch_id);
CREATE INDEX IF NOT EXISTS extractions_created ON extractions (created_at);
"""

# Columns added after the first release; init() adds any that an older database lacks.
ADDED_COLUMNS = {"events": {"caregiver": "TEXT"}}

EXTRACTION_FIELDS = (
    "utterance", "input_source", "transcribe_model", "provider", "model", "effort",
    "prompt_version", "context", "arguments", "outcome", "error", "latency_ms",
)


@contextmanager
def connect(db_path: Path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init(db_path: Path) -> None:
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)
        for table, columns in ADDED_COLUMNS.items():
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for name, kind in columns.items():
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["details"] = json.loads(d["details"])
    return d


def _insert_extraction(conn: sqlite3.Connection, extraction: dict, batch_id: str | None, now: str) -> int:
    row = {k: extraction.get(k) for k in EXTRACTION_FIELDS}
    if row["arguments"] is not None:
        row["arguments"] = json.dumps(row["arguments"])
    cols = ("created_at", "batch_id", *EXTRACTION_FIELDS)
    cur = conn.execute(
        f"INSERT INTO extractions ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
        (now, batch_id, *row.values()),
    )
    return cur.lastrowid


def record_extraction(db_path: Path, extraction: dict) -> int:
    """Keep a model call that saved nothing (a failure, or nothing to log). Returns its id."""
    with connect(db_path) as conn:
        return _insert_extraction(conn, extraction, None, _now_utc())


def list_extractions(
    db_path: Path, outcome: str | None = None, since: datetime | None = None, limit: int = 100
) -> list[dict]:
    """Model calls, newest first. `since` must be timezone-aware."""
    sql = "SELECT * FROM extractions WHERE 1=1"
    args: list = []
    if outcome is not None:
        sql += " AND outcome = ?"
        args.append(outcome)
    if since is not None:
        sql += " AND created_at >= ?"
        args.append(since.astimezone(timezone.utc).isoformat(timespec="seconds"))
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with connect(db_path) as conn:
        rows = [dict(r) for r in conn.execute(sql, args)]
    for r in rows:
        if r["arguments"] is not None:
            r["arguments"] = json.loads(r["arguments"])
    return rows


def insert_batch(
    db_path: Path,
    batch_id: str,
    events: list[ExtractedEvent],
    raw_utterance: str,
    tz: ZoneInfo,
    extraction: dict | None = None,
    caregiver: str | None = None,
) -> list[dict]:
    """Save one utterance's events. A correction hides the event it replaces.

    `caregiver` is who logged them (the name set on the page), stored on every event.

    If `extraction` is given, the model call that produced them is saved in the same
    transaction, so neither can exist without the other.
    """
    now = _now_utc()
    ids = []
    with connect(db_path) as conn:
        if extraction is not None:
            _insert_extraction(conn, extraction, batch_id, now)
        for e in events:
            cur = conn.execute(
                "INSERT INTO events (batch_id, type, at, at_utc, details, raw_utterance,"
                " confidence, replaces_id, created_at, caregiver) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    batch_id,
                    e.type,
                    e.at.astimezone(tz).isoformat(timespec="seconds"),
                    e.at.astimezone(timezone.utc).isoformat(timespec="seconds"),
                    json.dumps(e.details()),
                    raw_utterance,
                    e.confidence,
                    e.replaces_id,
                    now,
                    caregiver,
                ),
            )
            ids.append(cur.lastrowid)
            if e.replaces_id is not None:
                conn.execute(
                    "UPDATE events SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
                    (now, e.replaces_id),
                )
        marks = ",".join("?" * len(ids))
        rows = conn.execute(f"SELECT * FROM events WHERE id IN ({marks}) ORDER BY id", ids)
        return [_row(r) for r in rows]


def undo_batch(db_path: Path, batch_id: str) -> int:
    """Remove a batch's events and bring back anything they had replaced. Returns events removed."""
    now = _now_utc()
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, replaces_id FROM events WHERE batch_id = ? AND deleted_at IS NULL",
            (batch_id,),
        ).fetchall()
        for r in rows:
            conn.execute("UPDATE events SET deleted_at = ? WHERE id = ?", (now, r["id"]))
            if r["replaces_id"] is not None:
                conn.execute("UPDATE events SET deleted_at = NULL WHERE id = ?", (r["replaces_id"],))
        return len(rows)


def set_deleted(db_path: Path, event_id: int, deleted: bool) -> bool:
    """Hide one event, or bring a hidden one back. Returns False if there was nothing to change."""
    with connect(db_path) as conn:
        if deleted:
            cur = conn.execute(
                "UPDATE events SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
                (_now_utc(), event_id),
            )
        else:
            cur = conn.execute(
                "UPDATE events SET deleted_at = NULL WHERE id = ? AND deleted_at IS NOT NULL",
                (event_id,),
            )
        return cur.rowcount == 1


def recent_events(db_path: Path, limit: int = 5) -> list[dict]:
    """Most recently logged events first (by when they were entered, which is what corrections refer to)."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE deleted_at IS NULL ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [_row(r) for r in rows]


def list_events(db_path: Path, limit: int | None = None) -> list[dict]:
    """Events by when they happened, newest first."""
    sql = "SELECT * FROM events WHERE deleted_at IS NULL ORDER BY at_utc DESC, id DESC"
    args: tuple = ()
    if limit is not None:
        sql += " LIMIT ?"
        args = (limit,)
    with connect(db_path) as conn:
        return [_row(r) for r in conn.execute(sql, args)]


def medicine_names(db_path: Path, limit: int = 15) -> list[str]:
    """Medicine names as logged, most recently given first, one spelling per name (ignoring case)."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT json_extract(details, '$.name') AS name FROM events"
            " WHERE type = 'med' AND deleted_at IS NULL AND json_extract(details, '$.name') IS NOT NULL"
            " ORDER BY at_utc DESC, id DESC"
        )
        names: dict[str, str] = {}
        for r in rows:
            name = " ".join(str(r["name"]).split())
            if name and name.lower() not in names:
                names[name.lower()] = name
            if len(names) >= limit:
                break
        return list(names.values())


def query_events(
    db_path: Path,
    type: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int | None = None,
    caregiver: str | None = None,
) -> list[dict]:
    """Events that happened in [since, until), oldest first. Datetimes must be timezone-aware.

    `caregiver` matches the stored name ignoring case and surrounding spaces."""
    sql = "SELECT * FROM events WHERE deleted_at IS NULL"
    args: list = []
    if type is not None:
        sql += " AND type = ?"
        args.append(type)
    if caregiver is not None:
        sql += " AND lower(trim(caregiver)) = lower(trim(?))"
        args.append(caregiver)
    if since is not None:
        sql += " AND at_utc >= ?"
        args.append(since.astimezone(timezone.utc).isoformat(timespec="seconds"))
    if until is not None:
        sql += " AND at_utc < ?"
        args.append(until.astimezone(timezone.utc).isoformat(timespec="seconds"))
    sql += " ORDER BY at_utc, id"
    if limit is not None:
        sql += " LIMIT ?"
        args.append(limit)
    with connect(db_path) as conn:
        return [_row(r) for r in conn.execute(sql, args)]


def import_events(db_path: Path, events: list[dict], tz: ZoneInfo) -> tuple[int, int]:
    """Copy events from another database. Returns (imported, skipped).

    An event is skipped when one with the same type, time, wording and details is
    already here, so running an import twice adds nothing the second time.
    """
    now = _now_utc()
    batch_id = "import-" + now
    imported = skipped = 0
    with connect(db_path) as conn:
        for e in events:
            at: datetime = e["at"]
            at_utc = at.astimezone(timezone.utc).isoformat(timespec="seconds")
            details = json.dumps(e["details"], sort_keys=True)
            same = conn.execute(
                "SELECT details FROM events WHERE deleted_at IS NULL AND type = ? AND at_utc = ?"
                " AND raw_utterance = ?",
                (e["type"], at_utc, e["raw_utterance"]),
            ).fetchall()
            if any(json.dumps(json.loads(r["details"]), sort_keys=True) == details for r in same):
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO events (batch_id, type, at, at_utc, details, raw_utterance,"
                " confidence, replaces_id, created_at) VALUES (?,?,?,?,?,?,?,NULL,?)",
                (batch_id, e["type"], at.astimezone(tz).isoformat(timespec="seconds"), at_utc,
                 json.dumps(e["details"]), e["raw_utterance"], e["confidence"], now),
            )
            imported += 1
    return imported, skipped


def caregivers(db_path: Path) -> list[str]:
    """Names that have logged anything, most recently used first."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT caregiver, MAX(id) AS last FROM events WHERE caregiver IS NOT NULL"
            " GROUP BY caregiver ORDER BY last DESC"
        )
        return [r["caregiver"] for r in rows]
