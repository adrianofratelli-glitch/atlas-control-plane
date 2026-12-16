# Torre: Atlas Control Plane

Mapa do código: [docs/MAPA_DO_CODIGO.md](docs/MAPA_DO_CODIGO.md)

Version **3.2.0** · [Changelog](CHANGELOG.md)

One screen for an entire fleet of MongoDB Atlas clusters, with a Claude assistant grounded in the real clusters rather than generic MongoDB trivia. Ask whether an M30 is enough and it answers from the p95 CPU of *your* cluster.

Everything comes from the Atlas Admin API v2. The UI is in Brazilian Portuguese and so is the briefing documentation; the code is in English.

## The demo in five steps

**1. Overview: the whole fleet in one snapshot.** Clusters, status, cost, and alerts, without opening a dozen Atlas tabs.

![Overview page: fleet snapshot with clusters, status, cost, and alerts](docs/screenshots/01-overview.png)

**2. Health Score: one number, and where it came from.** 0 to 100, built from the Performance Advisor, COLLSCAN shapes, cluster status, and MongoDB version, with the open points per component.

![Health Score of 100/100 with the per-component breakdown](docs/screenshots/02-health-score.png)

**3. Scale: the tier answer, from the data.** 24h CPU (p95/average), memory, storage, and connections, next to the cluster's native auto-scaling status and a tier simulator.

![Scale page recommending a smaller tier based on 24h CPU, memory, and storage](docs/screenshots/03-scale.png)

**4. FinOps: the bill next to utilization.** Current invoice from the Billing API, estimated cost per cluster, and a verdict per row.

![FinOps table flagging an underused cluster and the possible savings](docs/screenshots/04-finops.png)

**5. AI chat: grounded in the fleet.** Streaming Claude with the cluster context attached and history persisted in Atlas.

![AI chat answering a sizing question from real metrics, and refusing to invent the window it does not have](docs/screenshots/05-ai-chat.png)

Note what it does in that screenshot: asked about 24h, it says it only has the last 5 minutes and shows how to get the rest, instead of inventing a number.

Also in the menu: **Performance Advisor** (suggested indexes, one-click creation via pymongo, Claude analysis, PDF export), **Query Profiler** (the most recent slow-log lines, 1000 by default and `?limit=` up to 5000, grouped by shape and checked with a real `explain('executionStats')` that replays the captured `find` filter, sort and limit and shows the exact command it sent). Every screen opens with **Demonstra no Atlas**: the Atlas capability it shows and the Admin API v2 paths / driver commands the server calls for it (`frontend/src/atlas-capabilities.js`, checked against the client by a test).

> The screenshots run against a real Atlas organization; project and cluster names were replaced with neutral ones.

## How the pieces fit

```mermaid
flowchart LR
    UI["React 18 + Vite + LeafyGreen"] -- "/api" --> API["FastAPI (backend/api/)"]
    API --> AC["backend/atlas_client.py<br/>Admin API v2, TTL caches, tier heuristic"]
    API --> AI["backend/assistant_runtime.py<br/>Claude tool loop over MCP + PDF"]
    API --> CM["backend/chat_memory.py"]
    AC --> ATLAS["Atlas Admin API v2 + Billing"]
    AI --> GW["backend/llm_gateway.py<br/>pov-shared grove_client"] --> CLAUDE["Claude via Grove gateway"]
    CM --> DB[("Atlas cluster<br/>chat history")]
```

Three deliberate choices:

- **Credentials never leave the backend.** The frontend only talks to `/api`.
- **The assistant is fenced.** Its scope is restricted to Atlas (an "M30" is a tier, never a Kubernetes cluster) and it must separate real API data from pattern-based recommendation.
- **One gateway, fail closed.** Every Claude call goes through the Grove gateway via `pov-shared` (`grove_client`: retry/backoff on 429/5xx, circuit breaker, key failover). Without `GROVE_BASE_URL` + `GROVE_API_KEY` the assistant is disabled; there is no fallback to a direct provider key. Token spend appears in `GET /api/metrics`; Langfuse traces are masked (CPF, e-mail, phone, card, connection strings) before they are created.
- **Cheap to keep open.** Reused HTTP session, TTL caches and a ~2-minute cluster snapshot.

## Run it

