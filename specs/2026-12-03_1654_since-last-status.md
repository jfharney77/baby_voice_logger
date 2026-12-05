# "Since last" status strip on the page, plus an MCP tool

- **Spec written:** 2026-12-03 16:54 America/New_York
- **Idea id:** baby_voice_logger-1203-2 (approved by John on 2026-12-03)
- **Status:** approved, being implemented on a pull request

## Problem

The question a caregiver most often has at 3 AM is not "what did I just log" but "when did
she last eat, which side was it, and how long has she been asleep?". Today the page answers
only by scrolling the Recent list (8 entries, mixed types, clock times only) and doing the
arithmetic by hand. The MCP server can answer it too, but only by pulling raw events with
`get_events` and leaving Claude to find the latest of each kind and subtract times, which is
slow and easy to get wrong across midnight.

## Current behavior

- `web/index.html` and `web/app.js`: one big button, a status line, Undo, the typed box, and a
  Recent list from `GET /events?limit=8`. No elapsed times anywhere.
- `api/stats.py`: daily totals, sleep pairing (`sleep_start` paired with the next `sleep_end`,
  stretches over 16 hours left out), longest night stretch, week comparison. Nothing about
  "the latest one".
- `mcp_server/server.py`: `get_events`, `daily_totals`, `longest_sleep_stretch`,
  `compare_weeks`, `add_note`, and the weekly summary resource.

## Proposed change

### 1. `stats.since_last(events, now)`

Plain code over stored events, like the rest of `api/stats.py`. Given events oldest first,
it returns, as of `now`:

| key | what |
|---|---|
| `feed` | latest feed |
| `breast_side` | latest breast feed that named a side (may be older than `feed`, when that was a bottle) |
| `diaper` | latest diaper |
| `pump` | latest pump |
| `sleep` | from the latest sleep log: `state` `asleep` (since a `sleep_start`), `awake` (since a `sleep_end`), or `unknown` (latest is a `sleep_start` more than 16 hours ago, the same cut-off the sleep numbers use); plus `since` and `minutes` |
| `meds` | latest dose of each medicine name (trimmed, case-insensitive), newest first |

Each entry carries `id`, `type`, `at`, `minutes_ago` and `details`. A kind with nothing
logged is `null` (or `[]` for meds). Events after `now` are ignored.

`stats.load_since_last(store, now)` reads the last 14 days (`SINCE_LAST_WINDOW`) up to a
minute past `now`, through the same `LocalStore` or `RemoteStore` as everything else.
Anything older than 14 days counts as not logged; `looked_back_days` says so in the result.

### 2. `GET /since-last` (token required)

Returns `since_last()` for the current time, with a `summary` read-back line (the same
`describe()` text as the Recent list) on every entry and `sleep.since_clock` ("1:05 AM", or
"Tue 1:05 AM" for another day). `describe()`'s clock formatting moves into a small `clock()`
helper so both use it.

### 3. The strip on the page

A row of small boxes above the Talk button, hidden when nothing has been logged:

- **Fed** 2h 05m ago, with "Bottle, 4 oz, 2:10 AM" under it
- **Last side** left, 5h 10m ago (only when the latest feed didn't already show the side)
- **Asleep** 1h 20m, since 1:05 AM / **Awake** 35m, since 3:10 AM / **Sleep** no wake logged
- **Diaper** 40m ago, with its read-back line
- **Pumped** and one box per **medicine** (name as logged), only when there is one in the window

It refreshes whenever the Recent list does (after a log, undo, delete or restore), redraws the
"ago" times every 30 seconds, refetches every 5 minutes so a second caregiver's logs appear,
and refetches when a phone brings the page back to the front. Elapsed times use the server's
clock (the page keeps the offset between the server's `now` and its own clock), so a phone with
the wrong time still shows the right "ago".

### 4. MCP tool `since_last(as_of=None)`

Same result, plus `timezone`. `as_of` answers for an earlier moment ("how long had she been
asleep at 2 AM?"); default now. The docstring says medicine times are as logged and that
Claude must never say when a next dose is due.

## Constraints kept

- **No medical interpretation:** only times and elapsed minutes. Nothing says a feed or dose
  is "due", "late" or "overdue", and nothing suggests which side to use next.
- **Meds only as said:** the strip shows the name and dose text exactly as logged.
- **Plain frontend:** a `<dl>` and some DOM code in `web/app.js`; no build step, no library.
- **Privacy:** tests use made-up events only.

## Out of scope

- Counts for the day ("6 feeds today"); `daily_totals` already covers that.
- Alerts or reminders of any kind.
- Any change to logging, extraction or the database schema.

## Acceptance

1. `GET /since-last` returns the latest feed, side, diaper, pump, sleep state and per-medicine
   doses with `minutes_ago`, read-back lines and `sleep.since_clock`; it requires the token.
2. After Undo, the strip no longer shows the undone events.
3. A `sleep_start` with no wake for over 16 hours reads as "unknown", not "asleep".
4. Events older than 14 days, or later than now, are not reported.
5. The MCP server lists `since_last`, and `as_of` gives the answer for that moment.
6. The page shows the strip above the button, keeps the "ago" times current, and hides the
   strip when nothing is logged.
7. Offline tests pass: `uv run pytest tests/test_api.py tests/test_stats.py tests/test_deploy.py tests/test_since_last.py`.

## Relation to pull request 1 (extraction provenance)

Independent of it: this change reads events only and adds no table or column. Both touch
`api/main.py`, `web/app.js` and `CLAUDE.md`, in different places; the endpoint tests are in
their own file, `tests/test_since_last.py`, so `tests/test_api.py` is left alone.
