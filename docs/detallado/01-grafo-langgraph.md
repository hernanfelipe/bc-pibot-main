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
    RT -->|"rag · calendar"| RG[rag]
    RT -->|"chitchat · econ_out_of_scope · ambiguous"| FB["fallback (3 rutas)"]
    DT --> MM[memory]
    RG --> MM
    FB --> MM
    MM --> END((END))
```

Los tres primeros nodos (`ingest`, `classify`, `router`) son **deterministas y sin LLM**: preparan contexto, clasifican la pregunta y deciden la ruta. El nodo `router` contiene el **árbol de decisión** sobre los scores de las 5 cabezas del clasificador setfit (macro → scope → tipo; detalle completo en [02 · Clasificación y ruteo](02-clasificacion-y-ruteo.md#3-nodo-router-el-árbol-de-decisión)). Los tres nodos terminales (`data`, `rag`, `fallback`) **generan la respuesta**; el `fallback` es un nodo unificado que atiende las tres rutas fuera de flujo (`chitchat`, `econ_out_of_scope`, `ambiguous`) leyendo `state["route_decision"]`. El nodo `memory` cierra el turno persistiendo todo.

La arista condicional se resuelve con `_route_from_router` (`agent_graph.py`):

```python
def _route_from_router(state: AgentState) -> str:
    decision = str(state.get("route_decision") or "ambiguous").strip().lower()
    return decision if decision in _ROUTE_MAP else "ambiguous"
    # _ROUTE_MAP: data→data | rag,calendar→rag |
    #             chitchat,econ_out_of_scope,ambiguous→fallback
```

> **Comportamiento real a tener presente:** son **seis decisiones sobre tres
> nodos**. `rag` y `calendar` convergen en el nodo rag (que deriva la inyección
> del calendario de la propia decisión); `chitchat`, `econ_out_of_scope` y
> `ambiguous` convergen en el nodo fallback unificado, que las usa para elegir
> su prompt: saluda, bloquea con guardrail fijo o pide clarificación — siempre
> **sin usar memoria conversacional** y con la salida sanitizada (ver
> [06 · Nodos LLM](06-nodos-llm.md)). El árbol vive como lógica dentro del nodo
> `router` (función pura `resolve_tree_route`), no como topología del grafo:
> los 5 scores llegan juntos de una sola llamada al clasificador, así que
> niveles intermedios como nodos solo agregarían saltos y checkpoints sin
> información nueva. La decisión de cada nivel queda auditable en el
> `routing_reason` del log `[ROUTER_NODE] PIBOT_TREE_ROUTE`.

---

## 2. `AgentState`: el estado compartido

`AgentState` es un `TypedDict` con `total=False` (`orchestrator/graph/state.py`): todos los campos son opcionales y cada nodo retorna solo el sub-diccionario de campos que modifica (patrón estándar de LangGraph, que hace *merge* del retorno sobre el estado).

```mermaid
classDiagram
    class AgentState {
        question: str
        session_id: str
        conversation_history: List~Dict~
        classification: ClassificationResult
        route_decision: str
        output: str
    }
    note for AgentState "route_decision ∈ {data, rag, calendar,\nchitchat, econ_out_of_scope, ambiguous}"
```

Campos clave y quién los escribe:

| Campo | Escrito por | Contenido |
|---|---|---|
| `question`, `session_id`, `conversation_history` | `ingest` | Pregunta saneada, id de sesión (o `graph-<uuid>` si no vino), ventana de historial desde memoria |
| `classification` | `classify` | `ClassificationResult` tipado (incluye los scores de ruteo del setfit) — única fuente de verdad de las señales del modelo. Las degradaciones son observables en el propio objeto: `None` si cayó la intent-api, `series.entities.normalized` vacío si fallaron las reglas; el detalle (`ok`/`api_error`/`normalize_error`) va al log `[CLASSIFY_NODE]` |
| `route_decision` | `router` | **Única clave que publica**: la decisión completa del árbol, seis valores sobre tres nodos. El nodo fallback elige su prompt con ella, rag deriva la inyección del calendario (`== "calendar"`) y el label de intención sale de `intent_label_for_route` |
| `output` | nodo terminal y luego `memory` | Texto final (memory le agrega el bloque `##FOLLOWUP_*`) |

No hay envelope de intents, entidades ni trazabilidad en el estado: las entidades viven solo en `classification.series.entities` (raw + normalized), los consumidores (rag, memory, suggestions) derivan lo que necesitan de `classification` + `route_decision`, y tanto el streaming como la observabilidad viajan por el canal `custom` (ver §3).

---

## 3. Streaming: el canal `custom`

El streaming no pasa por el `AgentState`: viaja por el modo `custom` de LangGraph
(`_emit_stream_chunk`, `state.py`), y es el **único** uso de ese canal — la
observabilidad va por los logs de cada nodo (§3.1).

