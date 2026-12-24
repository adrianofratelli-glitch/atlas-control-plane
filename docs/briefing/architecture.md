# Torre — Atlas Control Plane — Arquitetura

> Números de linha podem ficar defasados após mudanças: a fonte atualizada é [MAPA_DO_CODIGO.md](../MAPA_DO_CODIGO.md).

> Onde está o quê, e por quê. Consultas e índices MongoDB estão em `queries.md`,
> telas e fluxos em `ui-flows.md`, comportamento do agente de IA em `agent-behavior.md`.

## O problema que a PoV resolve

Quem opera várias organizações/projetos Atlas passa o dia navegando entre telas
da própria UI do Atlas pra responder pergunta simples: quais clusters estão
superdimensionados, o que o Performance Advisor está apontando, quanto está
custando e onde está o desperdício. O Torre consolida isso numa tela só e
permite perguntar em linguagem natural, com o modelo enxergando dado real da
Admin API — não um resumo pré-mastigado.

## Stack

| Camada | Escolha | Onde |
|---|---|---|
| Frontend | React 18 + Vite + LeafyGreen (design system MongoDB) | `frontend/src/` |
| Backend | FastAPI (Python) | `backend/api/` |
| Cluster observado | Atlas Admin API v2 (`HTTPDigestAuth`) | `backend/atlas_client.py` |
| IA — análise/chat | Claude via gateway configurado, evidências pelo MCP real | `backend/assistant_runtime.py`, `backend/assistant_graph.py`, `backend/assistant_report.py` |
| PDF | Renderização local do texto recebido | `backend/ai_agent.py` |
| IA — assistente operacional | Claude via gateway Grove (`backend/llm_gateway.py` → `_shared/grove_client`) + MCP (Model Context Protocol) sobre stdio | `backend/assistant_runtime.py`, `backend/torre_mcp_server.py`, `backend/assistant_tools.py` |
| Memória do chat | MongoDB Atlas via `pymongo` | `backend/chat_memory.py` |
| Aprovações do assistente | SQLite local, single-host | `backend/assistant_actions.py` (`.assistant-state/actions.sqlite3`) |
| Observability opcional | Langfuse (self-host, fail-open) | `backend/tracing.py` |
| Log/métricas em processo | logging estruturado + `GET /api/metrics` | `backend/observability.py` |

## Componentes (pacote `backend/` e utilitários em `scripts/`)

| Arquivo | Papel |
|---|---|
| `backend/api/` | backend FastAPI, todas as rotas `/api/...`, middleware de request-id e métricas, auth opcional por bearer token |
| `backend/cluster_identity.py` | decide se o `MONGODB_URI` aponta para o cluster selecionado, por interseção de hosts (ADR-001) |
| `backend/atlas_client.py` | cliente da Atlas Admin API v2 + heurística determinística de recomendação de escala |
| `backend/ai_agent.py` | utilitários de uso do modelo, renderização de PDF e helpers legados; rotas da UI usam o runtime MCP |
| `backend/chat_memory.py` | histórico de chat persistido no Atlas via pymongo (ver `queries.md`) |
| `backend/assistant_api.py` | rotas `/api/assistant/...` — conversa e aprovação/execução de ações |
| `backend/assistant_runtime.py` | loop de ferramentas Claude ↔ MCP do assistente operacional (ver `agent-behavior.md`) |
| `backend/llm_gateway.py` | único ponto de entrada de LLM: `AsyncGroveClient` do `_shared`, falha fechado sem Grove |
| `scripts/reset_demo.py` | reset idempotente do estado da Torre, com guarda `ALLOW_DEMO_DB_WRITE` |
| `backend/assistant_tools.py` | catálogo das 29 ferramentas MCP, validação de entrada, leitura e preparação de escrita |
| `backend/assistant_actions.py` | `ActionStore` — aprovações duráveis, single-use, em SQLite |
| `backend/torre_mcp_server.py` | servidor MCP sobre stdio; expõe só leitura + preparação, nunca execução |
| `backend/observability.py` | log estruturado (`LOG_JSON=1`) e métricas em processo |
| `backend/tracing.py` | integração Langfuse fail-open |
| `scripts/populate_workload.py`, `scripts/populate_profiler.py` | seeds standalone que geram carga real (find/aggregate) pra Performance Advisor e Query Profiler não ficarem vazios na demo |

## Fluxo de dados

### Leitura de frota (Overview, Health, Scale, FinOps)

```
React (frontend/src/pages/*.jsx)
  --axios /api--> FastAPI (backend/api/)
      --> atlas_client.AtlasClient --> Atlas Admin API v2
      (heurística de escala roda em atlas_client.recommend_scaling, testada com unittest)
  <-- JSON --
```

### Análise e relatórios (v3.1.0)

```
React --fetch NDJSON--> /api/assistant (mode=report)
  --> assistant_runtime --> MCP stdio --> torre_mcp_server --> Atlas/driver
  --> assistant_report --> Claude (API de mensagens via gateway configurado)
  <-- relatório em streaming, erro explícito ou conclusão
```

