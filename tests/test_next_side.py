"""Offline tests for the strip's "Next side": the other side from the last breast feed."""

from datetime import datetime, timedelta

from api import stats
from tests.test_since_last import TZ, make

NOW = datetime(2026, 11, 24, 6, 0, tzinfo=TZ)


def feed(id_, hours_ago, **details):
    at = (NOW - timedelta(hours=hours_ago)).isoformat(timespec="seconds")
    return {"id": id_, "type": "feed", "at": at, "details": details}


def test_next_side_alternates():
    left = feed(1, 3, method="breast", side="L", minutes=12)
    assert stats.since_last([left], NOW)["next_side"] == "R"
    right = feed(2, 2, method="breast", side="R")
    assert stats.since_last([left, right], NOW)["next_side"] == "L"
    # A bottle since then doesn't change the side; "both" leaves nothing to suggest.
    bottle = feed(3, 1, method="bottle", oz=3)
    assert stats.since_last([left, right, bottle], NOW)["next_side"] == "L"
    both = feed(4, 0.5, method="breast", side="both")
    status = stats.since_last([left, right, both], NOW)
    assert status["breast_side"]["id"] == 4 and status["next_side"] is None
    # No side ever logged.
    assert stats.since_last([bottle], NOW)["next_side"] is None
    assert stats.since_last([], NOW)["next_side"] is None


def test_since_last_endpoint_has_next_side(tmp_path):
    client, queued = make(tmp_path)
    now = datetime.now(TZ)
    queued[:] = [{"type": "feed", "at": (now - timedelta(hours=1)).isoformat(), "confidence": 0.9,
                  "method": "breast", "side": "R", "minutes": 10}]
    client.post("/log", json={"text": "right side ten minutes"})
    status = client.get("/since-last").json()
    assert status["breast_side"]["details"]["side"] == "R" and status["next_side"] == "L"
