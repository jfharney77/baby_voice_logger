"""The weekly summary: markdown text, and the same thing as a PDF to bring to an appointment.

The summary lists numbers and what was logged. It never says whether anything is
normal or concerning.
"""

import argparse
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import markdown
from fpdf import FPDF
from fpdf.fonts import FontFace

from . import stats
from .config import ROOT, load_settings
from .store import open_store

COMPARED = [
    ("feeds", "Feeds"),
    ("feed_oz", "Ounces fed"),
    ("nursing_minutes", "Nursing minutes"),
    ("diapers", "Diapers"),
    ("wet_diapers", "Wet diapers"),
    ("dirty_diapers", "Dirty diapers"),
    ("sleep_hours", "Sleep hours"),
    ("longest_sleep_stretch_hours", "Longest sleep (hours)"),
    ("average_feed_gap_hours", "Average time between feeds (hours)"),
    ("longest_feed_gap_hours", "Longest time between feeds (hours)"),
    ("pump_oz", "Ounces pumped"),
    ("days_with_logs", "Days with logs"),
]


def _n(value) -> str:
    if value is None:
        return "none logged"
    return f"{value:g}"


def _change(value) -> str:
    if value is None:
        return ""
    return "no change" if value == 0 else f"{value:+g}"


def _duration(hours: float) -> str:
    """'2h 50m' from 2.83 hours."""
    minutes = round(hours * 60)
    return f"{minutes // 60}h {minutes % 60:02d}m"


def _clock(moment: datetime) -> str:
    return moment.strftime("%I:%M %p").lstrip("0")


def _day(day: date) -> str:
    return f"{day.strftime('%a %b')} {day.day}"


def _when(iso: str, tz: ZoneInfo) -> str:
    moment = datetime.fromisoformat(iso).astimezone(tz)
    return f"{_day(moment.date())}, {_clock(moment)}"


def sleep_problem_text(problem: dict, tz: ZoneInfo) -> str:
    """What is wrong with one unpaired sleep log, in words."""
    kind = problem["problem"]
    if kind == "no_wake":
        return "asleep, with no wake-up logged before the next asleep"
    if kind == "open":
        return "asleep, with no wake-up logged since"
    if kind == "too_long":
        hours = (datetime.fromisoformat(problem["until"]) - datetime.fromisoformat(problem["at"])).total_seconds() / 3600
        return f"asleep, next awake logged {hours:.1f} hours later ({_when(problem['until'], tz)})"
    return "awake, with no asleep logged before it"
# Longest range one summary may cover.
MAX_DAYS = 366


class RangeError(ValueError):
    """The dates asked for can't be summarised. The message is safe to show."""


def week_ending(end: date) -> tuple[date, date]:
    """The 7 days that end on `end`."""
    return end - timedelta(days=6), end


def summary_range(start: date | None, end: date | None, today: date) -> tuple[date, date]:
    """The days a summary covers. Neither date: the 7 days ending today. Only `end`: the 7
    days ending then. Only `start`: from then through today. Raises RangeError."""
    if start is None:
        start, end = week_ending(end or today)
    end = end or max(start, today)
    if end < start:
        raise RangeError("The end date is before the start date.")
    if (end - start).days + 1 > MAX_DAYS:
        raise RangeError(f"Pick at most {MAX_DAYS} days at a time.")
    return start, end


def _span(start: date, end: date) -> str:
    """'Wed Nov 18 to Tue Nov 24, 2026', with both years when they differ."""
    if start == end:
        return f"{_day(start)}, {start.year}"
    if start.year != end.year:
        return f"{_day(start)}, {start.year} to {_day(end)}, {end.year}"
    return f"{_day(start)} to {_day(end)}, {end.year}"


