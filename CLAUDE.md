# Voice Logger

Speak a baby-care event ("fed 4 ounces, left side, 2:10"), get a structured log in SQLite.
The full spec is `03-voice-logger-SPEC.md`. Weekend 1 (log by voice on the laptop) and Weekend 2 (MCP server, weekly summary) are built;
Weekend 3 (Railway, phone) is not started.

## Commands

- Run the app: `uv run voice-logger`, then open http://localhost:8000 in Chrome
- Offline tests: `uv run pytest tests/test_api.py tests/test_stats.py` (plain `uv run pytest` also runs the paid accuracy test when a key is set)
- Weekly summary as markdown and PDF, written to `summaries/`: `uv run voice-logger-summary`
- MCP server over stdio (Claude Code starts it from `.mcp.json`): `uv run voice-logger-mcp`
- Extraction accuracy on the 30 utterances (calls the configured provider, needs its API key): `uv run pytest tests/test_extract.py -s`

## Layout

- `api/config.py`: settings from environment variables or `.env` (`PORT`, `HOST`, `DB_PATH`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `OPENROUTER_API_KEY`, `LLM_PROVIDER`, `CLAUDE_MODEL`, `OPENAI_MODEL`, `OPENROUTER_MODEL`, `REASONING_EFFORT`, `APP_TOKEN`, `APP_TZ`)
- `api/schema.py`: Pydantic event models and the `record_event` tool schema
- `api/extract.py`: the Claude, OpenAI and OpenRouter calls and their shared system prompt
- `api/db.py`: SQLite storage
- `api/main.py`: FastAPI routes (`/`, `/log`, `/undo`, `/events`, `/summary.pdf`, `/summary.md`, `/export.csv`) and the read-back summary
- `api/stats.py`: daily totals, sleep pairing, longest night stretch, week comparison
- `api/summary.py`: weekly summary markdown and its PDF
- `mcp_server/server.py`: MCP tools (`get_events`, `daily_totals`, `longest_sleep_stretch`, `compare_weeks`, `add_note`) and the `baby://summary/this-week` resource
- `web/`: plain HTML and JavaScript, no build step
- `tests/utterances.yaml`: the 30 sample utterances with expected events

## Rules that are easy to break

- Meds are logged only as said. Never suggest, convert, or calculate a dose.
- Summaries report numbers and patterns only, never whether something is normal or concerning.
- Undo and corrections are soft deletes (`deleted_at`). A correction inserts a new event with
  `replaces_id` and hides the old one; undoing the correction brings the old one back.
- Claude returns flat fields; `ExtractedEvent.details()` nests them into the stored `details` object.
- Sleep is a `sleep_start` paired with the next `sleep_end`; unpaired logs and stretches over 16 hours are left out of sleep numbers. A night is sleeps beginning 6 PM to 6 AM.
- The MCP server is on `mcp` 2.x (`MCPServer`, not `FastMCP`). Raise `ToolError` for bad arguments; any other exception reaches Claude as a generic message.
- The MCP server must never print to stdout; stdio is its transport.
- Event times are stored in `APP_TZ` with a UTC offset, plus `at_utc` for sorting.
- Claude Opus 5.5 rejects forced `tool_choice`, so the prompt asks for the tool call and the code checks one came back. The OpenAI path forces the call; the OpenRouter path does not, because some models there reject it.
- All providers share one prompt and one tool schema; a change to either needs the accuracy test re-run on each provider in use.
