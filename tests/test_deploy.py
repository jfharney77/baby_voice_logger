"""Offline tests for the hosted setup: required token, login limits, import, cost cap,
and the MCP server reading from the app over HTTP instead of from the file."""

import asyncio
import json
from dataclasses import replace
from zoneinfo import ZoneInfo

import mcp
import pytest
from fastapi.testclient import TestClient

from api import db
from api.config import Settings, load_settings
from api.main import create_app
from api.schema import ExtractedEvent
from api.store import RemoteStore, StoreError
from mcp_server.server import create_server

TZ = ZoneInfo("America/New_York")


def settings_for(tmp_path, **changes) -> Settings:
    base = Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token="s3cret",
                    tz=TZ, provider="anthropic", model="test", effort="low")
    return replace(base, **changes)


def fake_extractor(text, now, recent, **_):
    return [ExtractedEvent(type="feed", at="2026-11-24T02:10:00-05:00", confidence=0.9, method="bottle", oz=4)]


AUTH = {"Authorization": "Bearer s3cret"}


def test_token_is_required_when_hosted(tmp_path):
    with pytest.raises(SystemExit, match="APP_TOKEN"):
        create_app(settings_for(tmp_path, app_token="", on_railway=True))
    with pytest.raises(SystemExit, match="APP_TOKEN"):
        create_app(settings_for(tmp_path, app_token="", host="0.0.0.0"))
    create_app(settings_for(tmp_path, app_token=""))  # fine on your own computer


