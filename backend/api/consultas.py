"""Explain e criação de índice com travas de URI, namespace, chaves e filtro; custo."""

from __future__ import annotations

import logging
import os
import re
from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel, Field
from backend.cluster_identity import cluster_hosts
from backend.atlas_client import AtlasClient, create_index_direct

from . import app_http, nucleo, rotas_status

logger = logging.getLogger("torre")

# project_id/cluster_name are REQUIRED: optional fields would let a caller
# bypass _assert_uri_targets simply by omitting them.
class IndexBody(BaseModel):
    namespace: str = Field(..., min_length=3, max_length=255)
    index_keys: list[dict[str, int | str]] = Field(..., min_length=1, max_length=10)
    project_id: str = Field(..., min_length=1, max_length=64, pattern=nucleo.PROJECT_ID_PATTERN)
    cluster_name: str = Field(..., min_length=1, max_length=64, pattern=nucleo.CLUSTER_NAME_PATTERN)

class ExplainBody(BaseModel):
    namespace: str = Field(..., min_length=3, max_length=255)
    filter: dict = Field(default_factory=dict)
    # sort/limit of the captured find: a filter alone does not show whether an index serves the sort
    sort: Optional[dict] = Field(default=None, max_length=10)
    limit: Optional[int] = Field(default=None, ge=1, le=100)
    project_id: str = Field(..., min_length=1, max_length=64, pattern=nucleo.PROJECT_ID_PATTERN)
    cluster_name: str = Field(..., min_length=1, max_length=64, pattern=nucleo.CLUSTER_NAME_PATTERN)


def _assert_uri_targets(project_id: Optional[str], cluster_name: Optional[str]):
    """409 if MONGODB_URI points to a different cluster than the one selected in
    the UI — otherwise the index/explain would silently run on the wrong cluster."""
    if not (nucleo._uri_is_configured() and project_id and cluster_name):
        raise HTTPException(
            status_code=503,
            detail="Não foi possível validar o cluster-alvo da operação.",
        )
    try:
        cluster = nucleo.get_client().get_cluster(project_id, cluster_name)
    except Exception:
        logger.exception("get_cluster failed project_id=%s cluster=%s", project_id, cluster_name)
        raise HTTPException(
            status_code=503,
            detail="Atlas Admin API indisponível; operação recusada por segurança.",
        )
    if not cluster_hosts(cluster):
        raise HTTPException(
            status_code=503,
            detail="Atlas não retornou o endereço do cluster; operação recusada por segurança.",
        )
    if not nucleo._uri_targets(cluster):
        raise HTTPException(status_code=409, detail=(
            f"MONGODB_URI aponta para outro cluster — a ação seria executada fora de "
            f"'{cluster_name}'. Ajuste o MONGODB_URI no .env do servidor."))


_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_-]{1,63}\.[A-Za-z0-9_-]{1,120}$")
_PROTECTED_DATABASES = {"admin", "config", "local"}


def _assert_namespace_is_safe(namespace: str):
    if not _NAMESPACE_RE.fullmatch(namespace):
        raise HTTPException(status_code=400, detail="Namespace deve usar o formato database.collection.")
    database = namespace.split(".", 1)[0].lower()
    if database in _PROTECTED_DATABASES:
        raise HTTPException(status_code=403, detail=f"Database protegido: {database}")


_INDEX_FIELD_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_-]*)(?:\.[A-Za-z_][A-Za-z0-9_-]*)*$")
_INDEX_DIRECTIONS = {1, -1, "1", "-1", "hashed", "2dsphere", "text"}


def _assert_index_keys_are_safe(index_keys: list[dict[str, int | str]]):
    for key in index_keys:
        if len(key) != 1:
            raise HTTPException(status_code=400, detail="Cada chave de índice deve conter exatamente um campo.")
        field, direction = next(iter(key.items()))
        if not _INDEX_FIELD_RE.fullmatch(field):
            raise HTTPException(status_code=400, detail="Campo de índice inválido.")
        if direction not in _INDEX_DIRECTIONS:
            raise HTTPException(status_code=400, detail="Direção/tipo de índice inválido.")


_UNSAFE_FILTER_OPERATORS = {"$where", "$function", "$accumulator", "$expr"}

