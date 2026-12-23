"""Offline tests for the statistics, the weekly summary, and the MCP server."""

import asyncio
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import mcp
import pytest

from api import db, stats
from api.config import Settings
from api.schema import ExtractedEvent
from api.store import LocalStore
from api.summary import markdown_to_pdf, weekly_summary_markdown
from mcp_server.server import create_server

TZ = ZoneInfo("America/New_York")


def ev(type_, at, **fields):
    return ExtractedEvent(type=type_, at=f"{at}-05:00", confidence=0.9, **fields)


WEEK = [
    # Previous week (Nov 11-17): one logged day
    ev("feed", "2026-11-16T09:00:00", method="bottle", oz=3),
    ev("sleep_start", "2026-11-16T20:00:00"),
    ev("sleep_end", "2026-11-16T23:00:00"),
    # This week (Nov 18-24)
    ev("feed", "2026-11-23T08:00:00", method="bottle", oz=4),
    ev("feed", "2026-11-23T12:00:00", method="breast", side="L", minutes=15),
    ev("diaper", "2026-11-23T12:30:00", wet=True, dirty=False),
    ev("diaper", "2026-11-23T15:00:00", wet=True, dirty=True),
    ev("sleep_start", "2026-11-23T13:00:00"),   # nap, 1.5 h
    ev("sleep_end", "2026-11-23T14:30:00"),
    ev("sleep_start", "2026-11-23T19:00:00"),   # 2 h
    ev("sleep_end", "2026-11-23T21:00:00"),
    ev("sleep_start", "2026-11-23T22:00:00"),   # 5 h, crosses midnight
    ev("sleep_end", "2026-11-24T03:00:00"),
    ev("feed", "2026-11-24T03:10:00", method="bottle", oz=4.5),
    ev("med", "2026-11-24T02:00:00", med_name="Tylenol", dose_text="2.5 mils"),
    ev("note", "2026-11-24T04:00:00", note="spit up after the feed"),
    ev("sleep_end", "2026-11-24T10:00:00"),     # awake with no asleep before it
]


@pytest.fixture
def settings(tmp_path):
    s = Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token="",
                 tz=TZ, provider="anthropic", model="test", effort="low")
    db.init(s.db_path)
    db.insert_batch(s.db_path, "seed", WEEK, "seed", TZ)
    return s


def load(settings, start, end):
    return stats.load_events(LocalStore(settings.db_path, TZ), start, end, TZ)


def test_daily_totals(settings):
    start, end = date(2026, 11, 23), date(2026, 11, 24)
    mon, tue = stats.daily_totals(load(settings, start, end), start, end, TZ)

    assert (mon["feeds"], mon["feed_oz"], mon["nursing_minutes"]) == (2, 4, 15)
    assert (mon["diapers"], mon["wet_diapers"], mon["dirty_diapers"]) == (2, 2, 1)
    assert mon["sleep_hours"] == 1.5 + 2 + 2      # the overnight sleep gives Monday 10 PM to midnight
    assert tue["sleep_hours"] == 3                # and Tuesday midnight to 3 AM
    assert (tue["feeds"], tue["feed_oz"], tue["meds"], tue["notes"]) == (1, 4.5, 1, 1)


def test_sleep_pairing_counts_unpaired_logs(settings):
    sessions, unpaired = stats.sleep_sessions(load(settings, date(2026, 11, 23), date(2026, 11, 24)))
    assert len(sessions) == 3 and unpaired == 1


def test_longest_sleep_stretch_per_night(settings):
    start, end = date(2026, 11, 22), date(2026, 11, 23)
    sun, mon = stats.longest_sleep_stretches(load(settings, start, end), start, end, TZ)
    assert sun["hours"] is None
    assert mon["hours"] == 5 and mon["sleeps_logged"] == 2      # the nap is not a night sleep
    assert mon["start"].startswith("2026-11-23T22:00")


def test_compare_weeks(settings):
    a, b = date(2026, 11, 11), date(2026, 11, 18)
    result = stats.compare_weeks(load(settings, a, date(2026, 11, 24)), a, b, TZ)
    assert result["week_a"]["feed_oz"] == 3 and result["week_b"]["feed_oz"] == 8.5
    assert result["change_b_minus_a"]["feed_oz"] == 5.5
    assert result["change_b_minus_a"]["longest_sleep_stretch_hours"] == 2
    assert (result["week_a"]["days_with_logs"], result["week_b"]["days_with_logs"]) == (1, 2)


def since(settings, as_of):
    now = datetime.fromisoformat(f"{as_of}-05:00")
    return stats.since_last(stats.load_since_last(LocalStore(settings.db_path, TZ), now), now)


def test_since_last_after_the_overnight_feed(settings):
    s = since(settings, "2026-11-24T05:00:00")
    assert s["feed"]["details"] == {"method": "bottle", "oz": 4.5} and s["feed"]["minutes_ago"] == 110
    assert s["breast_side"]["details"]["side"] == "L"           # older than the latest feed
    assert s["breast_side"]["at"].startswith("2026-11-23T12:00")
    assert s["diaper"]["minutes_ago"] == 14 * 60
    assert s["pump"] is None
    assert (s["sleep"]["state"], s["sleep"]["minutes"]) == ("awake", 120)
    assert [(m["details"]["name"], m["minutes_ago"]) for m in s["meds"]] == [("Tylenol", 180)]
    assert s["meds"][0]["details"]["dose_text"] == "2.5 mils"   # exactly as logged