def test_railway_settings(monkeypatch):
    for name in ("DB_PATH", "HOST", "RAILWAY_PROJECT_ID", "RAILWAY_VOLUME_MOUNT_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    hosted = load_settings()
    assert hosted.on_railway and hosted.host == "0.0.0.0" and not hosted.persistent

    # DB_PATH alone is not enough: with no volume mounted there, the file is erased on redeploy.
    monkeypatch.setenv("DB_PATH", "/data/events.db")
    assert not load_settings().persistent

    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", "/data")
    assert load_settings().persistent
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", "/app/data")   # volume mounted somewhere else
    assert not load_settings().persistent

    monkeypatch.delenv("DB_PATH")                                   # no DB_PATH: follow the volume
    hosted = load_settings()
    assert str(hosted.db_path) == "/app/data/events.db" and hosted.persistent


def test_login_cookie_is_secure_when_hosted_and_tries_are_limited(tmp_path):
    client = TestClient(create_app(settings_for(tmp_path, on_railway=True)), follow_redirects=False)
    assert "Secure" in client.post("/login", data={"token": "s3cret"}).headers["set-cookie"]

    client = TestClient(create_app(settings_for(tmp_path)), follow_redirects=False)
    for _ in range(10):
        assert client.post("/login", data={"token": "guess"}).status_code == 401
    assert client.post("/login", data={"token": "guess"}).status_code == 429
    assert client.post("/login", data={"token": "s3cret"}).status_code == 429  # locked out for now


def test_hourly_cap_on_model_calls(tmp_path):
    app = create_app(settings_for(tmp_path, max_logs_per_hour=2), extractor=fake_extractor)
    client = TestClient(app)
    assert client.post("/log", json={"text": "a"}, headers=AUTH).status_code == 200
    assert client.post("/log", json={"text": "b"}, headers=AUTH).status_code == 200
    capped = client.post("/log", json={"text": "c"}, headers=AUTH)
    assert capped.status_code == 429 and "Hourly limit" in capped.json()["detail"]


def test_import_copies_events_once(tmp_path):
    client = TestClient(create_app(settings_for(tmp_path)))
    events = [
        {"type": "feed", "at": "2026-11-24T02:10:00-05:00", "details": {"method": "bottle", "oz": 4},
         "raw_utterance": "bottle four ounces", "confidence": 0.9},
        {"type": "note", "at": "2026-11-24T03:00:00-05:00", "details": {"note": "fussy"},
         "raw_utterance": "note fussy", "confidence": 0.8},
    ]
    assert client.post("/api/import", json={"events": events}, headers=AUTH).json() == {"imported": 2, "skipped": 0}
    assert client.post("/api/import", json={"events": events}, headers=AUTH).json() == {"imported": 0, "skipped": 2}
    saved = client.get("/api/events", headers=AUTH).json()["events"]
    assert [(e["type"], e["details"]) for e in saved] == [("feed", {"method": "bottle", "oz": 4}), ("note", {"note": "fussy"})]
    bad = [{"type": "nap", "at": "2026-11-24T02:10:00-05:00"}]
    assert client.post("/api/import", json={"events": bad}, headers=AUTH).status_code == 422


def test_mcp_server_reads_through_the_hosted_app(tmp_path):
    """The same MCP tools, pointed at the app's API with the token instead of at the file."""
    settings = settings_for(tmp_path)
    web = TestClient(create_app(settings, extractor=fake_extractor))
    web.post("/log", json={"text": "bottle four ounces"}, headers=AUTH)
    remote = RemoteStore("http://testserver", "s3cret", client=web)

    async def scenario():
        async with mcp.Client(create_server(settings, store=remote)) as client:
            async def call(name, **arguments):
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.content
                return result.structured_content or json.loads(result.content[0].text)

            feeds = await call("get_events", type="feed", since="2026-11-24", until="2026-11-24")
            assert [e["details"]["oz"] for e in feeds["events"]] == [4]
            days = (await call("daily_totals", start_date="2026-11-24", end_date="2026-11-24"))["days"]
            assert (days[0]["feeds"], days[0]["feed_oz"]) == (1, 4)
            note = await call("add_note", text="visit Friday", at="2026-11-24T09:00")
            assert note["at"] == "2026-11-24T09:00:00-05:00"
            assert "# Baby log:" in (await client.read_resource("baby://summary/this-week")).contents[0].text

        wrong = RemoteStore("http://testserver", "wrong-token", client=web)
        async with mcp.Client(create_server(settings, store=wrong)) as client:
            result = await client.call_tool("get_events", {})
            assert result.is_error and "rejected the token" in result.content[0].text

    asyncio.run(scenario())
    assert len(db.query_events(settings.db_path, type="note")) == 1   # the note landed in the app's database

    with pytest.raises(StoreError, match="rejected the token"):
        RemoteStore("http://testserver", "nope", client=web).query()


def test_recording_is_transcribed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    seen = {}

    def fake_transcriber(audio, content_type, *, provider, words=()):
        seen.update(size=len(audio), content_type=content_type, provider=provider)
        return "fed 4 ounces"

    app = create_app(settings_for(tmp_path, max_logs_per_hour=2), extractor=fake_extractor, transcriber=fake_transcriber)
    client = TestClient(app)
    audio = b"\x00" * 5000

    assert client.post("/transcribe", content=audio, headers={"Content-Type": "audio/mp4"}).status_code == 401
    headers = {**AUTH, "Content-Type": "audio/mp4"}
    response = client.post("/transcribe", content=audio, headers=headers)
    assert response.status_code == 200 and response.json() == {"text": "fed 4 ounces"}
    assert seen == {"size": 5000, "content_type": "audio/mp4", "provider": "openrouter"}

    # A clip too short to hold speech is turned away without a paid call.
    assert client.post("/transcribe", content=b"\x00" * 10, headers=headers).status_code == 422
    assert client.post("/transcribe", content=b"\x00" * (5 * 1024 * 1024), headers=headers).status_code == 413
    # Transcriptions have their own hourly limit, so a recorded log doesn't count twice.
    assert client.post("/transcribe", content=audio, headers=headers).status_code == 200
    assert client.post("/transcribe", content=audio, headers=headers).status_code == 429
    assert client.post("/log", json={"text": "fed 4 ounces"}, headers=AUTH).status_code == 200


def test_recording_needs_a_key_that_can_transcribe(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    client = TestClient(create_app(settings_for(tmp_path)))
    response = client.post("/transcribe", content=b"\x00" * 5000, headers={**AUTH, "Content-Type": "audio/mp4"})
    assert response.status_code == 501
