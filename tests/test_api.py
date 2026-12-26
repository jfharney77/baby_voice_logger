"""Offline tests for the API, storage and undo. Claude is replaced by a fake extractor."""

import hashlib
import json
import sqlite3
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from api.config import Settings
from api import db
from api.extract import PROMPT_VERSION, SYSTEM_PROMPT, ExtractionError, ProviderError, extract_events
from api.main import create_app, describe
from api.schema import RECORD_EVENT_TOOL, ExtractedEvent

TZ = ZoneInfo("America/New_York")


class FakeExtractor:
    """Returns whatever events the test queued up, and remembers what it was shown."""

    def __init__(self):
        self.next: list[dict] | Exception = []
        self.seen_recent: list[dict] = []

    def __call__(self, text, now, recent, trace=None, **settings):
        self.seen_recent = recent
        if trace is not None:
            trace["context"] = f"context for {text}"
            if not isinstance(self.next, ProviderError):
                trace["arguments"] = {"events": [] if isinstance(self.next, Exception) else self.next}
        if isinstance(self.next, Exception):
            raise self.next
        return [ExtractedEvent(**e) for e in self.next]


def make(tmp_path, token=""):
    settings = Settings(
        host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token=token, tz=TZ, provider="anthropic", model="test", effort="low"
    )
    fake = FakeExtractor()
    return TestClient(create_app(settings, extractor=fake), follow_redirects=False), fake


@pytest.fixture
def app(tmp_path):
    return make(tmp_path)


def bottle(**extra):
    return {"type": "feed", "at": "2026-11-24T02:10:00-05:00", "confidence": 0.9,
            "method": "bottle", "oz": 4, **extra}


def summaries(client):
    return [e["summary"] for e in client.get("/events").json()["events"]]


def test_log_saves_and_confirms(app):
    client, fake = app
    fake.next = [bottle()]
    body = client.post("/log", json={"text": "bottle four ounces ten past two"}).json()

    assert "Bottle, 4 oz" in body["summary"] and "2:10 AM" in body["summary"]
    event = body["events"][0]
    assert event["details"] == {"method": "bottle", "oz": 4}
    assert event["at"] == "2026-11-24T02:10:00-05:00"
    assert event["raw_utterance"] == "bottle four ounces ten past two"
    assert len(summaries(client)) == 1


def test_times_are_stored_in_app_timezone(app):
    client, fake = app
    fake.next = [bottle(at="2026-11-24T07:10:00+00:00")]
    event = client.post("/log", json={"text": "x"}).json()["events"][0]
    assert event["at"] == "2026-11-24T02:10:00-05:00"


def test_undo_removes_the_batch(app):
    client, fake = app
    fake.next = [bottle(), {"type": "diaper", "at": "2026-11-24T02:15:00-05:00", "confidence": 0.9, "wet": True}]
    batch = client.post("/log", json={"text": "bottle and a wet diaper"}).json()["batch_id"]
    assert len(summaries(client)) == 2

    assert client.post("/undo", json={"batch_id": batch}).json() == {"removed": 2}
    assert summaries(client) == []


def test_undo_only_touches_its_own_batch(app):
    client, fake = app
    fake.next = [bottle()]
    first = client.post("/log", json={"text": "one"}).json()["batch_id"]
    fake.next = [bottle(oz=2)]
    second = client.post("/log", json={"text": "two"}).json()["batch_id"]

    client.post("/undo", json={"batch_id": second})
    assert len(summaries(client)) == 1 and "4 oz" in summaries(client)[0]
    assert first != second


def test_undo_twice_or_unknown_batch_is_404(app):
    client, fake = app
    fake.next = [bottle()]
    batch = client.post("/log", json={"text": "x"}).json()["batch_id"]
    assert client.post("/undo", json={"batch_id": batch}).status_code == 200
    assert client.post("/undo", json={"batch_id": batch}).status_code == 404
    assert client.post("/undo", json={"batch_id": "nope"}).status_code == 404


