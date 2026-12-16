"""Métricas, saúde e liveness, clientes MongoDB diretos (_mongo), config, lista de clusters e escopo."""

from __future__ import annotations

import logging
import os
from threading import Lock

from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from backend import observability
from backend.atlas_client import AtlasClient, DEDICATED_TIERS, NVME_TIERS, TIER_PRICING_USD
from backend.llm_gateway import gateway_configured

from backend import tracing  # loaded by nucleo after load_dotenv (nucleo is imported first)
from . import app_http, nucleo

logger = logging.getLogger("torre")

@app_http.app.get("/api/metrics")
def api_metrics():
    """In-process counters: requests/errors/latency per route + business counters + tracing state."""
    return {**observability.metrics.snapshot(), "tracing": tracing.status()}


@app_http.app.get("/metrics", include_in_schema=False)
def prometheus_metrics():
    return Response(observability.metrics.prometheus(), media_type="text/plain; version=0.0.4")


@app_http.app.get("/api/health")
def api_health():
    components = {"atlas_admin_api": "ready", "mongodb": "ready"}
    try:
        nucleo.get_client().get_projects()
    except Exception:
        components["atlas_admin_api"] = "unavailable"
        logger.warning("healthcheck Atlas Admin API unavailable", exc_info=True)
    try:
        uri = os.getenv("MONGODB_URI", "")
        if not uri:
            raise RuntimeError("MONGODB_URI ausente")
        _mongo(uri).admin.command("ping")
    except Exception:
        components["mongodb"] = "unavailable"
        logger.warning("healthcheck MongoDB unavailable", exc_info=True)
    ready = all(value == "ready" for value in components.values())
    return JSONResponse(
        {"status": "ready" if ready else "degraded", "components": components},
        status_code=200 if ready else 503,
    )


@app_http.app.get("/health/live")
def api_liveness():
    return {"status": "alive"}


# ── MongoDB (cached client — connection pool reused across requests) ──────────
_mongo_clients: dict = {}
_mongo_clients_lock = Lock()

def _mongo(uri: str):
    from pymongo import MongoClient
    with _mongo_clients_lock:
        if uri not in _mongo_clients:
            _mongo_clients[uri] = MongoClient(uri, serverSelectionTimeoutMS=6000)
    return _mongo_clients[uri]


# ── Health / config ───────────────────────────────────────────────────────────
@app_http.app.get("/api/config")
def config():
    """Which integrations are configured on the server (without exposing secrets)."""
    return {
        "atlas":     bool(os.getenv("ATLAS_PUBLIC_KEY") and os.getenv("ATLAS_PRIVATE_KEY")),
        # Kept as "anthropic" for UI compatibility: true only when the Grove gateway is set.
        "anthropic": gateway_configured(),
        "llm_gateway": gateway_configured(),
        "mongodb":   bool(os.getenv("MONGODB_URI")),
        "usd_brl":   nucleo.USD_BRL,
        "tiers":     {"dedicated": DEDICATED_TIERS, "nvme": NVME_TIERS},
        "pricing":   TIER_PRICING_USD,
    }


# ── Clusters ──────────────────────────────────────────────────────────────────
@app_http.app.get("/api/clusters")
async def list_clusters():
    # _list_clusters_sync does synchronous network I/O (requests, not httpx) —
    # offload to the threadpool so it doesn't block the Uvicorn worker's
    # event loop for the whole duration of the Atlas API round-trips.
    return await run_in_threadpool(_list_clusters_sync)


def _list_clusters_sync():
    client = nucleo.get_client()
    rows = []
    try:
        projects = client.get_projects()
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    for proj in projects:
        try:
            clusters = client.get_clusters(proj["id"])
        except Exception:
            logger.exception("get_clusters failed project_id=%s", proj["id"])
            continue
        for c in clusters:
            tier = region = "—"
            autoscale = {}
            try:
                rc = c["replicationSpecs"][0]["regionConfigs"][0]
                tier = rc["electableSpecs"]["instanceSize"]
                region = rc["regionName"]
                autoscale = rc.get("autoScaling") or {}
            except (KeyError, IndexError, TypeError):
                tier = "Free/Shared"
            status = "PAUSED" if c.get("paused") else c.get("stateName", "—")
            cost = AtlasClient.estimate_cost(tier, nucleo.USD_BRL)
            compute = autoscale.get("compute") or {}
            rows.append({
                "project_id": proj["id"], "project_name": proj["name"],
                "cluster_name": c["name"], "tier": tier,
                "region": region, "region_pretty": nucleo.pretty_region(region),
                "status": status, "mongo_version": c.get("mongoDBVersion", "—"),
                "cluster_type": c.get("clusterType", "—"),
                "cost_usd": cost["usd"], "cost_brl": cost["brl"],
                # whether MONGODB_URI points to THIS cluster (gates index/explain actions)
                "is_uri_target": nucleo._uri_targets(c),
                "autoscale_compute": bool(compute.get("enabled")),
                "autoscale_min": compute.get("minInstanceSize", ""),
                "autoscale_max": compute.get("maxInstanceSize", ""),
                "autoscale_disk": bool((autoscale.get("diskGB") or {}).get("enabled")),
            })
    return {"clusters": _scope_rows(rows, lambda r: r["is_uri_target"])}


def _scope_rows(rows: list, is_target) -> list:
    """TORRE_CLUSTER_SCOPE=uri: keep only the cluster MONGODB_URI points to (cluster list,
    hence every page selector and the chat, and the FinOps table), so no page targets or
    shows a cluster the server has no driver connection to. Without a match (empty or
    foreign URI) the full list stays: the UI must never open with zero clusters."""
    if os.getenv("TORRE_CLUSTER_SCOPE", "all").strip().lower() != "uri":
        return rows
    scoped = [r for r in rows if is_target(r)]
    if not scoped:
        logger.warning("TORRE_CLUSTER_SCOPE=uri, mas nenhum cluster corresponde ao MONGODB_URI; listando todos.")
        return rows
    return scoped
