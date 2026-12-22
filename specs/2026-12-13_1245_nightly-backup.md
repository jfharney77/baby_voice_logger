# Nightly backup of the database

- **Spec written:** 2026-12-13 12:45 America/New_York
- **Idea id:** baby_voice_logger-1213-2 (approved by John on 2026-12-13)
- **Status:** approved, built on a pull request

## Problem

The whole log lives in one SQLite file on the Railway volume. Data surviving a redeploy has been
confirmed, but nothing protects it from a bad write, a mistaken bulk delete, a damaged file, or the
volume itself going away. The only copy today is the CSV export, which someone has to remember to
download, and which drops what the database keeps for later evaluation work (deleted rows,
`replaces_id`, `batch_id`, `created_at`).

## Current behavior

- `api/config.py` puts the database at `<volume>/events.db` on Railway, `data/events.db` locally.
- `GET /export` returns the live, non-deleted events as CSV. Nothing runs on a schedule.
- `/health` reports the database path and whether it is on the volume.

## Proposed change

### 1. `api/backup.py`

- `make_backup(db_path, folder, now, keep)`: copy the database with SQLite's own backup call
  (consistent while the app writes), run `PRAGMA integrity_check` on the copy, write it under a
  `.partial` name and rename it into place, then delete all but the newest `keep` copies.
  Copies are named for the household date and time they were taken:
  `events-2026-12-14_0400.db`. Other files in the folder are left alone.
- `due(folder, now, at)`: true once today's backup time has passed and no copy has been taken since
  then. Because it asks "since then", a restart, redeploy or sleeping service still gets its copy
  when it next runs.
- `NightlyBackup`: a daemon thread started from the app's lifespan that checks every 10 minutes
  and makes the copy when due. Failures are printed to the log and shown in `/health`; they never
  stop the app.
- `download_latest(url, token)`: fetch the deployed app's newest copy to this computer.

### 2. Settings

| variable | default | meaning |
|---|---|---|
| `BACKUP_DIR` | `backups` next to the database (`/data/backups` on Railway) | where copies go |
| `BACKUP_KEEP` | 14 | how many copies to keep; 0 turns the nightly copy off |
| `BACKUP_AT` | `04:00` | household time after which the night's copy is made |

### 3. Endpoints (token required)

- `GET /backups`: the copies, newest first, with `keep` and `at`.
- `POST /backups`: make a copy now.
- `GET /backups/{name}`: download one. Only names matching the backup pattern are served, so the
  route cannot reach any other file.

`/health` (open, as now) adds `last_backup` (time of the newest copy, or null) and `backup_error`
(the last failure, or null). It shows no file names.

### 4. Command

`uv run voice-logger-backup` copies the local database. `uv run voice-logger-backup --from-server`
downloads the deployed app's newest copy into `data/backups-from-server/` (git-ignored), which is
the off-volume copy.

## What this does not cover

Copies on the same volume do not survive the volume being deleted. The off-volume copy needs
someone to run `--from-server` (or download from `/backups`). An automatic off-site copy would
need an outside storage account and is left out.

## Acceptance

- A copy holds the same events as the database, is named for the time taken, and no `.partial`
  file is left behind.
- Only the newest `BACKUP_KEEP` copies remain; unrelated files are untouched.
- Not due before `BACKUP_AT`; due after it until a copy is taken; a copy taken earlier in the
  night does not count; a late wake still makes the copy.
- The running app makes the copy on its own; `BACKUP_KEEP=0` starts no timer.
- The three endpoints refuse requests without the token; download serves only backup names.
- `--from-server` fetches the newest copy and reports a wrong token plainly.
- Tests: `tests/test_backup.py`. The other offline tests still pass.