def test_correction_replaces_and_undo_restores(app):
    client, fake = app
    fake.next = [bottle()]
    original_id = client.post("/log", json={"text": "bottle 4"}).json()["events"][0]["id"]

    fake.next = [bottle(oz=3, replaces_id=original_id)]
    body = client.post("/log", json={"text": "actually 3 ounces"}).json()
    assert fake.seen_recent[0]["id"] == original_id  # Claude was shown the event to correct
    assert body["summary"].startswith("Corrected:")
    assert len(summaries(client)) == 1 and "3 oz" in summaries(client)[0]

    client.post("/undo", json={"batch_id": body["batch_id"]})
    assert len(summaries(client)) == 1 and "4 oz" in summaries(client)[0]


def test_nothing_to_log_and_extraction_errors_are_422(app):
    client, fake = app
    fake.next = []
    assert client.post("/log", json={"text": "hello"}).status_code == 422
    fake.next = ExtractionError("Couldn't find anything to log in that.")
    response = client.post("/log", json={"text": "hello"})
    assert response.status_code == 422
    assert response.json()["detail"] == "Couldn't find anything to log in that."
    assert client.post("/log", json={"text": ""}).status_code == 422


def test_provider_errors_reach_the_page(app):
    client, fake = app
    fake.next = ProviderError(429, "OpenAI is rate limited or out of credit right now. Try again in a minute.")
    response = client.post("/log", json={"text": "bottle"})
    assert response.status_code == 429
    assert "OpenAI" in response.json()["detail"]


def test_csv_export(app):
    client, fake = app
    fake.next = [{"type": "med", "at": "2026-11-24T02:00:00-05:00", "confidence": 0.8,
                  "med_name": "Tylenol", "dose_text": "2.5 mils"}]
    client.post("/log", json={"text": "gave tylenol 2.5 mils"})
    lines = client.get("/export.csv").text.strip().splitlines()
    assert lines[0].startswith("id,type,at,")
    assert "med" in lines[1] and "Tylenol" in lines[1] and "2.5 mils" in lines[1]


def test_page_is_served(app):
    client, _ = app
    assert "Tap to talk" in client.get("/").text
    assert client.get("/app.js").status_code == 200


def test_token_is_required_when_set(tmp_path):
    client, fake = make(tmp_path, token="s3cret")
    fake.next = [bottle()]
    assert client.get("/").headers["location"] == "/login"
    assert "Sign in" in client.get("/login").text
    assert client.get("/health").json()["status"] == "ok"      # open, for the host's health check
    assert client.get("/manifest.json").status_code == 200     # open, for the phone home screen
    for path in ("/events", "/app.js", "/export", "/export.csv", "/summary.pdf", "/api/events"):
        assert client.get(path).status_code == 401, path
    assert client.post("/api/import", json={"events": []}).status_code == 401
    assert client.post("/api/notes", json={"text": "x"}).status_code == 401
    assert client.delete("/events/1").status_code == 401
    assert client.post("/quick", json={"kind": "wet"}).status_code == 401
    assert client.post("/log", json={"text": "x"}).status_code == 401
    assert client.get("/events", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/events", headers={"Authorization": "Bearer s3cret"}).status_code == 200

    # A wrong token is refused; the right one sets a cookie, after which the page works.
    wrong = client.post("/login", data={"token": "nope"})
    assert wrong.status_code == 401 and "Wrong token" in wrong.text
    right = client.post("/login", data={"token": "s3cret"})
    assert right.status_code == 303 and "HttpOnly" in right.headers["set-cookie"]
    assert client.get("/").status_code == 200
    assert client.post("/log", json={"text": "x"}).status_code == 200


def test_schema_rejects_bad_events():
    with pytest.raises(ValueError):
        ExtractedEvent(type="feed", at="2026-11-24T02:10:00", confidence=0.9)  # no UTC offset
    with pytest.raises(ValueError):
        ExtractedEvent(type="med", at="2026-11-24T02:10:00-05:00", confidence=0.9)  # no name
    with pytest.raises(ValueError):
        ExtractedEvent(type="nap", at="2026-11-24T02:10:00-05:00", confidence=0.9)


def test_describe_lines():
    now = datetime(2026, 11, 24, 3, 5, tzinfo=TZ)

    def line(type_, details, at="2026-11-24T02:10:00-05:00"):
        return describe({"type": type_, "at": at, "details": details}, now)

    assert line("feed", {"method": "bottle", "oz": 4}) == "Bottle, 4 oz, 2:10 AM"
    assert line("feed", {"method": "breast", "side": "R", "minutes": 15}) == "Breast, right, 15 min, 2:10 AM"
    assert line("diaper", {"wet": True, "dirty": True}) == "Wet and dirty diaper, 2:10 AM"
    assert line("med", {"name": "Tylenol", "dose_text": "2.5 mils"}) == "Tylenol 2.5 mils, 2:10 AM"
    assert line("sleep_start", {}, at="2026-11-23T23:30:00-05:00") == "Asleep, Mon 11:30 PM"


def test_provider_is_picked_from_whichever_key_is_set(monkeypatch):
    from api.config import load_settings

    for name in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY",
                 "OPENROUTER_API_KEY", "CLAUDE_MODEL", "OPENAI_MODEL", "OPENROUTER_MODEL"):
        monkeypatch.setenv(name, "")
    assert load_settings().provider == "anthropic"

    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    settings = load_settings()
    assert (settings.provider, settings.model) == ("openrouter", "openai/gpt-5-mini")

    monkeypatch.setenv("OPENAI_API_KEY", "k")
    assert load_settings().provider == "openai"

    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_MODEL", "anthropic/some-model")
    settings = load_settings()
    assert (settings.provider, settings.model) == ("openrouter", "anthropic/some-model")


