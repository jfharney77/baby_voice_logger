"""Turn logged sentences into extraction test cases: `uv run voice-logger-cases`.

Every saved event keeps the sentence it came from (`raw_utterance`) next to what the model
made of it, and corrections, undo and delete keep the old rows. This reads a database file
(the laptop's, a nightly backup, or with `--from-server` the deployed app's newest backup)
and writes the sentences in the same shape as `tests/utterances.yaml`, so
`tests/test_extract.py` can score a model or prompt against them:

    UTTERANCES=data/real_utterances.yaml uv run pytest tests/test_extract.py -s

The output holds the household's real sentences, so it is written under `data/` (git-ignored)
or outside the repo, never into `tests/`. It has three lists:

- `cases`: sentences whose events still stand as logged. The expected answer is what the
  model said at the time, so these catch a new model or prompt doing worse, not mistakes the
  old one made.
- `review`: sentences with a proposed answer that needs a human look: events later replaced
  by a spoken correction (the model or the speaker may have been wrong; the row does not say
  which), events the model was unsure of, and corrections whose rebuilt context is missing
  the entry they corrected. Move one into `cases` once its answer is right.
- `needs_expectation`: sentences with no trustworthy answer: everything undone or deleted
  afterwards, and, when the `extractions` table exists, calls that saved nothing.

The "current time" and the 5 recent events the model saw are rebuilt from `created_at` and
row order, so they are close to what it saw, not exact.
"""

import argparse
import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .backup import BackupError, download_latest
from .config import ROOT, load_settings

RECENT = 5             # how many recent events /log shows the model
UNSURE_BELOW = 0.7     # the page's "Not sure I got that" line
FREE_TEXT = ("note", "dose_text")  # worded freely by the model, so not checked
API_NOTE = re.compile(r"^\([^)]*\) ")  # notes added through /api/notes, not spoken
OUT = ROOT / "data" / "real_utterances.yaml"


