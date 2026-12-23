"""Offline tests for recording which caregiver logged each entry. Names here are made up."""

import asyncio
import csv
import io
import json
import sqlite3
from datetime import datetime

import mcp
from fastapi.testclient import TestClient

from api import db
from api.config import Settings
from api.main import create_app
from api.schema import ExtractedEvent
from api.store import LocalStore
from mcp_server.server import create_server
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")


def settings_for(tmp_path):
    return Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token="",
                    tz=TZ, provider="anthropic", model="test", effort="low")


def make(tmp_path):
    queued: list[dict] = []
    client = TestClient(create_app(settings_for(tmp_path), extractor=lambda *a, **k: [ExtractedEvent(**e) for e in queued]))
    return client, queued


def feed(at="2026-11-24T02:10:00-05:00", **extra):
    return {"type": "feed", "at": at, "confidence": 0.9, "method": "bottle", "oz": 4, **extra}


def test_log_keeps_the_caregiver(tmp_path):
    client, queued = make(tmp_path)
    queued[:] = [feed()]
    saved = client.post("/log", json={"text": "four ounces", "caregiver": "  Robin   Lee "}).json()
    assert saved["events"][0]["caregiver"] == "Robin Lee"
    assert client.get("/events").json()["events"][0]["caregiver"] == "Robin Lee"

    # Blank, missing and older pages all store no name.
    client.post("/log", json={"text": "four ounces", "caregiver": "   "})
    client.post("/log", json={"text": "four ounces"})
    assert [e["caregiver"] for e in client.get("/events").json()["events"]].count(None) == 2

    assert client.post("/log", json={"text": "x", "caregiver": "x" * 41}).status_code == 422


def test_names_list_filter_and_csv(tmp_path):
    client, queued = make(tmp_path)
    queued[:] = [feed()]
    for name in ("Robin", "Sam", "robin"):
        client.post("/log", json={"text": "four ounces", "caregiver": name})
    # Most recently used first; names are kept as typed.
    assert client.get("/caregivers").json()["caregivers"] == ["robin", "Sam", "Robin"]

    robin = client.get("/api/events", params={"caregiver": "ROBIN"}).json()["events"]
    assert len(robin) == 2
    assert len(client.get("/api/events").json()["events"]) == 3

    rows = list(csv.DictReader(io.StringIO(client.get("/export.csv").text)))
    assert [r["caregiver"] for r in rows] == ["Robin", "Sam", "robin"]


def test_correction_belongs_to_whoever_made_it(tmp_path):
    client, queued = make(tmp_path)
    queued[:] = [feed()]
    first = client.post("/log", json={"text": "four ounces", "caregiver": "Robin"}).json()["events"][0]
    queued[:] = [feed(oz=3, replaces_id=first["id"])]
    client.post("/log", json={"text": "no, three", "caregiver": "Sam"})
    shown = client.get("/events").json()["events"]
    assert [(e["details"]["oz"], e["caregiver"]) for e in shown] == [(3, "Sam")]


def test_older_database_gains_the_column(tmp_path):
    path = tmp_path / "events.db"
    with sqlite3.connect(path) as conn:
        # The events table as it was before names were recorded.
        conn.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL,"
            " type TEXT NOT NULL, at TEXT NOT NULL, at_utc TEXT NOT NULL, details TEXT NOT NULL,"
            " raw_utterance TEXT NOT NULL, confidence REAL NOT NULL, replaces_id INTEGER,"
            " created_at TEXT NOT NULL, deleted_at TEXT)"
        )
        conn.execute(
            "INSERT INTO events (batch_id, type, at, at_utc, details, raw_utterance, confidence, created_at)"
            " VALUES ('b', 'note', '2026-11-24T02:10:00-05:00', '2026-11-24T07:10:00+00:00', '{\"note\": \"x\"}',"
            " 'x', 1, '2026-11-24T07:10:00+00:00')"
        )
    db.init(path)
    db.init(path)  # a second start changes nothing
    assert db.list_events(path)[0]["caregiver"] is None


def test_mcp_get_events_shows_and_filters_caregiver(tmp_path):
    settings = settings_for(tmp_path)
    db.init(settings.db_path)
    when = datetime(2026, 11, 24, 2, 10, tzinfo=TZ)
    db.insert_batch(settings.db_path, "a", [ExtractedEvent(**feed())], "x", TZ, caregiver="Robin")
    db.insert_batch(settings.db_path, "b", [ExtractedEvent(type="note", at=when, confidence=1, note="n")], "y", TZ)

    async def scenario():
        async with mcp.Client(create_server(settings, LocalStore(settings.db_path, TZ))) as client:
            async def call(**arguments):
                result = await client.call_tool("get_events", arguments)
                assert not result.is_error, result.content
                return result.structured_content or json.loads(result.content[0].text)

            every = await call(since="2026-11-24", until="2026-11-24")
            assert [e["caregiver"] for e in every["events"]] == ["Robin", None]
            only = await call(since="2026-11-24", until="2026-11-24", caregiver=" robin ")
            assert [e["type"] for e in only["events"]] == ["feed"]

    asyncio.run(scenario())