def _days_text(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def weekly_summary_markdown(store, end: date, tz: ZoneInfo, now: datetime | None = None) -> str:
    """Markdown summary of the 7 days ending on `end`, compared with the 7 days before."""
    return summary_markdown(store, *week_ending(end), tz, now)


def summary_markdown(store, start: date, end: date, tz: ZoneInfo, now: datetime | None = None) -> str:
    """Markdown summary of the days from `start` to `end` inclusive, compared with the same
    number of days just before."""
    now = now or datetime.now(tz)
    length = (end - start).days + 1
    previous = start - timedelta(days=length)
    events = stats.load_events(store, previous, end, tz)
    in_range = [e for e in events if start <= datetime.fromisoformat(e["at"]).astimezone(tz).date() <= end]

    lines = [
        f"# Baby log: {_span(start, end)}",
        "",
        f"Counts and times as logged by voice. Generated {_day(now.date())}, {_clock(now)}.",
        "",
    ]

    if not in_range:
        lines.append("Nothing was logged on this day." if length == 1 else f"Nothing was logged in these {length} days.")
        return "\n".join(lines) + "\n"

    lines += [
        "## Daily totals",
        "",
        "| Day | Feeds | Oz fed | Nursing min | Diapers | Wet | Dirty | Sleep hours |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in stats.daily_totals(events, start, end, tz):
        day = date.fromisoformat(row["date"])
        lines.append(
            f"| {_day(day)} | {row['feeds']} | {row['feed_oz']:g} | {row['nursing_minutes']:g} "
            f"| {row['diapers']} | {row['wet_diapers']} | {row['dirty_diapers']} | {row['sleep_hours']:g} |"
        )

    lines += [
        "",
        "## Longest sleep stretch each night",
        "",
        "A night covers sleeps that began between 6 PM that day and 6 AM the next.",
        "",
        "| Night of | Asleep | Awake | Hours |",
        "|---|---|---|---|",
    ]
    for night in stats.longest_sleep_stretches(events, start, end, tz):
        day = _day(date.fromisoformat(night["night_of"]))
        if night["hours"] is None:
            lines.append(f"| {day} | none logged | | |")
        else:
            asleep = _clock(datetime.fromisoformat(night["start"]))
            awake = _clock(datetime.fromisoformat(night["end"]))
            lines.append(f"| {day} | {asleep} | {awake} | {night['hours']:g} |")

    gaps = stats.feed_gaps(events, start, end, tz)
    if gaps["overall"]["gaps"]:
        overall = gaps["overall"]
        lines += [
            "",
            "## Time between feeds",
            "",
            "From the start of one feed to the start of the next. Feeds less than 30 minutes apart "
            "count as one. A gap counts on the day it ended.",
            "",
            "| Day | Gaps | Average | Longest | Longest from |",
            "|---|---|---|---|---|",
        ]
        for row in gaps["days"]:
            day = _day(date.fromisoformat(row["date"]))
            if not row["gaps"]:
                lines.append(f"| {day} | 0 | | | |")
                continue
            span = f"{_when(row['longest_from'], tz)} to {_clock(datetime.fromisoformat(row['longest_to']))}"
            lines.append(f"| {day} | {row['gaps']} | {_duration(row['average_hours'])} "
                         f"| {_duration(row['longest_hours'])} | {span} |")
        lines += [
            "",
            f"Overall: average {_duration(overall['average_hours'])}, longest "
            f"{_duration(overall['longest_hours'])} ({_when(overall['longest_from'], tz)} to "
            f"{_when(overall['longest_to'], tz)}).",
        ]
        if gaps["left_out"]:
            n = gaps["left_out"]
            lines += ["", f"{n} {'gap' if n == 1 else 'gaps'} over 12 hours {'is' if n == 1 else 'are'} "
                      "left out, as feeds were probably not logged."]

    problems = [p for p in stats.sleep_problems(events, now)
                if start <= datetime.fromisoformat(p["at"]).astimezone(tz).date() <= end]
    if problems:
        n = len(problems)
        lines += [
            "",
            f"{n} sleep {'log has' if n == 1 else 'logs have'} no matching asleep or awake "
            f"entry and {'is' if n == 1 else 'are'} left out of the sleep numbers:",
            "",
        ]
        lines += [f"- {_when(p['at'], tz)}: {sleep_problem_text(p, tz)}" for p in problems]

    comparison = stats.compare_periods(events, (previous, start - timedelta(days=1)), (start, end), tz)
    before, this = comparison["period_a"], comparison["period_b"]
    if length == 7:
        now_label, before_label = "This week", "Week before"
    elif length == 1:
        now_label, before_label = "This day", "Day before"
    else:
        now_label, before_label = f"These {length} days", f"{length} days before"
    lines += [
        "",
        f"## Compared with the {'day' if length == 1 else _days_text(length)} before",
        "",
        f"| | {now_label} | {before_label} | Change |",
        "|---|---|---|---|",
    ]
    for key, label in COMPARED:
        change = this[key] - before[key] if key == "days_with_logs" else comparison["change_b_minus_a"][key]
        lines.append(f"| {label} | {_n(this[key])} | {_n(before[key])} | {_change(change)} |")

    meds = [e for e in in_range if e["type"] == "med"]
    if meds:
        lines += ["", "## Medicines, as said", ""]
        for e in meds:
            said = " ".join(x for x in (e["details"].get("name"), e["details"].get("dose_text")) if x)
            lines.append(f"- {_when(e['at'], tz)}: {said}")

    notes = [e for e in in_range if e["type"] == "note"]
    if notes:
        lines += ["", "## Notes", ""]
        for e in notes:
            lines.append(f"- {_when(e['at'], tz)}: {e['details'].get('note', '')}")

    return "\n".join(lines) + "\n"


def markdown_to_pdf(text: str) -> bytes:
    """Render the summary markdown as a PDF."""
    html = markdown.markdown(text, extensions=["tables"])
    # The built-in PDF fonts only cover basic Latin characters; swap anything else for "?".
    html = html.encode("latin-1", "replace").decode("latin-1")
    pdf = FPDF(format="letter")
    pdf.set_margins(18, 18, 18)
    pdf.add_page()
    pdf.set_font("Helvetica", size=11)
    # Give the first column of every table room for its labels, so they don't wrap.
    html = re.sub(r"<thead>\s*<tr>\s*<th>", '<thead><tr><th width="26%">', html)
    black = (0, 0, 0)
    pdf.write_html(
        html,
        table_line_separators=True,
        tag_styles={
            "h1": FontFace(color=black, size_pt=20, emphasis="B"),
            "h2": FontFace(color=black, size_pt=14, emphasis="B"),
        },
    )
    return bytes(pdf.output())


def main() -> None:
    """Entry point for `uv run voice-logger-summary`."""
    parser = argparse.ArgumentParser(description="Write the weekly summary (or any date range) as markdown and PDF.")
    parser.add_argument("--start", help="first day, YYYY-MM-DD (default: 6 days before --end)")
    parser.add_argument("--end", help="last day, YYYY-MM-DD (default: today, or with --start alone, today)")
    parser.add_argument("--out", default=str(ROOT / "summaries"), help="folder to write into")
    args = parser.parse_args()

    settings = load_settings()
    try:
        start, end = summary_range(
            date.fromisoformat(args.start) if args.start else None,
            date.fromisoformat(args.end) if args.end else None,
            datetime.now(settings.tz).date(),
        )
    except ValueError as err:
        raise SystemExit(str(err)) from None
    text = summary_markdown(open_store(settings), start, end, settings.tz)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    # A plain week keeps its old name; any other range names both ends.
    name = f"summary-{end.isoformat()}" if (start, end) == week_ending(end) else f"summary-{start}-to-{end}"
    md_path = out / f"{name}.md"
    pdf_path = md_path.with_suffix(".pdf")
    md_path.write_text(text)
    pdf_path.write_bytes(markdown_to_pdf(text))
    print(f"Wrote {md_path}\nWrote {pdf_path}")
