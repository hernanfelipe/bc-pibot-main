# Orchestrator PIBot

Motor LangGraph que encapsula todo el flujo del asistente económico: clasificación por modelo (API
remota `PREDICT_URL`: setfit 5 cabezas de ruteo + JointBERT NER), ruteo por árbol de decisión con
umbrales, llamadas a la API de series del BCCh, respuestas con RAG metodológico y memoria
conversacional. El backend FastAPI (`backend/main.py`) ejecuta el grafo y reenvía al cliente —vía
streaming SSE— los chunks de texto que emiten los nodos por el canal `custom`, además del estado
por el canal `updates`.

## Arquitectura general
```mermaid
flowchart LR
   subgraph Cliente
      UI[Frontend React · SSE]
   end
   subgraph "LangGraph: Orquestador de grafo"
      IN[ingest]
      CL[classify]
      RT{"router (árbol)"}
      DT[data]
      RG[rag]
      FB["fallback (3 casos)"]
      MM[memory]
   end
   subgraph Backends
      S[(BCCh API)]
      R[(Retriever/PGVector)]
      M[(MemoryAdapter + PostgresSaver)]
   end

   UI --> IN --> CL --> RT
   RT -->|"data"| DT --> MM
   RT -->|"metodologia / calendario"| RG --> MM
   RT -->|"macro<τ · scope<τ · ambiguo"| FB --> MM
   MM --> UI
   DT -.-> S
   RG -.-> R
   IN -.-> M
   MM -.-> M
```

### Flujo detallado
1. **ingest** normaliza la pregunta, garantiza `session_id`, recupera una ventana corta de conversación
   desde `MemoryAdapter` y arma el `context` base.
2. **classify** usa `classifier_agent.py` (que llama al endpoint `PREDICT_URL`) para obtener un
   `ClassificationResult` con `router_scores` (setfit: `macro`, `scope`, `data`, `metodologia`,
   `calendario`) + entidades NER normalizadas (JointBERT), y genera `intent_info` estructurado.
3. **router** ([`graph/nodes/router.py`](./graph/README.md)) aplica el **árbol de decisión** con
   umbrales (`ROUTER_TAU_MACRO=0.5`, `ROUTER_TAU_SCOPE=0.7`, `ROUTER_TAU_TYPE=0.5`):
   `macro<τ` → fallback caso `chitchat`; `scope<τ` → fallback caso `econ_out_of_scope`;
   si no, gana la cabeza de tipo con mayor score (`calendario` → rag con inyección de calendario,
   `data` → data, `metodologia` → rag); ninguna sobre el piso → fallback caso `ambiguous`.
   Rellena entidades con el historial (el NER del turno actual pisa el backfill) y deja
   `routing_reason` + `fallback_case` auditables. Score bajo o ausente nunca continúa árbol abajo.
4. **data** construye `ResolvedEntities`, aplica las reglas de negocio
   (`apply_business_rules`, ver [`rules/`](./rules/README.md)) y produce la fase
   metodológica, tablas, markers de CSV/gráfico y follow-ups.
5. **rag** alimenta `LLMAdapter` con el retriever creado por `rag/rag_factory.py` (PGVector/FAISS/Chroma);
   con `calendar_intent=True` inyecta el calendario de publicaciones y el link canónico en el footer.
6. **fallback** (unificado, 3 casos según `fallback_case`): saluda e invita (`chitchat`); emite el
   guardrail fijo "Esta IA responde solamente consultas del PIB e IMACEC" + sugerencia sanitizada
   (`econ_out_of_scope`: IPC, TPM, dólar, UF…); o pide clarificación ofreciendo dato/metodología/
   calendario (`ambiguous`). NUNCA responde el tema fuera de alcance ni usa memoria conversacional
   (invocación directa solo con el prompt del caso + la pregunta; sanitizador compartido; respaldo
   determinístico por caso si el LLM falla).
