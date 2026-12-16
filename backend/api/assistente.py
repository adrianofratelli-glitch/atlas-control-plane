"""Análise, chat do assistente (escopo, recuperação de IA, snapshot), relatório PDF, conversas; por último o router do assistente MCP."""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Literal, Optional
from uuid import uuid4

from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from backend.atlas_client import AtlasClient
from backend.ai_agent import generate_pdf_report

from . import app_http, nucleo

logger = logging.getLogger("torre")

# ── AI: analysis (stream) and chat (stream) ───────────────────────────────────
class AnalyzeBody(BaseModel):
    project_id: str = Field(..., min_length=1, max_length=64, pattern=nucleo.PROJECT_ID_PATTERN)
    cluster_name: str = Field(..., min_length=1, max_length=64, pattern=nucleo.CLUSTER_NAME_PATTERN)

async def _mcp_text_response(messages, project_id, cluster_name, *, mode="chat", conversation_id=None):
    """Compatibility text streams use the same MCP runtime as the assistant."""
    from backend.assistant_api import AssistantBody, assistant
    body = AssistantBody(session_id=uuid4().hex, project_id=project_id or "",
                         cluster_name=cluster_name or "", messages=messages,
                         conversation_id=conversation_id, mode=mode)
    response = await assistant(body)
    async def text():
        async for frame in response.body_iterator:
            if isinstance(frame, bytes):
                frame = frame.decode()
            for line in frame.splitlines():
                event = json.loads(line)
                if event["type"] == "text":
                    yield event["text"]
                elif event["type"] == "error":
                    yield "\n\n" + event["message"]
    return StreamingResponse(text(), media_type="text/plain", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app_http.app.post("/api/analyze")
async def analyze(body: AnalyzeBody):
    return await _mcp_text_response([{"role": "user", "content": "Gere relatório técnico de performance e capacidade com evidências MCP, distinguindo fatos, hipóteses e dados ausentes."}],
                                    body.project_id, body.cluster_name, mode="report")


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=12_000)


class ChatBody(BaseModel):
    messages: list[ChatMessage] = Field(..., min_length=1, max_length=16)
    project_id: Optional[str] = Field(default=None, max_length=64, pattern=nucleo.PROJECT_ID_PATTERN)
    cluster_name: Optional[str] = Field(default=None, max_length=64, pattern=nucleo.CLUSTER_NAME_PATTERN)
    conversation_id: Optional[str] = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]*$")


_OUT_OF_SCOPE_PATTERNS = (
    "temperatura", "previsao do tempo", "previsão do tempo", "clima hoje",
    "placar", "resultado do jogo", "receita culinaria", "receita culinária",
    "horoscopo", "horóscopo",
)


def _is_obviously_out_of_scope(text: str) -> bool:
    normalized = " ".join(text.lower().split())
    return any(pattern in normalized for pattern in _OUT_OF_SCOPE_PATTERNS)


def _scope_redirect() -> str:
    return (
        "Essa solicitação está fora do papel da Torre. Posso ajudar com clusters MongoDB Atlas, "
        "métricas de CPU/memória/IOPS, Performance Advisor, Query Profiler, custo, health score "
        "e recomendações de sizing baseadas nos dados disponíveis."
    )


def _with_ai_recovery(message: str) -> str:
    return (
        message
        + "\n\nEnquanto o modelo se recupera, os painéis de Overview, Health Score, "
        "Performance Advisor, Query Profiler, FinOps e Scale continuam disponíveis "
        "com os dados determinísticos da Atlas Admin API."
    )

_chat_db_ready = False

def _ensure_chat_db(uri: str):
    """Ensures the history collection's indexes exist, once per process."""
    global _chat_db_ready
    if not _chat_db_ready:
        from backend.chat_memory import init_db
        init_db(uri)
        _chat_db_ready = True


# Atlas snapshot cache for /api/chat: 4 Atlas calls per chat turn is pure
# latency, and a stable snapshot lets the dynamic system block hit Anthropic's
# prompt cache across turns. Keyed per cluster, short TTL keeps data fresh.
_CHAT_SNAPSHOT_TTL = 150.0   # seconds (~2.5 min)
_chat_snapshots: dict = {}   # (project_id, cluster_name) -> (expires, (full_c, pa, sq, meas))


