"""Offline tests for catching event times that haven't happened yet."""

from datetime import datetime, timedelta

import pytest

from api.schema import ExtractedEvent
from api.times import FutureTimeError, pull_back
from tests.test_api import TZ, bottle, make


def at(text):
    return datetime.fromisoformat(text)


def feed(when):
    return ExtractedEvent(type="feed", at=when, confidence=0.9, method="bottle", oz=4)


def moved_to(when, now, said="fed at that time"):
    events, moved = pull_back([feed(at(when))], at(now), said, TZ)
    return events[0].at.isoformat(), bool(moved)


def test_past_and_present_times_are_left_alone():
    now = "2026-11-24T03:05:00-05:00"
    assert moved_to("2026-11-24T02:10:00-05:00", now) == ("2026-11-24T02:10:00-05:00", False)
    assert moved_to(now, now) == (now, False)
    # A few minutes ahead is clock difference and rounding, not a mistake.
    assert moved_to("2026-11-24T03:09:00-05:00", now) == ("2026-11-24T03:09:00-05:00", False)


def test_wrong_half_of_the_day_is_moved_back_twelve_hours():
    # "11:50" said at 12:10 AM, read as 11:50 AM today: meant 11:50 PM yesterday.
    assert moved_to("2026-11-24T11:50:00-05:00", "2026-11-24T00:10:00-05:00", "fed at 11:50") == (
        "2026-11-23T23:50:00-05:00", True)
    # "9" said at 3:05 PM, read as 9 PM today: meant 9 AM.
    assert moved_to("2026-11-24T21:00:00-05:00", "2026-11-24T15:05:00-05:00", "slept at 9") == (
        "2026-11-24T09:00:00-05:00", True)


def test_when_am_or_pm_was_said_it_moves_back_a_whole_day():
    now = "2026-11-24T13:00:00-05:00"
    for said in ("fed at 2:10 PM", "fed at 2:10 p.m.", "fed at 2:10pm", "fed this afternoon at 2:10"):
        assert moved_to("2026-11-24T14:10:00-05:00", now, said) == ("2026-11-23T14:10:00-05:00", True), said
    # "am" as a word, not a time, does not count.
    assert moved_to("2026-11-24T14:10:00-05:00", now, "I am done, fed at 2:10") == (
        "2026-11-24T02:10:00-05:00", True)


def test_tomorrow_by_mistake_becomes_today():
    # Twelve hours back is still ahead, so a whole day back is used.
    assert moved_to("2026-11-25T02:10:00-05:00", "2026-11-24T03:05:00-05:00") == (
        "2026-11-24T02:10:00-05:00", True)


def test_more_than_a_day_ahead_is_refused():
    with pytest.raises(FutureTimeError, match="more than a day ahead"):
        moved_to("2026-11-26T02:10:00-05:00", "2026-11-24T03:05:00-05:00")


def test_clock_time_is_kept_across_a_daylight_saving_change():
    # Clocks went back at 2 AM on 2026-11-01. 9:30 PM on the 1st, moved back a day, is 9:30 PM on Oct 31 (EDT).
    assert moved_to("2026-11-02T09:30:00-05:00", "2026-11-01T22:00:00-05:00", "fed at 9:30 am") == (
        "2026-11-01T09:30:00-05:00", True)
    when, moved = moved_to("2026-11-01T21:30:00-05:00", "2026-11-01T10:00:00-05:00", "fed at 9:30 at night")
    assert (when, moved) == ("2026-10-31T21:30:00-04:00", True)


def test_only_future_events_in_a_batch_move():
    events = [feed(at("2026-11-24T02:10:00-05:00")), feed(at("2026-11-24T14:10:00-05:00"))]
    out, moved = pull_back(events, at("2026-11-24T03:05:00-05:00"), "two feeds", TZ)
    assert [e.at.isoformat() for e in out] == ["2026-11-24T02:10:00-05:00", "2026-11-24T02:10:00-05:00"]
    assert moved == [{"index": 1, "heard": "2026-11-24T14:10:00-05:00", "logged": "2026-11-24T02:10:00-05:00"}]
    assert out[1].oz == 4 and out[1].confidence == 0.9  # nothing else changes


# ---- through /log -------------------------------------------------------------


def future(hours):
    now = datetime.now(TZ).replace(second=0, microsecond=0)
    return (now.replace(tzinfo=None) + timedelta(hours=hours)).replace(tzinfo=TZ)


def test_log_moves_a_future_time_back_and_says_so(tmp_path):
    client, fake = make(tmp_path)
    ahead = future(3)
    fake.next = [bottle(at=ahead.isoformat())]
    body = client.post("/log", json={"text": "bottle"}).json()
    saved = datetime.fromisoformat(body["events"][0]["at"])
    assert body["moved"] is True and saved <= datetime.now(TZ)
    assert (ahead.replace(tzinfo=None) - saved.replace(tzinfo=None)).total_seconds() == 12 * 3600
    assert body["events"][0]["moved_from"] == ahead.isoformat()
    stored = client.get("/events").json()["events"][0]
    assert stored["at"] == body["events"][0]["at"] and "moved_from" not in stored

    fake.next = [bottle(at=datetime.now(TZ).replace(microsecond=0).isoformat())]
    body = client.post("/log", json={"text": "bottle"}).json()
    assert body["moved"] is False and "moved_from" not in body["events"][0]


def test_log_refuses_a_time_days_ahead_and_saves_nothing(tmp_path):
    client, fake = make(tmp_path)
    fake.next = [bottle(at=future(60).isoformat())]
    response = client.post("/log", json={"text": "bottle"})
    assert response.status_code == 422 and "more than a day ahead" in response.json()["detail"]
    assert client.get("/events").json()["events"] == []
    [row] = client.get("/api/extractions").json()["extractions"]
    assert row["outcome"] == "future_time" and row["utterance"] == "bottle" and row["batch_id"] is None