7. **memory** sincroniza la salida completa con LangGraph checkpoints + Postgres (o `MemorySaver` en
   local) y conserva metadata relevante (por ejemplo, dominios de gráficos detectados en la salida).
   El fallback escribe su turno aquí, pero no lee memoria al generar.

## Mapa de carpetas
| Ruta | Rol principal |
| --- | --- |
| `graph/` | Define `AgentState`, nodos LangGraph y utilidades de streaming. |
| `classifier/` | Clasificación vía API remota `PREDICT_URL` (`classifier_agent.py`) + store de intents por sesión. |
| `catalog/` | Declaración de intents y helpers para expandir patrones JSON. |
| `rules/` | Reglas de negocio del post-clasificador (Rule01–Rule18). Las reglas de ruteo regex (Rule05/06/Greeting) fueron reemplazadas por el router de árbol. Ver [README](./rules/README.md). |
| `data/` | Flujo de series BCCh: prompts, fetch, tablas, markers, follow-ups. |
| `llm/` | `LLMAdapter`, `system_prompt.py` y construcción del mensaje de sistema con guardrails. |
| `rag/` | Fábrica de retrievers para PGVector/FAISS/Chroma. |
| `memory/` | Adaptadores de memoria conversacional + LangGraph checkpoints (Postgres + fallback). |
| `utils/` | utilidades compartidas (`pg_logging`, `followups`). |

## Contrato de streaming
- `_emit_stream_chunk` envía cada fragmento a `StreamWriter` y al runtime (`custom` event). La UI
   muestra los chunks tal cual llegan y detecta markers (`##CSV_DOWNLOAD_START`, `##CHART_START`).
- `Topic(str, accumulate=True)` en `AgentState.stream_chunks` conserva el historial para pruebas con
  `tools/debug_graph_stream.py` o `tools/debug_llm_stream.py`.
- Los nodos pueden adjuntar metadata usando `updates` (estado) para que el cliente muestre barras de
  progreso o banners reutilizables.

## Variables y toggles clave
- **Grafo**: `USE_AGENT_GRAPH`, `AGENT_DATA_MAX_ATTEMPTS`, `LANGGRAPH_CHECKPOINT_NS`.
- **LLM/RAG**: `OPENAI_MODEL`, `OPENAI_API_KEY`, `RAG_ENABLED`, `RAG_BACKEND`, `RAG_PGVECTOR_URL`,
  `RAG_TOP_K`, `OPENAI_EMBEDDINGS_MODEL`.
- **Clasificación**: `PREDICT_URL`, `PREDICT_TIMEOUT_SECONDS`.
- **Datos BCCh**: `BCCH_USER`, `BCCH_PASS`, `USE_REDIS_CACHE`, `REDIS_URL`, `REDIS_SERIES_TTL`.
- **Memoria**: `PG_DSN`, `REQUIRE_PG_MEMORY`, `LANGGRAPH_CHECKPOINT_NS`, `MEMORY_MAX_TURNS_PROMPT`,
  `MEMORY_MAX_TURNS_STORE`.
- **Logging**: `RUN_MAIN_LOG`, `LOG_LEVEL`, `LOG_EXPOSE_API_LINKS`, `THROTTLED_PG_LOG_PERIOD`.

## Almacenamiento (Postgres + Redis)

