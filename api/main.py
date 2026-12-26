"""FastAPI app: the webpage, the logging endpoints, login, and the API the MCP server calls."""

import csv
import hmac
import html
import io
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import db, stats
from .config import ROOT, Settings, has_api_key, load_settings
from . import backup  # kept on its own line, apart from the import above
from .schema import EventType, ExtractedEvent
from .store import LocalStore
from .summary import RangeError, markdown_to_pdf, summary_markdown, summary_range, week_ending
from .extract import KEY_NAMES, PROMPT_VERSION, PROVIDER_NAMES, ExtractionError, ProviderError, extract_events
from .times import FutureTimeError, pull_back
from .transcribe import MAX_BYTES, household_words, transcribe, transcription_model, transcription_provider

# The web folder sits next to the code; fall back to the working directory for
# builds that install the package somewhere else.
WEB = next((p for p in (ROOT / "web", Path.cwd() / "web") if p.is_dir()), ROOT / "web")
PUBLIC_FILES = {
    "manifest.json": "application/manifest+json",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "apple-touch-icon.png": "image/png",
}
LOGIN_TRIES = 10            # wrong tokens allowed per address...
LOGIN_WINDOW = 15 * 60      # ...in this many seconds
COOKIE = "app_token"
UNSURE_BELOW = 0.7  # confidence under this gets a "not sure" warning on the page
CAREGIVER_MAX = 40  # longest name the page may send as who is logging

TYPE_LABELS = {
    "sleep_start": "Asleep",
    "sleep_end": "Awake",
    "pump": "Pumped",
    "note": "Note",
}


def _num(n: float) -> str:
    return f"{n:g}"


def describe(event: dict, now: datetime) -> str:
    """Short read-back line, e.g. 'Bottle, 4 oz, 2:10 AM'."""
    d = event["details"]
    kind = event["type"]
    parts: list[str] = []
    if kind == "feed":
        parts.append({"breast": "Breast", "bottle": "Bottle"}.get(d.get("method"), "Fed"))
    elif kind == "diaper":
        words = [w for w in ("wet", "dirty") if d.get(w)]
        parts.append(f"{' and '.join(words).capitalize()} diaper" if words else "Diaper")
    elif kind == "med":
        parts.append(" ".join(x for x in (d.get("name"), d.get("dose_text")) if x))
    else:
        parts.append(TYPE_LABELS[kind])
    if d.get("side"):
        parts.append({"L": "left", "R": "right", "both": "both sides"}[d["side"]])
    if d.get("oz") is not None:
        parts.append(f"{_num(d['oz'])} oz")
    if d.get("minutes") is not None:
        parts.append(f"{_num(d['minutes'])} min")
    if d.get("note"):
        parts.append(d["note"])
    parts.append(clock(event["at"], now))
    return ", ".join(parts)


def clock(at: str, now: datetime) -> str:
    """'2:10 AM' for a time today, 'Tue 2:10 AM' for another day."""
    moment = datetime.fromisoformat(at)
    text = moment.strftime("%I:%M %p").lstrip("0")
    return text if moment.date() == now.date() else f"{moment.strftime('%a')} {text}"


# How far back a new sleep log looks for the one before it, to flag a sleep never ended.
SLEEP_CHECK_BACK = timedelta(days=2)


class LogRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    # How the page got the text: browser speech recognition, a recording transcribed on
    # the server, or the typing box. Older pages don't send it.
    source: Literal["speech", "recording", "typed"] | None = None
    # Who is logging, as set on this phone ("Sam", "Grandma"). Optional; older pages don't send it.
    caregiver: str | None = Field(default=None, max_length=CAREGIVER_MAX)


def caregiver_name(value: str | None) -> str | None:
    """A name as typed on the page, with spaces tidied; None when blank."""
    name = " ".join((value or "").split())
    return name or None


Outcome = Literal["saved", "no_events", "invalid", "extraction_error", "provider_error", "future_time"]


# The page's one-tap buttons: what each saves, with no model call.
QUICK = {
    "wet": ("diaper", {"wet": True, "dirty": False}),
    "dirty": ("diaper", {"wet": False, "dirty": True}),
    "both": ("diaper", {"wet": True, "dirty": True}),
    "asleep": ("sleep_start", {}),
    "awake": ("sleep_end", {}),
}
QUICK_BATCH = "tap-"  # batch ids of button logs start with this, as imports start with "import-"


class QuickRequest(BaseModel):
    kind: Literal["wet", "dirty", "both", "asleep", "awake"]
    caregiver: str | None = Field(default=None, max_length=CAREGIVER_MAX)  # as in LogRequest


