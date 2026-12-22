"""Offline tests for the page's "since last" strip (GET /since-last).

The numbers behind it are tested in test_stats.py; these check the endpoint itself.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from api.config import Settings
from api.main import create_app
from api.schema import ExtractedEvent

TZ = ZoneInfo("America/New_York")


def make(tmp_path, token=""):
    settings = Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token=token,
                        tz=TZ, provider="anthropic", model="test", effort="low")
    queued: list[dict] = []
    client = TestClient(create_app(settings, extractor=lambda *a, **k: [ExtractedEvent(**e) for e in queued]))
    return client, queued


def test_since_last_strip(tmp_path):
    client, queued = make(tmp_path)
    empty = client.get("/since-last").json()
    assert empty["feed"] is None and empty["sleep"] is None and empty["meds"] == []

    now = datetime.now(TZ)
    queued[:] = [
        {"type": "feed", "at": (now - timedelta(hours=2, minutes=5)).isoformat(), "confidence": 0.9,
         "method": "bottle", "oz": 4},
        {"type": "sleep_start", "at": (now - timedelta(minutes=40)).isoformat(), "confidence": 0.9},
        {"type": "med", "at": (now - timedelta(hours=3)).isoformat(), "confidence": 0.9,
         "med_name": "Tylenol", "dose_text": "2.5 ml"},
    ]
    batch = client.post("/log", json={"text": "bottle four ounces, then she fell asleep"}).json()["batch_id"]
    status = client.get("/since-last").json()
    assert status["feed"]["minutes_ago"] in (124, 125)
    assert status["feed"]["summary"].startswith("Bottle, 4 oz")
    assert status["sleep"]["state"] == "asleep" and status["sleep"]["minutes"] in (39, 40)
    assert status["sleep"]["since_clock"].endswith(("AM", "PM"))
    assert status["meds"][0]["summary"].startswith("Tylenol 2.5 ml")

    # Undo takes the strip back too.
    client.post("/undo", json={"batch_id": batch})
    assert client.get("/since-last").json()["feed"] is None


def test_since_last_needs_the_token(tmp_path):
    client, _ = make(tmp_path, token="s3cret")
    assert client.get("/since-last").status_code == 401
    assert client.get("/since-last", headers={"Authorization": "Bearer s3cret"}).status_code == 200
