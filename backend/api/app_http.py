"""App FastAPI: lifespan, handler de Admin API fora do ar, CORS, token opcional da API e middleware de observabilidade (mesma ordem de antes)."""

from __future__ import annotations

import hmac
import logging
import os
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import requests
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from backend import observability

from backend import tracing  # loaded by nucleo after load_dotenv (nucleo is imported first)
from . import nucleo

logger = logging.getLogger("torre")

# ── App ───────────────────────────────────────────────────────────────────────
@asynccontextmanager
async def _lifespan(_app):
    # Langfuse probe + auth_check start when the SERVER starts (background thread, never inside
    # a turn), not when the module is imported: importing backend.api opens no connection.
    tracing.warm_up()
    yield


app = FastAPI(title="Torre Atlas Control Plane API", version="3.2.1", lifespan=_lifespan,
              dependencies=[Depends(nucleo._validate_atlas_path_params)])


@app.exception_handler(requests.RequestException)
async def _atlas_unavailable(request: Request, exc: requests.RequestException):
    """Atlas Admin API 5xx/timeout/connection errors: sanitized 502, never a bare 500."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    logger.warning("Atlas Admin API falhou path=%s status=%s err=%s", request.url.path, status, type(exc).__name__)
    detail = (f"Atlas Admin API respondeu HTTP {status}." if status else "Atlas Admin API não respondeu a tempo.")
    return JSONResponse(status_code=502, content={"detail": detail + " Tente novamente em instantes; nenhum dado foi alterado."})

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv(
        "CORS_ORIGINS", "http://localhost:5290,http://127.0.0.1:5290"
    ).split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Conversation-Id"],
)


# ── Auth ──────────────────────────────────────────────────────────────────────
# The server holds real Atlas API keys and Mongo credentials; every /api/* route
# can trigger billable/destructive actions (scale, index, explain, delete chat
# history). CORS only stops browsers — a direct HTTP client bypasses it entirely.
# If API_AUTH_TOKEN is set, all /api requests must present it; unset preserves
# today's local-dev behavior.
_API_AUTH_TOKEN = os.getenv("API_AUTH_TOKEN", "")

@app.middleware("http")
async def _require_api_token(request, call_next):
    public_operational_paths = {"/api/health", "/health/live"}
    protected_path = request.url.path.startswith("/api") or request.url.path == "/metrics"
    if (
        _API_AUTH_TOKEN
        and protected_path
        and request.url.path not in public_operational_paths
    ):
        supplied = request.headers.get("authorization", "")
        if not hmac.compare_digest(supplied, f"Bearer {_API_AUTH_TOKEN}"):
            return Response(status_code=401, content="Unauthorized")
    return await call_next(request)


@app.middleware("http")
async def _request_observability(request: Request, call_next):
    """request_id on every response + per-route latency/error counters at /api/metrics."""
    request_id = request.headers.get("x-request-id") or uuid4().hex[:16]
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        observability.metrics.observe(request.url.path, 500, (time.perf_counter() - start) * 1000)
        logger.exception("unhandled error request_id=%s path=%s", request_id, request.url.path)
        raise
    elapsed_ms = (time.perf_counter() - start) * 1000
    observability.metrics.observe(request.url.path, response.status_code, elapsed_ms)
    response.headers["X-Request-Id"] = request_id
    return response
