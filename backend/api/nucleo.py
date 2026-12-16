"""Configuração (.env, logging, tracing), regiões e câmbio, cliente da Admin API (singleton com trava) e validação de project/cluster na URL."""

from __future__ import annotations

import hashlib
import os
import re
from threading import Lock
from typing import Optional

from dotenv import load_dotenv
from fastapi import HTTPException, Request
from backend.cluster_identity import uri_hosts, uri_targets_cluster
from backend import observability
from backend.atlas_client import AtlasClient

load_dotenv()
observability.setup_logging()
from backend import tracing  # noqa: E402 — after load_dotenv: reads LANGFUSE_* at call time

# ── Config ────────────────────────────────────────────────────────────────────
USD_BRL = float(os.getenv("USD_BRL", "5.70"))

REGION_NAMES = {
    "US_EAST_1": "AWS · N. Virginia", "US_EAST_2": "AWS · Ohio",
    "US_WEST_1": "AWS · N. California", "US_WEST_2": "AWS · Oregon",
    "SA_EAST_1": "AWS · São Paulo", "EU_WEST_1": "AWS · Ireland",
    "EU_WEST_2": "AWS · London", "EU_CENTRAL_1": "AWS · Frankfurt",
    "AP_SOUTHEAST_1": "AWS · Singapore", "AP_SOUTHEAST_2": "AWS · Sydney",
    "AP_SOUTH_1": "AWS · Mumbai", "AP_NORTHEAST_1": "AWS · Tokyo",
    "CA_CENTRAL_1": "AWS · Canadá",
}

def pretty_region(code: str) -> str:
    if not code or code == "—":
        return "—"
    return REGION_NAMES.get(code, code.replace("_", " ").title())


def _uri_is_configured() -> bool:
    return bool(uri_hosts(os.getenv("MONGODB_URI", "")))


def _uri_targets(cluster: dict) -> bool:
    """Whether MONGODB_URI points to THIS cluster. Compared by host name: the SRV
    label after the cluster name is the PROJECT hash, shared by every cluster of
    the project, so it is not identity (backend/cluster_identity.py)."""
    return uri_targets_cluster(os.getenv("MONGODB_URI", ""), cluster)


def _cpu_24h_stats(client: AtlasClient, project_id: str, process_id: str) -> Optional[dict]:
    """avg/p95 of normalized CPU over the last 24h — scaling and efficiency
    verdicts must not rely on a 5-min snapshot."""
    series = client.get_measurements_series(project_id, process_id)
    if "error" in series:
        return None
    vals = [v for v in series.get("cpu", []) if v is not None]
    if not vals:
        return None
    ordered = sorted(vals)
    return {"avg": round(sum(vals) / len(vals), 1),
            "p95": round(ordered[int(0.95 * (len(ordered) - 1))], 1)}


# ── Atlas client (singleton built from the environment) ───────────────────────
# One AtlasClient (and its requests.Session, with the Digest Auth handshake
# state) reused across every request in the process — rebuilding it per-request
# was defeating the session pooling the client promises. Rebuilt only if the
# env credentials actually change (simple hash check); otherwise a process
# restart is what picks up new credentials, which is fine for a local PoV.
_client_singleton: Optional[AtlasClient] = None
_client_singleton_key: Optional[str] = None
_atlas_client_lock = Lock()


def _client_credentials_key() -> str:
    raw = "|".join([
        os.getenv("ATLAS_PUBLIC_KEY", ""),
        os.getenv("ATLAS_PRIVATE_KEY", ""),
        os.getenv("ATLAS_ORG_ID", ""),
        os.getenv("ATLAS_PROJECT_ID", ""),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def get_client() -> AtlasClient:
    global _client_singleton, _client_singleton_key
    with _atlas_client_lock:
        pub  = os.getenv("ATLAS_PUBLIC_KEY", "")
        priv = os.getenv("ATLAS_PRIVATE_KEY", "")
        org  = os.getenv("ATLAS_ORG_ID", "")
        proj = os.getenv("ATLAS_PROJECT_ID", "")
        if not (pub and priv and (org or proj)):
            raise HTTPException(status_code=503, detail="Credenciais Atlas ausentes no servidor (.env).")
        key = _client_credentials_key()
        if _client_singleton is None or _client_singleton_key != key:
            _client_singleton = AtlasClient(pub, priv, org, proj)
            _client_singleton_key = key
        return _client_singleton


# ── Input boundary for Atlas identifiers ─────────────────────────────────────
# Path params and body ids are interpolated into Admin API URLs: anything outside the
# Atlas alphabet (dot segments, "?", JSON operators, unicode, megabyte strings) is a 422
# here, before any outbound call.
PROJECT_ID_PATTERN = r"^[A-Za-z0-9]*$"          # Atlas project ids: 24 hex chars
CLUSTER_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9-]*$|^$"  # Atlas: ASCII letters, digits, hyphen
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")
_CLUSTER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")


def _validate_atlas_path_params(request: Request):
    params = request.path_params
    if "project_id" in params and not _PROJECT_ID_RE.fullmatch(params["project_id"]):
        raise HTTPException(status_code=422, detail="project_id inválido: use o id do projeto Atlas.")
    if "cluster_name" in params and not _CLUSTER_NAME_RE.fullmatch(params["cluster_name"]):
        raise HTTPException(status_code=422, detail="cluster_name inválido: use letras, números e hífen (até 64).")
