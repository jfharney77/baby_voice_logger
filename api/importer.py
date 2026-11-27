"""Copy this computer's log to the deployed app: `uv run voice-logger-import`.

Safe to run more than once: events the deployed app already has are skipped.
"""

import argparse
from pathlib import Path

from . import db
from .config import load_settings
from .store import RemoteStore, StoreError

CHUNK = 500


def main() -> None:
    settings = load_settings()
    parser = argparse.ArgumentParser(description="Upload the local event log to the deployed app.")
    parser.add_argument("--url", default=settings.remote_url, help="the app's address (default: VOICE_LOGGER_URL)")
    parser.add_argument("--token", default=settings.remote_token, help="the app's token (default: VOICE_LOGGER_TOKEN)")
    parser.add_argument("--db", default=str(settings.db_path), help="local database file to read")
    args = parser.parse_args()

    if not args.url or not args.token:
        raise SystemExit("Set VOICE_LOGGER_URL and VOICE_LOGGER_TOKEN in .env (or pass --url and --token).")
    if not Path(args.db).exists():
        raise SystemExit(f"No database found at {args.db}.")

    events = [
        {key: e[key] for key in ("type", "at", "details", "raw_utterance", "confidence")}
        for e in db.query_events(Path(args.db))
    ]
    if not events:
        print("The local log is empty; nothing to import.")
        return

    remote = RemoteStore(args.url, args.token)
    imported = skipped = 0
    try:
        for start in range(0, len(events), CHUNK):
            result = remote.import_events(events[start:start + CHUNK])
            imported += result["imported"]
            skipped += result["skipped"]
    except StoreError as err:
        raise SystemExit(f"Import stopped after {imported} events: {err}") from None
    print(f"Imported {imported} events to {remote.where} ({skipped} were already there).")