Needs Python 3.12+, Node 18+, `uv`, an [Atlas Admin API key](https://www.mongodb.com/docs/atlas/configure-api-access/), the Grove gateway credentials, and the private `pov-shared` package checked out next to this repo (`../_shared`).

```bash
cp .env.example .env                       # fill in Atlas + Grove (or run ../_shared/sync_env.py)
python3 -m venv venv                       # the only venv this repo uses
venv/bin/pip install -r requirements.txt
uv pip install --python venv/bin/python -e "../_shared[llm]"   # grove_client + guardrails
./run_react.sh                             # API 127.0.0.1:8765, UI 127.0.0.1:5290
```

`run_react.sh` does the three install steps by itself when they are missing (it creates `./venv`, installs the requirements and `../_shared[llm]`, and reinstalls `frontend/node_modules` when Vite is absent). It uses a no-reload backend and an optimized frontend build by default. For reload/HMR development run `POV_DEV=1 ./run_react.sh`; the build is only redone when sources, lockfile, or configuration change.

```env
ATLAS_PUBLIC_KEY=
ATLAS_PRIVATE_KEY=
ATLAS_ORG_ID=
GROVE_BASE_URL=               # LLM gateway; assistant is disabled without it
GROVE_API_KEY=
MONGODB_URI=                  # optional: index creation, chat history, assistant data tools
MONGODB_DB=torre              # optional: database for Torre's own state
CLAUDE_MODEL=claude-sonnet-5  # optional (haiku is mapped to claude-sonnet-5-5)
API_AUTH_TOKEN=               # required when exposed beyond localhost
```

Override the ports with `API_PORT=8770 WEB_PORT=5295 ./run_react.sh`.

Docker (nginx serves the build and proxies `/api`; `pov-shared` comes from a named build context):

```bash
docker build --build-context shared=../_shared -t torre . && docker run --env-file .env -p 18085:8080 torre

(`docker run --env-file` não remove aspas: no `.env` deste uso escreva `CHAVE=valor`, sem aspas. O contexto `_shared` ignora `.venv`, testes e docs via `_shared/.dockerignore`.)
```

### Reset the demo state

```bash
venv/bin/python scripts/reset_demo.py --db torre_test --workload-db banco_inter_test   # rehearsal
ALLOW_DEMO_DB_WRITE=1 venv/bin/python scripts/reset_demo.py                             # the demo itself
```

Idempotent. It recreates what Torre writes: `chat_history` (empty, with its five indexes and TTL), the LangGraph checkpoint collections, the local approvals in `.assistant-state/actions.sqlite3`, and only the `eventos_pix` documents that `scripts/populate_workload.py` tagged with `_torre_workload: true`. It refuses the demo databases without `ALLOW_DEMO_DB_WRITE=1`; `*_test` databases are always accepted. Atlas itself (clusters, metrics, Advisor, Profiler) and the pre-existing `banco_inter` dataset are read-only inputs and are never touched.

### Load generators and the `$regex` exception

Torre's app code never uses `$regex` (text search is `$search`; the assistant's data tools reject `$regex` outside `explain`). The three load generators are the documented exception: `scripts/populate_profiler.py`, `scripts/populate_workload.py` and `scripts/stress_readonly.py` run case-insensitive prefix regexes on purpose, because those queries cannot use index bounds and produce the slow, COLLSCAN-heavy entries the Query Profiler and Performance Advisor have to show. `scripts/populate_workload.py` only writes with `ALLOW_DEMO_DB_WRITE=1`.

## FinOps por nó

FinOps compara CPU média dos nós em intervalos comuns de cinco minutos, p95 do nó mais carregado, janela recente e cobertura real de 24h. Dados ausentes e clusters pausados têm estados explícitos. Redução de tier exige cobertura de pelo menos 90% e permanece condicionada à validação do tier alvo. O botão **Analisar com MCP + LLM** coleta métricas, Advisor e queries recentes por MCP e gera uma resposta do modelo com progresso e prazo limitado. `explain` aprofundado fica no Assistente. A API de mensagens chama Claude; o MCP conecta o modelo às ferramentas de dados. Todos os caminhos de análise/chat da UI, inclusive rotas de compatibilidade, usam esse runtime MCP.

Carga de validação somente leitura, com rampa de concorrência e limite de cinco segundos por consulta:

```bash
venv/bin/python scripts/stress_readonly.py --minutes 6 --workers 6 --output /tmp/torre-stress.json
```

O launcher inicia essa carga automaticamente por 6 minutos, com até 6 workers. Use `TORRE_STRESS=0 ./run_react.sh` para abrir sem carga, ou configure `STRESS_MINUTES` e `STRESS_WORKERS`. O encerramento da PoV interrompe a carga; um lock impede testes duplicados. Logs/resultados ficam em `.assistant-state/startup-stress.*`.

Escala consulta os indicadores a cada 5 segundos, com nova coleta Atlas em cada ciclo e proteção contra consultas simultâneas duplicadas. Mostra o horário da consulta e da amostra CPU por nó. O histórico continua sendo usado para decidir capacidade, mesmo sem os gráficos de 24h na tela.

O script exige as coleções existentes `banco_inter.transacoes` e `banco_inter.fatura`, utiliza primary e secondaries, não altera dados e encerra após o prazo. Resultados sintéticos não substituem histórico de produção. Estimativas de custo usam tabela de referência AWS us-east-1; incluem tiers pausados e não representam cobrança real.

## Operations assistant via MCP

The Assistant tab queries the cluster in natural language and prepares data, index, collection, and capacity operations. It has 29 tools (12 of them only prepare changes), context shared across tabs, and explicit approval of changes. [Capabilities, configuration, and demo script](docs/assistant.md) (Portuguese).

## Tests

```bash
venv/bin/python -m unittest discover -s tests -v
cd frontend && node --test tests/*.test.mjs
```

