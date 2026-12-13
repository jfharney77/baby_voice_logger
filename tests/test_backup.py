"""Nightly database copies: making, pruning, when one is due, the endpoints, and fetching one."""

import sqlite3
import time as clock
from datetime import datetime, time
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from api import backup
from api.config import Settings
from api.main import create_app
from api.schema import ExtractedEvent

TZ = ZoneInfo("America/New_York")


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=TZ)


def fake_extractor(text, now, recent, **settings):
    return [ExtractedEvent(type="feed", at=now, confidence=0.9, method="bottle", oz=4)]


def settings_for(tmp_path, token="", **extra):
    return Settings(host="127.0.0.1", port=8000, db_path=tmp_path / "events.db", app_token=token,
                    tz=TZ, provider="anthropic", model="test", effort="low", **extra)


def logged(tmp_path, token="", **extra):
    """An app with one logged bottle, and its settings."""
    settings = settings_for(tmp_path, token, **extra)
    client = TestClient(create_app(settings, extractor=fake_extractor))
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    assert client.post("/log", json={"text": "bottle four ounces"}, headers=headers).status_code == 200
    return client, settings, headers


def count_events(path) -> int:
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]


def test_copy_holds_the_events_and_is_named_for_the_time(tmp_path):
    _, settings, _ = logged(tmp_path)
    where = tmp_path / "backups"
    made = backup.make_backup(settings.db_path, where, at("2026-12-14T04:00:31"))

    assert made["name"] == "events-2026-12-14_0400.db"
    assert made["events"] == 1
    assert count_events(where / made["name"]) == 1
    assert not list(where.glob("*.partial"))


def test_default_folder_sits_next_to_the_database(tmp_path):
    assert backup.folder(settings_for(tmp_path)) == tmp_path / "backups"
    assert backup.folder(settings_for(tmp_path, backup_dir=tmp_path / "x")) == tmp_path / "x"


def test_only_the_newest_copies_are_kept(tmp_path):
    _, settings, _ = logged(tmp_path)
    where = tmp_path / "backups"
    (where).mkdir()
    (where / "notes.txt").write_text("not a backup")  # other files are left alone
    for day in range(1, 6):
        backup.make_backup(settings.db_path, where, at(f"2026-12-0{day}T04:00"), keep=3)

    names = [b["name"] for b in backup.list_backups(where, TZ)]
    assert names == ["events-2026-12-05_0400.db", "events-2026-12-04_0400.db", "events-2026-12-03_0400.db"]
    assert (where / "notes.txt").exists()


def test_a_copy_is_due_once_the_time_passes_until_one_is_made(tmp_path):
    _, settings, _ = logged(tmp_path)
    where = tmp_path / "backups"
    four = time(4, 0)

    assert not backup.due(where, at("2026-12-14T03:59"), four)
    assert backup.due(where, at("2026-12-14T04:00"), four)
    # The service slept through 4:00; it still makes the copy when it wakes.
    assert backup.due(where, at("2026-12-14T11:20"), four)

    backup.make_backup(settings.db_path, where, at("2026-12-14T11:20"))
    assert not backup.due(where, at("2026-12-14T23:50"), four)
    assert backup.due(where, at("2026-12-15T04:01"), four)


def test_a_copy_made_before_the_time_does_not_count_for_tonight(tmp_path):
    _, settings, _ = logged(tmp_path)
    where = tmp_path / "backups"
    backup.make_backup(settings.db_path, where, at("2026-12-14T01:30"))  # someone pressed it at 1:30
    assert backup.due(where, at("2026-12-14T04:10"), time(4, 0))


def test_nightly_runs_once_and_reports_failures(tmp_path):
    _, settings, _ = logged(tmp_path)
    nightly = backup.NightlyBackup(settings)

    assert nightly.run_once(at("2026-12-14T03:00")) is None
    assert nightly.run_once(at("2026-12-14T04:05"))["name"] == "events-2026-12-14_0405.db"
    assert nightly.run_once(at("2026-12-14T04:15")) is None

    broken = backup.NightlyBackup(settings_for(tmp_path / "missing"))
    assert broken.run_once(at("2026-12-14T04:05")) is None
    assert "no database" in broken.last_error


def test_keep_zero_turns_the_timer_off(tmp_path):
    nightly = backup.NightlyBackup(settings_for(tmp_path, backup_keep=0))
    nightly.start()
    assert nightly._thread is None


def test_app_makes_the_copy_on_its_own_when_running(tmp_path):
    settings = settings_for(tmp_path, backup_at=time(0, 0))  # always past the time
    with TestClient(create_app(settings, extractor=fake_extractor)) as client:
        for _ in range(100):
            if client.get("/health").json()["last_backup"]:
                break
            clock.sleep(0.05)
        assert client.get("/health").json()["last_backup"]


def test_endpoints_need_the_token(tmp_path):
    client, _, _ = logged(tmp_path, token="secret")
    assert client.get("/backups").status_code == 401
    assert client.post("/backups").status_code == 401
    assert client.get("/backups/events-2026-12-14_0400.db").status_code == 401


def test_backup_now_list_and_download(tmp_path):
    client, _, headers = logged(tmp_path, token="secret")
    assert client.get("/health").json()["last_backup"] is None

    made = client.post("/backups", headers=headers).json()
    listing = client.get("/backups", headers=headers).json()
    assert listing["keep"] == 14 and listing["at"] == "04:00"
    assert [b["name"] for b in listing["backups"]] == [made["name"]]
    assert client.get("/health").json()["last_backup"] == made["taken_at"]

    response = client.get(f"/backups/{made['name']}", headers=headers)
    assert response.status_code == 200
    copy = tmp_path / "downloaded.db"
    copy.write_bytes(response.content)
    assert count_events(copy) == 1


@pytest.mark.parametrize("name", ["events.db", "..%2Fevents.db", "events-2026-12-14_0400.db.partial", "nope"])
def test_download_only_serves_backup_names(tmp_path, name):
    client, _, headers = logged(tmp_path, token="secret")
    client.post("/backups", headers=headers)
    assert client.get(f"/backups/{name}", headers=headers).status_code == 404


def test_download_latest_from_the_server(tmp_path):
    web, _, headers = logged(tmp_path / "server", token="secret")
    first = web.post("/backups", headers=headers).json()

    def forward(request: httpx.Request) -> httpx.Response:
        reply = web.request(request.method, request.url.path, headers=dict(request.headers))
        return httpx.Response(reply.status_code, content=reply.content)

    client = httpx.Client(transport=httpx.MockTransport(forward))
    path = backup.download_latest("http://app.test", "secret", tmp_path / "laptop", client=client)
    assert path.name == first["name"]
    assert count_events(path) == 1

    with pytest.raises(backup.BackupError, match="rejected the token"):
        backup.download_latest("http://app.test", "wrong", tmp_path / "laptop", client=client)
