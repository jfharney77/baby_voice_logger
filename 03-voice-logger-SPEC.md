# SPEC — Project C: 3am Voice Logger + Baby-Data MCP Server

**One line:** A webpage (laptop first, phone later) where you say "fed 4 ounces, left side, 2:10" with a baby in your arms. It turns speech into structured logs and exposes them to Claude through an MCP server, so you can ask "is she sleeping longer this week?"

**Why:** It's useful immediately, starting tonight. It also teaches three current agentic skills: tool use for structured extraction, voice UX, and building your own MCP server.

---

## Goals
- A logging webpage with one big button: speak, hear or see confirmation, done. It runs first in Chrome on a laptop; phone access is a later, separate step.
- Claude extracts structured events from messy speech, including relative times ("twenty minutes ago") and corrections ("no, the right side").
- Local storage you own (SQLite), with CSV export.
- An MCP server so Claude Desktop or Claude Code can query and summarize the data.
- A weekly summary you can show at pediatrician visits.

## Non-goals
- Medical interpretation. Summaries report patterns and numbers only, never "this is normal" or "this is concerning."
- Multi-family accounts or cloud sync in v1. One household, self-hosted.
- Always-listening wake word. Push-to-talk only.

## Event schema
```json
{
  "type": "feed | diaper | sleep_start | sleep_end | pump | med | note",
  "at": "2026-11-24T02:10:00-05:00",
  "details": {
    "feed": {"method": "breast|bottle", "side": "L|R|both", "oz": 4, "minutes": 15},
    "diaper": {"wet": true, "dirty": false},
    "med": {"name": "...", "dose_text": "as given by user"}
  },
  "raw_utterance": "fed four ounces left side ten past two",
  "confidence": 0.92
}
```
Meds are logged **only as said**. The app never suggests or calculates doses.

## Architecture
```
Phone PWA ──(push-to-talk)──► STT ──► /log API ──► Claude (tool: record_event)
    ▲                                    │                       │
    └──── spoken/visual confirm ◄────────┘◄── validated event ◄──┘
                                         ▼
                                    events.db (SQLite)
                                         ▲
                               MCP server (stdio) ◄── Claude Desktop / Code
```

- **Frontend:** a single webpage served by the backend at `http://localhost:8000`, using plain HTML and JavaScript with no build tools. Dark mode, giant button, readable one-handed. Phase 2 adds a manifest so the page can be added to a phone's home screen.
- **STT:** v1 uses the browser's Web Speech API in **desktop Chrome**, which has the best support. Browsers allow the microphone on `localhost` without https, so no certificates are needed in phase 1. Fallback is to record audio and transcribe it on the backend.
- **Extraction:** Claude with one tool, `record_event(events: Event[])`, so the schema is enforced. The system prompt includes the current time and the last 5 events, which makes corrections ("actually, the right side") and "same as last time" work.
- **Confirmation:** read back a short summary ("Bottle, 4 oz, 2:10 AM"). An "undo" button is always visible for 10 seconds.
- **Backend:** FastAPI and SQLite, running on your laptop. Start it with one command (`uv run voice-logger`).
- **Railway-ready from day one:** even in phase 1, the app reads its settings from environment variables, so deploying later means no code rewrites:
  - `PORT`: the port to listen on (default `8000` locally; Railway sets its own)
  - `DB_PATH`: where the SQLite file lives (default `./data/events.db` locally; `/data/events.db` on Railway)
  - `ANTHROPIC_API_KEY`: from a local `.env` file (git-ignored) or Railway variables
  - `APP_TOKEN`: login token (optional locally, **required** on Railway)
  - `APP_TZ`: your timezone, `America/New_York`, so "2:10 AM" means your 2:10 AM and not the server's (Railway servers run on UTC)

### Phase 2: deploy to Railway (only after the laptop version works)
Railway gives the app an always-on https address, which phone browsers require for microphone access, and it works even when your laptop is off.

**Railway setup checklist**
1. **Code on GitHub:** push the repo to a private GitHub repo and connect it to a new Railway project. Every push to `main` redeploys automatically.
2. **Start command:** add a `railway.json` (or Procfile) that starts the server on `0.0.0.0:$PORT`. Have Claude Code check Railway's current docs for how it builds Python and `uv` projects.
3. **Volume (critical):** add a Railway volume mounted at `/data` and set `DB_PATH=/data/events.db`. **Without a volume, every deploy erases your logs.**
4. **Variables:** set `ANTHROPIC_API_KEY`, `APP_TOKEN` (a long random string), `APP_TZ`, and `DB_PATH` in Railway's Variables tab. Never commit them.
5. **Domain:** generate a Railway domain (https is automatic) and open it on your phone.
6. **Health check:** add a `/health` endpoint and point Railway's health check at it.
7. **Login:** every page and API call requires `APP_TOKEN`. Enter it once on the phone and store it in a cookie so you aren't typing it at 3am.
8. **Backups:** a daily job (or a `/export` button) that downloads all events as CSV, so you have a copy that doesn't live only on Railway.
9. **Cost guard:** set a usage limit in Railway billing, and cap Claude calls per hour in the app.

