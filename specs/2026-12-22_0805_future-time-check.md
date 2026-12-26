# Catch entries logged with a time in the future

Idea: baby_voice_logger-1222-2.

## Problem

Nothing is logged before it happens, yet the model can return a time that hasn't come yet. The
usual cause is AM and PM: "fed at 11:50" said at 12:10 AM read as 11:50 AM today, eleven hours
ahead. Such an entry looks fine in the read-back unless the caregiver notices the clock, and it
then breaks the numbers: "time since last feed" goes negative, a sleep ends before it starts and
drops out of the sleep pairing, and the daily totals put it on the wrong day.

## Current state

- The prompt says a clock time without AM or PM means its most recent occurrence at or before
  now. Nothing in code checks the result; `ExtractedEvent` only requires an offset.
- The read-back line shows the time, but read-back is off by default on iPhones.
- `/api/notes` and `/api/import` take times from Claude or the laptop and are not covered here.

## Spec

1. After the model answers and before saving, every event whose `at` is more than 5 minutes
   after now is moved back. The 5 minutes allow for clock differences and rounding to the minute.
2. Where it goes: the most recent past reading of the same clock time, worked out on the
   household's wall clock (so a daylight-saving change does not shift it by an hour):
   - if the sentence did not say AM or PM, 12 hours back is tried first, then 24 hours;
   - if it did (a number followed by am, a.m., pm, p.m., or the words morning, afternoon,
     evening, night, tonight, noon, midnight), only 24 hours back, since the other half of the
     day would contradict what was said.
   The first candidate not ahead of now is used. This is the prompt's own rule, enforced in code
   the same way for every provider and model; the prompt is unchanged, so the accuracy test does
   not need re-running.
3. An event more than a day ahead (still ahead after 24 hours back) is refused with 422 "That time
   is more than a day ahead, so nothing was saved. Say it again with the time." Nothing in the
   sentence is saved.
4. Only the time changes; details, confidence and `replaces_id` are kept. Corrections are checked
   the same way.
5. Response: `"moved": true` when anything moved, and each moved event carries `moved_from`
   (the time the model gave). Not stored.
6. Page: when `moved` is true, the status line reads "That time hadn't come yet. Logged as:
   <read-back>" in the warning colour, and read-back speaks "Check the time. <read-back>". Undo is
   offered as usual.

## Known limits

- A planned event said ahead ("Tylenol at 6", said at 5:50 as a plan) is moved to the previous
  6 o'clock. Logging plans isn't supported; the warning and Undo cover it.
- The stored row does not say it was moved, and the original time is lost. With PR 1 merged, the
  raw model output in `extractions.arguments` keeps it.
- "am" counts only right after a number, so "I am done, fed at 2:10" is still treated as no AM/PM.

## Tests

- `tests/test_times.py`: past, present and up to 5 minutes ahead unchanged; wrong half of the day
  moved 12 hours; AM/PM said (several spellings) moves 24 hours; "I am" doesn't count; tomorrow
  becomes today; over a day ahead refused; wall-clock time kept across the November DST change;
  in a batch only the future event moves and nothing else changes; through `/log`, a future time
  is moved and flagged but `moved_from` is not stored; a time days ahead saves nothing.
- Page message checked in headless Chromium against a fake model returning a time 3 hours ahead.

## Clashes with open PRs and branches

- PR 1 (extraction log): edits the same lines of `/log` (the error handling and the return).
  Textual conflict. After merging, a refused future time should be recorded as an extraction
  outcome (for example `future_time`) like the other failures, and `arguments` keeps the
  original time.
- PR 4 (real-sentence cases): a moved entry becomes a case whose expected answer is the moved
  time, which is what the model should have said. Fine as is.
- `claude/offline-retry-queue`: changes the same lines of `/log` and introduces `heard` (now
  minus `age_seconds`). On merge, `pull_back` must compare with `heard`, not `now`, or a late
  sentence could pass a check meant for the moment it was said.
- `claude/edit-event`: a hand edit can still set a future time. Applying the same check there
  (refuse rather than move, since a person typed it) is a follow-up.
- PR 2, `claude/delete-reason`, `claude/quick-buttons`: textual conflicts in `web/app.js`
  (`sendLog` and the version line) only. Button presses use the server's own clock and can't be
  ahead.

## Out of scope

- Changing the prompt.
- Checking times on `/api/notes` and `/api/import`.
- Catching times in the past that are wrong (yesterday instead of today).
