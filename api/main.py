"""FastAPI app: serves the webpage and the /log, /undo, /events and /export.csv endpoints."""

import csv
import hmac
import io
import uuid
from datetime import datetime

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import db
from .config import ROOT, Settings, has_api_key, load_settings
from .summary import markdown_to_pdf, weekly_summary_markdown
from .extract import KEY_NAMES, PROVIDER_NAMES, ExtractionError, ProviderError, extract_events

WEB = ROOT / "web"
COOKIE = "app_token"
UNSURE_BELOW = 0.7  # confidence under this gets a "not sure" warning on the page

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
    at = datetime.fromisoformat(event["at"])
    clock = at.strftime("%I:%M %p").lstrip("0")
    parts.append(clock if at.date() == now.date() else f"{at.strftime('%a')} {clock}")
    return ", ".join(parts)


class LogRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class UndoRequest(BaseModel):
    batch_id: str


def create_app(settings: Settings | None = None, extractor=extract_events) -> FastAPI:
    settings = settings or load_settings()
    db.init(settings.db_path)
    app = FastAPI(title="Voice Logger")

    def require_token(request: Request) -> None:
        if not settings.app_token:
            return
        header = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        given = header or request.cookies.get(COOKIE, "")
        if not hmac.compare_digest(given.encode(), settings.app_token.encode()):
            raise HTTPException(401, "Missing or wrong app token.")

    def present(event: dict, now: datetime) -> dict:
        return {**event, "summary": describe(event, now), "unsure": event["confidence"] < UNSURE_BELOW}

    @app.get("/")
    def index(request: Request, token: str | None = None):
        # Opening /?token=... once stores the token in a cookie.
        if token is not None and settings.app_token:
            response = RedirectResponse("/")
            response.set_cookie(COOKIE, token, max_age=365 * 86400, httponly=True, samesite="strict")
            return response
        require_token(request)
        return FileResponse(WEB / "index.html")

    @app.get("/app.js", dependencies=[Depends(require_token)])
    def app_js():
        return FileResponse(WEB / "app.js", media_type="text/javascript")

    @app.post("/log", dependencies=[Depends(require_token)])
    def log(body: LogRequest):
        now = datetime.now(settings.tz)
        text = body.text.strip()
        recent = db.recent_events(settings.db_path, 5)
        try:
            events = extractor(text, now, recent, model=settings.model, provider=settings.provider, effort=settings.effort)
        except ExtractionError as err:
            raise HTTPException(422, str(err))
        except ProviderError as err:
            raise HTTPException(err.status, str(err))
        if not events:
            raise HTTPException(422, "Didn't hear anything to log.")

        batch_id = uuid.uuid4().hex
        saved = [present(e, now) for e in db.insert_batch(settings.db_path, batch_id, events, text, settings.tz)]
        corrected = any(e["replaces_id"] is not None for e in saved)
        summary = "; ".join(e["summary"] for e in saved)
        return {
            "batch_id": batch_id,
            "events": saved,
            "summary": f"Corrected: {summary}" if corrected else summary,
            "unsure": any(e["unsure"] for e in saved),
        }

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

    @app.get("/summary.md", dependencies=[Depends(require_token)])
    def summary_md():
        text = weekly_summary_markdown(settings.db_path, datetime.now(settings.tz).date(), settings.tz)
        return Response(text, media_type="text/markdown; charset=utf-8")

    @app.get("/summary.pdf", dependencies=[Depends(require_token)])
    def summary_pdf():
        today = datetime.now(settings.tz).date()
        pdf = markdown_to_pdf(weekly_summary_markdown(settings.db_path, today, settings.tz))
        return Response(
            pdf,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="baby-summary-{today.isoformat()}.pdf"'},
        )

    @app.get("/export.csv", dependencies=[Depends(require_token)])
    def export_csv():
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(
            ["id", "type", "at", "method", "side", "oz", "minutes", "wet", "dirty",
             "med_name", "dose_text", "note", "raw_utterance", "confidence"]
        )
        for e in reversed(db.list_events(settings.db_path)):
            d = e["details"]
            writer.writerow(
                [e["id"], e["type"], e["at"], d.get("method", ""), d.get("side", ""), d.get("oz", ""),
                 d.get("minutes", ""), d.get("wet", ""), d.get("dirty", ""), d.get("name", ""),
                 d.get("dose_text", ""), d.get("note", ""), e["raw_utterance"], e["confidence"]]
            )
        return Response(
            out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="baby-events.csv"'},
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
