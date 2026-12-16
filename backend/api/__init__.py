"""
api.py — Torre Atlas Control Plane · FastAPI backend
Exposes the Python logic (atlas_client / ai_agent / chat_memory) as a REST API
for the React + LeafyGreen frontend to consume via axios.

Credentials ALWAYS come from the environment (.env) — never from the frontend.
Run with:  uvicorn backend.api:app --reload --port 8765
"""

from __future__ import annotations

import sys
import types

# Ordem de import = ordem de registro das rotas (e do OpenAPI). Não ordene.
# isort: off
from . import nucleo  # noqa: F401
from . import app_http  # noqa: F401
from . import rotas_status  # noqa: F401
from . import rotas_cluster  # noqa: F401
from . import consultas  # noqa: F401
from . import assistente  # noqa: F401
# isort: on

# Nome de topo -> submódulo dono. Leitura de `api.X` resolve no dono (sempre o valor atual);
# troca (monkeypatch) tem de ser feita no dono, senão não vale para quem chama.
_DONO = {
    **dict.fromkeys(('CLUSTER_NAME_PATTERN', 'PROJECT_ID_PATTERN', 'REGION_NAMES', 'USD_BRL', '_CLUSTER_NAME_RE', '_PROJECT_ID_RE', '_atlas_client_lock', '_client_credentials_key', '_client_singleton', '_client_singleton_key', '_cpu_24h_stats', '_uri_is_configured', '_uri_targets', '_validate_atlas_path_params', 'get_client', 'pretty_region'), 'nucleo'),
    **dict.fromkeys(('_API_AUTH_TOKEN', '_atlas_unavailable', '_lifespan', '_request_observability', '_require_api_token', 'app'), 'app_http'),
    **dict.fromkeys(('_list_clusters_sync', '_mongo', '_mongo_clients', '_mongo_clients_lock', '_scope_rows', 'api_health', 'api_liveness', 'api_metrics', 'config', 'list_clusters', 'prometheus_metrics'), 'rotas_status'),
    **dict.fromkeys(('SLOW_LOG_DEFAULT_LINES', 'SLOW_LOG_MAX_LINES', 'ScaleBody', '_finops_sync', '_no_grade', '_primary_or_404', 'alerts', 'finops', 'health', 'invoice', 'live_metrics', 'measurements', 'perf_advisor', 'scale', 'scaling', 'series', 'slow_queries'), 'rotas_cluster'),
    **dict.fromkeys(('ExplainBody', 'IndexBody', '_INDEX_DIRECTIONS', '_INDEX_FIELD_RE', '_NAMESPACE_RE', '_PROTECTED_DATABASES', '_UNSAFE_FILTER_OPERATORS', '_assert_filter_is_safe', '_assert_index_keys_are_safe', '_assert_namespace_is_safe', '_assert_uri_targets', '_plan_stages', 'cost', 'create_index', 'explain_query', 'summarize_explain'), 'consultas'),
    **dict.fromkeys(('AnalyzeBody', 'ChatBody', 'ChatMessage', 'ReportBody', '_CHAT_SNAPSHOT_TTL', '_MONGO_DOWN', '_OUT_OF_SCOPE_PATTERNS', '_chat_cluster_snapshot', '_chat_db_ready', '_chat_snapshots', '_ensure_chat_db', '_is_obviously_out_of_scope', '_mcp_text_response', '_mongo_or_400', '_scope_redirect', '_with_ai_recovery', 'analyze', 'chat', 'conversation_messages', 'conversations', 'delete_conversation_ep', 'report'), 'assistente'),
}

# Nome importado -> submódulos que o usam. Leitura no pacote devolve o do primeiro; troca no pacote
# não alcançaria nenhum deles, então é recusada: troque em cada submódulo (ou no módulo de origem).
_IMPORTADOS = {
    'AtlasClient': ('assistente', 'consultas', 'nucleo', 'rotas_cluster', 'rotas_status'),
    'BaseModel': ('assistente', 'consultas', 'rotas_cluster'),
    'CORSMiddleware': ('app_http',),
    'DEDICATED_TIERS': ('rotas_cluster', 'rotas_status'),
    'Depends': ('app_http',),
    'FastAPI': ('app_http',),
    'Field': ('assistente', 'consultas', 'rotas_cluster'),
    'HTTPException': ('assistente', 'consultas', 'nucleo', 'rotas_cluster', 'rotas_status'),
    'JSONResponse': ('app_http', 'rotas_status'),
    'Literal': ('assistente',),
    'Lock': ('nucleo', 'rotas_status'),
    'NVME_TIERS': ('rotas_cluster', 'rotas_status'),
    'Optional': ('assistente', 'consultas', 'nucleo', 'rotas_cluster'),
    'Query': ('rotas_cluster',),
    'Request': ('app_http', 'nucleo'),
    'Response': ('app_http', 'assistente', 'rotas_status'),
    'StreamingResponse': ('assistente',),
    'TIER_PRICING_USD': ('rotas_status',),
    'ThreadPoolExecutor': ('rotas_cluster',),
    'assistant_router': ('assistente',),
    'asynccontextmanager': ('app_http',),
    'cluster_hosts': ('consultas',),
    'collect_insights': ('rotas_cluster',),
    'create_index_direct': ('consultas',),
    'gateway_configured': ('rotas_status',),
    'generate_pdf_report': ('assistente',),
    'hashlib': ('nucleo',),
    'hmac': ('app_http',),
    'json': ('assistente', 'rotas_cluster'),
    'load_dotenv': ('nucleo',),
    'logging': ('app_http', 'assistente', 'consultas', 'rotas_cluster', 'rotas_status'),
    'metrics_cache': ('rotas_cluster',),
    'observability': ('app_http', 'nucleo', 'rotas_status'),
    'os': ('app_http', 'assistente', 'consultas', 'nucleo', 'rotas_status'),
    're': ('consultas', 'nucleo'),
    'requests': ('app_http',),
    'run_in_threadpool': ('rotas_cluster', 'rotas_status'),
    'time': ('app_http', 'assistente'),
    'tracing': ('nucleo',),
    'uri_hosts': ('nucleo',),
    'uri_targets_cluster': ('nucleo',),
    'uuid4': ('app_http', 'assistente'),
}

class _Pacote(types.ModuleType):
    def __getattr__(self, nome):
        modulo = _DONO.get(nome) or (_IMPORTADOS.get(nome) or (None,))[0]
        if modulo is None:
            raise AttributeError(f"module {__name__!r} has no attribute {nome!r}")
        # the package's own submodule, not sys.modules: a re-import elsewhere must not cross the wires
        return getattr(self.__dict__[modulo], nome)

    def __setattr__(self, nome, valor):
        if nome in _DONO:
            raise AttributeError(
                f"{nome!r} mora em {__name__}.{_DONO[nome]}: troque lá, senão quem chama não vê a troca"
            )
        if nome in _IMPORTADOS:
            raise AttributeError(
                f"{nome!r} é importado por {', '.join(f'{__name__}.{m}' for m in _IMPORTADOS[nome])}: troque em cada um"
            )
        super().__setattr__(nome, valor)


sys.modules[__name__].__class__ = _Pacote
