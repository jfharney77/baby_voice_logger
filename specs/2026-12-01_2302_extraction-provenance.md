# Record what produced each extraction, and keep failed utterances

- **Spec written:** 2026-12-01 23:02 America/New_York
- **Idea id:** baby_voice_logger-1201-1 (approved by John on 2026-12-01)
- **Status:** approved, being implemented on a pull request

## Problem

Every saved event keeps the transcript it came from (`raw_utterance`), which makes the
events table a usable source of input and output pairs for evaluating or fine-tuning the
extraction step. Two things make that data much weaker than it could be:

1. **Nothing says what produced a row.** The provider, model, reasoning effort and prompt
   are all read from environment variables at request time and then forgotten. After a
   model or prompt change, old and new rows look the same, so a comparison between models
   or prompt versions cannot be made from real data. Latency per call, which the spec's
   3 second target depends on, is not recorded either.
2. **Failures leave no trace.** When the model refuses, returns no tool call, returns
   arguments that fail validation, or finds nothing to log, `POST /log` answers 422 and
   nothing is written. The cases most worth studying are exactly the ones thrown away.

The context the model was shown (the "current time" line and the 5 recent events) is also
not stored, so a real utterance cannot be replayed against a new model or prompt exactly as
it was first seen. CLAUDE.md lists all of these under "Not recorded".

## Current behavior

- `api/main.py`, `log()`: reads the 5 most recent events, calls `extractor(text, now, recent,
  model=..., provider=..., effort=...)`. On `ExtractionError` it raises 422, on
  `ProviderError` it raises the provider's status, on an empty list it raises 422
  "Didn't hear anything to log." Only on success does it call `db.insert_batch`.
- `api/extract.py`, `extract_events()`: builds the user message with `_context()`, calls the
  provider, validates the tool arguments with `ExtractedEvents`, and quietly drops any
  `replaces_id` the model was not shown. The context string and the raw tool arguments are
  local variables and are discarded.
- `api/db.py`: one table, `events`. Its columns hold the outcome but not the inputs to the
  model call or the settings used.
- `web/app.js`, `sendLog(text)`: posts `{text}` to `/log`. It is called from three places
  (typed box, browser speech recognition, record-and-upload), but `/log` cannot tell which,
  so the server does not know whether a transcript came from the browser, from the
  server's speech-to-text model, or from the keyboard.

## Proposed change

Add one row per model call to a new `extractions` table, written whether the call worked
or not. Events link to it through the `batch_id` they already have.

### 1. New table `extractions`

```sql
CREATE TABLE IF NOT EXISTS extractions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at       TEXT NOT NULL,   -- UTC, when the call finished
    utterance        TEXT NOT NULL,   -- exactly what was sent, same as events.raw_utterance
    input_source     TEXT,            -- 'speech', 'recording', 'typed', or NULL if the page didn't say
    transcribe_model TEXT,            -- speech-to-text model, only when input_source is 'recording'
    provider         TEXT NOT NULL,   -- 'anthropic', 'openai' or 'openrouter'
    model            TEXT NOT NULL,
    effort           TEXT NOT NULL,   -- REASONING_EFFORT as used
    prompt_version   TEXT NOT NULL,   -- see below
    context          TEXT,            -- the full user message the model was shown
    arguments        TEXT,            -- the raw record_event arguments as JSON, when the model returned any
    outcome          TEXT NOT NULL,   -- 'saved', 'no_events', 'invalid', 'extraction_error', 'provider_error'
    error            TEXT,            -- the message shown to the caregiver, for any outcome but 'saved'
    latency_ms       INTEGER NOT NULL,
    batch_id         TEXT             -- events.batch_id of what was saved; NULL unless outcome is 'saved'
);
CREATE INDEX IF NOT EXISTS extractions_batch ON extractions (batch_id);
CREATE INDEX IF NOT EXISTS extractions_created ON extractions (created_at);
```

Outcomes:

| outcome | when |
|---|---|
| `saved` | events were validated and written |
| `no_events` | the model called the tool with an empty list |
| `invalid` | the tool arguments failed Pydantic validation |
| `extraction_error` | any other `ExtractionError`: refusal, no tool call, cut off, unparseable JSON |
| `provider_error` | `ProviderError`: bad key, unknown model, rate limit, network |

Calls stopped by the app's own hourly limit (`MAX_LOGS_PER_HOUR`) never reach a model and
are not recorded. Failed transcriptions produce no text and are not recorded.

### 2. Prompt version

