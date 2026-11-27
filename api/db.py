"""SQLite storage. One table; undo and corrections are soft deletes, so nothing is lost."""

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
    deleted_at    TEXT             -- set when undone or replaced by a correction
);
CREATE INDEX IF NOT EXISTS events_at_utc ON events (at_utc);
CREATE INDEX IF NOT EXISTS events_batch ON events (batch_id);
"""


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


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["details"] = json.loads(d["details"])
    return d


def insert_batch(
    db_path: Path, batch_id: str, events: list[ExtractedEvent], raw_utterance: str, tz: ZoneInfo
) -> list[dict]:
    """Save one utterance's events. A correction hides the event it replaces."""
    now = _now_utc()
    ids = []
    with connect(db_path) as conn:
        for e in events:
            cur = conn.execute(
                "INSERT INTO events (batch_id, type, at, at_utc, details, raw_utterance,"
                " confidence, replaces_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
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


def query_events(
    db_path: Path,
    type: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Events that happened in [since, until), oldest first. Datetimes must be timezone-aware."""
    sql = "SELECT * FROM events WHERE deleted_at IS NULL"
    args: list = []
    if type is not None:
        sql += " AND type = ?"
        args.append(type)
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
