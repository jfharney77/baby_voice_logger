# Voice Logger

A webpage with one big button for logging baby care by voice. A caregiver says "fed 4 ounces,
left side, 2:10"; the app turns the sentence into structured events, stores them in SQLite, and
exposes them to Claude through an MCP server for questions like "is she sleeping longer this week?".
One household, self-hosted. The original spec is `03-voice-logger-SPEC.md`.

## Status (2026-11-30)

- **Built and working:** voice and typed logging, undo, spoken corrections, per-entry delete,
  low-confidence warning, CSV export, weekly summary (markdown and PDF), MCP server, login,
  health check, import command, phone home-screen files, "since last" status strip and its MCP
  tool (spec: `specs/2026-12-03_1654_since-last-status.md`), with a "Next side" box: the other
  side from the last breast feed that named one (spec: `specs/2026-12-23_0015_next-side.md`).
- **Who logged it:** each entry records the "Logging as" name set on the phone
  (spec: `specs/2026-12-22_2334_caregiver.md`).
- **Deployed:** on Railway from the `main` branch of a public GitHub repo, with the database on a
  volume. Data surviving a redeploy has been confirmed.
- **Done on the laptop:** its log is imported into the hosted app, and `.env` points the MCP server
  at the hosted app.
- **Confirmed on an iPhone (2026-12-01):** record-and-upload mode, built because iPhone Safari's
  speech recognition only hears the first session per page load.
- **Spending limits:** set on both the OpenRouter key and Railway.
- **Nightly backup:** a copy of the database every night on the volume, 14 kept
  (spec: `specs/2026-12-13_1245_nightly-backup.md`).
- **Not built:** any fine-tuning.
- **Data volume:** very small so far, a handful of real entries. The app has not yet been used for a
  full night.

## How a voice log becomes an event

1. **Speech to text** happens in one of two places. In desktop Chrome the browser does it (Web
   Speech API) and the server only receives the transcript. On iPhones, and browsers without speech
   recognition, the page records the audio and `POST /transcribe` (`api/transcribe.py`) turns it into
   text with a speech-to-text model (`openai/gpt-4o-mini-transcribe` through OpenRouter by default,
   `TRANSCRIBE_MODEL` to change). Its prompt lists the household's own names, from `TRANSCRIBE_WORDS`
   (comma-separated: the baby's name, medicines) and the medicine names already logged, so they are
   spelled as the family spells them (spec: `specs/2026-12-22_2345_transcribe-words.md`). The audio is not stored. `?mic=record` or `?mic=browser` on the
   address forces a mode; `?debug=1` lists each microphone step on the page. Typed text skips this step.
2. **`POST /log`** sends the transcript to one LLM call (`api/extract.py`) with:
   - a fixed system prompt (`SYSTEM_PROMPT`) holding the event types, time rules, and correction rules;
   - a user message with the current time in the household timezone, the 5 most recently logged
     events as JSON (with ids), and the utterance;
   - one tool, `record_event(events: Event[])`, whose JSON schema is in `api/schema.py`.
3. **Validation:** the tool arguments are checked with Pydantic (`ExtractedEvent`). Invalid output is
   rejected with a message to the user; nothing is saved.
4. **Future times:** `api/times.py` moves any event timed more than 5 minutes ahead back to the
   most recent past reading of that clock time (12 hours back first, unless the sentence said AM,
   PM, morning, night and so on; then 24 hours). More than a day ahead is refused. The response
   has `"moved": true` and the page says "That time hadn't come yet". The row stores only the
   moved time; nothing records that it was moved.
5. **Storage:** valid events are written to SQLite and a short read-back line is returned
   ("Bottle, 4 oz, 2:10 AM"). An Undo button is offered for 10 seconds.

**One-tap buttons:** Wet, Dirty, Both, Asleep and Awake under the talk button call `POST /quick`,
which saves the event as of now with no model call and no hourly limit. These rows have
`raw_utterance` "(button) <kind>", confidence 1.0, explicit `wet` and `dirty`, and a `batch_id`
starting `tap-`. They are not model output and must be left out of any evaluation or training set.

The model is the only non-deterministic step. Everything after it (statistics, summary, MCP tools)
is plain code over the stored events.

### Event schema

What the model returns, per event (flat fields; unused ones are omitted):

- `type`: `feed`, `diaper`, `sleep_start`, `sleep_end`, `pump`, `med`, or `note`
- `at`: ISO 8601 time with UTC offset
- `confidence`: 0 to 1
- `replaces_id`: only for corrections, the id of the recent event being replaced
- `method` (`breast`/`bottle`), `side` (`L`/`R`/`both`), `oz`, `minutes`, `wet`, `dirty`,
  `med_name`, `dose_text`, `note`

What is stored, per row in the `events` table: `id`, `batch_id` (one per utterance), `type`, `at`,
`at_utc`, `details` (JSON, the nested form of the fields above), `raw_utterance` (the transcript
exactly as heard), `confidence`, `replaces_id`, `created_at`, `deleted_at`, `caregiver` (the
"Logging as" name set on the phone, NULL when none; a label, not a login). Columns added after
the first release are listed in `db.ADDED_COLUMNS`, and `db.init()` adds them to older files.

Every `/log` request that reaches the model also leaves one row in the `extractions` table, whether
it saved anything or not: `utterance`, `input_source` (`speech`, `recording`, `typed`, sent by the
page), `transcribe_model` (recordings only), `provider`, `model`, `effort`, `prompt_version`,
`context` (the full message the model was shown), `arguments` (its raw tool arguments, JSON),
`outcome` (`saved`, `no_events`, `invalid`, `extraction_error`, `provider_error`, `future_time`), `error` (the
message the caregiver saw), `latency_ms`, and `batch_id` (links a `saved` row to its events). Spec:
`specs/2026-12-01_2302_extraction-provenance.md`.

### Providers and measured results

- Three interchangeable providers: Anthropic, OpenAI, OpenRouter. One prompt and one tool schema
  serve all three. The live deployment uses OpenRouter with `openai/gpt-5-mini`.
- `REASONING_EFFORT` controls how much the model thinks per request (default `low`).
- **Accuracy:** 30 of 30 on `tests/utterances.yaml` with `openai/gpt-5-mini` at `low` effort. That set
  was written by hand alongside the prompt, so it is not an independent measure. No other model has
  been run against it.
- **Latency:** the spec's target is under 3 seconds from voice to confirmation. Timed calls (two
  sentences per setting): about 9 to 13 seconds at default effort, 2.8 and 4.0 seconds at `low`,
  1.3 and 1.4 seconds at `minimal`. At `minimal`, one of the two came back wrong (an amount was
  dropped and a duration invented). So the current setup is right at the target, and the faster
  setting is not accurate enough.
