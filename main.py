"""Entry point for hosting (Railway starts the app with `uvicorn main:app`).

On your own computer, use `uv run voice-logger` instead.
"""

from api.main import create_app

app = create_app()