def test_low_confidence_is_flagged(app):
    client, fake = app
    fake.next = [{"type": "note", "at": "2026-11-24T02:00:00-05:00", "confidence": 0.5, "note": "Spread 8 oz"}]
    body = client.post("/log", json={"text": "spread 8 oz"}).json()
    assert body["unsure"] is True and body["events"][0]["unsure"] is True
    assert client.get("/events").json()["events"][0]["unsure"] is True

    fake.next = [bottle()]
    body = client.post("/log", json={"text": "bottle"}).json()
    assert body["unsure"] is False


def test_delete_and_restore_one_event(app):
    client, fake = app
    fake.next = [bottle()]
    keep = client.post("/log", json={"text": "bottle"}).json()["events"][0]["id"]
    fake.next = [bottle(oz=8)]
    wrong = client.post("/log", json={"text": "bottle 8"}).json()["events"][0]["id"]

    assert client.delete(f"/events/{wrong}").status_code == 200
    assert [e["id"] for e in client.get("/events").json()["events"]] == [keep]
    assert "8" not in client.get("/export.csv").text.splitlines()[-1].split(",")[5]
    assert client.delete(f"/events/{wrong}").status_code == 404
    assert client.delete("/events/9999").status_code == 404

    assert client.post(f"/events/{wrong}/restore").status_code == 200
    assert len(client.get("/events").json()["events"]) == 2
    assert client.post(f"/events/{wrong}/restore").status_code == 404


# ---- what produced each extraction, and failed utterances -----------------------


def extractions(client, **params):
    return client.get("/api/extractions", params=params).json()["extractions"]


def test_saved_log_records_what_produced_it(app):
    client, fake = app
    fake.next = [bottle()]
    body = client.post("/log", json={"text": "bottle four ounces", "source": "speech"}).json()

    [row] = extractions(client)
    assert row["outcome"] == "saved" and row["error"] is None
    assert row["batch_id"] == body["batch_id"]
    assert row["utterance"] == "bottle four ounces"
    assert (row["provider"], row["model"], row["effort"]) == ("anthropic", "test", "low")
    assert row["prompt_version"] == PROMPT_VERSION
    assert row["input_source"] == "speech" and row["transcribe_model"] is None
    assert row["context"] == "context for bottle four ounces"
    assert row["arguments"]["events"][0]["oz"] == 4
    assert row["latency_ms"] >= 0


def test_extraction_error_keeps_the_utterance(app):
    client, fake = app
    fake.next = ExtractionError("Couldn't find anything to log in that.")
    assert client.post("/log", json={"text": "mumble mumble"}).status_code == 422

    [row] = extractions(client)
    assert row["outcome"] == "extraction_error"
    assert row["utterance"] == "mumble mumble"
    assert row["error"] == "Couldn't find anything to log in that."
    assert row["batch_id"] is None and row["input_source"] is None
    assert summaries(client) == []


