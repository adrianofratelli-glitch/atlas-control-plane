"""Alertas, fatura, Performance Advisor, slow queries, medições, séries, nota de saúde, FinOps, escala e métricas ao vivo."""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from fastapi import HTTPException, Query
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from backend.cluster_insights import collect as collect_insights
from backend.metrics_cache import cache as metrics_cache
from backend.atlas_client import AtlasClient, DEDICATED_TIERS, NVME_TIERS

from . import app_http, nucleo, rotas_status

logger = logging.getLogger("torre")

@app_http.app.get("/api/alerts")
def alerts(project_ids: str = Query("", description="IDs separados por vírgula")):
    client = nucleo.get_client()
    total = 0
    for pid in [p for p in project_ids.split(",") if p]:
        try:
            total += len(client.get_open_alerts(pid))
        except Exception:
            logger.exception("get_open_alerts failed project_id=%s", pid)
    return {"open_alerts": total}


@app_http.app.get("/api/invoice")
def invoice():
    client = nucleo.get_client()
    if not client.org_id:
        return {"amount_usd": None, "status": "unavailable", "reason": "ATLAS_ORG_ID ausente; estimativas não são fatura."}
    inv = client.get_pending_invoice()
    cents = inv.get("amountBilledCents") if inv else None
    return {"amount_usd": cents / 100 if cents is not None else None,
            "status": "available" if cents is not None else "unavailable"}


# ── Performance Advisor / Profiler / Metrics ──────────────────────────────────
def _primary_or_404(client, project_id, cluster_name):
    pid = client.get_primary(project_id, cluster_name)
    if not pid:
        raise HTTPException(status_code=404, detail="Processo primário não encontrado (cluster pausado?).")
    return pid


@app_http.app.get("/api/cluster/{project_id}/{cluster_name}/pa")
def perf_advisor(project_id: str, cluster_name: str):
    client = nucleo.get_client()
    pid = _primary_or_404(client, project_id, cluster_name)
    return client.get_suggested_indexes(project_id, pid)


SLOW_LOG_DEFAULT_LINES = 1000
SLOW_LOG_MAX_LINES = 5000


@app_http.app.get("/api/cluster/{project_id}/{cluster_name}/slow")
def slow_queries(project_id: str, cluster_name: str,
                 limit: int = Query(SLOW_LOG_DEFAULT_LINES, ge=1, le=SLOW_LOG_MAX_LINES)):
    # The raw slow log can reach 20k lines (~12 MB) on the demo cluster; the Profiler only
    # groups shapes, so ask Atlas for the most recent `limit` lines and cap again here in case
    # the API ignores nLogs.
    client = nucleo.get_client()
    pid = _primary_or_404(client, project_id, cluster_name)
    data = client.get_slow_queries(project_id, pid, n_logs=limit) or {}
    rows = data.get("slowQueries") or []
    return {**data, "slowQueries": rows[:limit], "limit": limit, "truncated": len(rows) > limit}


@app_http.app.get("/api/cluster/{project_id}/{cluster_name}/measurements")
def measurements(project_id: str, cluster_name: str):
    client = nucleo.get_client()
    pid = _primary_or_404(client, project_id, cluster_name)
    return client.get_measurements(project_id, pid)


@app_http.app.get("/api/cluster/{project_id}/{cluster_name}/series")
def series(project_id: str, cluster_name: str):
    client = nucleo.get_client()
    pid = _primary_or_404(client, project_id, cluster_name)
    return client.get_measurements_series(project_id, pid)


def _no_grade(reason: str, tip: str) -> dict:
    """Health Score without a grade: the reason goes to the API and to the UI banner (tips[0])."""
    return {"score": None, "grade": "—", "color": "#7fa8bc", "n_pa": 0, "n_sq": 0,
            "components": [], "reason": reason, "issues": [reason],
            "tips": [{"gain": 0, "text": tip}]}


