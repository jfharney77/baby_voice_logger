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
    return Settings(
        host=os.environ.get("HOST") or "127.0.0.1",
        port=int(os.environ.get("PORT") or 8000),
        # A relative DB_PATH is relative to the project folder, wherever the app is started from.
        db_path=ROOT / (os.environ.get("DB_PATH") or "./data/events.db"),
        app_token=os.environ.get("APP_TOKEN") or "",
        tz=ZoneInfo(os.environ.get("APP_TZ") or "America/New_York"),
        provider=provider,
        model=model,
        effort=(os.environ.get("REASONING_EFFORT") or "low").strip().lower(),
    )

