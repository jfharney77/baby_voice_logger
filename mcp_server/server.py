"""MCP server: lets Claude Desktop or Claude Code read the baby log and add notes.

It talks over stdio. By default it reads the same SQLite file as the web app; when
VOICE_LOGGER_URL and VOICE_LOGGER_TOKEN are set it calls the deployed app instead. Start it with
`uv run voice-logger-mcp` (Claude does this for you once it is configured).
"""

from datetime import date, datetime, time, timedelta
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError

from api import stats
from api.config import Settings, load_settings
from api.store import StoreError, open_store
from api.summary import summary_markdown, weekly_summary_markdown

INSTRUCTIONS = """\
Baby-care events logged by voice in one household: feeds, diapers, sleep, pumping, \
medicines and notes. All dates and times are in the household's timezone.

Report counts, durations and patterns only. Do not say whether anything is normal, \
healthy or concerning, and do not give medical advice; suggest the pediatrician for \
those questions. Medicine entries are exactly what the caregiver said: never \
calculate, convert or suggest a dose.

The data is only as complete as the logging. A day with few entries may mean little \
was logged, not that little happened. Say so when it affects an answer.\
"""

EventType = Literal["feed", "diaper", "sleep_start", "sleep_end", "pump", "med", "note"]
MAX_EVENTS = 1000