**Moving your laptop data:** a one-time `import` command that uploads your laptop's `events.db` (or CSV) to the Railway app.

**MCP server after deploying:** the database now lives on Railway, so the MCP server on your laptop can't open the file directly. Switch it to call the app's API over https with `APP_TOKEN`; the tools stay the same.

**Phone:** add the home-screen manifest and icon, and test speech recognition in your phone's browser. iOS Safari support varies, so the audio-upload fallback may be needed.

## MCP server
Built with the official MCP Python SDK. Tools:
| Tool | Description |
|---|---|
| `get_events(type?, since?, until?)` | raw events |
| `daily_totals(date_range)` | feeds, oz, diapers, total sleep per day |
| `longest_sleep_stretch(date_range)` | per night |
| `compare_weeks(week_a, week_b)` | deltas on totals |
| `add_note(text, at?)` | write access, limited to notes only |

Resource: `baby://summary/this-week`, a markdown weekly summary.

## Milestones
**Weekend 1: log by voice on the laptop**
- [ ] FastAPI with SQLite and the event schema
- [ ] `/log` endpoint with Claude tool-use extraction, plus tests built from 30 sample utterances, including messy ones
- [ ] Webpage at `localhost:8000` with a push-to-talk button, confirmation, and undo (Chrome)
- [ ] A typed-text box as a backup to the microphone
- [ ] Use it for real that night from the laptop

**Weekend 2: talk to your data**
- [ ] MCP server with the tools above
- [ ] Connect it to Claude Desktop or Claude Code and ask 5 real questions
- [ ] Weekly summary export (markdown → PDF)

**Weekend 3: deploy to Railway and use it on your phone**
- [ ] Required login token, `/health` endpoint, `railway.json`
- [ ] Push to GitHub and create the Railway project with a volume at `/data` and the variables set
- [ ] Generate the Railway domain; confirm logs survive a redeploy (log something, redeploy, check it's still there)
- [ ] Import laptop data
- [ ] Home-screen manifest and icon; test the microphone on your phone; add the audio-upload fallback if needed
- [ ] Switch the MCP server to call the Railway API
- [ ] CSV backup export

**Stretch**
- [ ] Streaming, interruptible voice (realtime speech in and out) so there's no screen at all
- [ ] Apple Shortcuts or Siri trigger that posts to `/log`

## Acceptance criteria
- At least 90% of the 30-utterance test set extracts correctly, including relative times and corrections.
- On the laptop in Chrome, voice to confirmation takes under 3 seconds.
- The app starts with one command and needs no certificates or accounts in phase 1.
- Undo works and is tested.
- On Railway: data survives a redeploy, every request without the token is rejected, and times display in `APP_TZ`.
- The MCP server works from Claude Desktop with no code changes beyond config.

## Repo layout
```
voice-logger/
  CLAUDE.md
  api/  main.py extract.py db.py schema.py
  web/  index.html app.js          (manifest.json added in phase 2)
  railway.json  .env.example       (.env itself is git-ignored)
  mcp_server/  server.py
  tests/  utterances.yaml test_extract.py
```

## Kickoff prompt
> Read SPEC.md. Implement Weekend 1: a FastAPI backend with SQLite using the event schema, and a `/log` endpoint that sends the transcript plus the current time and last 5 events to Claude with a single `record_event` tool and validates the result with Pydantic. Create `tests/utterances.yaml` with 30 realistic, messy utterances (relative times, corrections, both sides, "same as last time") and a test that reports accuracy. Build a single webpage in `web/`, served by FastAPI at `http://localhost:8000`, with one large push-to-talk button using the Web Speech API in desktop Chrome, a typed-text backup box, a confirmation line, and a 10-second undo. Keep the frontend plain HTML/JS with no build step. The app should start with one command. Read all settings (PORT, DB_PATH, ANTHROPIC_API_KEY, APP_TOKEN, APP_TZ) from environment variables with local defaults and a `.env.example`, because I'll deploy to Railway later. Don't do any phone, https, or Railway work yet. I'm new to web development, so explain how to run it in plain steps when you're done.

## Kickoff prompt: Weekend 3 (Railway)
> Read SPEC.md, "Phase 2: deploy to Railway". First check Railway's current docs for deploying a Python/uv FastAPI app, volumes, and health checks, and tell me anything in the spec that's out of date. Then: make `APP_TOKEN` required with a login page that sets a cookie, add `/health`, add `railway.json` that starts on `0.0.0.0:$PORT`, add an `import` command for my laptop database, add a CSV `/export`, and switch the MCP server to call the API with the token. Then walk me step by step, in plain language, through creating the Railway project, adding the volume at `/data`, setting the variables, and generating the domain. Finish by having me test that data survives a redeploy.

## Open questions
- Railway plan: check which plan your account is on and that it includes volumes.
- Import history from an existing tracking app's CSV export?
