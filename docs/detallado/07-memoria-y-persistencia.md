# 07 · Memoria y persistencia

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [06 · Nodos LLM](06-nodos-llm.md) · Siguiente: [08 · Backend, API y streaming](08-backend-api-streaming.md)

PIBot mantiene contexto entre turnos con varias capas de persistencia sobre PostgreSQL, todas con fallback en memoria de proceso. Este documento cubre el nodo `memory` (cierre de cada turno), el `MemoryAdapter`, el intent store, las sugerencias de seguimiento y el feedback de usuario.

| Archivos que cubre | Rol |
|---|---|
| `orchestrator/graph/nodes/memory.py` | Nodo memory: persistencia + followups |
| `orchestrator/memory/memory_adapter.py` | Turnos, facts, checkpoints, saver LangGraph |
| `orchestrator/graph/session.py` | Snapshot del `AgentState` (ver [01 §5](01-grafo-langgraph.md#5-estado-entre-turnos-sessionpy)) |
| `orchestrator/graph/suggestions.py` | Generación de preguntas sugeridas |
| `orchestrator/classifier/intent_store.py` | Historial de intents (ver [02 §5](02-clasificacion-y-ruteo.md#5-persistencia-de-intents-intent_store)) |
| `usrfb/` | Feedback 👍/👎 |
| `cron/cleanup.sql` | Retención de datos |

---

## 1. Modelo de datos en PostgreSQL

```mermaid
erDiagram
    session_turns {
        text session_id
        bigserial turn_id PK
        text role "user | assistant"
        text content
        jsonb metadata "chart_domain, chart_ts, ..."
        timestamptz ts
    }
    session_facts {
        text session_id PK
        jsonb facts "clasificacion + perfil + session_payload"
        timestamp updated_at
    }
    intents {
        uuid id PK
        text session_id
        int turn_id
        text intent
        double score
        jsonb spans
        jsonb entities
        jsonb intent_raw "routing del clasificador"
        jsonb predict_raw "interpretation completa"
        timestamptz ts
    }
    user_feedback {
        serial id PK
        varchar session_id
        int message_index
        text question
        text answer
        varchar rating "up | down"
        text comment
        timestamptz created_at
    }
    checkpoints {
        text thread_id "session_id"
        jsonb checkpoint "incluye agent_state snapshot"
    }
    session_turns ||--o{ intents : "session_id + turn_id"
    session_turns ||--o{ user_feedback : "session_id"
    checkpoints ||--|| session_facts : "session_id"
```

`checkpoints` (+ `checkpoint_blobs`, `checkpoint_writes`) son las tablas del `PostgresSaver` de LangGraph; el resto las crea el propio código con `CREATE TABLE IF NOT EXISTS` (`memory_adapter.py:235`, `:346`; `intent_store.py:166`; `usrfb/store.py:16`). `tools/setup_memory_tables.py` permite crearlas explícitamente.

Retención: `cron/cleanup.sql` purga checkpoints y turnos > 30 días, facts e intents > 90 días, y hace `VACUUM ANALYZE` — pensado para ejecutarse como job programado en la infraestructura de `bc-pibot-db`.

---

## 2. `MemoryAdapter` (`orchestrator/memory/memory_adapter.py`)

Fachada única de memoria conversacional. Inicialización (`__init__`, `memory_adapter.py:55-105`):

- DSN: parámetro o `PG_DSN` (default `postgresql://postgres:postgres@localhost:5432/pibot`).
- **Saver LangGraph**: `PostgresSaver` sobre pool psycopg (con `saver.setup()` automático salvo `LANGGRAPH_AUTO_SETUP=0`); si falla → `MemorySaver` en RAM; `REQUIRE_PG_MEMORY=1` convierte el fallo en fatal. Este `saver` es el checkpointer con el que se compila el grafo ([01 §4](01-grafo-langgraph.md#4-construcción-del-grafo-y-factories-de-nodos)).
- Fallbacks en proceso espejo de cada superficie: `_fallback_turns` (tope `MEMORY_MAX_TURNS_STORE=200`), `_fallback_checkpoints` (tope 10), `_local_facts`. Toda escritura va **primero** al fallback local y luego a Postgres (best-effort con log throttled `pg_logging.throttled_pg_log`); toda lectura intenta Postgres y cae al fallback.

Superficies públicas:

| Método | Qué hace |
|---|---|
| `on_user_turn(session, msg)` / `on_assistant_turn(...)` | Insertan en `session_turns` (RETURNING `turn_id` — el `user_turn_id` del estado del grafo sale de aquí) |
| `get_window_for_llm(session, max_turns)` | Últimos `MEMORY_MAX_TURNS_PROMPT=8` turnos como `[{role, content}]` — la ventana que el nodo ingest pone en `conversation_history` |
| `get_recent_turns(...)` | Igual pero con metadata y timestamps (filtro `since_ts` opcional) |
| `set_facts` / `get_facts` | Upsert/lectura del JSONB `session_facts` (merge por clave) |
| `save_checkpoint(session, {"agent_state": ...})` / `load_checkpoint` | Snapshot explícito del estado del grafo vía `saver.put/get_tuple` (envelope v4 con `channel_values.checkpoint`) + cache local; el nodo ingest lo consume al inicio del turno siguiente |
| `clear_session(session)` | Borra facts + turnos + caches locales de la sesión |
| `get_backend_status()` | Diagnóstico: `using_pg`, tipo de saver, sesiones en fallback |

> Nota: hay **dos niveles de checkpoint** conviviendo. (1) El checkpointer nativo con el que se compiló el grafo (LangGraph lo invoca solo, por `thread_id`). (2) El snapshot explícito `agent_state` que guarda el nodo memory vía `save_checkpoint` — es el que realmente se usa para la herencia de entidades del turno siguiente. Ambos terminan en las mismas tablas `checkpoints*`.

---

## 3. Nodo `memory` (`orchestrator/graph/nodes/memory.py:17-43`)

Último nodo de todo turno, con cuatro responsabilidades:

```mermaid
sequenceDiagram
    participant G as grafo (fin de turno)
    participant M as memory_node
    participant MA as MemoryAdapter (PG)
    participant IS as intent_store

    G->>M: state (output, intent, entities, ...)
    M->>M: extract_chart_metadata_from_output(output)
    M->>MA: on_assistant_turn(session, output, metadata={chart_domain?})
    M->>MA: set_facts(session, facts de clasificación)
    opt intent=other & standalone
        M->>MA: set_facts(session, session_payload += perfil/preferencias)
    end
    M->>MA: save_checkpoint(session, {agent_state: snapshot})
    M->>IS: (lectura) contexto para sugerencias
    M-->>G: output + "\n\n##FOLLOWUP_START...##FOLLOWUP_END"
```

1. **Turno del asistente**: `on_assistant_turn` con metadata de gráfico si la respuesta contenía un bloque `##CHART_START…##CHART_END` (`extract_chart_metadata_from_output` extrae `domain=` → `{chart_domain, chart_ts}`; hoy el nodo DATA no emite estos bloques, pero el parser se mantiene por compatibilidad con respuestas legacy).
2. **Facts de clasificación** (`_persist_classification_facts`, `memory.py:69-98`): guarda en `session_facts` el resumen del turno (`macro_cls/intent_cls/context_cls`, indicador, estacionalidad, actividad, región, período, y los `*_cls`) — la base de conocimiento por sesión que también consume el LLMAdapter como "facts".
3. **Payload de fallback** (`_persist_fallback_payload`, `memory.py:101-139`): cuando el turno fue `intent='other'` + `standalone` (small talk), extrae señales de perfil ("me llamo X" → `{type: profile, key: name}`; "solo quiero respuestas metodológicas" → preferencia) y las apila en `session_facts.session_payload` con timestamp.
4. **Snapshot `agent_state`** (`persist_agent_state`) y **followups** (§4).

---

## 4. Sugerencias de seguimiento (`##FOLLOWUP`)

`_append_followups` (`memory.py:46-66`) agrega al final del texto — salvo que ya exista uno — el bloque que el frontend renderiza como chips clicables:

```
##FOLLOWUP_START
suggestion_1=¿Cuál es el IMACEC desestacionalizado?
suggestion_2=¿Cómo estuvo el IMACEC minero?
suggestion_3=¿Qué mide el IMACEC?
##FOLLOWUP_END
```

`generate_suggested_questions` (`orchestrator/graph/suggestions.py:119-189`) construye hasta 3 sugerencias deterministas a partir de la entidad primaria del turno (indicador/actividad/estacionalidad):

- Sin indicador: intenta recuperar el último contexto de indicador desde el intent store (últimos 25 registros); si tampoco, sugerencias genéricas ("¿Prefieres consultar IMACEC o PIB?").
- Con indicador: alterna la variante de estacionalidad ("¿Cuál es el X desestacionalizado?"), rota componentes IMACEC (total ↔ minero ↔ no minero), ofrece desglose sectorial para PIB y una metodológica ("¿Qué mide el X?"). Si el turno fue metodológico, antepone "¿Cuál es el último valor del X?".
- Dedupe por clave normalizada y corte a 3.

(El módulo `orchestrator/utils/followups.py` con `build_followups` es una versión legacy sin importadores activos.)

---

## 5. Feedback de usuario (`usrfb/`)

Router FastAPI dedicado montado en el backend (`backend/main.py:55-56`): `POST /api/feedback` con `{session_id, message_index, question, answer, rating: up|down, comment?}` → `FeedbackStore.save_feedback` inserta en `user_feedback` (`usrfb/store.py`). Sin autenticación adicional (misma superficie CORS que el chat). Es el insumo para evaluar calidad de respuestas en producción.

## 6. Ciclo de vida de una sesión

1. El frontend genera/recuerda un `session_id` (UUID) y lo envía en cada request; si falta, el backend crea uno y lo devuelve en el evento `done`.
2. `ingest` registra el turno del usuario, carga ventana (8 turnos) + snapshot previo.
3. `classify` registra el intent del turno (tabla `intents`).
4. El nodo terminal responde; `memory` persiste todo y decora con followups.
5. La sesión no expira en el backend: la limpieza es por retención (`cron/cleanup.sql`) o explícita (`MemoryAdapter.clear_session`).

## Documentos relacionados

- [01 · Grafo LangGraph](01-grafo-langgraph.md) — checkpointer y snapshot de estado.
- [02 · Clasificación y ruteo](02-clasificacion-y-ruteo.md) — cómo el followup consume `intents`.
- README existente: [`orchestrator/memory/README.md`](../../orchestrator/memory/README.md) · [`docs/FOLLOWUP_SUGGESTIONS.md`](../FOLLOWUP_SUGGESTIONS.md).
