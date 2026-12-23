"""Offline tests for the time between feeds. Events are made up."""

import asyncio
import json
from datetime import date, datetime

import mcp

from api import stats
from api.store import LocalStore
from api.summary import weekly_summary_markdown
from mcp_server.server import create_server
from tests.test_stats import TZ, settings  # noqa: F401  (the seeded week of made-up events)


def feed(id_, at, **details):
    return {"id": id_, "type": "feed", "at": f"{at}-05:00", "details": details}


DAY = [
    feed(1, "2026-11-22T21:00:00"),                    # the day before: starts the first gap
    feed(2, "2026-11-23T00:30:00"),                    # 3h 30m, overnight, counts on the 23rd
    feed(3, "2026-11-23T03:30:00", side="L"),          # 3h
    feed(4, "2026-11-23T03:50:00", side="R"),          # same feed: 20 minutes after
    feed(5, "2026-11-23T08:30:00"),                    # 5h, from 3:30 (the feed's start)
    {"id": 6, "type": "diaper", "at": "2026-11-23T09:00:00-05:00", "details": {}},
    feed(7, "2026-11-24T09:00:00"),                    # 24h 30m later: left out
]


def test_feed_gaps_per_day_and_overall():
    result = stats.feed_gaps(DAY, date(2026, 11, 23), date(2026, 11, 24), TZ)
    first, second = result["days"]
    assert first["gaps"] == 3 and first["average_hours"] == 3.83 and first["longest_hours"] == 5
    assert (first["longest_from"], first["longest_to"]) == ("2026-11-23T03:30-05:00", "2026-11-23T08:30-05:00")
    assert second == {"date": "2026-11-24", "gaps": 0, "average_hours": None, "longest_hours": None,
                      "longest_from": None, "longest_to": None}
    assert result["overall"]["gaps"] == 3 and result["left_out"] == 1
    empty = stats.feed_gaps([], date(2026, 11, 23), date(2026, 11, 23), TZ)
    assert empty["overall"]["average_hours"] is None and empty["left_out"] == 0


def test_week_totals_and_comparison_carry_gaps():
    week = stats.week_totals(DAY, date(2026, 11, 18), TZ)
    assert week["average_feed_gap_hours"] == 3.83 and week["longest_feed_gap_hours"] == 5
    compared = stats.compare_weeks(DAY, date(2026, 11, 11), date(2026, 11, 18), TZ)
    assert compared["week_a"]["longest_feed_gap_hours"] is None
    assert compared["change_b_minus_a"]["longest_feed_gap_hours"] is None


def test_summary_section(settings):  # noqa: F811
    now = datetime(2026, 11, 24, 15, 0, tzinfo=TZ)
    text = weekly_summary_markdown(LocalStore(settings.db_path, TZ), date(2026, 11, 24), TZ, now)
    assert "## Time between feeds" in text
    assert "| Mon Nov 23 | 1 | 4h 00m | 4h 00m | Mon Nov 23, 8:00 AM to 12:00 PM |" in text
    assert "Overall: average 4h 00m, longest 4h 00m" in text
    assert "1 gap over 12 hours is left out" in text
    assert "| Longest time between feeds (hours) | 4 | none logged |  |" in text


def test_mcp_feed_gaps(settings):  # noqa: F811
    async def scenario():
        async with mcp.Client(create_server(settings)) as client:
            result = await client.call_tool("feed_gaps", {"start_date": "2026-11-23", "end_date": "2026-11-24"})
            assert not result.is_error
            body = result.structured_content or json.loads(result.content[0].text)
            assert body["overall"]["longest_hours"] == 4 and body["left_out"] == 1

    asyncio.run(scenario())