@app_http.app.get("/api/cluster/{project_id}/{cluster_name}/health")
def health(project_id: str, cluster_name: str, status: str = "", mongo_version: str = "0"):
    """Status and version come only from Atlas. The `status`/`mongo_version`
    query parameters are accepted for compatibility and IGNORED: a caller must
    never be able to raise the grade. Without a trustworthy Atlas read there is
    no grade (score None), the same honest answer as a paused cluster."""
    client = nucleo.get_client()
    try:
        cluster = client.get_cluster(project_id, cluster_name) or {}
    except Exception:
        logger.exception("health: get_cluster failed project_id=%s cluster=%s", project_id, cluster_name)
        return _no_grade("Atlas Admin API indisponível — não foi possível ler o estado do cluster.",
                         "Tente de novo em instantes; sem o estado real do Atlas a nota não é calculada.")
    status = "PAUSED" if cluster.get("paused") else str(cluster.get("stateName") or "")
    mongo_version = str(cluster.get("mongoDBVersion") or "")
    if not status or not mongo_version:
        return _no_grade("Atlas não informou o estado ou a versão do cluster.",
                         "Sem estado e versão vindos do Atlas a nota não é calculada; confira o cluster no Atlas.")
    pid = client.get_primary(project_id, cluster_name)
    if not pid:
        # Paused/transitioning cluster: PA and profiler have no process to report
        # on — an honest "no grade" beats scoring 90 on absent data.
        return _no_grade("Cluster pausado ou em transição — sem dados de PA/profiler.",
                         "Retome o cluster para calcular o Health Score — "
                         "pausado, não há processo primário para o Performance Advisor e o profiler avaliarem.")

    n_pa = n_sq = 0
    collscan_shapes = set()
    try:
        n_pa = len(client.get_suggested_indexes(project_id, pid).get("suggestedIndexes", []))
        slow = client.get_slow_queries(project_id, pid).get("slowQueries", [])
        n_sq = len(slow)
        for q in slow:
            try:
                attr = json.loads(q.get("line") or "{}").get("attr", {})
            except Exception:
                attr = {}
            if "COLLSCAN" in str(attr.get("planSummary", "")):
                collscan_shapes.add((q.get("namespace", ""), str(attr.get("type", ""))))
    except Exception:
        logger.exception("health score data gathering failed project_id=%s cluster=%s", project_id, cluster_name)

    try:
        major = int(str(mongo_version).split(".")[0])
    except Exception:
        major = 0

    idx_pen = min(n_pa * 5, 30)
    # Penalize by COLLSCAN shape, not raw log volume — a busy, healthy cluster
    # always has slow-log entries; what hurts is repeated unindexed shapes.
    q_pen = min(len(collscan_shapes) * 10, 30)
    if q_pen == 0 and n_sq > 50:
        q_pen = 5
    ver_pts = 10 if major >= 8 else 5 if major == 7 else 0

    components = [
        {"label": "Status do Cluster", "earned": 20 if status == "IDLE" else 10, "max": 20,
         "detail": "IDLE = estável" if status == "IDLE" else f"Status {status} (em transição)",
         "ok": status == "IDLE"},
        {"label": "Saúde de Índices", "earned": 30 - idx_pen, "max": 30,
         "detail": "Nenhum índice sugerido pelo PA" if n_pa == 0 else f"{n_pa} índice(s) sugerido(s) pelo PA",
         "ok": n_pa == 0},
        {"label": "Saúde de Queries", "earned": 30 - q_pen, "max": 30,
         "detail": (f"{len(collscan_shapes)} shape(s) COLLSCAN em {n_sq} slow queries" if collscan_shapes
                    else f"Volume alto de slow queries ({n_sq}), sem COLLSCAN" if q_pen
                    else f"Sem COLLSCANs ({n_sq} slow queries no log)"),
         "ok": q_pen == 0},
        {"label": "Versão do MongoDB", "earned": ver_pts, "max": 10,
         "detail": f"MongoDB {mongo_version}" + ("" if major >= 8 else
                    " — atualize para 8.0+ (9.0 é a mais recente)" if major == 7 else " — desatualizada (<7)"),
         "ok": major >= 8},
        {"label": "Base", "earned": 10, "max": 10, "detail": "pontuação base", "ok": True},
    ]
    score = sum(c["earned"] for c in components)
    grade = "A" if score >= 90 else "B" if score >= 75 else "C" if score >= 60 else "D" if score >= 40 else "F"
    color = "#00ED64" if score >= 75 else "#FFA500" if score >= 50 else "#FF4444"
    issues = [f"{c['label']}: {c['detail']} (-{c['max'] - c['earned']} pts)"
              for c in components if not c["ok"]]

    tips = []
    if n_pa:
        tips.append({"gain": idx_pen, "text": f"Crie os {n_pa} índice(s) sugeridos no **Performance Advisor** — recupera até +{idx_pen} pts."})
    if collscan_shapes:
        tips.append({"gain": q_pen, "text": f"Elimine os {len(collscan_shapes)} shape(s) COLLSCAN (veja o **Query Profiler**) — recupera até +{q_pen} pts."})
    elif q_pen:
        tips.append({"gain": q_pen, "text": f"Volume alto de slow queries ({n_sq}) — revise no **Query Profiler** para recuperar +{q_pen} pts."})
    if major < 8:
        tips.append({"gain": 10 - ver_pts, "text": f"Atualize o MongoDB {mongo_version} → 8.0+ — recupera +{10 - ver_pts} pts e melhora performance."})
    if status != "IDLE":
        tips.append({"gain": 10, "text": f"Cluster em {status} — a nota volta a +10 pts quando estabilizar em IDLE."})
    if not tips:
        tips.append({"gain": 0, "text": "Cluster já está no topo — nenhuma ação necessária. 🎉"})

    return {"score": score, "grade": grade, "color": color, "n_pa": n_pa, "n_sq": n_sq,
            "components": components, "issues": issues, "tips": tips}