`/api/analyze` e `/api/chat` são adaptadores desse mesmo runtime. `/api/report` renderiza o PDF localmente. O modelo recebe evidências retornadas por chamadas MCP reais, sem mocks no caminho de produção.

### Assistente operacional (aba Assistente)

```
React --fetch NDJSON--> /api/assistant (backend/assistant_api.py)
  --> assistant_runtime._produce (loop de tool-use, Claude via Grove)
      --> MCP client (stdio) --> backend/torre_mcp_server.py --> assistant_tools.ClusterTools
              --> leitura: Atlas Admin API / pymongo
              --> escrita: só PREPARA (proposal), nunca executa
  --> aprovação do usuário no cartão --> POST /api/assistant/actions/{id}
      --> assistant_actions.store (SQLite) reivindica o token atomicamente
      --> ClusterTools.execute(...) --> Atlas Admin API (scale_cluster) / pymongo (única vez que grava)
```

Detalhado nó a nó em `agent-behavior.md`.

## Decisões de arquitetura (o "porquê")

- **O número vem da heurística determinística; o modelo escreve a justificativa.**
  A recomendação de escala (subir/descer/manter tier) sai de
  `cluster_insights.summarize` e as guardas de `backend/atlas_client.py`, testadas com
  `unittest`, sem LLM no caminho. O Claude recebe a recomendação pronta e
  traduz em argumento de negócio. Isso existe porque a pergunta que sempre vem
  é "esse tier foi o modelo que chutou?" — a resposta precisa ser "não, tem
  teste unitário cobrindo a regra", e a UI separa número e justificativa
  literalmente na diagramação (ver `ui-flows.md`).
- **Decisão de escala não pode sair de um instantâneo de 5 minutos.** Quando
  existe série de 24h, scale up olha p95 (pico importa pra subir) e scale down
  olha a média (comportamento típico importa pra descer) — assimétrico de
  propósito. Scale down também exige todos os sinais baixos ao mesmo tempo e
  nunca desce de M10.
- **Não inventa métrica.** Se a Admin API não devolve, a tela — e o assistente
  — dizem que não devolve, em vez de estimar. Ponto nulo é ponto nulo: pega o
  último valor não-nulo em vez de assumir zero (zero e "não reportou" são
  coisas diferentes; confundir as duas produz um scale-down bonito e errado).
- **Escopo de escrita minimizado e isolado.** Sobre a Admin API, o único ponto
  de escrita é `AtlasClient.scale_cluster` (`backend/atlas_client.py:183-194`),
  chamado só depois de aprovação explícita — qualquer revisão de segurança tem
  um lugar único pra olhar. No assistente operacional, todas as 29 ferramentas
  MCP são somente-leitura ou apenas preparam uma proposta (`ClusterTools.prepare`,
  `backend/assistant_tools.py:218-251`); a execução real fica isolada em
  `ClusterTools.execute` (`backend/assistant_tools.py:253-307`) e só roda depois que
  `assistant_actions.store.claim(...)` reivindica o token de aprovação de forma
  atômica no SQLite.
- **Credencial nunca chega ao frontend.** `ATLAS_PUBLIC_KEY`/`ATLAS_PRIVATE_KEY`
  e `MONGODB_URI` vivem só no `.env` do backend. O browser só fala com `/api`.
- **Guardas de injeção nas duas superfícies onde entrada de usuário toca o
  banco:** `_oid()` valida `conversation_id` antes de virar `ObjectId`
  (`backend/chat_memory.py:47-53`); namespace/chaves de índice passam por gramática
  explícita antes do driver (`api._assert_namespace_is_safe`,
  `api._assert_index_keys_are_safe`, usadas também por `assistant_tools.safe_namespace`).
  No assistente, todo pipeline de agregação é validado contra uma lista fechada
  de estágios de leitura (`assistant_tools.READ_STAGES`) e uma lista de
  operadores proibidos que executam JS/expressão arbitrária
  (`assistant_tools.safe_expression`, bloqueando `$where`, `$function`,
  `$accumulator`, `$out`, `$merge`).
- **Cache com TTL nas chamadas caras da Admin API.** Resolver o primário de um
  cluster custa uma sequência de chamadas; múltiplas telas pedindo isso a cada
  render transformaria a Admin API no gargalo da própria ferramenta
  (`backend/atlas_client.py:82-115`, TTL de 60s pro primário e 30s pra listagens).
- **Métrica vem do primário, resolvido explicitamente** — não do primeiro
  processo que a lista devolver (`backend/atlas_client.py:200-270`, usa o hash do
  cluster na `connectionString`, porque nomes genéricos de cluster colidem com
  "mongodb" no hostname de qualquer cluster).
- **Identidade do cluster pelo host, não pelo hash do projeto.** Explain, criar
  índice, ferramentas `mongo_*` e execução de aprovações só rodam se os hosts do
  `MONGODB_URI` aparecem nos `connectionStrings` que a Admin API publica para o
  cluster selecionado (`backend/cluster_identity.py`, `api._assert_uri_targets`).
  O segundo rótulo do host SRV é compartilhado por todos os clusters do projeto;
  compará-lo sozinho deixava uma ação do cluster B rodar no A (achado ao vivo em
  2026-11-12, `docs/adr/ADR-001-identidade-do-cluster-por-host.md`).
