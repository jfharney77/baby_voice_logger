"""Offline tests for the summary over any date range: the markdown, the endpoints, the MCP tool."""

import asyncio
from datetime import date, datetime

import mcp
import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from api.store import LocalStore
from api.summary import RangeError, summary_markdown, summary_range, weekly_summary_markdown
from mcp_server.server import create_server
from tests.test_stats import TZ, settings  # noqa: F401  (the seeded week of made-up events)


def test_range_defaults_and_limits():
    today = date(2026, 11, 24)
    assert summary_range(None, None, today) == (date(2026, 11, 18), today)
    assert summary_range(None, date(2026, 11, 10), today) == (date(2026, 11, 4), date(2026, 11, 10))
    assert summary_range(date(2026, 11, 20), None, today) == (date(2026, 11, 20), today)
    assert summary_range(date(2026, 11, 23), date(2026, 11, 23), today) == (date(2026, 11, 23),) * 2
    with pytest.raises(RangeError, match="before the start"):
        summary_range(date(2026, 11, 24), date(2026, 11, 23), today)
    with pytest.raises(RangeError, match="at most 366"):
        summary_range(date(2025, 1, 1), date(2026, 1, 2), today)


def test_two_day_summary(settings):  # noqa: F811
    now = datetime(2026, 11, 25, 9, 0, tzinfo=TZ)
    store = LocalStore(settings.db_path, TZ)
    text = summary_markdown(store, date(2026, 11, 23), date(2026, 11, 24), TZ, now)
    assert "# Baby log: Mon Nov 23 to Tue Nov 24, 2026" in text
    assert "| Mon Nov 23 | 2 | 4 | 15 | 2 | 2 | 1 | 5.5 |" in text
    assert "Wed Nov 18" not in text  # only the days asked for
    assert "## Compared with the 2 days before" in text
    assert "| | These 2 days | 2 days before | Change |" in text
    assert "| Ounces fed | 8.5 | 0 | +8.5 |" in text
    # The week is still the week, word for word.
    week = weekly_summary_markdown(store, date(2026, 11, 24), TZ, now)
    assert week == summary_markdown(store, date(2026, 11, 18), date(2026, 11, 24), TZ, now)
    assert "| | This week | Week before | Change |" in week


def test_single_day_and_across_a_new_year(settings):  # noqa: F811
    store = LocalStore(settings.db_path, TZ)
    day = summary_markdown(store, date(2026, 11, 16), date(2026, 11, 16), TZ)
    assert "# Baby log: Mon Nov 16, 2026" in day and "## Compared with the day before" in day
    empty = summary_markdown(store, date(2026, 12, 28), date(2027, 1, 3), TZ)
    assert "# Baby log: Mon Dec 28, 2026 to Sun Jan 3, 2027" in empty
    assert "Nothing was logged in these 7 days." in empty
    assert "Nothing was logged on this day." in summary_markdown(store, date(2026, 12, 1), date(2026, 12, 1), TZ)


def test_summary_endpoints_take_dates(settings):  # noqa: F811
    client = TestClient(create_app(settings))
    md = client.get("/summary.md", params={"start": "2026-11-23", "end": "2026-11-24"})
    assert md.status_code == 200 and "Mon Nov 23 to Tue Nov 24, 2026" in md.text
    pdf = client.get("/summary.pdf", params={"start": "2026-11-23", "end": "2026-11-24"})
    assert pdf.content.startswith(b"%PDF")
    assert 'filename="baby-summary-2026-11-23-to-2026-11-24.pdf"' in pdf.headers["content-disposition"]
    assert client.get("/summary.pdf").status_code == 200  # no dates: the last 7 days, as before
    bad = client.get("/summary.md", params={"start": "2026-11-24", "end": "2026-11-01"})
    assert bad.status_code == 422 and "before the start" in bad.json()["detail"]
    assert client.get("/summary.md", params={"start": "last week"}).status_code == 422


def test_mcp_summary_tool(settings):  # noqa: F811
    async def scenario():
        async with mcp.Client(create_server(settings)) as client:
            result = await client.call_tool("summary", {"start_date": "2026-11-23", "end_date": "2026-11-24"})
            assert not result.is_error
            assert "# Baby log: Mon Nov 23 to Tue Nov 24, 2026" in result.content[0].text
            bad = await client.call_tool("summary", {"start_date": "2026-11-24", "end_date": "2026-11-23"})
            assert bad.is_error

    asyncio.run(scenario())