def _date(value: str, name: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{name} must be a date like 2026-11-24, not {value!r}") from None


def _range(start_date: str, end_date: str) -> tuple[date, date]:
    start, end = _date(start_date, "start_date"), _date(end_date, "end_date")
    if end < start:
        raise ToolError("end_date is before start_date")
    if (end - start).days > 366:
        raise ToolError("ask for at most a year at a time")
    return start, end


def create_server(settings: Settings | None = None, store=None) -> MCPServer:
    settings = settings or load_settings()
    tz = settings.tz
    store = store or open_store(settings)
    server = MCPServer("baby-data", instructions=INSTRUCTIONS)

    def moment(value: str, name: str, *, end_of_day: bool = False) -> datetime:
        """Parse a date or a date-time. A bare date means the start (or end) of that day."""
        try:
            if len(value) <= 10:
                day = date.fromisoformat(value) + timedelta(days=1 if end_of_day else 0)
                return datetime.combine(day, time(0, 0), tzinfo=tz)
            parsed = datetime.fromisoformat(value)
        except ValueError:
            raise ToolError(
                f"{name} must look like 2026-11-24 or 2026-11-24T02:10, not {value!r}"
            ) from None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)

    def reading(action):
        """Run a store call, turning a connection or token problem into a message Claude can relay."""
        try:
            return action()
        except StoreError as err:
            raise ToolError(str(err)) from None

    def public(event: dict) -> dict:
        shown = {key: event[key] for key in ("id", "type", "at", "details", "raw_utterance", "confidence")}
        return {**shown, "caregiver": event.get("caregiver")}

    @server.tool()
    def get_events(
        type: EventType | None = None,
        since: str | None = None,
        until: str | None = None,
        caregiver: str | None = None,
    ) -> dict:
        """Raw logged events, oldest first. Each has caregiver: who logged it, as named on
        the page, or null when no name was set (and for everything logged before names).

        type: only this kind of event.
        caregiver: only events this person logged (case does not matter).
        since, until: a date (2026-11-24) or date-time (2026-11-24T02:10). A bare
        `until` date includes that whole day. With no dates, returns the last 7 days.
        At most 1000 events come back; if there are more, the most recent are kept.
        """
        start = moment(since, "since") if since else None
        end = moment(until, "until", end_of_day=True) if until else None
        if start is None and end is None:
            start = datetime.now(tz) - timedelta(days=7)
        who = " ".join((caregiver or "").split()) or None
        events = reading(lambda: store.query(type=type, since=start, until=end, caregiver=who))
        return {
            "timezone": str(tz),
            "total_matching": len(events),
            "truncated": len(events) > MAX_EVENTS,
            "events": [public(e) for e in events[-MAX_EVENTS:]],
        }

    @server.tool()
    def daily_totals(start_date: str, end_date: str) -> dict:
        """Per-day totals from start_date to end_date inclusive (dates like 2026-11-24).

        Each day has: feeds, feed_oz, nursing_minutes, diapers, wet_diapers,
        dirty_diapers, sleep_hours, pumps, pump_oz, meds, notes. Sleep that crosses
        midnight is split between the two days.
        """
        start, end = _range(start_date, end_date)
        events = reading(lambda: stats.load_events(store, start, end, tz))
        return {"timezone": str(tz), "days": stats.daily_totals(events, start, end, tz)}

    @server.tool()
    def longest_sleep_stretch(start_date: str, end_date: str) -> dict:
        """The longest single sleep for each night from start_date to end_date inclusive.

        The night of a date covers sleeps that began between 6 PM that day and 6 AM
        the next. hours is null when no complete sleep was logged that night.
        """
        start, end = _range(start_date, end_date)
        events = reading(lambda: stats.load_events(store, start, end, tz))
        return {"timezone": str(tz), "nights": stats.longest_sleep_stretches(events, start, end, tz)}

    @server.tool()
    def unmatched_sleep_logs(start_date: str, end_date: str) -> dict:
        """Sleep logs from start_date to end_date inclusive that don't pair up, and so are
        left out of every sleep number. Use it to point the caregiver at entries to fix.

        problem is one of: "no_wake" (asleep, then another asleep with no awake between),
        "open" (the latest asleep, over 16 hours ago, never ended), "too_long" (the next awake
        came more than 16 hours later; until is that awake), "no_asleep" (awake with no
        asleep before it).
        """
        start, end = _range(start_date, end_date)
        events = reading(lambda: stats.load_events(store, start, end, tz))
        now = datetime.now(tz)
        found = [p for p in stats.sleep_problems(events, now)
                 if start <= datetime.fromisoformat(p["at"]).astimezone(tz).date() <= end]
        return {"timezone": str(tz), "unmatched": found}

    @server.tool()
    def feed_gaps(start_date: str, end_date: str) -> dict:
        """Time between feeds, start to start, for each day from start_date to end_date
        inclusive and overall: gaps, average_hours, longest_hours, and when the longest ran
        (longest_from, longest_to).

        Feeds starting within 30 minutes of the one before count as one feed. A gap counts
        on the day it ended. Gaps over 12 hours are left out (left_out counts them) because
        they usually mean feeds were not logged. Report the numbers only; don't say whether
        a gap is too long.
        """
        start, end = _range(start_date, end_date)
        events = reading(lambda: stats.load_events(store, start, end, tz))
        return {"timezone": str(tz), **stats.feed_gaps(events, start, end, tz)}

    @server.tool()
    def compare_weeks(week_a: str, week_b: str) -> dict:
        """Totals for two 7-day windows and the change between them (B minus A).

        week_a and week_b are the first day of each window (dates like 2026-11-17).
        Check days_with_logs before comparing: a week with fewer logged days has
        lower totals for that reason alone.
        """
        a, b = _date(week_a, "week_a"), _date(week_b, "week_b")
        first, last = min(a, b), max(a, b) + timedelta(days=6)
        events = reading(lambda: stats.load_events(store, first, last, tz))
        return {"timezone": str(tz), **stats.compare_weeks(events, a, b, tz)}

    @server.tool()
    def since_last(as_of: str | None = None) -> dict:
        """How long since the last feed, diaper and pump, the last dose of each medicine,
        and whether the baby is asleep or awake according to the latest sleep log.

        as_of: a date-time like 2026-11-24T02:10 to answer for an earlier moment
        (default: now). Looks back 14 days; a kind with nothing logged in that time is
        null. minutes_ago and sleep.minutes count back from as_of. breast_side is the
        latest breast feed that named a side, which can be older than the latest feed;
        next_side is simply the other side from it (null after "both"). It is what the page
        shows as "Next side", a plain alternation: don't present it as feeding advice.
        sleep.state is "unknown" when the latest sleep log is "asleep" from more than
        16 hours ago, which usually means a wake-up was not logged.

        Medicine times are as logged: never say when a next dose is due.
        """
        now = moment(as_of, "as_of") if as_of else datetime.now(tz)
        events = reading(lambda: stats.load_since_last(store, now))
        return {"timezone": str(tz), **stats.since_last(events, now)}

    @server.tool()
    def summary(start_date: str, end_date: str) -> str:
        """The printable summary, as markdown, for start_date to end_date inclusive (dates
        like 2026-11-24): daily totals, the longest sleep each night, a comparison with the
        same number of days just before, and the medicines and notes as logged.
        For the last 7 days, read the resource baby://summary/this-week instead.
        """
        start, end = _range(start_date, end_date)
        try:
            return summary_markdown(store, start, end, tz)
        except StoreError as err:
            raise ToolError(str(err)) from None

    @server.tool()
    def add_note(text: str, at: str | None = None) -> dict:
        """Add a free-text note to the log. This is the only thing that can be written.

        at: when the note applies, as a date-time like 2026-11-24T02:10 (default: now).
        """
        text = text.strip()
        if not text:
            raise ToolError("the note is empty")
        when = moment(at, "at") if at else datetime.now(tz)
        return public(reading(lambda: store.add_note(text[:2000], when, "added through Claude")))

    @server.resource(
        "baby://summary/this-week",
        name="This week's summary",
        description="Markdown summary of the last 7 days, compared with the 7 days before.",
        mime_type="text/markdown",
    )
    def this_week() -> str:
        try:
            return weekly_summary_markdown(store, datetime.now(tz).date(), tz)
        except StoreError as err:
            raise ResourceError(str(err)) from None

    return server


def main() -> None:
    """Entry point for `uv run voice-logger-mcp`."""
    try:
        server = create_server()
    except StoreError as err:
        raise SystemExit(str(err)) from None
    server.run("stdio")
