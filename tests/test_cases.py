"""Test cases built from logged sentences (api/cases.py). Every sentence here is made up."""

import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import yaml
from fastapi.testclient import TestClient

from api import cases
from api.config import ROOT, Settings
from api.main import create_app
from api.schema import ExtractedEvent
from test_extract import case_mismatch  # the scorer the accuracy test uses

TZ = ZoneInfo("America/New_York")


class Queue:
    """A stand-in for the model: returns the events each test queues, in order."""

    def __init__(self):
        self.next: list[list[dict]] = []

    def __call__(self, text, now, recent, **settings):
        return [ExtractedEvent(**e) for e in self.next.pop(0)]


@pytest.fixture
def app(tmp_path):
    settings = Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token="",
                        tz=TZ, provider="anthropic", model="test", effort="low")
    model = Queue()
    client = TestClient(create_app(settings, extractor=model))

    def say(text: str, *events: dict) -> dict:
        model.next.append(list(events))
        body = client.post("/log", json={"text": text}).json()
        assert "events" in body, body
        return body

    return client, say, settings.db_path


def feed(at="2026-12-10T02:10:00-05:00", confidence=0.95, **fields):
    return {"type": "feed", "at": at, "confidence": confidence, **fields}


def by_say(found, key):
    return {c["say"]: c for c in found[key]}


def test_sentences_are_sorted_into_cases_review_and_unanswered(app):
    client, say, db_path = app
    say("bottle four ounces at ten past two", feed(method="bottle", oz=4))
    left = say("nursed left side ten minutes", feed(at="2026-12-10T02:40:00-05:00", method="breast", side="L", minutes=10))
    left_id = left["events"][0]["id"]
    say("no the right side", feed(at="2026-12-10T02:40:00-05:00", method="breast", side="R", minutes=10, replaces_id=left_id))
    undone = say("wet diaper", {"type": "diaper", "at": "2026-12-10T02:50:00-05:00", "confidence": 0.9, "wet": True, "dirty": False})
    client.post("/undo", json={"batch_id": undone["batch_id"]})
    say("gave her something", {"type": "note", "at": "2026-12-10T03:00:00-05:00", "confidence": 0.4, "note": "something given"})
    client.post("/api/notes", json={"text": "added by Claude", "at": "2026-12-10T03:05:00-05:00"})
    client.post("/api/import", json={"events": [{"type": "feed", "at": "2026-12-01T01:00:00-05:00", "details": {"oz": 3}, "raw_utterance": "old laptop entry"}]})
    client.post("/quick", json={"kind": "wet"})

    found = cases.build(db_path, TZ)
    kept, review, unanswered = by_say(found, "cases"), by_say(found, "review"), by_say(found, "needs_expectation")

    assert set(kept) == {"bottle four ounces at ten past two", "no the right side"}
    assert set(review) == {"nursed left side ten minutes", "gave her something"}
    assert set(unanswered) == {"wet diaper"}
    assert found["skipped"] == 3  # the API note, the import and the button press

    bottle = kept["bottle four ounces at ten past two"]
    assert bottle["expect"] == [{"type": "feed", "at": "2026-12-10T02:10:00-05:00", "replaces_id": None,
                                 "details": {"method": "bottle", "oz": 4}}]
    assert "recent" not in bottle  # nothing was logged before it
    assert datetime.fromisoformat(bottle["now"]).utcoffset() == datetime(2026, 12, 10, tzinfo=TZ).utcoffset()

    # The correction was shown the entry it fixed, newest first, and expects to replace it.
    correction = kept["no the right side"]
    assert correction["recent"][0]["id"] == left_id and correction["recent"][0]["details"]["side"] == "L"
    assert correction["expect"][0]["replaces_id"] == left_id

    # The corrected sentence gets the corrected answer, but only as a proposal.
    nursed = review["nursed left side ten minutes"]
    assert nursed["expect"][0]["details"]["side"] == "R" and nursed["expect"][0]["replaces_id"] is None
    assert "corrected afterwards" in nursed["reason"]
    assert "unsure" in review["gave her something"]["reason"]
    assert "details" not in review["gave her something"]["expect"][0]  # free-text notes aren't checked


