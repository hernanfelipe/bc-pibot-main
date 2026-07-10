# 01 · El grafo LangGraph: estado, nodos y streaming

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [README](README.md) · Siguiente: [02 · Clasificación y ruteo](02-clasificacion-y-ruteo.md)

Este documento describe la **columna vertebral de PIBot**: el grafo de LangGraph que orquesta cada turno de conversación. Cubre el estado compartido (`AgentState`), el cableado de nodos, el mecanismo de streaming, el checkpointing y la inicialización de backends con degradación controlada.

| Archivos que cubre | Rol |
|---|---|
| `orchestrator/graph/agent_graph.py` | Construcción y cableado del grafo |
| `orchestrator/graph/state.py` | `AgentState`, canal de streaming, helpers de estado |
| `orchestrator/graph/backends.py` | Bootstrap de memoria, retriever, LLMs e intent store |
| `orchestrator/graph/session.py` | Snapshot/carga del estado entre turnos (checkpoints) |
| `orchestrator/graph/nodes/__init__.py` | Exportación de las factories de nodos |

---

## 1. Visión general

PIBot **no** es un agente monolítico: cada turno del usuario se procesa como una pasada por un grafo dirigido de nodos, donde cada nodo lee y escribe un estado tipado compartido (`AgentState`). El grafo se define con `langgraph.graph.StateGraph` en `orchestrator/graph/agent_graph.py:114-158`:

```mermaid
flowchart LR
    START((START)) --> IN[ingest]
    IN --> CL[classify]
    CL --> RT{"router (árbol)"}
    RT -->|"data"| DT[data]
    RT -->|"rag"| RG[rag]
    RT -->|"fallback / out_of_scope"| FB["fallback (3 casos)"]
    DT --> MM[memory]
    RG --> MM
    FB --> MM
    MM --> END((END))
```

