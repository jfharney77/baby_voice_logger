# Turn real logged sentences into test cases

- **Spec written:** 2026-12-13 12:50 America/New_York
- **Idea id:** baby_voice_logger-1213-3 (approved by John on 2026-12-13)
- **Status:** approved, built on a pull request

## Problem

The only accuracy measure is `tests/utterances.yaml`: 30 sentences written by hand alongside the
prompt, so it is not an independent check. Meanwhile every saved event keeps the sentence it came
from (`raw_utterance`), and corrections, undo and delete keep the old rows. That is a growing set of
real sentences, worded the way this household actually talks at 3 AM, with what the model made of
them and sometimes what the caregiver changed it to. Nothing turns them into something the accuracy
test can run.

The sentences are one family's private data about an infant, and the repo is public. They cannot
be copied into `tests/`.

## Current behavior

- `tests/test_extract.py` reads `tests/utterances.yaml` only.
- Each case: `id`, `say`, `now`, optional `recent` (events shown to the model, newest first),
  `expect` (events; only the listed fields are checked).
- The context the model saw is not stored with an event (open PR 1 adds an `extractions` table
  that does store it, plus calls that saved nothing).

## Proposed change

### 1. `api/cases.py` and `uv run voice-logger-cases`

Reads a database file read-only: the local one by default, `--db PATH` for any file (a nightly
backup, for instance), or `--from-server` to fetch the deployed app's newest nightly backup
(see `specs/2026-12-13_1245_nightly-backup.md`) and read that. Writes
`data/real_utterances.yaml` (git-ignored) in the shape of `tests/utterances.yaml`, one entry per
logged sentence (`batch_id`):

- `now`: when it was logged, in household time (minus the call's latency when the `extractions`
  table has it).
- `recent`: the 5 events `/log` would have shown then, rebuilt from `created_at`, `deleted_at`
  and row order. An entry hidden at that same moment was hidden by this sentence's own
  correction, so it counts as shown.
- `expect`: the stored events with `type`, `at`, `replaces_id` and `details`. Free-text fields
  (`note`, `dose_text`) are left out, because the model words them freely and the scorer matches
  strings as substrings.

Sentences are sorted into three lists:

| list | what | expected answer |
|---|---|---|
| `cases` | every event still stands | as logged; scored by the test |
| `review` | replaced later by a spoken correction; or confidence under 0.7; or a correction whose rebuilt context lacks the entry it fixed | proposed (the corrected values); a person decides and moves it into `cases` |
| `needs_expectation` | undone or deleted afterwards; and, when the `extractions` table exists, calls that ended `no_events`, `invalid` or `extraction_error` | none |

`cases` are expected as the model logged them, so they catch a new model, prompt or effort level
doing worse than the current one, not mistakes the current one made. The corrected ones in `review`
are where those mistakes are, but a correction does not say whether the model or the speaker was
wrong, so they need a person.

Left out: imported events (logged at another time, so no context can be rebuilt) and notes added
through `/api/notes` (not spoken). Provider errors are outages, not answers, and are left out too.

### 2. Privacy guard

The command refuses to write anywhere inside the repo except under `data/`. Real sentences never
go into `tests/`, specs or examples. The tests for this feature use made-up sentences only.

### 3. `tests/test_extract.py`

`UTTERANCES=<file>` scores that file instead of `tests/utterances.yaml`. The check that the shipped
file has 30 cases still reads the shipped file. An empty file skips the paid test.

## What was used to build it

Only what the repo holds: the schema in `api/db.py`, the case format in `tests/utterances.yaml`,
and the `extractions` columns from open PR 1. No real sentences were read or copied.

## Acceptance

- A sentence whose events stand becomes a case expecting exactly what was logged, and the
  accuracy test's own scorer passes it against those events and fails it against a changed one.
- A correction case lists the corrected entry in `recent` and expects `replaces_id` to point at it.
- A sentence corrected later goes to `review` with the corrected values; an undone one goes to
  `needs_expectation`; a low-confidence one goes to `review`.
- `recent` holds at most 5 events, newest first, without ones undone before the sentence.
- Imported events and API notes are skipped and counted.
- With an `extractions` table, failed calls appear in `needs_expectation`; provider errors do not.
- The written file loads as an utterances file; writing into `tests/`, the repo root or `specs/`
  is refused; `data/` and paths outside the repo are allowed.
- Tests: `tests/test_cases.py` (made-up sentences). The other offline tests still pass.
