"""Numbers computed from logged events: daily totals, sleep stretches, week comparisons.

Everything here reports counts and durations only. Nothing judges whether a number is
normal or concerning.

Every function takes `events` sorted oldest first, in the shape api/db.py returns.
`store` is a LocalStore or RemoteStore from api/store.py.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


# A "sleep" longer than this almost certainly means a wake-up was never logged.
MAX_SLEEP = timedelta(hours=16)
# A night's sleep stretch is one that starts between 6 PM that day and 6 AM the next.
NIGHT_STARTS = time(18, 0)
NIGHT_ENDS = time(6, 0)
# Feeds that start within this long of the previous one are one feed (two sides logged
# separately, or a top-up bottle), so the time between them isn't a gap.
FEED_SESSION = timedelta(minutes=30)
# A gap longer than this almost certainly means feeds went unlogged; it is left out.
MAX_FEED_GAP = timedelta(hours=12)


def _at(event: dict) -> datetime:
    return datetime.fromisoformat(event["at"])


def _midnight(day: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=tz)


def load_events(store, start: date, end: date, tz: ZoneInfo) -> list[dict]:
    """Events from the day before `start` through the day after `end`, so sleep
    that crosses midnight at either edge is still paired up."""
    return store.query(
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


def sleep_problems(events: list[dict], now: datetime | None = None) -> list[dict]:
    """Sleep logs that couldn't be paired, so they are left out of the sleep numbers.

    One entry per problem, oldest first, each with the sleep log's `id`, `type`, `at` and a
    `problem`:
    - "no_wake": an asleep followed by another asleep, with no awake between.
    - "open": the latest asleep, with no awake after it and more than 16 hours old as of
      `now` (a newer one is just the current sleep). Only reported when `now` is given.
    - "too_long": an asleep whose next awake is more than 16 hours later; `until` is that awake.
    - "no_asleep": an awake with no asleep before it.
    """
    problems: list[dict] = []

    def flag(e: dict, problem: str, **extra) -> None:
        problems.append({"id": e["id"], "type": e["type"], "at": e["at"], "problem": problem, **extra})

    start: dict | None = None
    for e in events:
        if e["type"] == "sleep_start":
            if start is not None:
                flag(start, "no_wake")
            start = e
        elif e["type"] == "sleep_end":
            if start is None:
                flag(e, "no_asleep")
            elif not timedelta(0) < _at(e) - _at(start) <= MAX_SLEEP:
                flag(start, "too_long", until=e["at"])
            start = None
    if start is not None and now is not None and now - _at(start) > MAX_SLEEP:
        flag(start, "open")
    return problems


def previous_sleep_log(events: list[dict], event_id: int) -> dict | None:
    """The sleep log just before the event with `event_id` among `events` (oldest first), or None."""
    sleeps = [e for e in events if e["type"] in ("sleep_start", "sleep_end")]
    for i, e in enumerate(sleeps):
        if e["id"] == event_id:
            return sleeps[i - 1] if i else None
    return None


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


def _hours(delta: timedelta) -> float:
    return round(delta.total_seconds() / 3600, 2)


def _gap_row(gaps: list[tuple[datetime, datetime]], tz: ZoneInfo) -> dict:
    if not gaps:
        return {"gaps": 0, "average_hours": None, "longest_hours": None, "longest_from": None, "longest_to": None}
    a, b = max(gaps, key=lambda g: g[1] - g[0])
    total = sum(((y - x) for x, y in gaps), timedelta(0))
    return {
        "gaps": len(gaps),
        "average_hours": _hours(total / len(gaps)),
        "longest_hours": _hours(b - a),
        "longest_from": a.astimezone(tz).isoformat(timespec="minutes"),
        "longest_to": b.astimezone(tz).isoformat(timespec="minutes"),
    }


def feed_gaps(events: list[dict], start: date, end: date, tz: ZoneInfo) -> dict:
    """Time between feeds, start to start, for each day from `start` to `end` and overall.

    Feeds starting within 30 minutes of the one before count as the same feed. A gap
    belongs to the day of the feed that ends it, so the night's gap counts on the morning
    it ended. Gaps over 12 hours are left out (counted in `left_out`), since they almost
    always mean feeds were not logged; a gap from a feed earlier than the day before `start`
    is not counted at all.
    """
    feeds = sorted(_at(e) for e in events if e["type"] == "feed")
    starts: list[datetime] = []
    last = None
    for moment in feeds:
        if last is None or moment - last > FEED_SESSION:
            starts.append(moment)
        last = moment
    by_day: dict[date, list] = {day: [] for day in _days(start, end)}
    left_out = 0
    for a, b in zip(starts, starts[1:]):
        day = b.astimezone(tz).date()
        # Only gaps ending in the range, from a feed no earlier than the day before it, so
        # the answer doesn't depend on how far back the events were loaded.
        if day not in by_day or a.astimezone(tz).date() < start - timedelta(days=1):
            continue
        if b - a > MAX_FEED_GAP:
            left_out += 1
        else:
            by_day[day].append((a, b))
    return {
        "days": [{"date": day.isoformat(), **_gap_row(gaps, tz)} for day, gaps in by_day.items()],
        "overall": _gap_row([g for gaps in by_day.values() for g in gaps], tz),
        "left_out": left_out,
    }


SUMMED = ("feeds", "feed_oz", "nursing_minutes", "diapers", "wet_diapers", "dirty_diapers",
          "sleep_hours", "pumps", "pump_oz", "meds", "notes")
# Week figures that are a longest or an average, not a sum. None when nothing was logged.
UNSUMMED = ("longest_sleep_stretch_hours", "average_feed_gap_hours", "longest_feed_gap_hours")


def week_totals(events: list[dict], start: date, tz: ZoneInfo) -> dict:
    """Totals for the 7 days beginning on `start`."""
    return period_totals(events, start, start + timedelta(days=6), tz)


def period_totals(events: list[dict], start: date, end: date, tz: ZoneInfo) -> dict:
    """Totals for the days from `start` to `end` inclusive."""
    days = daily_totals(events, start, end, tz)
    totals = {key: round(sum(day[key] for day in days), 2) for key in SUMMED}
    stretches = [n["hours"] for n in longest_sleep_stretches(events, start, end, tz) if n["hours"] is not None]
    gaps = feed_gaps(events, start, end, tz)["overall"]
    logged = {_at(e).astimezone(tz).date() for e in events}
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        # Totals from a week with few logged days are not comparable to a full week.
        "days_with_logs": sum(day in logged for day in _days(start, end)),
        **totals,
        "longest_sleep_stretch_hours": max(stretches) if stretches else None,
        "average_feed_gap_hours": gaps["average_hours"],
        "longest_feed_gap_hours": gaps["longest_hours"],
    }


def compare_weeks(events: list[dict], week_a: date, week_b: date, tz: ZoneInfo) -> dict:
    """Totals for two 7-day windows and the change from A to B (B minus A)."""
    return _compare(week_totals(events, week_a, tz), week_totals(events, week_b, tz), "week_a", "week_b")


def compare_periods(events: list[dict], a: tuple[date, date], b: tuple[date, date], tz: ZoneInfo) -> dict:
    """Totals for two date ranges (first and last day, inclusive) and the change from A to B."""
    return _compare(period_totals(events, *a, tz), period_totals(events, *b, tz), "period_a", "period_b")


def _compare(a: dict, b: dict, name_a: str, name_b: str) -> dict:
    change = {}
    for key in (*SUMMED, *UNSUMMED):
        change[key] = None if a[key] is None or b[key] is None else round(b[key] - a[key], 2)
    return {name_a: a, name_b: b, "change_b_minus_a": change}


# How far back since_last() looks. A kind with nothing logged in this window is reported as none.
SINCE_LAST_WINDOW = timedelta(days=14)


def load_since_last(store, now: datetime) -> list[dict]:
    """The events since_last() needs: the last 14 days up to `now` (plus a minute, so an
    event logged "just now" with a time a few seconds ahead still counts)."""
    return store.query(since=now - SINCE_LAST_WINDOW, until=now + timedelta(minutes=1))


# The side after the last one named, for the strip's "Next side" box. After "both", none.
OTHER_SIDE = {"L": "R", "R": "L"}


def _entry(event: dict, now: datetime) -> dict:
    return {
        "id": event["id"],
        "type": event["type"],
        "at": event["at"],
        "minutes_ago": max(0, int((now - _at(event)).total_seconds() // 60)),
        "details": event["details"],
    }


def since_last(events: list[dict], now: datetime) -> dict:
    """The latest event of each kind and how long ago it was, as of `now`.

    `events` are sorted oldest first; any after `now` are ignored. Reports times only:
    nothing here says when the next feed or dose is due.

    - feed, diaper, pump: the latest of each, or None.
    - breast_side: the latest breast feed that named a side (it may be older than the
      latest feed, when that one was a bottle).
    - next_side: the other side from breast_side ("L" after "R", "R" after "L"); None
      after "both" or when no side was logged. A plain alternation, not advice.
    - sleep: from the latest sleep log. "asleep" since a sleep_start, "awake" since a
      sleep_end, or "unknown" when the latest is a sleep_start more than 16 hours ago
      (a wake-up was almost certainly never logged). None when no sleep was logged.
    - meds: the latest dose of each medicine name, newest first, exactly as logged.
    """
    latest: dict[str, dict] = {}
    breast_side = None
    last_sleep = None
    meds: dict[str, dict] = {}
    for e in events:
        if _at(e) > now + timedelta(minutes=1):
            continue
        kind = e["type"]
        if kind in ("feed", "diaper", "pump"):
            latest[kind] = e
        if kind == "feed" and e["details"].get("method") == "breast" and e["details"].get("side"):
            breast_side = e
        elif kind in ("sleep_start", "sleep_end"):
            last_sleep = e
        elif kind == "med":
            meds[(e["details"].get("name") or "").strip().lower()] = e

    sleep = None
    if last_sleep is not None:
        since = _at(last_sleep)
        if last_sleep["type"] == "sleep_end":
            state = "awake"
        elif now - since <= MAX_SLEEP:
            state = "asleep"
        else:
            state = "unknown"
        sleep = {
            "state": state,
            "since": last_sleep["at"],
            "minutes": max(0, int((now - since).total_seconds() // 60)),
            "event": _entry(last_sleep, now),
        }

    return {
        "now": now.isoformat(timespec="seconds"),
        "looked_back_days": SINCE_LAST_WINDOW.days,
        "feed": latest.get("feed") and _entry(latest["feed"], now),
        "breast_side": breast_side and _entry(breast_side, now),
        "next_side": breast_side and OTHER_SIDE.get(breast_side["details"]["side"]),
        "diaper": latest.get("diaper") and _entry(latest["diaper"], now),
        "pump": latest.get("pump") and _entry(latest["pump"], now),
        "sleep": sleep,
        "meds": [_entry(e, now) for e in sorted(meds.values(), key=_at, reverse=True)],
    }