```python
def _emit_stream_chunk(chunk_text, writer=None):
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

`state.py` incluye además `_yield_openai_stream_chunks`, un normalizador defensivo que extrae texto de cualquier forma de stream OpenAI/LangChain (deltas, mensajes, strings) — se reexporta desde `agent_graph.py` para compatibilidad con herramientas de debug.

### 3.1 Observabilidad: los logs de cada nodo

No hay campo de estado ni evento dedicado para la trazabilidad. Cada nodo la escribe en su propio logger, que es la fuente autoritativa:

| Log | Qué trae |
|---|---|
| `[CLASSIFY_NODE] status=…` | `ok` \| `api_error` \| `normalize_error` |
| `[ROUTER_NODE] PIBOT_TREE_ROUTE` | decisión, razón (`scope=0.31<0.70`) y los 5 scores |
| `[DATA_NODE] resolved entities (pre-rules) / (post-rules)` | `ResolvedEntities` antes y después del pipeline, con `applied_rules` |
| `[DATA_NODE] search_output_payloads kwargs=… / cuadro=… / target_series=…` | filtros de búsqueda, cuadro elegido y serie objetivo |

Las herramientas de QA los consumen de dos formas: `qa/qa.py` engancha el logger `orchestrator` a su propio archivo (`qa_trace.log`), y `qa/run_detail.py` —que necesita los datos estructurados para su reporte— instrumenta `stream_data_response` directamente, de donde saca las entidades post-reglas, la serie objetivo y `_url_debug`.

---

## 4. Construcción del grafo y factories de nodos

Cada nodo se crea con una **factory** `make_*_node(...)` que recibe sus dependencias explícitas (inyección manual, lo que facilita el monkeypatching en tests):

| Factory (módulo `orchestrator/graph/nodes/`) | Dependencias inyectadas |
|---|---|
| `make_ingest_node(memory_adapter)` (`ingest.py`) | Memoria conversacional |
| `make_classify_node()` (`classify.py`) | — (las funciones del clasificador se importan directo del módulo) |
| `make_router_node()` (`router.py`) | — (árbol de decisión puro; umbrales por env `ROUTER_TAU_*`) |
| `make_data_node(memory_adapter)` (`data.py`) | Memoria (reservado) |
| `make_rag_node(llm_adapter)` (`rag.py`) | `LLMAdapter` modo `rag` con retriever |
| `make_fallback_node(llm_adapter)` (`fallback.py`) | `LLMAdapter` (usa solo su `_chat`) — nodo unificado de 3 rutas, genera sin memoria y con salida sanitizada |
| `make_memory_node(memory_adapter)` (`memory.py`) | Memoria |

`build_graph()` (`agent_graph.py:114-158`) hace el cableado completo: crea los nodos con los backends singleton, agrega aristas fijas y la condicional, y compila con checkpointer:

```python
checkpointer = getattr(_MEMORY, "saver", None)
return builder.compile(checkpointer=checkpointer)
```

El `thread_id` que identifica cada hilo de conversación para el checkpointer es el `session_id` que envía el frontend (`backend/main.py:127`: `config = {"configurable": {"thread_id": session_id}}`).

El módulo también expone wrappers a nivel de módulo (`ingest_node`, `classify_node`, … en `agent_graph.py:58-104`) que reconstruyen el nodo en cada llamada usando los singletons globales — son la superficie que usan tests y herramientas de debug (`tools/debug_graph*.py`) sin compilar el grafo completo.

---

## 5. Estado entre turnos

El checkpoint explícito `agent_state` y el backfill de entidades entre turnos fueron **eliminados** (`session.py` ya no existe): todo turno se procesa standalone. Lo que persiste por sesión vive fuera del estado del grafo:

- La conversación en `session_turns` (`on_user_turn` en ingest / `on_assistant_turn` en memory) — es la ventana que rag recibe como `conversation_history`.
- Los facts de clasificación en `session_facts` (`set_facts` en el nodo memory).

El *follow-up* (herencia de entidades/ruta entre turnos) quedó pospuesto para una fase 2 (ver [02 §3.3](02-clasificacion-y-ruteo.md)); retomarlo implicará reintroducir una persistencia de entidades.

---

## 6. Bootstrap de backends: `backends.py`

`_ensure_backends()` (`agent_graph.py:44-55`) inicializa una sola vez cinco singletons de módulo:

| Singleton | Constructor | Fallback si falla |
|---|---|---|
| `_MEMORY` | `_safe_memory_adapter()` → `MemoryAdapter` (Postgres) | `_InProcessMemoryAdapter` (dict en RAM, sin checkpointer) |
| `_RETRIEVER` | `_safe_retriever()` → `create_retriever()` (PGVector→FAISS→Chroma) | `None` (RAG degradado) |
| `_RAG_LLM` | `_safe_llm(retriever=_RETRIEVER, mode="rag")` | `None` (el nodo responde mensaje de error) |
| `_FALLBACK_LLM` | `_safe_llm(retriever=None, mode="fallback")` | `None` |
| `_INTENT_STORE` | `_safe_classify_store()` → Postgres → Redis → memoria | `None` |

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