class UndoRequest(BaseModel):
    batch_id: str


class NoteRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    at: datetime | None = None
    source: str = Field(default="added through the API", max_length=60)


class ImportedEvent(BaseModel):
    type: EventType
    at: datetime
    details: dict = Field(default_factory=dict)
    raw_utterance: str = Field(default="", max_length=2000)
    confidence: float = Field(default=1.0, ge=0, le=1)


class ImportRequest(BaseModel):
    events: list[ImportedEvent] = Field(max_length=5000)


class SlidingLimit:
    """Allow at most `limit` hits per `window` seconds for each key."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def _recent(self, key: str) -> deque:
        hits = self._hits[key]
        cutoff = time.monotonic() - self.window
        while hits and hits[0] < cutoff:
            hits.popleft()
        return hits

    def full(self, key: str = "") -> bool:
        with self._lock:
            return len(self._recent(key)) >= self.limit

    def hit(self, key: str = "") -> None:
        with self._lock:
            self._recent(key).append(time.monotonic())


def create_app(settings: Settings | None = None, extractor=extract_events, transcriber=transcribe) -> FastAPI:
    settings = settings or load_settings()
    exposed = settings.on_railway or settings.host not in ("127.0.0.1", "localhost", "::1")
    if exposed and not settings.app_token:
        raise SystemExit(
            "APP_TOKEN is not set. It is required whenever the app is reachable from outside "
            "this computer. Set APP_TOKEN to a long random string and start again."
        )
    db.init(settings.db_path)
    store = LocalStore(settings.db_path, settings.tz)
    nightly = backup.NightlyBackup(settings)
    backups_dir = backup.folder(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nightly.start()  # does nothing when BACKUP_KEEP is 0
        yield
        nightly.stop()

    app = FastAPI(title="Voice Logger", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    login_failures = SlidingLimit(LOGIN_TRIES, LOGIN_WINDOW)
    model_calls = SlidingLimit(settings.max_logs_per_hour, 3600)
    transcriptions = SlidingLimit(settings.max_logs_per_hour, 3600)  # a recorded log is one of each

    def token_ok(given: str) -> bool:
        return hmac.compare_digest(given.encode(), settings.app_token.encode())

    def logged_in(request: Request) -> bool:
        if not settings.app_token:
            return True
        header = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        return token_ok(header or request.cookies.get(COOKIE, ""))

    def require_token(request: Request) -> None:
        if not logged_in(request):
            raise HTTPException(401, "Missing or wrong app token.")

    def aware(moment: datetime | None) -> datetime | None:
        """Times without an offset are taken to be in the household timezone."""
        if moment is None or moment.tzinfo is not None:
            return moment
        return moment.replace(tzinfo=settings.tz)

    def present(event: dict, now: datetime) -> dict:
        return {**event, "summary": describe(event, now), "unsure": event["confidence"] < UNSURE_BELOW}

    def login_page(error: str = "", status: int = 200) -> HTMLResponse:
        page = (WEB / "login.html").read_text()
        note = f'<p id="error" role="alert">{html.escape(error)}</p>' if error else ""
        return HTMLResponse(page.replace("<!--ERROR-->", note), status_code=status)

    # ---- open to everyone: health check, login, home-screen files -------------

    @app.get("/health")
    def health():
        db.recent_events(settings.db_path, 1)  # fails loudly if the database is unreachable
        newest = backup.list_backups(backups_dir, settings.tz)[:1]
        return {
            "status": "ok",
            "persistent": settings.persistent,
            "database": str(settings.db_path),
            "volume": settings.volume or None,
            "last_backup": newest[0]["taken_at"] if newest else None,
            "backup_error": nightly.last_error,
        }

    @app.get("/login")
    def login_form(request: Request):
        if logged_in(request):
            return RedirectResponse("/", status_code=303)
        return login_page()

    @app.post("/login")
    async def login(request: Request):
        # Railway's proxy passes the caller's address in X-Real-IP.
        address = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
        if login_failures.full(address):
            return login_page("Too many wrong tries. Wait 15 minutes and try again.", 429)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        token = (form.get("token") or [""])[0].strip()
        if not settings.app_token or not token_ok(token):
            login_failures.hit(address)
            return login_page("Wrong token. Check it and try again.", 401)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(
            COOKIE, token, max_age=365 * 86400, httponly=True, samesite="lax",
            secure=settings.on_railway or request.url.scheme == "https",
        )
        return response

    @app.post("/logout")
    def logout():
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE)
        return response

    def serve_public(name: str, media_type: str):
        return lambda: FileResponse(WEB / name, media_type=media_type)

    for name, media_type in PUBLIC_FILES.items():
        app.get(f"/{name}")(serve_public(name, media_type))

    # ---- the page ---------------------------------------------------------------

    # Phones hold on to old copies of the page; make them check for a new one every time.
    NO_CACHE = {"Cache-Control": "no-cache"}

    @app.get("/")
    def index(request: Request):
        if not logged_in(request):
            return RedirectResponse("/login", status_code=303)
        return FileResponse(WEB / "index.html", headers=NO_CACHE)

    @app.get("/app.js", dependencies=[Depends(require_token)])
    def app_js():
        return FileResponse(WEB / "app.js", media_type="text/javascript", headers=NO_CACHE)

    @app.post("/log", dependencies=[Depends(require_token)])
    def log(body: LogRequest):
        if model_calls.full():
            raise HTTPException(429, f"Hourly limit of {settings.max_logs_per_hour} logs reached. Try again later.")
        model_calls.hit()
        now = datetime.now(settings.tz)
        text = body.text.strip()
        recent = db.recent_events(settings.db_path, 5)
        trace: dict = {}
        started = time.monotonic()

        def extraction(outcome: Outcome, error: str | None = None) -> dict:
            """What produced this call's result, kept whether it worked or not."""
            stt = None
            if body.source == "recording":
                stt_provider = transcription_provider(settings.provider)
                stt = transcription_model(stt_provider) if stt_provider else None
            return {
                "utterance": text,
                "input_source": body.source,
                "transcribe_model": stt,
                "provider": settings.provider,
                "model": settings.model,
                "effort": settings.effort,
                "prompt_version": PROMPT_VERSION,
                "context": trace.get("context"),
                "arguments": trace.get("arguments"),
                "outcome": outcome,
                "error": error,
                "latency_ms": round((time.monotonic() - started) * 1000),
            }

        def fail(status: int, message: str, outcome: Outcome):
            db.record_extraction(settings.db_path, extraction(outcome, message))
            return HTTPException(status, message)

        try:
            events = extractor(
                text, now, recent,
                model=settings.model, provider=settings.provider, effort=settings.effort, trace=trace,
            )
        except ExtractionError as err:
            raise fail(422, str(err), "invalid" if trace.get("invalid") else "extraction_error")
        except ProviderError as err:
            raise fail(err.status, str(err), "provider_error")
        if not events:
            raise fail(422, "Didn't hear anything to log.", "no_events")
        try:
            events, moved = pull_back(events, now, text, settings.tz)
        except FutureTimeError as err:
            raise fail(422, str(err), "future_time")

        batch_id = uuid.uuid4().hex
        rows = db.insert_batch(settings.db_path, batch_id, events, text, settings.tz, extraction("saved"),
                               caregiver=caregiver_name(body.caregiver))
        saved = [present(e, now) for e in rows]
        for m in moved:
            saved[m["index"]]["moved_from"] = m["heard"]
        corrected = any(e["replaces_id"] is not None for e in saved)
        summary = "; ".join(e["summary"] for e in saved)
        return {
            "batch_id": batch_id,
            "events": saved,
            "summary": f"Corrected: {summary}" if corrected else summary,
            "unsure": any(e["unsure"] for e in saved),
            # A time that hadn't come yet was moved back; the page asks the caregiver to check it.
            "moved": bool(moved),
            "warnings": sleep_warnings(rows, now),
        }

    def sleep_warnings(rows: list[dict], now: datetime) -> list[str]:
        """Flags for sleep logs that don't pair up: a new asleep while the last one was never
        ended, or an awake with no asleep before it. Nothing is changed; it's only said."""
        warnings: list[str] = []
        for row in rows:
            if row["type"] not in ("sleep_start", "sleep_end"):
                continue
            at = datetime.fromisoformat(row["at"])
            nearby = store.query(since=at - SLEEP_CHECK_BACK, until=at + timedelta(minutes=1))
            before = stats.previous_sleep_log(nearby, row["id"])
            if row["type"] == "sleep_start" and before and before["type"] == "sleep_start":
                warnings.append(f"The sleep from {clock(before['at'], now)} has no wake-up logged.")
            elif row["type"] == "sleep_end" and (before is None or before["type"] == "sleep_end"):
                warnings.append("No asleep was logged before this wake-up.")
        return warnings

    @app.post("/quick", dependencies=[Depends(require_token)])
    def quick(body: QuickRequest):
        """Log a diaper or sleep change from a button, at this moment. No model call, no hourly limit."""
        now = datetime.now(settings.tz)
        kind, fields = QUICK[body.kind]
        event = ExtractedEvent(type=kind, at=now.replace(microsecond=0), confidence=1.0, **fields)
        batch_id = QUICK_BATCH + uuid.uuid4().hex
        # The stored "sentence" says where the entry came from; nobody spoke it.
        rows = db.insert_batch(settings.db_path, batch_id, [event], f"(button) {body.kind}", settings.tz,
                               caregiver=caregiver_name(body.caregiver))
        saved = present(rows[0], now)
        return {"batch_id": batch_id, "events": [saved], "summary": saved["summary"], "unsure": False,
                "warnings": sleep_warnings(rows, now)}

    @app.post("/transcribe", dependencies=[Depends(require_token)])
    async def transcribe_audio(request: Request):
        """Turn an uploaded recording into text. The page then sends that text to /log."""
        provider = transcription_provider(settings.provider)
        if provider is None:
            raise HTTPException(501, "Recording needs an OpenRouter or OpenAI key on the server. Type below instead.")
        if int(request.headers.get("content-length") or 0) > MAX_BYTES:
            raise HTTPException(413, "That recording is too long. Keep it under a minute.")
        audio = await request.body()
        if len(audio) > MAX_BYTES:
            raise HTTPException(413, "That recording is too long. Keep it under a minute.")
        if len(audio) < 1000:
            raise HTTPException(422, "Didn't hear anything. Tap and try again.")
        if transcriptions.full():
            raise HTTPException(429, f"Hourly limit of {settings.max_logs_per_hour} logs reached. Try again later.")
        transcriptions.hit()
        # The household's names first (TRANSCRIBE_WORDS), then medicines already logged.
        words = household_words(settings.transcribe_words, db.medicine_names(settings.db_path))
        try:
            text = await run_in_threadpool(
                transcriber, audio, request.headers.get("content-type", ""), provider=provider, words=words
            )
        except ProviderError as err:
            raise HTTPException(err.status, str(err))
        if not text:
            raise HTTPException(422, "Didn't hear anything. Tap and try again.")
        return {"text": text}

    @app.post("/undo", dependencies=[Depends(require_token)])
    def undo(body: UndoRequest):
        removed = db.undo_batch(settings.db_path, body.batch_id)
        if removed == 0:
            raise HTTPException(404, "Nothing to undo.")
        return {"removed": removed}

    @app.delete("/events/{event_id}", dependencies=[Depends(require_token)])
    def delete_event(event_id: int):
        if not db.set_deleted(settings.db_path, event_id, True):
            raise HTTPException(404, "That entry is already gone.")
        return {"deleted": event_id}

    @app.post("/events/{event_id}/restore", dependencies=[Depends(require_token)])
    def restore_event(event_id: int):
        if not db.set_deleted(settings.db_path, event_id, False):
            raise HTTPException(404, "Nothing to bring back.")
        return {"restored": event_id}

    @app.get("/events", dependencies=[Depends(require_token)])
    def events(limit: int = 20):
        now = datetime.now(settings.tz)
        rows = db.list_events(settings.db_path, max(1, min(limit, 500)))
        return {"events": [present(e, now) for e in rows]}

    @app.get("/caregivers", dependencies=[Depends(require_token)])
    def caregivers():
        """Names that have logged anything, most recent first, for the page's name picker."""
        return {"caregivers": db.caregivers(settings.db_path)}

    @app.get("/since-last", dependencies=[Depends(require_token)])
    def since_last():
        """The page's status strip: how long since the last feed, diaper and so on."""
        now = datetime.now(settings.tz)
        status = stats.since_last(stats.load_since_last(store, now), now)
        for entry in (status["feed"], status["breast_side"], status["diaper"], status["pump"],
                      status["sleep"] and status["sleep"]["event"], *status["meds"]):
            if entry:
                entry["summary"] = describe(entry, now)
        if status["sleep"]:
            status["sleep"]["since_clock"] = clock(status["sleep"]["since"], now)
        return status

    # ---- for the MCP server and the import command -------------------------------

    @app.get("/api/events", dependencies=[Depends(require_token)])
    def api_events(type: EventType | None = None, since: datetime | None = None, until: datetime | None = None,
                   caregiver: str | None = None):
        """Raw events that happened in [since, until), oldest first; one caregiver's when named."""
        return {"events": store.query(type=type, since=aware(since), until=aware(until),
                                      caregiver=caregiver_name(caregiver))}

    @app.get("/api/extractions", dependencies=[Depends(require_token)])
    def api_extractions(outcome: Outcome | None = None, since: datetime | None = None, limit: int = 100):
        """Model calls, newest first, including the ones that saved nothing."""
        rows = db.list_extractions(settings.db_path, outcome=outcome, since=aware(since), limit=max(1, min(limit, 1000)))
        return {"extractions": rows}

    @app.post("/api/notes", dependencies=[Depends(require_token)])
    def api_add_note(body: NoteRequest):
        text = body.text.strip()
        if not text:
            raise HTTPException(422, "The note is empty.")
        return store.add_note(text, aware(body.at) or datetime.now(settings.tz), body.source)

    @app.post("/api/import", dependencies=[Depends(require_token)])
    def api_import(body: ImportRequest):
        rows = [{**e.model_dump(), "at": aware(e.at)} for e in body.events]
        imported, skipped = db.import_events(settings.db_path, rows, settings.tz)
        return {"imported": imported, "skipped": skipped}

    # ---- summary and backup ---------------------------------------------------------

    def summary_days(start: date | None, end: date | None) -> tuple[date, date]:
        try:
            return summary_range(start, end, datetime.now(settings.tz).date())
        except RangeError as err:
            raise HTTPException(422, str(err))

    # With no dates, the 7 days ending today. ?start=&end= (YYYY-MM-DD) pick any range.
    @app.get("/summary.md", dependencies=[Depends(require_token)])
    def summary_md(start: date | None = None, end: date | None = None):
        text = summary_markdown(store, *summary_days(start, end), settings.tz)
        return Response(text, media_type="text/markdown; charset=utf-8")

    @app.get("/summary.pdf", dependencies=[Depends(require_token)])
    def summary_pdf(start: date | None = None, end: date | None = None):
        first, last = summary_days(start, end)
        pdf = markdown_to_pdf(summary_markdown(store, first, last, settings.tz))
        name = f"baby-summary-{last}" if (first, last) == week_ending(last) else f"baby-summary-{first}-to-{last}"
        return Response(
            pdf,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{name}.pdf"'},
        )

    @app.get("/export", dependencies=[Depends(require_token)])
    @app.get("/export.csv", dependencies=[Depends(require_token)])
    def export_csv():
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(
            ["id", "type", "at", "method", "side", "oz", "minutes", "wet", "dirty",
             "med_name", "dose_text", "note", "raw_utterance", "confidence", "caregiver"]
        )
        for e in reversed(db.list_events(settings.db_path)):
            d = e["details"]
            writer.writerow(
                [e["id"], e["type"], e["at"], d.get("method", ""), d.get("side", ""), d.get("oz", ""),
                 d.get("minutes", ""), d.get("wet", ""), d.get("dirty", ""), d.get("name", ""),
                 d.get("dose_text", ""), d.get("note", ""), e["raw_utterance"], e["confidence"],
                 e.get("caregiver") or ""]
            )
        today = datetime.now(settings.tz).date().isoformat()
        return Response(
            out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="baby-events-{today}.csv"'},
        )

    @app.get("/backups", dependencies=[Depends(require_token)])
    def list_backups():
        """Nightly copies of the database, newest first."""
        return {
            "keep": settings.backup_keep,
            "at": settings.backup_at.strftime("%H:%M"),
            "backups": backup.list_backups(backups_dir, settings.tz),
        }

    @app.post("/backups", dependencies=[Depends(require_token)])
    def backup_now():
        try:
            return backup.make_backup(
                settings.db_path, backups_dir, datetime.now(settings.tz), max(settings.backup_keep, 1)
            )
        except backup.BackupError as err:
            raise HTTPException(500, str(err))

    @app.get("/backups/{name}", dependencies=[Depends(require_token)])
    def download_backup(name: str):
        # Only names the app itself writes, so nothing outside the folder can be asked for.
        path = backups_dir / name
        if not backup.NAME.match(name) or not path.is_file():
            raise HTTPException(404, "No backup by that name.")
        return FileResponse(path, media_type="application/vnd.sqlite3", filename=name)

    if settings.on_railway and not settings.persistent:
        print(
            f"WARNING: the database ({settings.db_path}) is not inside a mounted volume "
            f"(volume: {settings.volume or 'none attached'}), so every redeploy will erase the log.",
            flush=True,
        )
    return app


def run() -> None:
    """Entry point for `uv run voice-logger`."""
    settings = load_settings()
    print(f"Voice Logger: open http://localhost:{settings.port} in Chrome", flush=True)
    print(f"Using {PROVIDER_NAMES[settings.provider]} ({settings.model})", flush=True)
    if not has_api_key(settings.provider):
        key = KEY_NAMES[settings.provider]
        print(f"Warning: {key} is not set, so logging won't work yet. Add it to .env.", flush=True)
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level="warning")