def test_a_kept_case_scores_as_a_pass_for_what_was_logged(app):
    _, say, db_path = app
    say("bottle four ounces", feed(method="bottle", oz=4))
    say("dirty diaper", {"type": "diaper", "at": "2026-12-10T02:30:00-05:00", "confidence": 0.9, "wet": False, "dirty": True})

    for case in cases.build(db_path, TZ)["cases"]:
        as_logged = [ExtractedEvent(**{**e, **e.get("details", {}), "confidence": 0.9}) for e in case["expect"]]
        assert case_mismatch(case, as_logged) is None
        changed = [as_logged[0].model_copy(update={"at": datetime(2026, 12, 9, 12, tzinfo=TZ)})]
        assert case_mismatch(case, changed) is not None


def test_recent_shows_at_most_five_and_hides_what_was_undone_earlier(app):
    client, say, db_path = app
    for minute in range(6):
        say(f"bottle {minute}", feed(at=f"2026-12-10T02:0{minute}:00-05:00", method="bottle", oz=minute + 1))
    gone = say("oops", feed(at="2026-12-10T02:09:00-05:00", oz=9))
    with sqlite3.connect(db_path) as conn:  # undone well before the next sentence
        conn.execute("UPDATE events SET deleted_at = '2026-01-01T00:00:00+00:00' WHERE batch_id = ?", (gone["batch_id"],))
    say("last one", feed(at="2026-12-10T02:20:00-05:00", oz=2))

    last = by_say(cases.build(db_path, TZ), "cases")["last one"]
    assert [e["details"]["oz"] for e in last["recent"]] == [6, 5, 4, 3, 2]


def test_failed_calls_are_listed_when_the_extractions_table_exists(app):
    _, say, db_path = app
    say("bottle four ounces", feed(method="bottle", oz=4))
    now = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(timespec="seconds")
    with sqlite3.connect(db_path) as conn:
        # The columns the extraction-records change adds; the app makes this table itself once it has it.
        conn.execute("CREATE TABLE IF NOT EXISTS extractions (id INTEGER PRIMARY KEY, created_at TEXT, utterance TEXT,"
                     " provider TEXT, model TEXT, effort TEXT, prompt_version TEXT, outcome TEXT, error TEXT,"
                     " latency_ms INTEGER, batch_id TEXT)")
        conn.executemany("INSERT INTO extractions (created_at, utterance, provider, model, effort, prompt_version,"
                         " outcome, error, latency_ms) VALUES (?,?,'test','test','low','x',?,?,?)", [
            (now, "spread eight ounces", "no_events", "Didn't hear anything to log.", 2500),
            (now, "bottle again", "provider_error", "The service is down.", 100),
        ])

    unanswered = by_say(cases.build(db_path, TZ), "needs_expectation")
    assert set(unanswered) == {"spread eight ounces"}
    assert unanswered["spread eight ounces"]["reason"].startswith("no_events")
    assert unanswered["spread eight ounces"]["recent"][0]["details"]["oz"] == 4


def test_written_file_loads_as_an_utterances_file(app, tmp_path):
    _, say, db_path = app
    say("bottle four ounces", feed(method="bottle", oz=4))
    out = tmp_path / "real.yaml"
    cases.write(cases.build(db_path, TZ), out)

    data = yaml.safe_load(out.read_text())
    assert data["default_now"] == data["cases"][0]["now"]
    assert data["cases"][0]["say"] == "bottle four ounces"
    assert out.read_text().startswith("# Real sentences")


@pytest.mark.parametrize("where", ["tests/real.yaml", "real.yaml", "specs/real.yaml"])
def test_refuses_to_write_real_sentences_into_the_repo(where):
    with pytest.raises(SystemExit, match="inside the repo"):
        cases.check_destination(ROOT / where)


def test_data_folder_and_outside_the_repo_are_allowed(tmp_path):
    assert cases.check_destination(ROOT / "data" / "real.yaml") == (ROOT / "data" / "real.yaml").resolve()
    assert cases.check_destination(tmp_path / "real.yaml") == (tmp_path / "real.yaml").resolve()