def _open(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise SystemExit(f"No database found at {db_path}.")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _local(utc_iso: str, tz: ZoneInfo) -> str:
    return datetime.fromisoformat(utc_iso).astimezone(tz).isoformat(timespec="seconds")


def _shown(row: dict) -> dict:
    return {"id": row["id"], "type": row["type"], "at": row["at"], "details": row["details"]}


def _expected(row: dict, replaces_id: int | None) -> dict:
    details = {k: v for k, v in row["details"].items() if k not in FREE_TEXT}
    event = {"type": row["type"], "at": row["at"], "replaces_id": replaces_id}
    if details:
        event["details"] = details
    return event


class _Log:
    def __init__(self, rows: list[dict]):
        self.rows = rows  # oldest first, deleted ones included
        self.by_id = {r["id"]: r for r in rows}
        self.replaced_by = {r["replaces_id"]: r for r in rows if r["replaces_id"] is not None}

    def recent(self, before_id: int | None, moment: str) -> list[dict]:
        """The events /log would have shown at `moment` (UTC), newest first.

        A row hidden at that very moment was hidden by the call being rebuilt (a correction
        hides what it replaces in the same instant), so it still counts as shown.
        """
        shown = [
            r for r in reversed(self.rows)
            if (before_id is None or r["id"] < before_id) and r["created_at"] <= moment
            and (r["deleted_at"] is None or r["deleted_at"] >= moment)
        ]
        return [_shown(r) for r in shown[:RECENT]]

    def final(self, row: dict) -> dict | None:
        """What a row became: itself, the correction that replaced it, or None if removed."""
        seen = set()
        while row["deleted_at"] is not None:
            nxt = self.replaced_by.get(row["id"])
            if nxt is None or nxt["batch_id"] == row["batch_id"] or nxt["id"] in seen:
                return None
            seen.add(nxt["id"])
            row = nxt
        return row


def _skipped(batch: list[dict]) -> bool:
    first = batch[0]
    if first["batch_id"].startswith("import-"):
        return True  # copied from the laptop: logged at another time, so no context to rebuild
    if first["batch_id"].startswith("tap-"):
        return True  # a one-tap button: nobody said anything and no model ran
    return all(r["type"] == "note" and r["confidence"] == 1.0 for r in batch) and bool(
        API_NOTE.match(first["raw_utterance"])
    )


def build(db_path: Path, tz: ZoneInfo) -> dict:
    """Read a database file and sort its logged sentences into the three lists."""
    conn = _open(db_path)
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY id")]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        calls = []
        if "extractions" in tables:
            calls = [dict(r) for r in conn.execute(
                "SELECT id, created_at, utterance, outcome, error, latency_ms, batch_id FROM extractions ORDER BY id"
            )]
    finally:
        conn.close()
    for r in rows:
        r["details"] = json.loads(r["details"])
    log = _Log(rows)
    latency = {c["batch_id"]: c["latency_ms"] for c in calls if c["batch_id"] and c["latency_ms"] is not None}

    batches: dict[str, list[dict]] = {}
    for r in rows:
        batches.setdefault(r["batch_id"], []).append(r)

    out = {"cases": [], "review": [], "needs_expectation": [], "skipped": 0}
    for batch_id, batch in batches.items():
        if _skipped(batch):
            out["skipped"] += 1
            continue
        first = batch[0]
        moment = first["created_at"]
        asked = datetime.fromisoformat(moment) - timedelta(milliseconds=latency.get(batch_id, 0))
        case = {"id": f"real-{first['id']}", "say": first["raw_utterance"],
                "now": asked.astimezone(tz).isoformat(timespec="seconds")}
        recent = log.recent(first["id"], moment)
        if recent:
            case["recent"] = recent

        finals = [log.final(r) for r in batch]
        if any(f is None for f in finals):
            out["needs_expectation"].append({**case, "reason": "undone or deleted afterwards"})
            continue
        case["expect"] = [_expected(f, r["replaces_id"]) for r, f in zip(batch, finals)]
        reasons = []
        if any(f is not r for r, f in zip(batch, finals)):
            reasons.append("corrected afterwards: check whether the model or the speaker was wrong")
        if any(r["confidence"] < UNSURE_BELOW for r in batch):
            reasons.append("the model was unsure")
        shown = {e["id"] for e in recent}
        if any(r["replaces_id"] is not None and r["replaces_id"] not in shown for r in batch):
            reasons.append("the rebuilt recent events miss the entry this corrected")
        if reasons:
            out["review"].append({**case, "reason": "; ".join(reasons)})
        else:
            out["cases"].append(case)

    for c in calls:
        if c["outcome"] in ("saved", "provider_error"):
            continue  # saved ones are above; provider errors are outages, not the model's answer
        asked = datetime.fromisoformat(c["created_at"]) - timedelta(milliseconds=c["latency_ms"] or 0)
        case = {"id": f"unsaved-{c['id']}", "say": c["utterance"],
                "now": asked.astimezone(tz).isoformat(timespec="seconds")}
        recent = log.recent(None, asked.isoformat(timespec="seconds"))
        if recent:
            case["recent"] = recent
        out["needs_expectation"].append({**case, "reason": f"{c['outcome']}: {c['error'] or ''}".strip(": ")})
    return out


def check_destination(path: Path) -> Path:
    """Real sentences may go under data/ or outside the repo, nowhere else in it."""
    path = path.resolve()
    if path.is_relative_to(ROOT) and not path.is_relative_to(ROOT / "data"):
        raise SystemExit(
            f"{path} is inside the repo, which is public. Write real sentences under "
            f"{ROOT / 'data'} (git-ignored) or outside the repo."
        )
    return path


def write(result: dict, path: Path) -> None:
    import yaml  # a dev dependency; `uv run` installs it

    path = check_destination(path)
    nows = [c["now"] for key in ("cases", "review", "needs_expectation") for c in result[key]]
    body = {
        "default_now": max(nows) if nows else None,
        "cases": result["cases"],
        "review": result["review"],
        "needs_expectation": result["needs_expectation"],
    }
    header = (
        "# Real sentences from the household log, made by `uv run voice-logger-cases`.\n"
        "# Private: keep this file out of the repo. Score a model against `cases` with\n"
        f"#   UTTERANCES={path} uv run pytest tests/test_extract.py -s\n"
        "# Move a `review` entry into `cases` once its `expect` is right.\n\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + yaml.safe_dump(body, sort_keys=False, allow_unicode=True, width=1000))


def main() -> None:
    settings = load_settings()
    parser = argparse.ArgumentParser(description="Turn logged sentences into extraction test cases.")
    parser.add_argument("--db", default=str(settings.db_path), help="database file to read (default: the local one)")
    parser.add_argument("--from-server", action="store_true",
                        help="read the deployed app's newest nightly backup instead (needs VOICE_LOGGER_URL and VOICE_LOGGER_TOKEN)")
    parser.add_argument("--out", default=str(OUT), help=f"where to write the cases (default: {OUT.relative_to(ROOT)})")
    args = parser.parse_args()

    out = check_destination(Path(args.out))
    db_path = Path(args.db)
    if args.from_server:
        if not settings.remote_url or not settings.remote_token:
            raise SystemExit("Set VOICE_LOGGER_URL and VOICE_LOGGER_TOKEN in .env first.")
        try:
            db_path = download_latest(settings.remote_url, settings.remote_token)
        except BackupError as err:
            raise SystemExit(str(err)) from None
    result = build(db_path, settings.tz)
    write(result, out)
    print(
        f"Read {db_path}. Wrote {out}: {len(result['cases'])} cases, {len(result['review'])} to review, "
        f"{len(result['needs_expectation'])} without an answer, {result['skipped']} imported or API entries skipped."
    )
    if result["cases"]:
        print(f"Score them with: UTTERANCES={out} uv run pytest tests/test_extract.py -s")