def test_since_last_ignores_later_events_and_reports_asleep(settings):
    s = since(settings, "2026-11-23T23:00:00")
    assert (s["sleep"]["state"], s["sleep"]["minutes"]) == ("asleep", 60)
    assert s["feed"]["id"] == s["breast_side"]["id"]             # the latest feed was the breast feed
    assert s["meds"] == []


def test_since_last_old_and_missing_logs():
    now = datetime(2026, 12, 1, 12, 0, tzinfo=TZ)

    def row(id_, type_, at, **details):
        return {"id": id_, "type": type_, "at": at, "details": details}

    events = [
        row(1, "med", "2026-12-01T01:00:00-05:00", name="tylenol", dose_text="2.5 ml"),
        row(2, "med", "2026-12-01T06:00:00-05:00", name="Tylenol ", dose_text="2.5 ml"),
        row(3, "med", "2026-12-01T04:00:00-05:00", name="Gas drops", dose_text="20 drops"),
        row(4, "sleep_start", "2026-11-30T19:00:00-05:00"),    # 17 hours, no wake logged
        row(5, "feed", "2026-12-01T13:00:00-05:00", method="bottle", oz=3),  # after now
    ]
    s = stats.since_last(events, now)
    assert [m["id"] for m in s["meds"]] == [2, 3]                # one per name, newest first
    assert s["sleep"]["state"] == "unknown"
    assert s["feed"] is None and s["breast_side"] is None and s["diaper"] is None

    nothing = stats.since_last([], now)
    assert nothing["sleep"] is None and nothing["meds"] == [] and nothing["looked_back_days"] == 14


def test_since_last_looks_back_two_weeks(settings):
    s = since(settings, "2026-12-09T12:00:00")
    assert s["feed"] is None and s["sleep"] is None and s["meds"] == []


def test_weekly_summary_and_pdf(settings):
    now = datetime(2026, 11, 24, 15, 0, tzinfo=TZ)
    text = weekly_summary_markdown(LocalStore(settings.db_path, TZ), date(2026, 11, 24), TZ, now)
    assert "# Baby log: Wed Nov 18 to Tue Nov 24, 2026" in text
    assert "| Mon Nov 23 | 2 | 4 | 15 | 2 | 2 | 1 | 5.5 |" in text
    assert "| Mon Nov 23 | 10:00 PM | 3:00 AM | 5 |" in text
    assert "| Ounces fed | 8.5 | 3 | +5.5 |" in text
    assert "Tylenol 2.5 mils" in text and "spit up after the feed" in text
    assert "1 sleep log has no matching" in text
    assert markdown_to_pdf(text).startswith(b"%PDF")


def test_empty_week_summary(tmp_path):
    text = weekly_summary_markdown(LocalStore(tmp_path / "empty.db", TZ), date(2026, 11, 24), TZ)
    assert "Nothing was logged" in text
    assert markdown_to_pdf(text).startswith(b"%PDF")


def test_mcp_server_tools_and_resource(settings):
    async def scenario():
        async with mcp.Client(create_server(settings)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert names == {"get_events", "daily_totals", "longest_sleep_stretch", "compare_weeks", "since_last", "summary", "unmatched_sleep_logs", "feed_gaps",
                             "add_note"}

            async def call(name, **arguments):
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.content
                return result.structured_content or json.loads(result.content[0].text)

            feeds = await call("get_events", type="feed", since="2026-11-23", until="2026-11-24")
            assert [e["details"].get("oz") for e in feeds["events"]] == [4, None, 4.5]

            days = (await call("daily_totals", start_date="2026-11-23", end_date="2026-11-24"))["days"]
            assert days[0]["sleep_hours"] == 5.5

            nights = (await call("longest_sleep_stretch", start_date="2026-11-23", end_date="2026-11-23"))["nights"]
            assert nights[0]["hours"] == 5

            weeks = await call("compare_weeks", week_a="2026-11-11", week_b="2026-11-18")
            assert weeks["change_b_minus_a"]["feed_oz"] == 5.5

            status = await call("since_last", as_of="2026-11-24T05:00")
            assert status["feed"]["minutes_ago"] == 110 and status["sleep"]["state"] == "awake"
            assert status["timezone"] == "America/New_York"

            note = await call("add_note", text="pediatrician visit booked", at="2026-11-24T09:00")
            assert note["type"] == "note" and note["at"] == "2026-11-24T09:00:00-05:00"
            notes = await call("get_events", type="note", since="2026-11-24", until="2026-11-24")
            assert len(notes["events"]) == 2

            bad = await client.call_tool("daily_totals", {"start_date": "last week", "end_date": "2026-11-24"})
            assert bad.is_error and "must be a date like" in bad.content[0].text

            resource = await client.read_resource("baby://summary/this-week")
            assert "# Baby log:" in resource.contents[0].text

    asyncio.run(scenario())