`api/extract.py` gets a constant `PROMPT_VERSION`: the first 12 hex characters of the
SHA-256 of `SYSTEM_PROMPT` plus `RECORD_EVENT_TOOL` serialised with sorted keys. It changes
by itself whenever the prompt or the tool schema changes, so nobody has to remember to bump
it. Rows with the same value were produced with the same instructions.

### 3. Capturing context and raw arguments

`extract_events()` takes an optional `trace: dict | None = None`. When given, it sets
`trace["context"]` to the user message before calling the provider and
`trace["arguments"]` to the raw tool arguments as soon as they come back, before
validation. It also sets `trace["invalid"] = True` when validation fails. The return value
and the errors raised are unchanged, so callers that do not pass `trace` (the accuracy test,
the fakes in the offline tests) keep working.

### 4. Input source

`LogRequest` gets an optional `source: Literal["speech", "recording", "typed"] | None`.
`web/app.js` passes it from each of its three callers of `sendLog`. When the source is
`recording`, the server records the speech-to-text model it is configured to use
(`api/transcribe.py` gets a small `transcription_model(provider)` helper so the rule for
choosing the model lives in one place). Old pages that don't send `source` still work and
store NULL.

### 5. Writing the row

`log()` in `api/main.py` times the extractor call with `time.monotonic()` and writes one
`extractions` row in every branch above, then raises or returns as it does today. For
`saved`, the row and the events are written in the same SQLite transaction
(`db.insert_batch` gains an optional `extraction` argument) so one cannot exist without the
other. The HTTP responses to the page do not change.

### 6. Reading it back

`GET /api/extractions` (token required, like `/api/events`) returns rows newest first with
optional `outcome`, `since` and `limit` (default 100, at most 1000) query parameters. The
`context` and `arguments` columns are returned parsed: `arguments` as JSON, `context` as the
string it was. This is the export path for evaluation work; it is not added to the MCP
server, whose tools are about the baby, not the app.

## Data and schema changes, and existing records

- `db.init()` already runs `CREATE TABLE IF NOT EXISTS`, so adding the new table to
  `SCHEMA` creates it on the next start, on Railway and on the laptop, with no separate
  migration step. The `events` table is not altered.
- Existing events keep working unchanged. They have no `extractions` row, and nothing is
  back-filled: the model, prompt and context they were made with are not known, and a
  guessed value would be worse than none. A join on `batch_id` simply finds nothing for them.
- Imported events (`/api/import`) and notes added through the API or MCP server did not come
  from a model call and get no `extractions` row.
- Undo, corrections and deletes are unchanged. An undone batch keeps its `extractions` row,
  which is useful: it pairs what the model produced with the caregiver taking it back.

## Privacy

The new columns hold the same kind of data the events table already holds (the utterance,
and recent events inside `context`). Everything stays in the household's own SQLite file.
Audio is still never stored. Test fixtures use invented data only.

## Tests

Added to `tests/test_api.py` (offline, no API key):

- A successful log writes one `saved` row with provider, model, effort, `PROMPT_VERSION`,
  a latency, the context the extractor reported, and the same `batch_id` as the events.
- An `ExtractionError` writes an `extraction_error` row with the utterance and the error
  message, and no events.
- A `ProviderError` writes a `provider_error` row.
- An empty event list writes a `no_events` row.
- `source` is stored, and `recording` also stores the transcription model.
- `/api/extractions` needs the token, returns newest first, and filters by outcome.
- A database created with the old schema and holding events opens with the new table
  added and its events untouched.
- `extract_events` with a fake OpenAI-style client fills `trace` with the context and raw
  arguments, including when validation fails (and then the row is `invalid`).
- `PROMPT_VERSION` is 12 hex characters and stable across imports.

The paid accuracy test (`tests/test_extract.py`) is not affected: the prompt and the tool
schema do not change, so it does not need re-running for this change.

## Acceptance criteria

1. Every `/log` request that reaches the model leaves exactly one `extractions` row, whether
   it succeeded or failed.
2. Every event saved through `/log` can be joined to the row that produced it by `batch_id`,
   and that row names the provider, model, effort, prompt version and input source.
3. A failed utterance can be read back through `/api/extractions` with its text, outcome
   and the message the caregiver saw.
4. The page behaves exactly as before: same responses, same messages, same undo.
5. The existing database upgrades itself on start with no manual step and no change to
   existing rows.
6. The offline test suite passes.
7. CLAUDE.md's "Not recorded" list is updated to match.