### ER diagram (Postgres)
```mermaid
---
id: 9325cb89-430d-4267-bf7e-42748511f627
---
erDiagram
SESSION_FACTS ||--o{ SESSION_TURNS : "session_id"
SESSION_FACTS ||--o{ INTENTS : "session_id"
SESSION_FACTS ||--o{ SHORT_TERM_TURNS : "session_id"
SESSION_FACTS ||--o{ CHECKPOINTS : "thread_id"

SESSION_FACTS {
    string session_id PK
    jsonb facts
    timestamp updated_at
}

SESSION_TURNS {
    int turn_id PK
    string session_id
    string role
    string content
    jsonb metadata
    timestamptz ts
}

SHORT_TERM_TURNS {
    uuid id PK
    string session_id
    string role
    string content
    timestamptz ts
}

INTENTS {
    uuid id PK
    string session_id
    int turn_id
    string intent
    float score
    jsonb spans
    jsonb entities
    string model_version
    timestamptz ts
}

CHECKPOINTS {
    string thread_id PK
    string checkpoint_ns PK
    string checkpoint_id PK
    string parent_checkpoint_id
    string type
    jsonb checkpoint
    jsonb metadata
}

CHECKPOINT_BLOBS {
    string thread_id PK
    string checkpoint_ns PK
    string channel PK
    string version PK
    string type
    bytea blob
}

CHECKPOINT_WRITES {
    string thread_id PK
    string checkpoint_ns PK
    string checkpoint_id PK
    string task_id PK
    string task_path
    int idx PK
    string channel
    string type
    bytea blob
}

CHECKPOINT_MIGRATIONS {
    int v PK
}

SERIES_METADATA {
    string cod_serie PK
    string freq
    string desc_serie_esp
    string nkname_esp
    string cap_esp
    string cod_capitulo
    string cod_cuadro
    string desc_cuad_esp
    string url
    string metadata_unidad
    string metadata_fuente
    string metadata_rezago
    string metadata_base
    string metadata_metodologia
    string metadata_concep_est
    string metadata_recom_uso
    jsonb extra
}

SERIES_EMBEDDINGS {
    string cod_serie PK
    string nkname_esp
    vector embedding
}
```

### Utilidad de tablas (Postgres)
- **session_facts**: memoria estructurada por sesión. Guarda `macro_cls`, `intent_cls`, `context_cls`,
   NER (`indicator`, `seasonality`, `activity`, `region`, `period`), y `session_payload` para suposiciones
   o preferencias del usuario.
- **session_turns**: historial persistente (role/content/metadata) para ventanas de contexto.
- **short_term_turns**: almacenamiento rápido de turnos de baja latencia (sidecar) para debugging.
- **intents**: histórico del IntentStore (intents, score, spans, entities) por sesión/turno.
- **checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations**: tablas del
   checkpointer LangGraph para reanudar el estado del grafo.
- **series_metadata**: catálogo de series BCCh normalizado (metadata + extra JSON).
- **series_embeddings**: embeddings pgvector para búsqueda semántica de series (db/pgvector.sql).

### Utilidad de claves (Redis)
Redis se usa como cache de series BCCh. En orquestación, las claves siguen el formato:
`bcch:series:{series_id}:{firstdate}:{lastdate}:{frequency}:{agg}`
para almacenar la respuesta completa de la API (meta + observaciones + variaciones).

### Script de setup
Todas las tablas se crean desde `docker/postgres/init.sql` del repo `bc-pibot-db` (docker compose o psql -f).

## Desarrollo y pruebas
- `tools/debug_graph_stream.py` y `tools/debug_graph_invoke.py`: validan streaming LangGraph (updates vs
  custom) y muestran markers en consola.
- `tools/test_orch2_chunk.py`: smoke test completo del grafo, útil en CI o tras cambios grandes.
- `pytest tests/test_agent_graph_streaming.py tests/test_classifier_agent.py tests/test_followup_routing.py`:
  validan clasificación, ruteo y emisión de markers.
- `agents/*.prompt.md`: hojas de ruta activas (mejoras en prompts, deduplicación de chunks,
  prompt audit, etc.).

## Documentación relacionada
- [README raíz del proyecto](../README.md)
- [README del grafo](graph/README.md)
- [README de datos](data/README.md)
- [README del clasificador](classifier/README.md)
- [README de RAG](rag/README.md)
- [README de memoria](memory/README.md)
- [Guía de despliegue Docker](../docs/DEPLOY_DOCKER.md)
- [README de pruebas](../tests/README.md)