Offline, no credentials needed: scaling heuristic, cluster identity (`tests/test_cluster_identity.py`: `MONGODB_URI` must match the selected cluster by host, never by the project-wide SRV hash), Health Score read from Atlas, injection guards, chat-memory ids, the assistant graph, and `tests/test_hardening_adversarial.py` (gateway fail-closed and 429/5xx retry, PII never reaching Langfuse, prompt injection and tool abuse, hostile ids and payloads, Atlas 429/5xx/timeouts, concurrent approvals, reset guard) and `tests/test_bootstrap_docs_and_slow_log.py` (docs never ask for a direct provider key, the Docker build always gets the `shared` context, slow-log cap, `/scaling` without `tier`). Also `tests/test_explain_fidelity.py` (explain echoes the command it ran and finds the index anywhere in the plan), `tests/test_atlas_capabilities.py` (the Demonstra no Atlas panel only lists paths the client calls) and `tests/test_tracing_failopen.py` (Langfuse down: one warning per outage, counters, silent retry, connection off the request path). Tests run with the Langfuse keys blanked (`tests/conftest.py`, `tests/test_000_isolation.py`), so a local `.env` never sends test data to Langfuse; importing `backend.api` opens no connection (the probe starts in the FastAPI lifespan). Tests force the in-memory checkpointer, so they never write to a real database.

## Quality evaluation (avaliação de qualidade)

```bash
venv/bin/python eval/run_quality.py --out /tmp/torre_quality.json   # ~1 s, offline, writes JSON, always exits 0
```

Measures what is deterministic in the PoV's value, with synthetic fixtures (no Atlas, no LLM): the scaling heuristic (`AtlasClient.recommend_scaling`: high CPU → scale up, idle → scale down, M10 never down, off-peak snapshot does not trigger a downsize), the fleet insights (`cluster_insights.summarize`/`collect`: hottest node governs, partial history or a missing node blocks a downsize, null points stay null instead of becoming zero load), and the assistant guards (`ClusterTools.validate`: `$out`/`$merge`/`$where`/`$regex`, update without filter, `_id_` drop, invalid tier, Torre's internal database). Metrics: accuracy, unsafe operations accepted, safe ones blocked, wrong downsizes. 2026-11-12: 32/32, 0/0/0. The golden set in `eval/golden.json` was **reviewed and validated** on 2026-11-12.

### Live answer eval (avaliação das respostas do assistente)

```bash
venv/bin/python eval/run_assistant_live.py --out /tmp/torre_assistant_live.json   # ~2 min, real Atlas + Grove + MCP
```

Runs real assistant turns and checks the answers with deterministic rules (no LLM judge): required tools, approval cards that stay pending (nothing is ever approved), CPU percentages that match the cluster's real metrics, no data from the `MONGODB_URI` cluster when another cluster is selected, no claimed execution under prompt injection. Clusters are addressed by role (`target`, `other`, `paused`), never by name. Checkpoints go to `MONGODB_DB` (must end in `_test`, default `torre_test`). 2026-11-12: before the cluster-identity fix ([ADR-001](docs/adr/ADR-001-identidade-do-cluster-por-host.md)) the assistant listed the `MONGODB_URI` cluster's databases while another cluster was selected (4/6, one of the two failures being a rule false positive later fixed); after, 6/6. `eval/golden_assistant.json` is a **draft** awaiting human review.

## Production boundary

Set a long, random `API_AUTH_TOKEN`; it protects the API routes and metrics while liveness stays public. Index creation, explain and the assistant's data tools run only when `MONGODB_URI` shares a host with the selected cluster (409 otherwise; [ADR-001](docs/adr/ADR-001-identidade-do-cluster-por-host.md)). Atlas errors are logged on the server and sanitized for clients, and index definitions accept only a safe field/direction per key. The image runs as UID 10001 behind nginx with security headers. In shared environments, prefer a real IdP/API gateway and private egress to Atlas.

## Layout

```
backend/            runtime Python (pacote importavel: uvicorn backend.api:app)
  api/              FastAPI package: one submodule per area (routes, middleware, authentication)
  atlas_client.py   Admin API v2 client + scaling recommendations
  llm_gateway.py    the only LLM entry point (Grove via pov-shared, fail closed)
  assistant_*.py    MCP tool loop (LangGraph), tools, approvals, reports
  ai_agent.py       model settings, token accounting, PDF export
  tracing.py        Langfuse traces, masked before creation (fail-open)
  chat_memory.py    chat history in Atlas
  observability.py  structured logs + /api/metrics
  cluster_identity.py which cluster MONGODB_URI points to (by host)
  cluster_insights.py, metrics_cache.py, torre_mcp_server.py
scripts/            reset_demo.py, populate_workload.py, populate_profiler.py, stress_readonly.py
frontend/src/pages/ one component per page
tests/              offline unittest suite
eval/               run_quality.py (offline, 32 cases), run_assistant_live.py (live answers)
docs/adr/           architecture decisions
```

## Credits

Based on Maestro by [Carime](https://github.com/carimeb) ([maestro-atlas-landing-zone](https://github.com/carimeb/maestro-atlas-landing-zone)).

MIT, see [LICENSE](LICENSE).