def test_provider_error_and_no_events_are_kept(app):
    client, fake = app
    fake.next = ProviderError(429, "OpenAI is rate limited.")
    assert client.post("/log", json={"text": "bottle"}).status_code == 429
    fake.next = []
    assert client.post("/log", json={"text": "hello"}).status_code == 422

    newest, oldest = extractions(client)
    assert (oldest["outcome"], oldest["error"], oldest["arguments"]) == ("provider_error", "OpenAI is rate limited.", None)
    assert (newest["outcome"], newest["error"]) == ("no_events", "Didn't hear anything to log.")


def test_recording_source_stores_the_transcription_model(app, monkeypatch):
    client, fake = app
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.delenv("TRANSCRIBE_MODEL", raising=False)
    fake.next = [bottle()]
    client.post("/log", json={"text": "bottle", "source": "recording"})
    [row] = extractions(client)
    assert row["input_source"] == "recording"
    assert row["transcribe_model"] == "openai/gpt-4o-mini-transcribe"
    assert client.post("/log", json={"text": "x", "source": "telepathy"}).status_code == 422


def test_extractions_filter_and_need_the_token(tmp_path):
    client, fake = make(tmp_path, token="s3cret")
    auth = {"Authorization": "Bearer s3cret"}
    assert client.get("/api/extractions").status_code == 401
    fake.next = [bottle()]
    client.post("/log", json={"text": "one"}, headers=auth)
    fake.next = ExtractionError("nope")
    client.post("/log", json={"text": "two"}, headers=auth)

    rows = client.get("/api/extractions", headers=auth).json()["extractions"]
    assert [r["utterance"] for r in rows] == ["two", "one"]
    failed = client.get("/api/extractions", params={"outcome": "extraction_error"}, headers=auth).json()
    assert [r["utterance"] for r in failed["extractions"]] == ["two"]


def test_undo_keeps_the_extraction_row(app):
    client, fake = app
    fake.next = [bottle()]
    batch = client.post("/log", json={"text": "x"}).json()["batch_id"]
    client.post("/undo", json={"batch_id": batch})
    assert extractions(client)[0]["batch_id"] == batch


def test_old_database_gains_the_table_and_keeps_its_events(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA.split("CREATE TABLE IF NOT EXISTS extractions")[0])
    conn.execute(
        "INSERT INTO events (batch_id, type, at, at_utc, details, raw_utterance, confidence, created_at)"
        " VALUES ('b', 'diaper', '2026-11-24T02:00:00-05:00', '2026-11-24T07:00:00+00:00',"
        " '{\"wet\": true}', 'wet diaper', 0.9, '2026-11-24T07:00:00+00:00')"
    )
    conn.commit()
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name = 'extractions'").fetchall()
    conn.close()

    db.init(path)
    [event] = db.list_events(path)
    assert event["details"] == {"wet": True} and event["raw_utterance"] == "wet diaper"
    assert db.list_extractions(path) == []


class FakeOpenAI:
    """Just enough of the OpenAI client to return one record_event call."""

    def __init__(self, arguments: dict):
        call = SimpleNamespace(type="function", function=SimpleNamespace(name="record_event", arguments=json.dumps(arguments)))
        message = SimpleNamespace(refusal=None, tool_calls=[call], content=None)
        response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")])
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **_: response))


NOW = datetime(2026, 11, 24, 3, 5, tzinfo=TZ)


def test_extract_events_fills_the_trace():
    trace: dict = {}
    args = {"events": [bottle()]}
    events = extract_events("bottle 4", NOW, [], model="m", provider="openai", client=FakeOpenAI(args), trace=trace)
    assert events[0].oz == 4
    assert trace["arguments"] == args and "invalid" not in trace
    assert 'Utterance: "bottle 4"' in trace["context"] and "2026-11-24T03:05:00-05:00" in trace["context"]


def test_invalid_arguments_are_kept_and_marked(tmp_path):
    bad = {"events": [{"type": "feed", "at": "2026-11-24T02:10:00-05:00", "confidence": 7}]}
    trace: dict = {}
    with pytest.raises(ExtractionError):
        extract_events("x", NOW, [], model="m", provider="openai", client=FakeOpenAI(bad), trace=trace)
    assert trace["invalid"] is True and trace["arguments"] == bad

    settings = Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token="", tz=TZ,
                        provider="openai", model="m", effort="low")

    def real_extract_with_fake_client(text, now, recent, **kwargs):
        return extract_events(text, now, recent, client=FakeOpenAI(bad), **kwargs)

    client = TestClient(create_app(settings, extractor=real_extract_with_fake_client))
    assert client.post("/log", json={"text": "bottle 4"}).status_code == 422
    [row] = extractions(client)
    assert row["outcome"] == "invalid" and row["arguments"] == bad


