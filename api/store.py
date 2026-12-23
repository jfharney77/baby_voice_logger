"""Where the MCP server, the summary and the import command read events from.

LocalStore opens the SQLite file directly. RemoteStore calls a deployed copy of the
app over https with its login token. Both answer the same two questions, so the code
that uses them does not care which one it has.
"""

import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from . import db
from .schema import ExtractedEvent


class StoreError(Exception):
    """The events could not be read or written. The message is safe to show the user."""


class LocalStore:
    def __init__(self, db_path: Path, tz: ZoneInfo):
        self.db_path = db_path
        self.tz = tz
        self.where = str(db_path)
        db.init(db_path)

    def query(self, type: str | None = None, since: datetime | None = None, until: datetime | None = None,
              caregiver: str | None = None) -> list[dict]:
        """Events that happened in [since, until), oldest first; only one caregiver's when named."""
        return db.query_events(self.db_path, type=type, since=since, until=until, caregiver=caregiver)

    def add_note(self, text: str, when: datetime, source: str) -> dict:
        note = ExtractedEvent(type="note", at=when, confidence=1.0, note=text)
        return db.insert_batch(self.db_path, uuid.uuid4().hex, [note], f"({source}) {text}", self.tz)[0]


class RemoteStore:
    def __init__(self, url: str, token: str, client: httpx.Client | None = None):
        self.where = url.rstrip("/")
        self._client = client or httpx.Client(timeout=30.0)
        self._headers = {"Authorization": f"Bearer {token}"}

    def _call(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = self._client.request(method, self.where + path, headers=self._headers, **kwargs)
        except httpx.HTTPError as err:
            raise StoreError(f"Couldn't reach the app at {self.where} ({type(err).__name__}).") from err
        if response.status_code == 401:
            raise StoreError("The app rejected the token. Check VOICE_LOGGER_TOKEN matches APP_TOKEN on the server.")
        if response.status_code >= 400:
            detail = ""
            try:
                detail = response.json().get("detail", "")
            except ValueError:
                pass
            raise StoreError(f"The app returned an error ({response.status_code}). {detail}".strip())
        return response.json()

    def query(self, type: str | None = None, since: datetime | None = None, until: datetime | None = None,
              caregiver: str | None = None) -> list[dict]:
        params = {"type": type, "since": since and since.isoformat(), "until": until and until.isoformat(),
                  "caregiver": caregiver}
        return self._call("GET", "/api/events", params={k: v for k, v in params.items() if v})["events"]

    def add_note(self, text: str, when: datetime, source: str) -> dict:
        return self._call("POST", "/api/notes", json={"text": text, "at": when.isoformat(), "source": source})

    def import_events(self, events: list[dict]) -> dict:
        return self._call("POST", "/api/import", json={"events": events})


def open_store(settings) -> LocalStore | RemoteStore:
    """The deployed app when VOICE_LOGGER_URL is set, otherwise the local database file."""
    if settings.remote_url:
        if not settings.remote_token:
            raise StoreError("VOICE_LOGGER_URL is set but VOICE_LOGGER_TOKEN is not. Add the app's token to .env.")
        return RemoteStore(settings.remote_url, settings.remote_token)
    return LocalStore(settings.db_path, settings.tz)
