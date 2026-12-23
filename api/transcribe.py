"""Speech to text on the server, for phones whose browser can't do it reliably.

The page records a few seconds of audio and uploads it; this turns it into text,
which then goes through the same /log path as typed text. Transcription uses the
OpenRouter or OpenAI key. Claude has no speech-to-text, so a Claude-only setup
can't use this.
"""

import os

import openai

from .extract import KEY_NAMES, OPENROUTER_URL, PROVIDER_NAMES, ProviderError

# provider: default model. Override with TRANSCRIBE_MODEL.
DEFAULT_MODELS = {"openrouter": "openai/gpt-4o-mini-transcribe", "openai": "gpt-4o-mini-transcribe"}
# Words the caregiver is likely to say; steers the model toward "four ounces" over "for ounces".
HINT = "Baby care log. Fed 4 ounces, left side, at 2:10. Wet diaper. Dirty diaper. Asleep. Awake. Pumped 3 ounces."
# The household's own words (the baby's name, medicines) go after the hint. Kept short:
# transcription prompts are cut off past a couple of hundred tokens.
MAX_WORDS = 20
MAX_WORD_CHARS = 40
# What browsers record, and the file name ending each needs for the service to recognise it.
EXTENSIONS = {"audio/mp4": "m4a", "audio/aac": "m4a", "audio/webm": "webm", "audio/ogg": "ogg", "audio/wav": "wav", "audio/mpeg": "mp3"}
MAX_BYTES = 4 * 1024 * 1024  # a minute of phone audio is well under 1 MB


def transcription_provider(preferred: str) -> str | None:
    """The provider to transcribe with: the one in use if it can, else any other with a key."""
    for name in (preferred, "openrouter", "openai"):
        if name in DEFAULT_MODELS and os.environ.get(KEY_NAMES[name]):
            return name
    return None


def transcription_model(provider: str) -> str:
    """The speech-to-text model used with `provider`: TRANSCRIBE_MODEL, or that provider's default."""
    return os.environ.get("TRANSCRIBE_MODEL") or DEFAULT_MODELS[provider]


def household_words(*sources) -> list[str]:
    """Names to listen for, from each source in order: duplicates (ignoring case) and blanks
    dropped, each trimmed to MAX_WORD_CHARS, at most MAX_WORDS in all."""
    words: list[str] = []
    seen: set[str] = set()
    for source in sources:
        for word in source:
            word = " ".join(str(word).split())[:MAX_WORD_CHARS].strip()
            if word and word.lower() not in seen:
                seen.add(word.lower())
                words.append(word)
    return words[:MAX_WORDS]


def hint(words=()) -> str:
    """The prompt sent with a recording: the fixed hint, then the household's own names."""
    words = household_words(words)
    return f"{HINT} Names: {', '.join(words)}." if words else HINT


def transcribe(audio: bytes, content_type: str, *, provider: str, words=(), model: str | None = None, client=None) -> str:
    """Text heard in `audio`. `words` are names the household uses (the baby's, medicines'),
    passed to the model so it spells them as the family does. Raises ProviderError with a
    message safe to show."""
    kind = content_type.split(";")[0].strip().lower()
    extension = EXTENSIONS.get(kind)
    if extension is None:
        raise ProviderError(415, "This browser records audio in a format the app can't read. Type below instead.")
    model = model or transcription_model(provider)
    prompt = hint(words)
    name, key = PROVIDER_NAMES[provider], KEY_NAMES[provider]
    try:
        if client is None:
            if provider == "openrouter":
                client = openai.OpenAI(base_url=OPENROUTER_URL, api_key=os.environ.get(key) or "", timeout=30.0, max_retries=1)
            else:
                client = openai.OpenAI(timeout=30.0, max_retries=1)
        result = client.audio.transcriptions.create(
            model=model, file=(f"speech.{extension}", audio, kind), language="en", prompt=prompt
        )
    except openai.AuthenticationError:
        raise ProviderError(500, f"The {name} API key is wrong. Check {key}.")
    except openai.NotFoundError:
        raise ProviderError(500, f"{name} doesn't know the transcription model '{model}'. Check TRANSCRIBE_MODEL.")
    except openai.RateLimitError:
        raise ProviderError(429, f"{name} is rate limited or out of credit right now. Try again in a minute.")
    except openai.APIStatusError as err:
        raise ProviderError(502, f"{name} couldn't transcribe that ({err.status_code}). Try again, or type below.")
    except openai.APIConnectionError:
        raise ProviderError(502, f"Couldn't reach {name}. Check the internet connection.")
    except openai.OpenAIError:
        raise ProviderError(500, f"No {name} API key found. Set {key}.")
    text = (getattr(result, "text", "") or "").strip()
    # With silence, these models tend to echo the hint back instead of returning nothing.
    if text in (HINT, prompt) or (words and text.rstrip(".") == prompt[len(HINT):].strip().rstrip(".")):
        return ""
    return text