@app_http.app.get("/api/finops")
async def finops():
    # Same reasoning as list_clusters: run the whole synchronous, thread-pooled
    # evaluation off the event loop so the worker isn't blocked waiting on it.
    return await run_in_threadpool(_finops_sync)


def _finops_sync():
    """Evaluates cost efficiency (estimated cost vs. 24h average CPU) per cluster."""
    client = nucleo.get_client()
    try:
        projects = client.get_projects()
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))

    work = []
    for proj in projects:
        try:
            work += [(proj, c) for c in client.get_clusters(proj["id"])]
        except Exception:
            logger.exception("get_clusters failed project_id=%s", proj["id"])
            continue
    work = rotas_status._scope_rows(work, lambda item: nucleo._uri_targets(item[1]))

    def _tier_down(tier: str) -> Optional[str]:
        tiers = NVME_TIERS if tier.endswith("_NVME") else DEDICATED_TIERS
        i = tiers.index(tier) if tier in tiers else -1
        return tiers[i - 1] if i > 0 else None

    def evaluate(item):
        proj, c = item
        try:
            rc = c["replicationSpecs"][0]["regionConfigs"][0]
            tier = rc["electableSpecs"]["instanceSize"]
        except (KeyError, IndexError, TypeError):
            tier = "Free/Shared"
        insight = collect_insights(client, proj["id"], c["name"], tier)
        cost = AtlasClient.estimate_cost(tier, nucleo.USD_BRL)
        down = _tier_down(tier)
        savings = max(0, cost["usd"] - AtlasClient.estimate_cost(down, nucleo.USD_BRL)["usd"]) if insight["action"] == "down" and down else 0
        return {**insight, "project_id": proj["id"], "project": proj["name"],
                "cluster": c["name"], "tier": tier, "cost_usd": cost["usd"], "cost_brl": cost["brl"],
                "savings_usd": savings, "target_tier": down if savings else None}

    # Each cluster needs 3-4 Atlas API calls — sequential would take minutes on a real org
    with ThreadPoolExecutor(max_workers=8) as ex:
        out = list(ex.map(evaluate, work))

    return {"clusters": out, "total_usd": sum(c["cost_usd"] for c in out),
            "potential_savings_usd": sum(c["savings_usd"] for c in out)}