def _chat_cluster_snapshot(client: AtlasClient, project_id: str, cluster_name: str) -> tuple:
    key = (project_id, cluster_name)
    hit = _chat_snapshots.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    pid = client.get_primary(project_id, cluster_name)
    full_c = client.get_cluster(project_id, cluster_name)
    pa = client.get_suggested_indexes(project_id, pid) if pid else {}
    sq = client.get_slow_queries(project_id, pid) if pid else {}
    meas = client.get_measurements(project_id, pid) if pid else {}
    snapshot = (full_c, pa, sq, meas)
    _chat_snapshots[key] = (time.monotonic() + _CHAT_SNAPSHOT_TTL, snapshot)
    return snapshot


@app_http.app.post("/api/chat")
async def chat(body: ChatBody):
    messages = [message.model_dump() for message in body.messages]
    if _is_obviously_out_of_scope(messages[-1]["content"]):
        return StreamingResponse(iter([_scope_redirect()]), media_type="text/plain")
    return await _mcp_text_response(messages, body.project_id, body.cluster_name,
                                    conversation_id=body.conversation_id)


# ── Analysis PDF report (MongoDB branding, Markdown fallback) ─────────────────
class ReportBody(BaseModel):
    cluster_name: str = Field(..., min_length=1, max_length=64, pattern=nucleo.CLUSTER_NAME_PATTERN)
    analysis: str = Field(..., min_length=1, max_length=100_000)
    health_score: Optional[int] = Field(default=None, ge=0, le=100)
    health_issues: Optional[list[str]] = Field(default=None, max_length=50)

@app_http.app.post("/api/report")
def report(body: ReportBody):
    data, mime, ext = generate_pdf_report(
        body.cluster_name, body.analysis, body.health_score, body.health_issues
    )
    return Response(
        content=data, media_type=mime,
        headers={"Content-Disposition": f'attachment; filename="torre-{body.cluster_name}.{ext}"'},
    )


# ── Chat history (Atlas persistence, optional) ────────────────────────────────
def _mongo_or_400():
    uri = os.getenv("MONGODB_URI", "")
    if not uri:
        raise HTTPException(status_code=400, detail="MONGODB_URI não configurado.")
    return uri

_MONGO_DOWN = "Cluster do MONGODB_URI inacessível (pausado ou IP fora da access list)."

@app_http.app.get("/api/chat/conversations")
def conversations(q: str = ""):
    uri = _mongo_or_400()
    from backend.chat_memory import list_conversations, search_conversations
    try:
        rows = search_conversations(uri, q) if q else list_conversations(uri, limit=25)
    except Exception:
        raise HTTPException(status_code=503, detail=_MONGO_DOWN)
    return {"conversations": [
        {"id": r["id"], "title": r["title"], "cluster": r.get("cluster", ""),
         "msg_count": r.get("msg_count", 0), "updated_at": str(r.get("updated_at", ""))}
        for r in rows
    ]}

@app_http.app.get("/api/chat/conversations/{conv_id}")
def conversation_messages(conv_id: str):
    uri = _mongo_or_400()
    from backend.chat_memory import load_messages
    try:
        msgs = load_messages(uri, conv_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("load_messages failed conv_id=%s", conv_id)
        raise HTTPException(status_code=503, detail=_MONGO_DOWN)
    return {"messages": [
        {"role": m.get("role"), "content": m.get("content"), "ts": str(m.get("ts", ""))}
        for m in msgs
    ]}

@app_http.app.delete("/api/chat/conversations/{conv_id}")
def delete_conversation_ep(conv_id: str):
    uri = _mongo_or_400()
    from backend.chat_memory import delete_conversation
    try:
        delete_conversation(uri, conv_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("delete_conversation failed conv_id=%s", conv_id)
        raise HTTPException(status_code=503, detail=_MONGO_DOWN)
    return {"ok": True}


# Operational MCP assistant (same authentication and observability middleware).
from backend.assistant_api import router as assistant_router
app_http.app.include_router(assistant_router)
