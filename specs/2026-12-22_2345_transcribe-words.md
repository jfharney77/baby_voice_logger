# Help transcription hear the baby's name and the family's medicines

- **Spec written:** 2026-12-22 23:45 America/New_York
- **Idea id:** baby_voice_logger-1218-3
- **Status:** built on local branch `claude/transcribe-words`, not pushed

## Problem

On iPhones the page records audio and `POST /transcribe` turns it into text. The speech-to-text
model is sent one fixed hint (`HINT` in `api/transcribe.py`) about ounces, sides and diapers. It
knows nothing about this household: an unusual baby name, or medicines such as "gripe water" or
"Mylicon", come back misspelled or as sound-alikes, and the extraction model then stores the
wrong `med_name`. Meds are logged only as said, so the spelling matters.

## Current behavior

- `transcribe()` always sends `prompt=HINT`.
- Silence often makes the model echo the hint; that echo is dropped.
- Browser speech recognition (desktop Chrome) takes no vocabulary hints that browsers honour.

## Proposed change

1. **`TRANSCRIBE_WORDS`** (new setting, comma-separated): names to listen for, such as the
   baby's name and medicines the family uses. Set in Railway's Variables tab, so no name lands in
   the public repo. `Settings.transcribe_words`.
2. **Logged medicine names:** `db.medicine_names()` returns the names already in the log
   (not deleted), most recently given first, one spelling per name ignoring case, up to 15. So a
   medicine typed once with the right spelling is heard correctly from then on, with no setup.
3. **The prompt:** `hint(words)` is `HINT` followed by `Names: Juniper, gripe water.`.
   `household_words()` merges the sources in order (setting first, then logged medicines),
   drops blanks and repeats ignoring case, trims each to 40 characters and keeps at most 20, so
   the prompt stays well under the model's prompt limit.
4. **Echo check:** an answer that is the full prompt, the bare hint, or just the names list
   counts as silence, as before.

## Constraints kept

- **Meds only as said:** this changes only how audio is spelled into text; the extraction prompt
  and its rules are untouched. `PROMPT_VERSION` does not change.
- **Privacy:** real names live only in the Railway variable and the household database. Tests use
  made-up names.

## Out of scope

- Desktop Chrome's built-in speech recognition (it ignores grammar hints). Typed corrections there
  still work as before.
- Passing the names to the extraction model; that would change the model's context and need the
  accuracy test re-run on each provider.
- A page to edit the word list.

## Acceptance

1. With `TRANSCRIBE_WORDS=Juniper,Tylenol` and "Gripe water" logged, a recording is transcribed
   with `Names: Juniper, Tylenol, Gripe water.` after the hint.
2. Deleted medicine entries are not used.
3. An echoed prompt or names list returns no text.
4. Offline tests pass: `uv run pytest --ignore=tests/test_extract.py` (new file
   `tests/test_transcribe_words.py`; the fake transcriber in `tests/test_deploy.py` now accepts
   `words`).

## Not checked

Whether `openai/gpt-4o-mini-transcribe` actually spells a given name better with it in the prompt.
That needs a real recording on the phone after deploying.