def test_prompt_version_is_a_short_stable_hash():
    assert len(PROMPT_VERSION) == 12 and int(PROMPT_VERSION, 16) >= 0
    digest = hashlib.sha256((SYSTEM_PROMPT + json.dumps(RECORD_EVENT_TOOL, sort_keys=True)).encode()).hexdigest()
    assert PROMPT_VERSION == digest[:12]


def test_quick_buttons_log_without_the_model(app):
    client, fake = app
    fake.next = ExtractionError("the model must not be called")
    expected = {
        "wet": ("diaper", {"wet": True, "dirty": False}, "Wet diaper"),
        "dirty": ("diaper", {"wet": False, "dirty": True}, "Dirty diaper"),
        "both": ("diaper", {"wet": True, "dirty": True}, "Wet and dirty diaper"),
        "asleep": ("sleep_start", {}, "Asleep"),
        "awake": ("sleep_end", {}, "Awake"),
    }
    for kind, (type_, details, words) in expected.items():
        before = datetime.now(TZ).replace(microsecond=0)
        body = client.post("/quick", json={"kind": kind}).json()
        event = body["events"][0]
        assert (event["type"], event["details"]) == (type_, details), kind
        assert body["summary"].startswith(words + ",") and body["unsure"] is False
        assert body["batch_id"].startswith("tap-") and event["batch_id"] == body["batch_id"]
        assert event["raw_utterance"] == f"(button) {kind}" and event["confidence"] == 1.0
        at = datetime.fromisoformat(event["at"])
        assert at.utcoffset() == before.utcoffset() and 0 <= (at - before).total_seconds() < 5
    assert len(summaries(client)) == 5
    assert fake.seen_recent == []  # never asked


def test_quick_button_undo_and_bad_kind(app):
    client, _ = app
    batch = client.post("/quick", json={"kind": "both"}).json()["batch_id"]
    assert client.post("/undo", json={"batch_id": batch}).json() == {"removed": 1}
    assert summaries(client) == []
    assert client.post("/quick", json={"kind": "feed"}).status_code == 422
    assert client.post("/quick", json={}).status_code == 422


def test_quick_buttons_count_in_the_daily_totals(app):
    from api import stats

    client, _ = app
    for kind in ("wet", "dirty", "both", "asleep", "awake"):
        client.post("/quick", json={"kind": kind})
    events = client.get("/api/events").json()["events"]
    today = datetime.fromisoformat(events[0]["at"]).date()
    row = stats.daily_totals(events, today, today, TZ)[0]
    assert (row["diapers"], row["wet_diapers"], row["dirty_diapers"]) == (3, 2, 2)
    # Asleep then Awake are a start and an end, which is all sleep pairing needs. (Tapped in the
    # same second here, so the stretch itself is zero long and left out.)
    assert [e["type"] for e in events if e["type"].startswith("sleep")] == ["sleep_start", "sleep_end"]


def test_quick_buttons_skip_the_hourly_limit(tmp_path):
    settings = Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token="", tz=TZ,
                        provider="anthropic", model="test", effort="low", max_logs_per_hour=1)
    fake = FakeExtractor()
    client = TestClient(create_app(settings, extractor=fake))
    fake.next = [bottle()]
    assert client.post("/log", json={"text": "bottle"}).status_code == 200
    assert client.post("/log", json={"text": "bottle"}).status_code == 429
    assert all(client.post("/quick", json={"kind": "wet"}).status_code == 200 for _ in range(3))


def test_quick_buttons_record_the_caregiver_and_flag_unpaired_sleep(app):
    client, _ = app
    first = client.post("/quick", json={"kind": "asleep", "caregiver": " Sam "}).json()
    assert first["events"][0]["caregiver"] == "Sam" and first["warnings"] == []
    again = client.post("/quick", json={"kind": "asleep"}).json()
    assert again["events"][0]["caregiver"] is None
    assert len(again["warnings"]) == 1 and "no wake-up logged" in again["warnings"][0]
