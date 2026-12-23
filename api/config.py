"""All settings come from environment variables (or a local .env file)."""

import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

# Values typed into a hosting dashboard often pick up stray spaces or quote marks,
# which a .env file would have ignored. Clean them once, here, for every setting.
for _name, _value in list(os.environ.items()):
    if _name.startswith(("RAILWAY_", "VOICE_LOGGER_")) or _name in (
        "APP_TOKEN", "APP_TZ", "DB_PATH", "HOST", "PORT", "LLM_PROVIDER", "REASONING_EFFORT",
        "MAX_LOGS_PER_HOUR", "BACKUP_DIR", "BACKUP_KEEP", "BACKUP_AT",
        "CLAUDE_MODEL", "OPENAI_MODEL", "OPENROUTER_MODEL", "TRANSCRIBE_MODEL", "TRANSCRIBE_WORDS",
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
    ):
        _clean = _value.strip()
        if len(_clean) >= 2 and _clean[0] == _clean[-1] and _clean[0] in "\"'":
            _clean = _clean[1:-1].strip()
        if _clean != _value:
            os.environ[_name] = _clean


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    db_path: Path
    app_token: str
    tz: ZoneInfo
    provider: str  # "anthropic", "openai" or "openrouter"
    model: str
    effort: str  # how hard the model thinks per request; "default" leaves it to the model
    on_railway: bool = False
    persistent: bool = True  # False when hosted with the database outside a volume, so data dies on redeploy
    volume: str = ""  # where the host mounted a volume, if it did
    max_logs_per_hour: int = 120  # cost guard on calls to the AI model
    remote_url: str = ""  # laptop only: the deployed app the MCP server and import command talk to
    remote_token: str = ""
    # Nightly database copies. None means a "backups" folder next to the database, which
    # puts them on the volume when hosted. keep=0 turns the nightly copy off.
    backup_dir: Path | None = None
    backup_keep: int = 14
    backup_at: time = time(4, 0)  # household time
    # Names the speech-to-text model should listen for (the baby's name, medicines), from
    # TRANSCRIBE_WORDS, comma-separated. Medicine names already logged are added on their own.
    transcribe_words: tuple[str, ...] = ()


PROVIDERS = {
    # provider: (environment variables holding its key, model variable, default model)
    "anthropic": (("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"), "CLAUDE_MODEL", "claude-opus-5-5"),
    "openai": (("OPENAI_API_KEY",), "OPENAI_MODEL", "gpt-5-mini"),
    "openrouter": (("OPENROUTER_API_KEY",), "OPENROUTER_MODEL", "openai/gpt-5-mini"),
}


def has_api_key(provider: str) -> bool:
    return any(os.environ.get(name) for name in PROVIDERS[provider][0])


def _with_scheme(url: str) -> str:
    """Accept an address pasted without its https:// prefix."""
    if url and "://" not in url:
        local = url.startswith(("localhost", "127.0.0.1"))
        return ("http://" if local else "https://") + url
    return url


def _clock(value: str, name: str) -> time:
    try:
        hour, minute = value.split(":")
        return time(int(hour), int(minute))
    except ValueError:
        raise SystemExit(f"{name} must be a 24-hour time like 04:00, not '{value}'.") from None


def load_settings() -> Settings:
    # LLM_PROVIDER picks the AI service. If it is unset, use the first one
    # that has a key, in the order above (Claude when none do).
    provider = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    if not provider:
        provider = next((name for name in PROVIDERS if has_api_key(name)), "anthropic")
    if provider not in PROVIDERS:
        raise SystemExit(f"LLM_PROVIDER must be one of {', '.join(PROVIDERS)}, not '{provider}'.")
    _, model_var, default_model = PROVIDERS[provider]
    model = os.environ.get(model_var) or default_model
    # Railway sets these itself. With a volume attached and no DB_PATH, keep the
    # database on the volume so a redeploy does not erase it.
    on_railway = bool(os.environ.get("RAILWAY_ENVIRONMENT_NAME") or os.environ.get("RAILWAY_PROJECT_ID"))
    volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or ""
    if os.environ.get("DB_PATH"):
        db_path = ROOT / os.environ["DB_PATH"]  # a relative path is relative to the project folder
    elif on_railway and volume:
        db_path = Path(volume) / "events.db"
    else:
        db_path = ROOT / "data" / "events.db"
    return Settings(
        host=os.environ.get("HOST") or ("0.0.0.0" if on_railway else "127.0.0.1"),
        port=int(os.environ.get("PORT") or 8000),
        db_path=db_path,
        app_token=os.environ.get("APP_TOKEN") or "",
        tz=ZoneInfo(os.environ.get("APP_TZ") or "America/New_York"),
        provider=provider,
        model=model,
        effort=(os.environ.get("REASONING_EFFORT") or "low").strip().lower(),
        on_railway=on_railway,
        # Hosted data only survives a redeploy if the database file is inside the mounted volume.
        persistent=not on_railway or (bool(volume) and db_path.resolve().is_relative_to(Path(volume).resolve())),
        volume=volume,
        max_logs_per_hour=int(os.environ.get("MAX_LOGS_PER_HOUR") or 120),
        remote_url=_with_scheme((os.environ.get("VOICE_LOGGER_URL") or "").strip().rstrip("/")),
        remote_token=(os.environ.get("VOICE_LOGGER_TOKEN") or "").strip(),
        backup_dir=ROOT / os.environ["BACKUP_DIR"] if os.environ.get("BACKUP_DIR") else None,
        backup_keep=max(0, int(os.environ.get("BACKUP_KEEP") or 14)),
        backup_at=_clock(os.environ.get("BACKUP_AT") or "04:00", "BACKUP_AT"),
        transcribe_words=tuple(w.strip() for w in (os.environ.get("TRANSCRIBE_WORDS") or "").split(",") if w.strip()),
    )

