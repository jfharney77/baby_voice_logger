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


def week_ending(end: date) -> tuple[date, date]:
    """The 7 days that end on `end`."""
    return end - timedelta(days=6), end


def weekly_summary_markdown(store, end: date, tz: ZoneInfo, now: datetime | None = None) -> str:
    """Markdown summary of the 7 days ending on `end`, compared with the 7 days before."""
    now = now or datetime.now(tz)
    start, end = week_ending(end)
    previous = start - timedelta(days=7)
    events = stats.load_events(store, previous, end, tz)
    in_week = [e for e in events if start <= datetime.fromisoformat(e["at"]).astimezone(tz).date() <= end]

    lines = [
        f"# Baby log: {_day(start)} to {_day(end)}, {end.year}",
        "",
        f"Counts and times as logged by voice. Generated {_day(now.date())}, {_clock(now)}.",
        "",
    ]

    if not in_week:
        lines.append("Nothing was logged in these 7 days.")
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

    _, unpaired = stats.sleep_sessions(in_week)
    if unpaired:
        lines += [
            "",
            f"{unpaired} sleep {'log has' if unpaired == 1 else 'logs have'} no matching asleep or awake "
            "entry and are left out of the sleep numbers.",
        ]

    comparison = stats.compare_weeks(events, previous, start, tz)
    before, this = comparison["week_a"], comparison["week_b"]
    lines += [
        "",
        "## Compared with the 7 days before",
        "",
        "| | This week | Week before | Change |",
        "|---|---|---|---|",
    ]
    for key, label in COMPARED:
        change = this[key] - before[key] if key == "days_with_logs" else comparison["change_b_minus_a"][key]
        lines.append(f"| {label} | {_n(this[key])} | {_n(before[key])} | {_change(change)} |")

    meds = [e for e in in_week if e["type"] == "med"]
    if meds:
        lines += ["", "## Medicines, as said", ""]
        for e in meds:
            said = " ".join(x for x in (e["details"].get("name"), e["details"].get("dose_text")) if x)
            lines.append(f"- {_when(e['at'], tz)}: {said}")

    notes = [e for e in in_week if e["type"] == "note"]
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
    parser = argparse.ArgumentParser(description="Write the weekly summary as markdown and PDF.")
    parser.add_argument("--end", help="last day of the 7-day week, YYYY-MM-DD (default: today)")
    parser.add_argument("--out", default=str(ROOT / "summaries"), help="folder to write into")
    args = parser.parse_args()

    settings = load_settings()
    end = date.fromisoformat(args.end) if args.end else datetime.now(settings.tz).date()
    text = weekly_summary_markdown(open_store(settings), end, settings.tz)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    md_path = out / f"summary-{end.isoformat()}.md"
    pdf_path = md_path.with_suffix(".pdf")
    md_path.write_text(text)
    pdf_path.write_bytes(markdown_to_pdf(text))
    print(f"Wrote {md_path}\nWrote {pdf_path}")
