"""python -m backend.api: local development server (same as the old `if __name__` block)."""

import os

import uvicorn

# Local-only by design — holds real Atlas/Mongo credentials. Override via
# API_HOST if you know what you're doing (see API_AUTH_TOKEN in .env.example).
uvicorn.run("backend.api:app", host=os.getenv("API_HOST", "127.0.0.1"), port=8000, reload=True)