@app_http.app.get("/api/cluster/{project_id}/{cluster_name}/scaling")
def scaling(project_id: str, cluster_name: str, tier: Optional[str] = Query(None, max_length=32)):
    client = nucleo.get_client()
    if not tier:  # the UI always sends it; API callers may omit it and get the cluster's own tier
        try:
            tier = client.get_cluster(project_id, cluster_name)["replicationSpecs"][0]["regionConfigs"][0]["electableSpecs"]["instanceSize"]
        except Exception:  # noqa: BLE001 — collect_insights reports the Atlas failure itself
            tier = None
    insight = metrics_cache.get((nucleo._client_credentials_key(), "scaling", project_id, cluster_name, tier), 60,
        lambda: collect_insights(client, project_id, cluster_name, tier))
    # Keep the existing UI contract, but use worst-node CPU and avoid false OK.
    snapshot = next((n.get("snapshot", {}) for n in insight["nodes"] if n.get("role") == "REPLICA_PRIMARY"), {})
    metrics = {**snapshot, "cpu_p95_24h": insight["worst_node_p95"], "cpu_avg_24h": insight["cpu"],
               "conn_pct": round(snapshot.get("connections", 0) / AtlasClient.TIER_CONN_LIMIT.get(tier, 1500) * 100, 1)}
    return {**insight, "tier": tier, "headline": insight["verdict"],
            "severity": "high" if insight["action"] == "up" else "med" if insight["action"] in ("unknown", "investigate") else "low",
            "metrics": metrics if snapshot and "error" not in snapshot else None}



@app_http.app.get("/api/cluster/{project_id}/{cluster_name}/live")
def live_metrics(project_id: str, cluster_name: str, tier: str):
    client = nucleo.get_client()
    def fetch():
        processes = client.get_cluster_processes(project_id, cluster_name)
        def node(p):
            pid = p.get("id") or f"{p['hostname']}:{p['port']}"
            return {"alias": p.get("userAlias") or p["hostname"], "role": p.get("typeName"),
                    "snapshot": client.get_measurements(project_id, pid)}
        with ThreadPoolExecutor(max_workers=3) as pool:
            nodes = list(pool.map(node, processes))
        from datetime import datetime, timezone
        return {"nodes": nodes, "fetched_at": datetime.now(timezone.utc).isoformat(),
                "source": "Atlas Admin API", "connection_limit": AtlasClient.TIER_CONN_LIMIT.get(tier), "granularity_seconds": 60, "refresh_seconds": 5}
    return metrics_cache.get((nucleo._client_credentials_key(), "live", project_id, cluster_name, tier), 1, fetch)


# ── Scale / Index (actions) ───────────────────────────────────────────────────
class ScaleBody(BaseModel):
    new_tier: str = Field(..., min_length=3, max_length=16)
    session_id: str = Field(..., min_length=32, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


@app_http.app.post("/api/cluster/{project_id}/{cluster_name}/scale/prepare")
def scale_prepare(project_id: str, cluster_name: str, body: ScaleBody):
    """Só prepara. Quem altera o cluster é POST /api/assistant/actions/{id}, com esta ação aprovada uma única vez."""
    from backend.assistant_actions import store
    from backend.assistant_tools import ClusterTools
    if body.new_tier not in DEDICATED_TIERS + NVME_TIERS:
        raise HTTPException(status_code=400, detail=f"Tier inválido: {body.new_tier}")
    try:
        proposal = ClusterTools(project_id, cluster_name).call("atlas_scale", {"tier": body.new_tier})
        return store.create(body.session_id, project_id, cluster_name, proposal)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