def _assert_filter_is_safe(value):
    """Rejects filters using $where/$function/$accumulator/$expr — these run
    attacker-supplied JavaScript/expressions server-side."""
    if isinstance(value, dict):
        for k, v in value.items():
            if k in _UNSAFE_FILTER_OPERATORS:
                raise HTTPException(status_code=400, detail=f"Operador não permitido: {k}")
            _assert_filter_is_safe(v)
    elif isinstance(value, list):
        for item in value:
            _assert_filter_is_safe(item)


def _plan_stages(node, out=None):
    """All stages of a winning plan, depth-first (classic engine and SBE `queryPlan`)."""
    out = [] if out is None else out
    if isinstance(node, dict):
        if node.get("stage"):
            out.append(node)
        for key in ("queryPlan", "inputStage", "outerStage", "innerStage"):
            _plan_stages(node.get(key), out)
        for child in node.get("inputStages") or []:
            _plan_stages(child, out)
    return out


def summarize_explain(plan: dict) -> dict:
    """Explain output -> what the Profiler shows. The index is looked up in the WHOLE plan:
    SORT/FETCH/PROJECTION on top of an IXSCAN is still an indexed plan."""
    exe = plan.get("executionStats", {})
    stages = _plan_stages(plan.get("queryPlanner", {}).get("winningPlan", {}))
    names = [st["stage"] for st in stages]
    indexes = [st["indexName"] for st in stages if st.get("indexName")]
    return {
        "stage": " → ".join(names) or "—",
        "docs_examined": exe.get("totalDocsExamined", "—"),
        "keys_examined": exe.get("totalKeysExamined", "—"),
        "n_returned": exe.get("nReturned", "—"),
        "exec_ms": exe.get("executionTimeMillis", "—"),
        "index_used": ", ".join(dict.fromkeys(indexes)) or ("COLLSCAN (sem índice)" if "COLLSCAN" in names else "—"),
    }


@app_http.app.post("/api/explain")
def explain_query(body: ExplainBody):
    """Runs a real explain('executionStats') via pymongo and returns the exact command it ran."""
    uri = os.getenv("MONGODB_URI", "")
    if not uri:
        raise HTTPException(status_code=400, detail="MONGODB_URI não configurado no servidor.")
    _assert_uri_targets(body.project_id, body.cluster_name)
    _assert_namespace_is_safe(body.namespace)
    _assert_filter_is_safe(body.filter)
    if body.sort:
        _assert_index_keys_are_safe([{k: v} for k, v in body.sort.items()])
        if any(v not in (1, -1) for v in body.sort.values()):
            raise HTTPException(status_code=400, detail="sort aceita só 1 ou -1.")
    parts = body.namespace.split(".", 1)
    db_name, coll = parts[0], (parts[1] if len(parts) > 1 else parts[0])
    find = {"find": coll, "filter": body.filter}
    if body.sort:
        find["sort"] = body.sort
    if body.limit:
        find["limit"] = body.limit
    find["maxTimeMS"] = 10000
    try:
        plan = rotas_status._mongo(uri)[db_name].command("explain", find, verbosity="executionStats")
    except Exception as e:
        # Driver errors can carry hostnames/URIs: log server-side, sanitize for the client.
        logger.warning("explain falhou namespace=%s err=%s", body.namespace, type(e).__name__)
        raise HTTPException(status_code=502, detail="Explain falhou no cluster (filtro inválido, prazo de 10 s ou permissão). Revise o filtro e tente novamente.")
    # `command` is what the driver sent (db.runCommand form): the UI shows it as is.
    return {**summarize_explain(plan), "database": db_name,
            "command": {"explain": find, "verbosity": "executionStats"}}


@app_http.app.post("/api/index")
def create_index(body: IndexBody):
    uri = os.getenv("MONGODB_URI", "")
    if not uri:
        raise HTTPException(status_code=400, detail="MONGODB_URI não configurado no servidor.")
    _assert_uri_targets(body.project_id, body.cluster_name)
    _assert_namespace_is_safe(body.namespace)
    _assert_index_keys_are_safe(body.index_keys)
    return create_index_direct(uri, body.namespace, body.index_keys)


# ── Cost / estimate ───────────────────────────────────────────────────────────
@app_http.app.get("/api/cost")
def cost(tier: str):
    return AtlasClient.estimate_cost(tier, nucleo.USD_BRL)