Los tres primeros nodos (`ingest`, `classify`, `router`) son **deterministas y sin LLM**: preparan contexto, clasifican la pregunta y deciden la ruta. El nodo `router` contiene el **árbol de decisión** sobre los scores de las 5 cabezas del clasificador setfit (macro → scope → tipo; detalle completo en [02 · Clasificación y ruteo](02-clasificacion-y-ruteo.md#3-nodo-router-el-árbol-de-decisión)). Los tres nodos terminales (`data`, `rag`, `fallback`) **generan la respuesta**; el `fallback` es un nodo unificado que atiende los tres casos fuera de flujo (`chitchat`, `econ_out_of_scope`, `ambiguous`) según `state["fallback_case"]`. El nodo `memory` cierra el turno persistiendo todo.

La arista condicional se resuelve con `_route_from_router` (`agent_graph.py`):

```python
def _route_from_router(state: AgentState) -> str:
    decision = str(state.get("route_decision") or "fallback").strip().lower()
    if decision not in {"data", "rag", "fallback", "out_of_scope"}:
        return "fallback"
    return decision
```

> **Comportamiento real a tener presente:** las decisiones `fallback` y
> `out_of_scope` conservan sus strings (logs/memoria) pero **convergen en el
> mismo nodo fallback unificado**, que diferencia el comportamiento por
> `state["fallback_case"]`: saluda (`chitchat`), bloquea con guardrail fijo
> (`econ_out_of_scope`) o pide clarificación (`ambiguous`) — siempre **sin usar
> memoria conversacional** y con la salida sanitizada (ver
> [06 · Nodos LLM](06-nodos-llm.md)). El árbol vive como lógica dentro del nodo
> `router` (función pura `resolve_tree_route`), no como topología del grafo:
> los 5 scores llegan juntos de una sola llamada al clasificador, así que
> niveles intermedios como nodos solo agregarían saltos y checkpoints sin
> información nueva. La decisión de cada nivel queda auditable en
> `routing_reason` + `fallback_case`.

---

## 2. `AgentState`: el estado compartido

`AgentState` es un `TypedDict` con `total=False` (`orchestrator/graph/state.py:41-65`): todos los campos son opcionales y cada nodo retorna solo el sub-diccionario de campos que modifica (patrón estándar de LangGraph, que hace *merge* del retorno sobre el estado).

```mermaid
classDiagram
    class AgentState {
        question: str
        history: AgentState previo (checkpoint)
        conversation_history: List~Dict~
        context: Dict
        session_id: str
        user_turn_id: int
        classification: ClassificationResult
        history_text: str
        intent_info: Dict
        intent: IntentEnvelope
        entities: List~EntityPayload~
        route_decision: str
        router_scores: Dict~str,float~
        routing_reason: str
        calendar_intent: bool
        fallback_case: str
        output: str
        stream_chunks: List~str~ (canal Topic)
        parsed_point: str
        parsed_range: Tuple
        series: str
        data_classification: Dict
    }
    class IntentEnvelope {
        macro_cls
        intent_cls
        context_cls
        intent (legacy)
        context_mode (legacy)
    }
    class EntityPayload {
        indicator / indicador
        activity + activity_cls
        seasonality
        region + region_cls
        period
        metric_type_cls / calc_mode_cls
        req_form_cls / frequency_cls
        timeseries: Dict~str,float~
    }
    AgentState --> IntentEnvelope : intent
    AgentState --> EntityPayload : entities[0..n]
```

Campos clave y quién los escribe:

| Campo | Escrito por | Contenido |
|---|---|---|
| `question`, `session_id`, `context`, `conversation_history` | `ingest` | Pregunta saneada, id de sesión (o `graph-<uuid>` si no vino), ventana de historial desde memoria |
| `history` | `ingest` | **Snapshot del `AgentState` del turno anterior** cargado desde el checkpoint (ver §5) |
| `user_turn_id` | `ingest` | Id del turno insertado en `session_turns` (Postgres) |
| `classification`, `history_text`, `intent_info` | `classify` | `ClassificationResult` tipado (incluye `router_scores` del setfit) + dict serializable |
| `route_decision`, `routing_reason`, `calendar_intent`, `fallback_case`, `router_scores`, `intent`, `entities` | `router` | Decisión del árbol + razón auditable + flag de calendario + caso del fallback + sobre de intents + entidades enriquecidas |
| `output` | nodo terminal y luego `memory` | Texto final (memory le agrega el bloque `##FOLLOWUP_*`) |
| `parsed_point`, `parsed_range`, `series`, `data_classification` | `data` | Trazabilidad de la consulta de datos (período puntual/rango, serie objetivo, entidades post-reglas) |
| `stream_chunks` | nodos terminales (vía writer) | Canal de streaming (ver §3) |

La distinción entre `intent` (el *envelope* con la taxonomía nueva `macro_cls/intent_cls/context_cls` + campos legacy) e `intent_info` (dict "ancho" con todo el payload del clasificador para prompts y persistencia) es deliberada: el primero es el contrato compacto del grafo, el segundo es la superficie de consumo para LLMs y el intent store.

---

## 3. Streaming: canal `Topic` + `StreamWriter`

El campo `stream_chunks` se declara con un canal acumulativo de LangGraph (`state.py:55`):

```python
stream_chunks: Annotated[List[str], Topic(str, accumulate=True)]
```

Pero el mecanismo operativo de streaming **no** pasa por ese canal sino por el modo `custom` de LangGraph. Los nodos terminales emiten cada fragmento con `_emit_stream_chunk` (`state.py:68-84`):

```python
def _emit_stream_chunk(chunk_text, writer):
    resolved_writer = writer
    if resolved_writer is None:
        runtime = get_runtime()                       # contexto LangGraph
        resolved_writer = getattr(runtime, "stream_writer", None)
    if resolved_writer:
        resolved_writer({"stream_chunks": chunk_text})
```

- Si el nodo fue invocado con un `writer: StreamWriter` explícito (firma `def data_node(state, *, writer=None)`), se usa ese.
- Si no, se resuelve el `stream_writer` del runtime de LangGraph (`langgraph.runtime.get_runtime()`), lo que permite que los mismos nodos funcionen igual bajo `graph.stream(...)` sin pasar writers a mano.

El backend consume el grafo con **dos modos de stream simultáneos** (`backend/main.py:128`):

```python
for mode, event in graph.stream(input_state, config=config, stream_mode=["custom", "updates"]):
```

- `custom` → cada dict `{"stream_chunks": "<texto>"}` emitido por los nodos, en tiempo real.
- `updates` → el retorno de cada nodo al completarse; el backend lo usa como **red de seguridad**: si terminó el grafo y ningún chunk llegó por `custom` (p. ej. respuesta no-streaming), toma `output` del update y lo emite como un único chunk (`backend/main.py:163-171`).

```mermaid
sequenceDiagram
    participant N as Nodo terminal (data/rag/...)
    participant W as StreamWriter (runtime)
    participant G as graph.stream()
    participant B as backend (hilo + queue)
    participant F as Frontend (SSE)

    N->>W: _emit_stream_chunk("El IMACEC...")
    W->>G: evento modo "custom" {stream_chunks: ...}
    G->>B: (mode="custom", event)
    B->>F: data: {"type":"chunk","content":"El IMACEC..."}
    Note over N,G: al terminar el nodo
    G->>B: (mode="updates", {nodo: {output: ...}})
    B->>F: data: {"type":"done","content":"<texto completo>"}
```

El detalle del puente hilo/cola/SSE está en [08 · Backend, API y streaming](08-backend-api-streaming.md).

`state.py` incluye además `_yield_openai_stream_chunks` (`state.py:128-158`), un normalizador defensivo que extrae texto de cualquier forma de stream OpenAI/LangChain (deltas, mensajes, strings) — se reexporta desde `agent_graph.py` para compatibilidad con herramientas de debug.

---

## 4. Construcción del grafo y factories de nodos

Cada nodo se crea con una **factory** `make_*_node(...)` que recibe sus dependencias explícitas (inyección manual, lo que facilita el monkeypatching en tests):

| Factory (módulo `orchestrator/graph/nodes/`) | Dependencias inyectadas |
|---|---|
| `make_ingest_node(memory_adapter)` (`ingest.py`) | Memoria conversacional |
| `make_classify_node(intent_store, classify_fn, intent_info_builder)` (`classify.py`) | Intent store + funciones del clasificador |
| `make_router_node()` (`router.py`) | — (árbol de decisión puro; umbrales por env `ROUTER_TAU_*`) |
| `make_data_node(memory_adapter)` (`data.py`) | Memoria (reservado) |
| `make_rag_node(llm_adapter)` (`rag.py`) | `LLMAdapter` modo `rag` con retriever |
| `make_fallback_node(llm_adapter)` (`fallback.py`) | `LLMAdapter` (usa solo su `_chat`) — nodo unificado de 3 casos, genera sin memoria y con salida sanitizada |
| `make_memory_node(memory_adapter, intent_store)` (`memory.py`) | Memoria + intent store |

`build_graph()` (`agent_graph.py:114-158`) hace el cableado completo: crea los nodos con los backends singleton, agrega aristas fijas y la condicional, y compila con checkpointer:

```python
checkpointer = getattr(_MEMORY, "saver", None)
return builder.compile(checkpointer=checkpointer)
```

El `thread_id` que identifica cada hilo de conversación para el checkpointer es el `session_id` que envía el frontend (`backend/main.py:127`: `config = {"configurable": {"thread_id": session_id}}`).

El módulo también expone wrappers a nivel de módulo (`ingest_node`, `classify_node`, … en `agent_graph.py:58-104`) que reconstruyen el nodo en cada llamada usando los singletons globales — son la superficie que usan tests y herramientas de debug (`tools/debug_graph*.py`) sin compilar el grafo completo.

---

## 5. Estado entre turnos: `session.py`

Además del checkpointer nativo de LangGraph, PIBot guarda un **snapshot explícito del `AgentState`** al final de cada turno y lo recarga al inicio del siguiente:

- `persist_agent_state(memory_adapter, session_id, state)` (`session.py:81-92`): el nodo `memory` guarda `{"agent_state": snapshot}` vía `memory_adapter.save_checkpoint(...)`. El snapshot (`_snapshot_agent_state`, `session.py:57-78`) copia en profundidad pregunta, clasificación, intents, entidades, historial, `output` y un timestamp `recorded_at`.
- `load_previous_agent_state(memory_adapter, session_id)` (`session.py:40-54`): el nodo `ingest` lo recupera y lo deja en `state["history"]`, filtrando por una lista blanca de claves (`_coerce_agent_state`, `session.py:15-37`).
- `extract_latest_entity_from_history(history)` (`session.py:95-106`): camina la cadena `history → history → ...` (máximo 5 niveles) y devuelve la primera entidad encontrada. Lo usa el nodo `router` para **heredar** indicador/actividad/estacionalidad/región/período del turno anterior cuando el turno actual no los trae (el NER del turno actual siempre pisa lo heredado).

Este snapshot es hoy el único sustrato multi-turno: el *follow-up* explícito (herencia de ruta) quedó pospuesto para una fase 2 (ver [02 §3.3](02-clasificacion-y-ruteo.md)); lo que persiste es este backfill de entidades.

---

## 6. Bootstrap de backends: `backends.py`

`_ensure_backends()` (`agent_graph.py:44-55`) inicializa una sola vez cinco singletons de módulo:

| Singleton | Constructor | Fallback si falla |
|---|---|---|
| `_MEMORY` | `_safe_memory_adapter()` → `MemoryAdapter` (Postgres) | `_InProcessMemoryAdapter` (dict en RAM, sin checkpointer) |
| `_RETRIEVER` | `_safe_retriever()` → `create_retriever()` (PGVector→FAISS→Chroma) | `None` (RAG degradado) |
| `_RAG_LLM` | `_safe_llm(retriever=_RETRIEVER, mode="rag")` | `None` (el nodo responde mensaje de error) |
| `_FALLBACK_LLM` | `_safe_llm(retriever=None, mode="fallback")` | `None` |
| `_INTENT_STORE` | `_safe_intent_store()` → Postgres → Redis → memoria | `None` |

Detalles de `_safe_memory_adapter` (`backends.py:71-91`) que afectan la operación:

- `PG_FORCE_LOCALHOST` **por defecto es `1`**: en desarrollo local usa `PG_LOCALHOST_DSN` o `postgresql://postgres:postgres@localhost:5432/pibot`, ignorando `PG_DSN`. En Docker/K8s se exporta `PG_FORCE_LOCALHOST=0` para que respete `PG_DSN` (así lo hace `docker-compose.yml:23` y `k8s/configmap.yaml`).
- `REQUIRE_PG_MEMORY=1` convierte cualquier fallo de Postgres en un error fatal (no hay degradación silenciosa); es el valor usado en K8s.

`_InProcessMemoryAdapter` (`backends.py:17-68`) implementa la misma interfaz mínima (`on_user_turn`, `on_assistant_turn`, `get_window_for_llm`, `clear_session`) sobre un dict en memoria con tope de 200 turnos por sesión, y expone `saver = None` (⇒ el grafo se compila **sin** checkpointer).

Toda la cadena está pensada para que el bot **siempre levante**: sin Postgres pierde memoria persistente, sin PGVector pierde RAG, sin OpenAI los nodos LLM devuelven mensajes de error controlados — pero el grafo se compila y responde.

---

## 7. Tecnologías y dependencias del grafo

- **LangGraph ≥ 1.0** (`langgraph[postgres]` en `pyproject.toml`): `StateGraph`, `START/END`, canal `Topic`, `StreamWriter`, `get_runtime`, checkpointer `PostgresSaver`.
- **LangChain 1.x** solo en los nodos LLM (RAG/fallback) vía `LLMAdapter` — el nodo DATA usa el SDK de OpenAI directamente (ver [04 · Nodo DATA](04-nodo-data.md)).
- **Postgres** (psycopg 3 + pool) para checkpoints, turnos, facts e intents; **Redis** opcional para intent store y cache de series legacy.
- El grafo es **síncrono** (nodos funciones normales); la asincronía la aporta el backend ejecutándolo en un hilo dedicado por request ([08](08-backend-api-streaming.md)).

## Documentos relacionados

- [02 · Clasificación y ruteo](02-clasificacion-y-ruteo.md) — cómo se llega a `route_decision`.
- [07 · Memoria y persistencia](07-memoria-y-persistencia.md) — `MemoryAdapter`, tablas y checkpoints en detalle.
- [08 · Backend, API y streaming](08-backend-api-streaming.md) — consumo del grafo desde FastAPI.
- README existente del paquete: [`orchestrator/graph/README.md`](../../orchestrator/graph/README.md).