- **Cost guard:** at most `MAX_LOGS_PER_HOUR` model calls (default 120).

## Data that exists, for evaluation or training

Facts about what the app records today, relevant to any fine-tuning or evaluation work:

- **Input and output pairs:** every saved event keeps `raw_utterance` next to the structured result,
  and `batch_id` groups the events one utterance produced.
- **Human correction signal:** a spoken correction ("no, the right side") inserts a new event with
  `replaces_id` pointing at the one it fixes; the old row is kept with `deleted_at` set. Undo and the
  Delete button also set `deleted_at` instead of removing rows. So the database retains what the
  model first produced and what the caregiver changed it to. A deleted row does not say why it was
  deleted (wrong extraction, misheard speech, or a change of mind).
- **Confidence:** the model's own 0 to 1 score per event. Below 0.7 the page shows "Not sure I got that".
- **Hand-written test set:** `tests/utterances.yaml`, 30 cases with a fixed "now", optional prior
  events, and expected events. `tests/test_extract.py` scores any configured provider against it.
- **Provenance and failures:** the `extractions` table (above) records, per model call, which
  provider, model, effort and prompt version ran, the exact context sent, the raw tool arguments,
  the latency, and how it ended. Failed calls and calls with nothing to log are kept there too.
  Read it through `GET /api/extractions` (token; `outcome`, `since`, `limit` filters).
  `prompt_version` is a hash of the system prompt and tool schema, so it changes on its own.
  Events logged before this table existed, imported events and API notes have no row.
- **Not recorded:** audio (in record-and-upload mode it passes through the server but is not kept);
  requests stopped by the app's own hourly limit; failed transcriptions.
- **Where the data lives:** real entries are in SQLite on the Railway volume (reachable through
  `GET /api/events` with the token, or the CSV export). The laptop has its own separate file under
  `data/`. Both are git-ignored and must stay out of the public repo.
- **Speech recognition errors are upstream of the model:** mishearings such as "Spread 8 oz" for a
  feed, or "for ounces" for "four ounces", come from the browser's speech-to-text. The prompt
  handles some sound-alikes; the transcript is all the model sees.
