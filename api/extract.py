"""Turn a spoken sentence into validated events using one tool, record_event.

Works with Claude (Anthropic), OpenAI, or OpenRouter; see `provider` in api/config.py.
"""

import hashlib
import json
import os
from datetime import datetime

import anthropic
import openai
from pydantic import ValidationError

from .schema import RECORD_EVENT_TOOL, ExtractedEvent, ExtractedEvents

SYSTEM_PROMPT = """\
You turn a tired caregiver's spoken sentence into structured baby-care log entries. \
The text comes from speech recognition, so expect mishearings, missing punctuation, \
number words ("four ounces"), and half sentences. Numbers are often misheard as \
sound-alike words: "for ounces" is 4 ounces, "to ounces" or "too ounces" is 2, \
"ate ounces" is 8, and the same before "minutes". Always answer by calling the \
record_event tool exactly once; never reply with text alone. If nothing in the \
utterance is loggable, call it with an empty events list.

Each message gives you the current time, the most recently logged events (newest \
first, with ids), and the utterance.

Event types
- feed: breast or bottle feeding. A side or "nursed" means method breast. Ounces with \
no side means method bottle. If both a side and ounces are given and the method was \
not said, leave method out.
- diaper: set wet and dirty both. What was mentioned is true; the other is false. \
"Changed her" with no detail leaves both out.
- sleep_start / sleep_end: falling asleep ("down", "asleep", "napping") and waking \
("up", "awake"). "Slept from 1 to 3" is two events.
- pump: pumping milk, with side, oz, and minutes when said.
- med: a medicine or vitamin. Copy the name into med_name and the dose into dose_text \
in the caregiver's own words. Never add, convert, or correct a dose.
- note: anything else worth keeping (spit-up, fussiness, temperature readings, \
reminders). Put the text in note.

Times
- Write "at" as ISO 8601 with the same UTC offset as the current time, seconds 00.
- No time mentioned means the current time.
- Relative times ("twenty minutes ago", "half an hour ago") count back from the \
current time.
- A clock time without AM/PM means its most recent occurrence at or before the \
current time. "2:10" said at 3:05 AM is 2:10 AM today; "11:30" said at 12:15 AM is \
11:30 PM yesterday.
- A feed's or pump's "at" is when it started. If only a duration and no start time \
is given ("just nursed for 15 minutes"), use the current time.

Corrections and repeats
- When the utterance corrects a recent event ("no, the right side", "actually that \
was 3 ounces", "that was at 2 not 2:30"), send the whole corrected event with \
replaces_id set to that event's id. Keep every field the correction did not change, \
including the time. A correction with no clear target refers to the newest event.
- "Same as last time" or "again" means copy the details of the newest event of that \
type, with the time taken from this utterance.

Confidence is 0 to 1: lower it when you had to guess at a misheard word, an \
ambiguous time, or which event a correction refers to.\
"""


# Changes by itself whenever the prompt or the tool schema changes, so stored rows
# made with the same instructions share a value and nobody has to remember to bump it.
PROMPT_VERSION = hashlib.sha256(
    (SYSTEM_PROMPT + json.dumps(RECORD_EVENT_TOOL, sort_keys=True)).encode()
).hexdigest()[:12]


class ExtractionError(Exception):
    """The model's answer could not be turned into events. The message is safe to show the user."""


