"""Numbers computed from logged events: daily totals, sleep stretches, week comparisons.

Everything here reports counts and durations only. Nothing judges whether a number is
normal or concerning.

Every function takes `events` sorted oldest first, in the shape api/db.py returns.
"""

from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import db

# A "sleep" longer than this almost certainly means a wake-up was never logged.
MAX_SLEEP = timedelta(hours=16)
# A night's sleep stretch is one that starts between 6 PM that day and 6 AM the next.
NIGHT_STARTS = time(18, 0)
NIGHT_ENDS = time(6, 0)


def _at(event: dict) -> datetime:
    return datetime.fromisoformat(event["at"])


def _midnight(day: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=tz)


def load_events(db_path: Path, start: date, end: date, tz: ZoneInfo) -> list[dict]:
    """Events from the day before `start` through the day after `end`, so sleep
    that crosses midnight at either edge is still paired up."""
    return db.query_events(
        db_path,
        since=_midnight(start - timedelta(days=1), tz),
        until=_midnight(end + timedelta(days=2), tz),
    )


def sleep_sessions(events: list[dict]) -> tuple[list[tuple[datetime, datetime]], int]:
    """Pair each sleep_start with the next sleep_end.

    Returns (sessions, unpaired), where unpaired counts sleep logs that had no
    partner (two "asleep" in a row, an "awake" with no "asleep" before it, or a
    stretch too long to be real). A final "asleep" with no "awake" yet is ignored.
    """
    sessions: list[tuple[datetime, datetime]] = []
    unpaired = 0
    start: datetime | None = None
    for e in events:
        if e["type"] == "sleep_start":
            if start is not None:
                unpaired += 1
            start = _at(e)
        elif e["type"] == "sleep_end":
            end = _at(e)
            if start is None:
                unpaired += 1
            elif timedelta(0) < end - start <= MAX_SLEEP:
                sessions.append((start, end))
            else:
                unpaired += 1
            start = None
    return sessions, unpaired


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def daily_totals(events: list[dict], start: date, end: date, tz: ZoneInfo) -> list[dict]:
    """One row per day from `start` to `end` inclusive."""
    rows = {
        day: {
            "date": day.isoformat(),
            "feeds": 0,
            "feed_oz": 0.0,
            "nursing_minutes": 0.0,
            "diapers": 0,
            "wet_diapers": 0,
            "dirty_diapers": 0,
            "sleep_hours": 0.0,
            "pumps": 0,
            "pump_oz": 0.0,
            "meds": 0,
            "notes": 0,
        }
        for day in _days(start, end)
    }

    for e in events:
        row = rows.get(_at(e).astimezone(tz).date())
        if row is None:
            continue
        d = e["details"]
        if e["type"] == "feed":
            row["feeds"] += 1
            row["feed_oz"] += d.get("oz") or 0
            if d.get("method") != "bottle":
                row["nursing_minutes"] += d.get("minutes") or 0
        elif e["type"] == "diaper":
            row["diapers"] += 1
            row["wet_diapers"] += bool(d.get("wet"))
            row["dirty_diapers"] += bool(d.get("dirty"))
        elif e["type"] == "pump":
            row["pumps"] += 1
            row["pump_oz"] += d.get("oz") or 0
        elif e["type"] == "med":
            row["meds"] += 1
        elif e["type"] == "note":
            row["notes"] += 1

    # Sleep is split at midnight, so each day gets only the hours slept on that day.
    sessions, _ = sleep_sessions(events)
    for day, row in rows.items():
        day_start, day_end = _midnight(day, tz), _midnight(day + timedelta(days=1), tz)
        seconds = sum(
            max(0.0, (min(end_, day_end) - max(start_, day_start)).total_seconds())
            for start_, end_ in sessions
        )
        row["sleep_hours"] = round(seconds / 3600, 2)

    for row in rows.values():
        for key in ("feed_oz", "nursing_minutes", "pump_oz"):
            row[key] = round(row[key], 2)
    return list(rows.values())


def longest_sleep_stretches(events: list[dict], start: date, end: date, tz: ZoneInfo) -> list[dict]:
    """The longest single sleep each night from `start` to `end`.

    The night of a date covers sleeps that begin between 6 PM that day and 6 AM the next.
    """
    sessions, _ = sleep_sessions(events)
    rows = []
    for day in _days(start, end):
        opens = datetime.combine(day, NIGHT_STARTS, tzinfo=tz)
        closes = datetime.combine(day + timedelta(days=1), NIGHT_ENDS, tzinfo=tz)
        night = [(s, e) for s, e in sessions if opens <= s < closes]
        if night:
            s, e = max(night, key=lambda pair: pair[1] - pair[0])
            rows.append(
                {
                    "night_of": day.isoformat(),
                    "hours": round((e - s).total_seconds() / 3600, 2),
                    "start": s.astimezone(tz).isoformat(timespec="minutes"),
                    "end": e.astimezone(tz).isoformat(timespec="minutes"),
                    "sleeps_logged": len(night),
                }
            )
        else:
            rows.append({"night_of": day.isoformat(), "hours": None, "start": None, "end": None, "sleeps_logged": 0})
    return rows


SUMMED = ("feeds", "feed_oz", "nursing_minutes", "diapers", "wet_diapers", "dirty_diapers",
          "sleep_hours", "pumps", "pump_oz", "meds", "notes")


def week_totals(events: list[dict], start: date, tz: ZoneInfo) -> dict:
    """Totals for the 7 days beginning on `start`."""
    end = start + timedelta(days=6)
    days = daily_totals(events, start, end, tz)
    totals = {key: round(sum(day[key] for day in days), 2) for key in SUMMED}
    stretches = [n["hours"] for n in longest_sleep_stretches(events, start, end, tz) if n["hours"] is not None]
    logged = {_at(e).astimezone(tz).date() for e in events}
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        # Totals from a week with few logged days are not comparable to a full week.
        "days_with_logs": sum(day in logged for day in _days(start, end)),
        **totals,
        "longest_sleep_stretch_hours": max(stretches) if stretches else None,
    }


def compare_weeks(events: list[dict], week_a: date, week_b: date, tz: ZoneInfo) -> dict:
    """Totals for two 7-day windows and the change from A to B (B minus A)."""
    a, b = week_totals(events, week_a, tz), week_totals(events, week_b, tz)
    change = {}
    for key in (*SUMMED, "longest_sleep_stretch_hours"):
        change[key] = None if a[key] is None or b[key] is None else round(b[key] - a[key], 2)
    return {"week_a": a, "week_b": b, "change_b_minus_a": change}