- **Real sentences as test cases:** `uv run voice-logger-cases` (`api/cases.py`) reads a database
  file (local, a backup, or `--from-server` for the hosted app's newest nightly copy) and writes
  `data/real_utterances.yaml` in the shape of `tests/utterances.yaml`: `cases` (events that still
  stand, expected as logged, so they catch a regression, not the old model's mistakes), `review`
  (corrected later, low confidence, or a correction whose rebuilt context lacks its target), and
  `needs_expectation` (undone or deleted, and calls that saved nothing when the `extractions` table
  exists). Context is rebuilt from `created_at` and row order. It refuses to write inside the repo
  except under `data/`. Score with `UTTERANCES=data/real_utterances.yaml uv run pytest
  tests/test_extract.py -s`. Spec: `specs/2026-12-13_1250_real-sentence-cases.md`.

## Commands

- Run the app locally: `uv run voice-logger`, then open http://localhost:8000 in Chrome
- Offline tests (what CI runs): `uv run pytest --ignore=tests/test_extract.py`
  (plain `uv run pytest` also runs the paid accuracy test when a key is set)
- Extraction accuracy on the 30 utterances (calls the configured provider, costs credit):
  `uv run pytest tests/test_extract.py -s`
- Weekly summary as markdown and PDF, written to `summaries/`: `uv run voice-logger-summary`
  (`--start` and `--end`, YYYY-MM-DD, for any range of up to 366 days; the page and
  `/summary.pdf?start=&end=` do the same; spec: `specs/2026-12-22_2355_summary-range.md`)
- Back up the database now: `uv run voice-logger-backup`; fetch the hosted app's newest nightly
  copy to `data/backups-from-server/`: `uv run voice-logger-backup --from-server`
- Real logged sentences as test cases, written to `data/real_utterances.yaml` (git-ignored):
  `uv run voice-logger-cases` (`--from-server` reads the hosted app's newest backup)
- Copy the laptop log to the hosted app (needs `VOICE_LOGGER_URL` and `VOICE_LOGGER_TOKEN`):
  `uv run voice-logger-import`
- MCP server over stdio (Claude Code starts it from `.mcp.json`): `uv run voice-logger-mcp`

## Layout

- `api/config.py`: settings from environment variables or `.env` (`PORT`, `HOST`, `DB_PATH`,
  `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `OPENROUTER_API_KEY`, `LLM_PROVIDER`, `CLAUDE_MODEL`,
  `OPENAI_MODEL`, `OPENROUTER_MODEL`, `REASONING_EFFORT`, `MAX_LOGS_PER_HOUR`, `VOICE_LOGGER_URL`,
  `VOICE_LOGGER_TOKEN`, `APP_TOKEN`, `APP_TZ`, `TRANSCRIBE_MODEL`, `TRANSCRIBE_WORDS`)
- `api/schema.py`: Pydantic event models and the `record_event` tool schema
- `api/extract.py`: the system prompt and the Anthropic, OpenAI and OpenRouter calls
- `api/transcribe.py`: speech to text for uploaded recordings (OpenRouter or OpenAI key; Claude has none)
- `api/db.py`: SQLite storage (`events`, and `extractions`: one row per model call)
- `api/main.py`: FastAPI routes (`/`, `/login`, `/health`, `/log`, `/undo`, `/events`, `/api/events`,
  `/api/extractions`, `/caregivers`, `/api/notes`, `/api/import`, `/summary.pdf`, `/export`, `/transcribe`) and the read-back line
- `api/store.py`: `LocalStore` (SQLite file) and `RemoteStore` (hosted app over https); stats,
  summary and MCP server read through one of these
- `api/stats.py`: daily totals, sleep pairing, longest night stretch, week comparison, time
  between feeds (start to start; feeds under 30 minutes apart are one; gaps over 12 hours left
  out; spec: `specs/2026-12-23_0025_feed-gaps.md`), and
  `since_last` (latest feed, side, diaper, pump, each medicine, asleep or awake), which the page's
  status strip reads through `GET /since-last` and Claude through the `since_last` MCP tool
- `api/summary.py`: summary markdown for a week or any date range, and its PDF
- `api/importer.py`: the import command
- `api/cases.py`: turns logged sentences into extraction test cases
- `api/backup.py`: nightly database copies (the app's timer, `voice-logger-backup`, and the
  `GET /backups`, `POST /backups`, `GET /backups/{name}` routes in `main.py` use it)
- `main.py`: `app` for hosting; Railway's builder starts FastAPI projects with `uvicorn main:app`
- `mcp_server/server.py`: MCP tools (`get_events`, `daily_totals`, `longest_sleep_stretch`,
  `compare_weeks`, `since_last`, `summary`, `unmatched_sleep_logs`, `feed_gaps`, `add_note`) and the `baby://summary/this-week` resource
- `web/`: plain HTML and JavaScript, no build step
- `tests/utterances.yaml`: the 30 sample utterances with expected events

Stack: Python 3.13, `uv`, FastAPI, SQLite, Pydantic, the `anthropic` and `openai` SDKs, `mcp` 2.x.
About 2,000 lines of code.

## Hosting on Railway

- There is no `railway.json`: Railway deprecated config-as-code and new services cannot use it.
  The start command is auto-detected from `main.py`; the health check path (`/health`) is set in the
  service's settings.
- `APP_TOKEN` is required when hosted; the app refuses to start without it. Only `/health`,
  `/login`, the manifest and the icons are open.
- The database must be inside the volume (mounted at `/data`). Leave `DB_PATH` unset, or set it to
  the absolute path `/data/events.db`; a relative path lands on the container's temporary disk and
  is erased on every redeploy. `/health` reports the database path, the volume path, and
  `"persistent": false` when the file is outside the volume.
- Nightly backups go to `backups/` next to the database (`/data/backups` on the volume), taken
  after `BACKUP_AT` (default `04:00` household time), newest `BACKUP_KEEP` kept (default 14, 0 turns
  them off), `BACKUP_DIR` to move them. `/health` shows `last_backup` and `backup_error`. They are
  on the same volume as the database, so they do not survive losing the volume; `--from-server`
  is the off-volume copy.
- Every push to `main` redeploys. Secrets go in Railway's Variables tab, never in a committed file.
  The repo is public.
- CI gate: `.github/workflows/tests.yml` runs the offline tests on every push to `main` and every
  pull request, with no secrets and provider keys set empty. With **Wait for CI** on in the
  service's settings, Railway holds each deploy until it passes and skips the deploy if it fails.
  Keep the push trigger free of path filters: Railway lets a skipped workflow through.
  `tests/test_ci.py` checks this.

## Constraints

- **No medical interpretation.** Summaries and MCP answers report numbers and patterns only, never
  whether something is normal or concerning.
- **Meds are logged only as said.** Never suggest, convert, or calculate a dose.
- **Privacy.** This is one family's data about an infant. It stays in the household's own database;
  nothing real goes into the repo, test files, or examples.
- **Push-to-talk only.** No always-listening mode.
- **Plain frontend.** HTML and JavaScript with no build step.

## Rules that are easy to break

- Undo and corrections are soft deletes (`deleted_at`). A correction inserts a new event with
  `replaces_id` and hides the old one; undoing the correction brings the old one back.
- The model returns flat fields; `ExtractedEvent.details()` nests them into the stored `details` object.
- Sleep is a `sleep_start` paired with the next `sleep_end`; unpaired logs and stretches over 16
  hours are left out of sleep numbers. `stats.sleep_problems()` names each one; `/log` returns
  `warnings` when a new asleep follows one never ended, or an awake has no asleep before it, and
  saves the entry anyway (spec: `specs/2026-12-23_0005_unended-sleep.md`). A night is sleeps beginning 6 PM to 6 AM.
- Event times are stored in `APP_TZ` with a UTC offset, plus `at_utc` for sorting.
- All providers share one prompt and one tool schema; a change to either needs the accuracy test
  re-run on each provider in use.
- Claude Opus 5.5 rejects forced `tool_choice`, so the prompt asks for the tool call and the code
  checks one came back. The OpenAI path forces the call; the OpenRouter path does not, because some
  models there reject it.
- The MCP server is on `mcp` 2.x (`MCPServer`, not `FastMCP`). Raise `ToolError` for bad arguments;
  any other exception reaches Claude as a generic message. It must never print to stdout.
- iPhone Safari: a second speech-recognition session in the same page load opens the microphone
  but never hears speech, so iPhones use record-and-upload instead. The microphone can only be
  started directly from a tap. Read-back defaults to off there.
- A recorded log makes two paid calls (transcribe, then extract), each with its own hourly limit.