class ProviderError(Exception):
    """The AI provider could not be called. Carries an HTTP status and a message safe to show the user."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


PROVIDER_NAMES = {"anthropic": "Claude", "openai": "OpenAI", "openrouter": "OpenRouter"}
KEY_NAMES = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}
OPENROUTER_URL = "https://openrouter.ai/api/v1"


def _context(text: str, now: datetime, recent: list[dict], tz_name: str) -> str:
    lines = [
        f"Current time: {now.strftime('%A')} {now.isoformat(timespec='seconds')} ({tz_name})",
        "Recently logged events, newest first:",
    ]
    if recent:
        for e in recent:
            lines.append(
                json.dumps(
                    {"id": e["id"], "type": e["type"], "at": e["at"], "details": e["details"]},
                    sort_keys=True,
                )
            )
    else:
        lines.append("(none)")
    lines.append(f"Utterance: {json.dumps(text)}")
    return "\n".join(lines)


def _ask_claude(context: str, model: str, client: anthropic.Anthropic | None, effort: str = "low") -> dict:
    """Return the record_event arguments from Claude."""
    client = client or anthropic.Anthropic(timeout=30.0, max_retries=1)
    response = client.beta.messages.create(
        model=model,
        max_tokens=16000,
        output_config={"effort": "low" if effort == "default" else effort},  # low keeps voice-to-confirm fast
        # If a safety classifier wrongly declines a request, retry on Anthropic's recommended fallback model.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=SYSTEM_PROMPT,
        tools=[RECORD_EVENT_TOOL],
        messages=[{"role": "user", "content": context}],
    )
    if response.stop_reason == "refusal":
        raise ExtractionError("Claude declined that one. Try rewording it.")
    if response.stop_reason == "max_tokens":
        raise ExtractionError("The answer was cut off. Try a shorter sentence.")
    call = next(
        (b for b in response.content if b.type == "tool_use" and b.name == "record_event"), None
    )
    if call is None:
        said = " ".join(b.text for b in response.content if b.type == "text").strip()
        raise ExtractionError(said or "Couldn't find anything to log in that.")
    return call.input


def _ask_openai(
    context: str, model: str, client: openai.OpenAI | None, provider: str = "openai", effort: str = "low"
) -> dict:
    """Return the record_event arguments from an OpenAI model, or any model on OpenRouter.

    OpenRouter speaks the same API as OpenAI at a different address, with its own key.
    """
    if client is None and provider == "openrouter":
        client = openai.OpenAI(
            base_url=OPENROUTER_URL,
            # An empty key makes the SDK raise its "no key" error instead of falling back to OPENAI_API_KEY.
            api_key=os.environ.get("OPENROUTER_API_KEY") or "",
            timeout=30.0,
            max_retries=1,
        )
    client = client or openai.OpenAI(timeout=30.0, max_retries=1)
    # OpenAI can be made to call the tool. On OpenRouter some models reject that,
    # so there the prompt asks for the call and the check below confirms it happened.
    if provider == "openrouter":
        tool_choice = "auto"
    else:
        tool_choice = {"type": "function", "function": {"name": RECORD_EVENT_TOOL["name"]}}
    # Less "thinking" per request means a faster answer. Each service has its own spelling for it.
    speed: dict = {}
    if effort != "default":
        if provider == "openrouter":
            speed["extra_body"] = {"reasoning": {"effort": effort}}
        else:
            speed["reasoning_effort"] = effort
    response = client.chat.completions.create(
        model=model,
        max_completion_tokens=16000,
        **speed,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": context},
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": RECORD_EVENT_TOOL["name"],
                    "description": RECORD_EVENT_TOOL["description"],
                    "parameters": RECORD_EVENT_TOOL["input_schema"],
                },
            }
        ],
        tool_choice=tool_choice,
    )
    if not response.choices:
        raise ExtractionError("The model sent back nothing. Try again.")
    choice = response.choices[0]
    if choice.message.refusal:
        raise ExtractionError("The model declined that one. Try rewording it.")
    if choice.finish_reason == "length":
        raise ExtractionError("The answer was cut off. Try a shorter sentence.")
    calls = [
        c for c in choice.message.tool_calls or []
        if c.type == "function" and c.function.name == RECORD_EVENT_TOOL["name"]
    ]
    if not calls:
        raise ExtractionError((choice.message.content or "").strip() or "Couldn't find anything to log in that.")
    try:
        return json.loads(calls[0].function.arguments)
    except json.JSONDecodeError as err:
        raise ExtractionError("Couldn't make sense of that. Try again.") from err


def _call_provider(provider: str, context: str, model: str, client, effort: str = "low") -> dict:
    """Call the chosen provider, turning its errors into ProviderError."""
    sdk = anthropic if provider == "anthropic" else openai
    name, key = PROVIDER_NAMES[provider], KEY_NAMES[provider]
    no_key = ProviderError(500, f"No {name} API key found. Put {key} in .env and restart.")
    try:
        if provider == "anthropic":
            return _ask_claude(context, model, client, effort)
        return _ask_openai(context, model, client, provider, effort)
    except sdk.AuthenticationError:
        raise ProviderError(500, f"The {name} API key is wrong. Check {key} in .env.")
    except sdk.NotFoundError:
        raise ProviderError(500, f"{name} doesn't know the model '{model}'. Check the model name in .env.")
    except sdk.RateLimitError:
        raise ProviderError(429, f"{name} is rate limited or out of credit right now. Try again in a minute.")
    except sdk.APIStatusError as err:
        raise ProviderError(502, f"{name} returned an error ({err.status_code}). Try again.")
    except sdk.APIConnectionError:
        raise ProviderError(502, f"Couldn't reach {name}. Check the internet connection.")
    except openai.OpenAIError:
        # The OpenAI SDK raises this when no key is configured at all.
        raise no_key
    except TypeError as err:
        # The Anthropic SDK raises a TypeError when no credentials are configured at all.
        if "authentication" not in str(err):
            raise
        raise no_key


def extract_events(
    text: str,
    now: datetime,
    recent: list[dict],
    *,
    model: str,
    provider: str = "anthropic",
    effort: str = "low",
    client=None,
    trace: dict | None = None,
) -> list[ExtractedEvent]:
    """Ask the model to extract events from `text`. `now` must be timezone-aware.

    If `trace` is given, it is filled in as the call goes: "context" (the message the
    model was shown), "arguments" (its raw tool arguments) and "invalid" (True when those
    failed validation). It is filled even when this raises, so failures can be kept.
    """
    trace = {} if trace is None else trace
    now = now.replace(second=0, microsecond=0)
    context = _context(text, now, recent, str(now.tzinfo))
    trace["context"] = context
    arguments = _call_provider(provider, context, model, client, effort)
    trace["arguments"] = arguments

    try:
        events = ExtractedEvents.model_validate(arguments).events
    except ValidationError as err:
        trace["invalid"] = True
        first = err.errors()[0]
        raise ExtractionError(f"Couldn't make sense of that ({first['msg']}). Try again.") from err

    # A correction may only replace an event the model was actually shown.
    known_ids = {e["id"] for e in recent}
    for e in events:
        if e.replaces_id not in known_ids:
            e.replaces_id = None
    return events
