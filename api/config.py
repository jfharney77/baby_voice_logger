"""All settings come from environment variables (or a local .env file)."""

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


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
    persistent: bool = True  # False when deployed without a volume, so data dies on redeploy
    max_logs_per_hour: int = 120  # cost guard on calls to the AI model
    remote_url: str = ""  # laptop only: the deployed app the MCP server and import command talk to
    remote_token: str = ""


PROVIDERS = {
    # provider: (environment variables holding its key, model variable, default model)
    "anthropic": (("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"), "CLAUDE_MODEL", "claude-opus-5-5"),
    "openai": (("OPENAI_API_KEY",), "OPENAI_MODEL", "gpt-5-mini"),
    "openrouter": (("OPENROUTER_API_KEY",), "OPENROUTER_MODEL", "openai/gpt-5-mini"),
}


def has_api_key(provider: str) -> bool:
    return any(os.environ.get(name) for name in PROVIDERS[provider][0])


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
        persistent=not on_railway or bool(volume) or bool(os.environ.get("DB_PATH")),
        max_logs_per_hour=int(os.environ.get("MAX_LOGS_PER_HOUR") or 120),
        remote_url=(os.environ.get("VOICE_LOGGER_URL") or "").strip().rstrip("/"),
        remote_token=(os.environ.get("VOICE_LOGGER_TOKEN") or "").strip(),
    )

