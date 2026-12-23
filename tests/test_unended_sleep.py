"""Offline tests for flagging sleep logs that never pair up. Events are made up."""

import asyncio
import json
from datetime import date, datetime, timedelta

import mcp
from fastapi.testclient import TestClient

from api import stats
from api.config import Settings
from api.main import create_app
from api.schema import ExtractedEvent
from api.store import LocalStore
from api.summary import weekly_summary_markdown
from mcp_server.server import create_server
from tests.test_stats import TZ, settings  # noqa: F401  (the seeded week of made-up events)


def sleep(kind, at, id_):
    return {"id": id_, "type": kind, "at": f"{at}-05:00", "details": {}}


def test_sleep_problems():
    events = [
        sleep("sleep_end", "2026-11-23T06:00:00", 1),     # awake with nothing before
        sleep("sleep_start", "2026-11-23T13:00:00", 2),   # never ended: another asleep follows
        sleep("sleep_start", "2026-11-23T19:00:00", 3),
        sleep("sleep_end", "2026-11-23T21:00:00", 4),     # pairs with 3
        sleep("sleep_start", "2026-11-23T22:00:00", 5),
        sleep("sleep_end", "2026-11-24T16:30:00", 6),     # 18.5 h later
        sleep("sleep_start", "2026-11-24T20:00:00", 7),   # still open
    ]
    found = stats.sleep_problems(events)
    assert [(p["id"], p["problem"]) for p in found] == [(1, "no_asleep"), (2, "no_wake"), (5, "too_long")]
    assert found[2]["until"] == "2026-11-24T16:30:00-05:00"
    # The latest asleep counts as never ended only once it's over 16 hours old.
    assert stats.sleep_problems(events, datetime(2026, 11, 25, 3, 0, tzinfo=TZ))[-1:] == found[-1:]
    late = stats.sleep_problems(events, datetime(2026, 11, 25, 13, 0, tzinfo=TZ))
    assert (late[-1]["id"], late[-1]["problem"]) == (7, "open")
    assert stats.previous_sleep_log(events, 3)["id"] == 2 and stats.previous_sleep_log(events, 1) is None


def make(tmp_path):
    settings = Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token="",
                        tz=TZ, provider="anthropic", model="test", effort="low")
    queued: list[dict] = []
    client = TestClient(create_app(settings, extractor=lambda *a, **k: [ExtractedEvent(**e) for e in queued]))
    return client, queued


def test_log_flags_a_sleep_never_ended(tmp_path):
    client, queued = make(tmp_path)
    now = datetime.now(TZ).replace(microsecond=0)

    def log(kind, ago):
        queued[:] = [{"type": kind, "at": (now - ago).isoformat(), "confidence": 0.9}]
        return client.post("/log", json={"text": kind}).json()

    first = log("sleep_start", timedelta(hours=3))
    assert first["warnings"] == []
    again = log("sleep_start", timedelta(hours=1))
    assert len(again["warnings"]) == 1 and again["warnings"][0].startswith("The sleep from ")
    assert again["warnings"][0].endswith(" has no wake-up logged.")
    assert len(client.get("/events").json()["events"]) == 2  # flagged, still saved
    assert log("sleep_end", timedelta(minutes=10))["warnings"] == []
    assert log("sleep_end", timedelta(minutes=5))["warnings"] == ["No asleep was logged before this wake-up."]

    # "Slept from 1 to 3" in one sentence pairs up with itself.
    queued[:] = [{"type": "sleep_start", "at": (now - timedelta(minutes=4)).isoformat(), "confidence": 0.9},
                 {"type": "sleep_end", "at": (now - timedelta(minutes=2)).isoformat(), "confidence": 0.9}]
    assert client.post("/log", json={"text": "slept"}).json()["warnings"] == []
    # Other kinds are never flagged.
    queued[:] = [{"type": "note", "at": now.isoformat(), "confidence": 0.9, "note": "x"}]
    assert client.post("/log", json={"text": "x"}).json()["warnings"] == []


def test_summary_lists_each_unmatched_log(settings):  # noqa: F811
    now = datetime(2026, 11, 24, 15, 0, tzinfo=TZ)
    text = weekly_summary_markdown(LocalStore(settings.db_path, TZ), date(2026, 11, 24), TZ, now)
    assert "1 sleep log has no matching asleep or awake entry and is left out of the sleep numbers:" in text
    assert "- Tue Nov 24, 10:00 AM: awake, with no asleep logged before it" in text


def test_mcp_unmatched_sleep_logs(settings):  # noqa: F811
    async def scenario():
        async with mcp.Client(create_server(settings)) as client:
            result = await client.call_tool("unmatched_sleep_logs", {"start_date": "2026-11-18", "end_date": "2026-11-24"})
            assert not result.is_error
            body = result.structured_content or json.loads(result.content[0].text)
            assert [(p["problem"], p["at"]) for p in body["unmatched"]] == [("no_asleep", "2026-11-24T10:00:00-05:00")]

    asyncio.run(scenario())