- **Health Score não confia no navegador.** Status e versão do MongoDB vêm do
  `get_cluster` no servidor; os parâmetros `status`/`mongo_version` da query
  string são aceitos por compatibilidade e ignorados. Se a Admin API falhar ou
  não informar estado/versão, não há nota (`score: null`, com `reason`), o mesmo
  "sem nota" do cluster pausado; a página Saúde mostra o motivo no aviso.
- **Aprovações são duráveis e single-use**, guardadas em SQLite
  (`.assistant-state/actions.sqlite3`, fora do Git) e não no processo, pra
  sobreviver a restart do worker; reivindicadas com `BEGIN IMMEDIATE` +
  atualização de estado numa transação, pra dois cliques na mesma aprovação
  nunca executarem duas vezes.
- **Um único CLAUDE_MODEL, com fallback Sonnet 5.** O assistente operacional e
  a análise simples reusam o mesmo modelo/config, evitando duas fontes de
  verdade sobre "qual Claude está respondendo".

- **`AtlasClient` é singleton por processo** (`backend/api/nucleo.py:get_client`), reconstruído só quando as
  credenciais do `.env` mudam: recriá-lo a cada request perdia o pooling da `requests.Session`.
- **Rotas que esperam a Admin API não bloqueiam o event loop:** `/api/clusters` e `/api/finops` são
  `async def` com o corpo síncrono em `run_in_threadpool`.
- **Escala ao vivo sem martelar a Admin API:** a tela consulta `/live` a cada 5 s sem sobrepor requests e
  para ao sair da aba; o backend tem cache single-flight de 1 s só para colapsar consultas simultâneas.
  Recomendações históricas a cada 60 s.

## Ambiente

| Variável | Obrigatória | Papel |
|---|---|---|
| `ATLAS_PUBLIC_KEY` / `ATLAS_PRIVATE_KEY` | sim | credenciais da Admin API |
| `ATLAS_ORG_ID` | sim | organização a inspecionar |
| `GROVE_BASE_URL` / `GROVE_API_KEY` | sim (para o assistente) | gateway LLM; sem eles o assistente fica desligado, sem fallback para chave direta |
| `MONGODB_DB` | não | banco de estado da Torre (padrão `torre`): histórico e checkpoints |
| `MONGODB_URI` | não | criação de índices direta + histórico de chat + dados do assistente |
| `TORRE_CLUSTER_SCOPE` | não | `all` (padrão) lista todos os clusters da org; `uri` lista só o cluster do `MONGODB_URI` no seletor de todas as telas, no chat e na tabela do FinOps (sem correspondência, volta a listar todos) |
| `CLAUDE_MODEL` | não | default Sonnet 5 |
| `API_AUTH_TOKEN` | não | liga autenticação bearer em todo endpoint `/api` não-health |
| `TORRE_ACTION_DB` | não | caminho alternativo do SQLite de aprovações |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | não | observability opcional, fail-open |
| `LANGFUSE_RETRY_SECONDS` | não | intervalo da nova tentativa silenciosa com o Langfuse fora do ar (padrão 300) |

## Comandos

```bash
./run_react.sh                              # sobe backend (8765) + frontend (5290)
uvicorn backend.api:app --reload --port 8765
cd frontend && npm run dev / npm run build
python -m unittest discover -s tests -v     # sem credencial Atlas/Mongo
python scripts/populate_workload.py                 # semeia carga pra Performance Advisor/Profiler
python scripts/populate_profiler.py
docker build --build-context shared=../_shared -t torre . && docker run --env-file .env -p 18085:8080 torre   # pov-shared via contexto nomeado
```

## Coleta e demo — v3.1.0

`backend/cluster_insights.py` agrega os nós corretos do cluster, alinha CPU em intervalos comuns de cinco minutos e conserva lacunas. FinOps diferencia clusters pausados, erro de fatura e cobertura insuficiente. Redução exige pelo menos 90% de cobertura simultânea, dados recentes suficientes e snapshots completos; memória usada não prova pressão de cache.

Escala consulta `/live` a cada cinco segundos, sem requisições sobrepostas. `backend/metrics_cache.py` usa apenas um segundo de cache nesse endpoint para colapsar consultas concorrentes; recomendações históricas usam 60 segundos. As amostras Atlas têm granularidade de um minuto e timestamps por nó. Os gráficos históricos foram retirados da tela, mas continuam alimentando as guardas.

`run_react.sh` inicia carga somente leitura de seis minutos, até seis workers, sobre o dataset existente. `TORRE_STRESS=0` desativa; `STRESS_MINUTES`/`STRESS_WORKERS` ajustam o teste. Não cria documentos, índices ou tiers. Logs e evidências ficam locais em `.assistant-state/`, ignorados pelo Git.
