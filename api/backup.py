"""Nightly copies of the database: `uv run voice-logger-backup`, and a timer inside the app.

The copies sit in a `backups` folder next to the database, which puts them on the Railway
volume when hosted. That guards against a bad write, a mistaken delete or a damaged file,
but not against losing the volume itself, so `--from-server` pulls the newest copy down to
this computer for a second place to keep it.

Each copy is made with SQLite's own backup call, so it is consistent even while the app is
writing, and is checked with `PRAGMA integrity_check` before it replaces anything. A copy is
written under a temporary name and renamed into place, so a half-written file never looks
like a backup.
"""

import argparse
import os
import re
import sqlite3
import threading
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .config import ROOT, Settings, load_settings

# events-2026-12-14_0400.db: the household date and time the copy was taken.
NAME = re.compile(r"^events-(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})\.db$")
CHECK_EVERY = 10 * 60  # seconds between looks at whether tonight's copy is due
DOWNLOADS = ROOT / "data" / "backups-from-server"


class BackupError(Exception):
    """A copy could not be made or fetched. The message is safe to show the user."""


def folder(settings: Settings) -> Path:
    return settings.backup_dir or settings.db_path.parent / "backups"


def _taken(name: str, tz: ZoneInfo) -> datetime | None:
    match = NAME.match(name)
    if not match:
        return None
    day, hour, minute = match.groups()
    return datetime.combine(date.fromisoformat(day), time(int(hour), int(minute)), tz)


def list_backups(where: Path, tz: ZoneInfo) -> list[dict]:
    """The copies in `where`, newest first."""
    found = []
    if where.is_dir():
        for path in where.iterdir():
            taken = _taken(path.name, tz)
            if taken is not None and path.is_file():
                found.append({"name": path.name, "taken_at": taken.isoformat(), "bytes": path.stat().st_size})
    return sorted(found, key=lambda b: b["taken_at"], reverse=True)


def prune(where: Path, keep: int, tz: ZoneInfo) -> list[str]:
    """Delete all but the newest `keep` copies. Returns the names removed."""
    old = list_backups(where, tz)[max(keep, 1):]
    for b in old:
        (where / b["name"]).unlink(missing_ok=True)
    return [b["name"] for b in old]


def make_backup(db_path: Path, where: Path, now: datetime, keep: int = 14) -> dict:
    """Copy the database into `where`, named for `now` (household time), then prune."""
    if not db_path.exists():
        raise BackupError(f"There is no database at {db_path} to copy.")
    where.mkdir(parents=True, exist_ok=True)
    final = where / f"events-{now:%Y-%m-%d_%H%M}.db"
    partial = where / (final.name + ".partial")
    partial.unlink(missing_ok=True)
    source = sqlite3.connect(db_path)
    copy = sqlite3.connect(partial)
    try:
        source.backup(copy)
        result = copy.execute("PRAGMA integrity_check").fetchone()[0]
        events = copy.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    except sqlite3.Error as err:
        copy.close()
        source.close()
        partial.unlink(missing_ok=True)
        raise BackupError(f"The copy failed ({err}).") from err
    copy.close()
    source.close()
    if result != "ok":
        partial.unlink(missing_ok=True)
        raise BackupError(f"The copy failed its integrity check ({result}).")
    os.replace(partial, final)
    prune(where, keep, now.tzinfo)
    return {"name": final.name, "taken_at": now.replace(second=0, microsecond=0).isoformat(),
            "bytes": final.stat().st_size, "events": events}


def due(where: Path, now: datetime, at: time) -> bool:
    """True once today's backup time has passed and no copy has been taken since then.

    Checking "since then" rather than "at that minute" means a copy still gets made after a
    restart, a redeploy or the service sleeping through the scheduled time.
    """
    scheduled = datetime.combine(now.date(), at, now.tzinfo)
    if now < scheduled:
        return False
    newest = list_backups(where, now.tzinfo)
    return not newest or datetime.fromisoformat(newest[0]["taken_at"]) < scheduled


class NightlyBackup:
    """Runs inside the app: every few minutes, makes tonight's copy if it is due."""

    def __init__(self, settings: Settings, check_every: float = CHECK_EVERY):
        self.settings = settings
        self.where = folder(settings)
        self.check_every = check_every
        self.last_error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self, now: datetime | None = None) -> dict | None:
        now = now or datetime.now(self.settings.tz)
        if not due(self.where, now, self.settings.backup_at):
            return None
        try:
            made = make_backup(self.settings.db_path, self.where, now, self.settings.backup_keep)
        except (BackupError, OSError) as err:
            self.last_error = f"{now.isoformat(timespec='minutes')}: {err}"
            print(f"WARNING: nightly backup failed: {err}", flush=True)
            return None
        self.last_error = None
        print(f"Nightly backup saved: {self.where / made['name']} ({made['events']} events)", flush=True)
        return made

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(self.check_every)

    def start(self) -> None:
        if self.settings.backup_keep <= 0 or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="nightly-backup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def download_latest(url: str, token: str, into: Path = DOWNLOADS, client: httpx.Client | None = None) -> Path:
    """Fetch the newest copy from the deployed app into `into`. Returns the file's path."""
    client = client or httpx.Client(timeout=120.0)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        listing = client.get(f"{url}/backups", headers=headers)
        if listing.status_code == 401:
            raise BackupError("The app rejected the token. Check VOICE_LOGGER_TOKEN matches APP_TOKEN on the server.")
        listing.raise_for_status()
        backups = listing.json()["backups"]
        if not backups:
            raise BackupError(f"The app at {url} has no backups yet.")
        name = backups[0]["name"]
        if not NAME.match(name):
            raise BackupError(f"The app listed an unexpected file name ({name!r}).")
        into.mkdir(parents=True, exist_ok=True)
        target = into / name
        partial = into / (name + ".partial")
        with client.stream("GET", f"{url}/backups/{name}", headers=headers) as response:
            response.raise_for_status()
            with partial.open("wb") as out:
                for chunk in response.iter_bytes():
                    out.write(chunk)
    except httpx.HTTPError as err:
        raise BackupError(f"Couldn't fetch a backup from {url} ({type(err).__name__}).") from err
    os.replace(partial, target)
    return target


def main() -> None:
    settings = load_settings()
    parser = argparse.ArgumentParser(description="Copy the event database, or fetch the newest copy from the deployed app.")
    parser.add_argument("--from-server", action="store_true",
                        help="download the deployed app's newest backup (needs VOICE_LOGGER_URL and VOICE_LOGGER_TOKEN)")
    args = parser.parse_args()
    try:
        if args.from_server:
            if not settings.remote_url or not settings.remote_token:
                raise SystemExit("Set VOICE_LOGGER_URL and VOICE_LOGGER_TOKEN in .env first.")
            path = download_latest(settings.remote_url, settings.remote_token)
            print(f"Saved the newest backup from {settings.remote_url} to {path}")
            return
        made = make_backup(settings.db_path, folder(settings), datetime.now(settings.tz), max(settings.backup_keep, 1))
    except BackupError as err:
        raise SystemExit(str(err)) from None
    print(f"Saved {folder(settings) / made['name']} ({made['events']} events)")
