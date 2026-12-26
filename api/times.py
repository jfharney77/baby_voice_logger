"""Catch event times that haven't happened yet.

Every event is logged after it happened, so a time ahead of now is a mistake: usually the
model read a clock time as the wrong AM or PM ("11:50" said at 12:10 AM taken as 11:50 AM
today), or put it on the wrong day. The prompt already asks for the most recent occurrence
of a clock time; this enforces it in code, the same way for every provider and model.
"""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .schema import ExtractedEvent

AHEAD_ALLOWED = timedelta(minutes=5)  # phone and server clocks differ; "now" rounds to the minute
HALF_DAY, DAY = timedelta(hours=12), timedelta(hours=24)

# Words that fix AM or PM, so moving back 12 hours would contradict what was said.
SAID_AM_PM = re.compile(
    r"\d\s*(a\.?\s?m\b\.?|p\.?\s?m\b\.?)|\b(morning|afternoon|evening|night|tonight|noon|midnight)\b",
    re.IGNORECASE,
)


class FutureTimeError(Exception):
    """A time too far ahead to guess what was meant. The message is safe to show the caregiver."""


def _back(at: datetime, by: timedelta, tz: ZoneInfo) -> datetime:
    """The same wall-clock reading `by` earlier, in the household timezone (keeps clock times across DST)."""
    local = at.astimezone(tz).replace(tzinfo=None) - by
    return local.replace(tzinfo=tz)


def pull_back(
    events: list[ExtractedEvent], now: datetime, utterance: str, tz: ZoneInfo
) -> tuple[list[ExtractedEvent], list[dict]]:
    """Move each event timed in the future to the most recent matching past time.

    Without AM or PM in the sentence the other half of the day is tried first, then the same
    time yesterday. Returns the events and a list of what was moved ({index, heard, logged}).
    Raises FutureTimeError if an event is more than a day ahead.
    """
    limit = now + AHEAD_ALLOWED
    steps = (DAY,) if SAID_AM_PM.search(utterance) else (HALF_DAY, DAY)
    out, moved = [], []
    for i, e in enumerate(events):
        if e.at <= limit:
            out.append(e)
            continue
        earlier = next((t for t in (_back(e.at, s, tz) for s in steps) if t <= limit), None)
        if earlier is None:
            raise FutureTimeError(
                "That time is more than a day ahead, so nothing was saved. Say it again with the time."
            )
        out.append(e.model_copy(update={"at": earlier}))
        moved.append({"index": i, "heard": e.at.isoformat(), "logged": earlier.isoformat()})
    return out, moved
