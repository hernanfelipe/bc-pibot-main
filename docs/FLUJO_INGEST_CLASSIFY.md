# Flujo de datos: nodos `ingest` y `classify`

> Documento técnico standalone. Complementa la serie detallada:
> [01 · Grafo LangGraph](detallado/01-grafo-langgraph.md) (visión general del grafo) y
> [02 · Clasificación y ruteo](detallado/02-clasificacion-y-ruteo.md) (classify → router).
> Aquí el foco es el **flujo de datos**: qué claves del `AgentState` produce y consume cada
> nodo, el contrato tipado `ClassificationResult`, y propuestas de mejora de arquitectura.

Código analizado (branch `smena/rules`, actualizado tras `c5e2591` — eliminación de
`intent_info`):

| Archivo | Rol |
|---|---|
| `orchestrator/graph/agent_graph.py` | Cableado del grafo (edges, `_ROUTE_MAP`) |
| `orchestrator/graph/state.py` | `AgentState`, `IntentEnvelope`, `EntityPayload` |
| `orchestrator/graph/nodes/ingest.py` | Nodo ingest (sesión + memoria) |
| `orchestrator/graph/nodes/classify.py` | Nodo classify (señales crudas) |
| `orchestrator/graph/nodes/rag.py` | Deriva las señales del prompt desde el estado |
| `orchestrator/graph/session.py` | Carga/persistencia del snapshot de estado |
| `orchestrator/classifier/classifier_agent.py` | Cliente de la intent-api (`PREDICT_URL`) |
| `orchestrator/classifier/models.py` | `ClassificationResult` y dataclasses asociados |
| `orchestrator/llm/llm_adapter.py` | Consumidor final: kwargs explícitos del prompt |
| `orchestrator/utils/http_client.py` | `post_json` (urllib) |

---

## 1. Vista general del grafo

El grafo se construye en `build_graph()` (`orchestrator/graph/agent_graph.py:114-132`). El
camino `START → ingest → classify → router` es **fijo** — no hay edges condicionales entre
`ingest` y `classify` ni entre `classify` y `router`; toda la lógica de bifurcación vive
después, en la conditional edge del `router`:

```mermaid
flowchart LR
    START([START]) --> ingest
    ingest --> classify
    classify --> router
    router -. "data" .-> data
    router -. "rag" .-> rag
    router -. "fallback / out_of_scope" .-> fallback
    data --> memory
    rag --> memory
    fallback --> memory
    memory --> END([END])

    style ingest fill:#1f6feb,color:#fff
    style classify fill:#1f6feb,color:#fff
```

- `_ROUTE_MAP` (`agent_graph.py:101-106`) mapea la decisión del router al nodo destino;
  `fallback` y `out_of_scope` convergen en el mismo nodo `fallback` y se diferencian por
  `state["fallback_case"]`.
- `_route_from_router` (`agent_graph.py:109-111`) lee `state["route_decision"]` y degrada
  a `"fallback"` ante cualquier valor desconocido.
- Las dependencias de cada nodo se inyectan una sola vez en `_make_nodes()`
  (`agent_graph.py:52-67`): `ingest` recibe el `memory_adapter` singleton; `classify` no
  recibe nada (su dependencia, `PREDICT_URL`, es configuración de módulo).

**División de responsabilidades del tramo inicial** (filosofía "crudo hasta DATA"):

| Nodo | Responsabilidad | Lo que NO hace |
|---|---|---|
| `ingest` | Sesión + memoria: resolver `session_id`, registrar el turno, cargar historial y snapshot previo | Cero semántica: no interpreta la pregunta |
| `classify` | Traer las señales **crudas** de la intent-api y tiparlas en `ClassificationResult` | No normaliza entidades ni coerciona `req_form` |
| `router` | Árbol de decisión sobre los scores de las 5 cabezas | No parametriza la serie |
| `data` | Único consumidor que normaliza (`normalize_classification`) | — |

---

## 2. `AgentState`: el contrato del grafo

`AgentState` es un `TypedDict` con `total=False` (`orchestrator/graph/state.py:41-68`):
todas las claves son opcionales y los nodos pueden devolver **updates parciales** (dict con
solo las claves que producen), que LangGraph mergea sobre el estado acumulado.

Campos relevantes al tramo ingest/classify (productor → consumidor):

| Campo | Tipo | Producido por | Consumido por |
|---|---|---|---|
| `question` | `str` | entrada / **ingest** (coerción a texto + `strip`) | classify, router, data, LLM |
| `history` | `Optional[AgentState]` | **ingest** (snapshot del turno anterior) | router (backfill de entidades) |
| `conversation_history` | `List[Dict[str, str]]` | **ingest** (ventana de memoria o entrada) | nodos LLM (rag/fallback) |
| `context` | `Dict[str, Any]` | **ingest** (re-inyecta `session_id`) | varios |
| `session_id` | `str` | **ingest** (contexto → estado → uuid nuevo) | memory, data |
| `user_turn_id` | `int` | **ingest** (`memory_adapter.on_user_turn`) | memory |
| `entities` | `List[EntityPayload]` | **ingest** (siempre `[]`) → router (merge NER + backfill) | data |
| `classification` | `Any` (†) | **classify** (`ClassificationResult` o `None`) | router (scores), data (heads + NER), rag (entidades para el prompt/filtro RAG) |
| `intent` | `IntentEnvelope` | router | memory, rag (label para el prompt) |
| `calendar_intent` | `bool` | router (cabeza `calendario`) | rag → adapter (inyección del calendario) |
| `route_decision` | `str` | router | conditional edge |
| `router_scores` | `Dict[str, float]` | router | telemetría |

(†) `classification` está anotado como `Any` con el comentario
*"ClassificationResult, but typed late to avoid cycle"* (`state.py:48`): tiparlo
directamente crearía un ciclo de imports entre `orchestrator.graph` y
`orchestrator.classifier`. Ver propuesta de mejora §7.4.

Tipos auxiliares en el mismo archivo:

- `IntentEnvelope` (`state.py:13-20`): taxonomía nueva (`macro_cls`, `intent_cls`,
  `context_cls`) + claves legacy (`intent`, `context_mode`). Lo produce el router.
- `EntityPayload` (`state.py:23-38`): slot de entidad mergeada (indicador, actividad,
  región, período, clasificadores `*_cls`, `timeseries`). Lo puebla el router y lo
  refina data.

Helpers defensivos que usa ingest: `_ensure_text` (`state.py:100-105`, coerción a `str`)
y `_ensure_list` (`state.py:91-97`, clona la lista de mensajes).

---

## 3. Nodo `ingest`

**Archivo:** `orchestrator/graph/nodes/ingest.py`
**Fábrica:** `make_ingest_node(memory_adapter)` (`ingest.py:25`) → closure
`ingest_node(state: AgentState) -> AgentState` (`ingest.py:26`).

Su única misión es dejar el turno "listo para clasificar": texto limpio, sesión resuelta y
memoria conversacional cargada. **No hay normalización semántica** — solo
`_ensure_text(...).strip()` sobre `question` (`ingest.py:27`), consistente con el refactor
"clasificador crudo, normalización en nodo data".

### 3.1 Paso a paso

1. **Coerción del texto** (`ingest.py:27`): `question = _ensure_text(state.get("question", "")).strip()`.
2. **Clonado del historial entrante** (`ingest.py:28`): `_ensure_list(state.get("conversation_history"))`.
3. **Resolución de sesión** (`ingest.py:29-31`), en orden de prioridad:
   `context["session_id"]` → `state["session_id"]` → `f"graph-{uuid.uuid4().hex}"`.
   El valor resuelto se re-inyecta en `context["session_id"]`.
4. **Priming de memoria** (`ingest.py:35-44`), solo si hay `memory_adapter` y `session_id`,
   dentro de un único `try/except`:
   - `user_turn_id = memory_adapter.on_user_turn(session_id, question)` — registra el
     turno del usuario (solo si `question` no está vacía).
   - `memory_adapter.get_window_for_llm(session_id)` — si devuelve ventana, **reemplaza**
     el `conversation_history` entrante.
   - `load_previous_agent_state(memory_adapter, session_id)` — snapshot del estado del
     turno anterior → clave `history`.
   - Cualquier excepción se degrada en silencio (`logger.debug(..., exc_info=True)`):
     un fallo de memoria nunca tumba el grafo.
5. **Construcción del estado de salida** (`ingest.py:45-54`): devuelve un `AgentState`
   con `question`, `history`, `conversation_history`, `context`, `session_id`,
   `entities: []` (siempre vacío: el merge real lo hace el router) y, solo si existe,
   `user_turn_id`.

### 3.2 Diagrama de secuencia

```mermaid
sequenceDiagram
    autonumber
    participant G as LangGraph
    participant I as ingest_node
    participant M as memory_adapter
    participant S as session.py

    G->>I: state (question, context?, session_id?)
    I->>I: _ensure_text(question).strip()
    I->>I: resolver session_id (context - state - uuid nuevo)
    alt hay memory_adapter y session_id
        I->>M: on_user_turn(session_id, question)
        M-->>I: user_turn_id
        I->>M: get_window_for_llm(session_id)
        M-->>I: conversation_history (ventana)
        I->>S: load_previous_agent_state(adapter, session_id)
        S->>M: load_checkpoint(session_id)
        M-->>S: {checkpoint: {agent_state: ...}}
        S-->>I: snapshot filtrado por whitelist
    else fallo de memoria
        I->>I: logger.debug (degradacion silenciosa)
    end
    I-->>G: {question, history, conversation_history, context, session_id, entities: [], user_turn_id?}
```

### 3.3 El snapshot previo (`history`)

`load_previous_agent_state` (`orchestrator/graph/session.py:38-52`) llama
`memory_adapter.load_checkpoint(session_id)`, navega `checkpoint → agent_state` y filtra
el resultado con la **whitelist** de `_coerce_agent_state` (`session.py:15-35`):
`question`, `session_id`, `intent`, `classification`, `route_decision`,
`entities`, `history`, `conversation_history`, `context`, `user_turn_id`, `output`.
Cada valor se `deepcopy`-a, así el snapshot es inmune a mutaciones posteriores.

El simétrico `persist_agent_state` (`session.py:77-88`) corre al final del turno (nodo
memory) y guarda el mismo contrato — por eso `history` puede anidar recursivamente
(`history.history...`); `extract_latest_entity_from_history` (`session.py:91-102`) lo
recorre con tope de 5 niveles.

---

## 4. Nodo `classify`

**Archivo:** `orchestrator/graph/nodes/classify.py`
**Fábrica:** `make_classify_node()` sin argumentos (`classify.py:24`) → closure
`classify_node(state: AgentState) -> Dict[str, Any]` (`classify.py:37`).

A diferencia de ingest, devuelve un **update parcial** del estado (patrón LangGraph):
solo `{"classification": ...}`.

### 4.1 Contrato

- **Lee del estado:** únicamente `question` (`classify.py`). El historial
  conversacional **no participa** en la clasificación (decisión explícita del
  docstring) — cada turno se clasifica standalone; el seguimiento (followup)
  quedó pospuesto a una fase 2.
- **Escribe:** `classification` (`ClassificationResult` o `None`) — la única
  fuente de verdad de las señales del modelo en el estado.
- **Errores:** un `try/except` degrada a `None` con `logger.exception`
  (`classify.py:39-43`). Una intent-api caída **no tumba el grafo**: el router
  recibe `classification=None`, no encuentra scores y decide
  `fallback/ambiguous` (`router.py:121-122`).

### 4.2 Paso a paso (incluye el cliente de la intent-api)

El trabajo real vive en `orchestrator/classifier/classifier_agent.py`:

1. `classify_question(question)` (`classifier_agent.py:119`) loguea, mide latencia y
   delega en `_classify_via_predict_api`.
2. **POST a la intent-api** (`classifier_agent.py:75`):
   `post_json(PREDICT_URL, {"text": question}, timeout=PREDICT_TIMEOUT_SECONDS)`.
   - `PREDICT_URL`: `config.py` (default `http://localhost:8000/predict`).
   - `PREDICT_TIMEOUT_SECONDS`: env, default 10 s (`classifier_agent.py:31`).
   - `post_json` (`orchestrator/utils/http_client.py:43-76`) usa `urllib.request` y
     convierte todo error HTTP/parse en `RuntimeError` — sin reintentos.
3. **Bloque `interpretation`** (`classifier_agent.py:79-80`): se toma tal cual del
   payload (contrato único de la API 1.1.0: siempre `{routing, interpretation:
   {intents, entities}}`); si faltara o no fuera un dict, se trata como `{}` — ningún
   consumidor de más abajo necesita un caso especial. (La rama de compatibilidad con
   "respuestas planas" sin `interpretation` — nunca ejercida por ningún test — fue
   **retirada**, igual que `routing_tree`.)
4. **Entidades NER crudas** (`classifier_agent.py:82`):
   `interpretation["entities"]`, coaccionadas por
   `_coerce_entities_payload` (`classifier_agent.py:38-63`) al tipo garantizado
   `Dict[str, List[str]]`:

   ```python
   # Lo que puede llegar:                # Lo que sale:
   {"indicator": ["pib"],                {"indicator": ["pib"],
    "period": "2024",              →      "period": ["2024"],     # escalar → lista
    "region": [None, " biobío "],         "region": ["biobío"],   # None fuera, strip
    "": ["x"]}                            }                       # clave vacía descartada
   ```

5. **Bloque `routing` crudo** (`classifier_agent.py:84-85`) → `RoutingSignals.raw`
   (solo trazabilidad).
6. **Cabezas de ruteo** (`classifier_agent.py:93-100`): 5 nombres fijos conocidos
   (`ROUTER_HEADS`), construidos **directo** — sin función intermedia — con
   `BinaryHeadPrediction.from_payload(routing_payload.get(head))` uno por uno, igual
   que los heads finos de abajo. (Antes vivía en una función `_extract_routing_signals`
   que además normalizaba mayúsculas/espacios en los nombres de cabeza — sin ningún
   test que lo ejerciera; se retiró junto con la función.)
7. **Heads finos** (`classifier_agent.py:107-114`): del bloque `intents` se construyen
   `calc_mode`, `activity`, `region`, `investment` y `req_form` con
   `HeadPrediction.from_payload`, que acepta tres formas:

   ```python
   {"label": "yoy", "confidence": 0.99}  →  HeadPrediction(label="yoy", confidence=0.99)
   "yoy"                                 →  HeadPrediction(label="yoy", confidence=None)
   None                                  →  HeadPrediction()  # ambos None
   ```

8. Se arma el `ClassificationResult` (`classifier_agent.py:105-116`) con
   `predict_raw` = payload completo (trazabilidad, QA, telemetría). Es lo único
   que el nodo escribe en el estado: las señales que consumen los prompts
   (label de intención, entidades, flag de calendario) las derivan los nodos
   rag/fallback directamente del estado — no existe una proyección
   `intent_info` paralela.

### 4.3 Diagrama de secuencia

```mermaid
sequenceDiagram
    autonumber
    participant G as LangGraph
    participant C as classify_node
    participant A as classifier_agent
    participant API as intent-api (/predict)

    G->>C: state (solo lee question)
    C->>A: classify_question(question)
    A->>API: POST {text: question} (timeout 10s)
    API-->>A: payload {routing, interpretation: {intents, entities}}
    A->>A: _coerce_entities_payload / HeadPrediction.from_payload
    A->>A: BinaryHeadPrediction.from_payload x 5 (P(clase 1))
    A-->>C: ClassificationResult (CRUDO)
    C-->>G: {classification}
    Note over C: cualquier excepcion → None + logger.exception<br/>(el grafo sigue: router degrada a fallback)
```

Los tres helpers del parseo (`_coerce_entities_payload`, `HeadPrediction.from_payload`,
`BinaryHeadPrediction.from_payload`) son la **aduana** entre el JSON flexible de la
intent-api y el contrato tipado del grafo: el primero normaliza la *forma* de las
entidades (set abierto de claves, valores heterogéneos — necesita un loop genérico),
el segundo la *forma* de cada head fino, y el tercero la *semántica* de las cabezas
binarias (siempre P(clase 1), ver §5.2). Estos dos últimos se llaman **directo**, uno
por head, tanto para `intents` (heads finos) como para `routing` (cabezas de ruteo):
son 5 nombres fijos conocidos en ambos casos, así que no hace falta una función
intermedia — la coerción por-valor ya vive completa en `models.py`; lo que la
propuesta §7.3 deja pendiente es el parser de topología del resto del payload.

### 4.4 Consumo aguas abajo: del resultado crudo al prompt

Tras la eliminación de `intent_info` (commit `c5e2591`), los prompts LLM ya no reciben
un dict pre-cocinado: el nodo **rag** deriva las señales del estado justo antes de
invocar al adapter, y el `LLMAdapter` las recibe como **kwargs explícitos keyword-only**
(`llm_adapter.py:241`, `_build_messages(question, history, *, intent_label, entities,
calendar_intent)`):

| Kwarg del adapter | Derivación en el nodo rag | Fuente en el estado |
|---|---|---|
| `intent_label` | `_intent_label_from_state` (`rag.py:169`) | `intent.intent_cls` (envelope del router; fallback al `intent` legacy) |
| `entities` | `_entities_from_state` (`rag.py:179`) | `classification.series.entities.normalized` si data corrió; si no, `raw` (spans NER) |
| `calendar_intent` | lectura directa | `state["calendar_intent"]` (cabeza `calendario` del router) |

El nodo **fallback** no pasa por el adapter: invoca el chat directo con solo el prompt
del caso + la pregunta (garantía estructural de que no se filtra historia ni señales
del clasificador). El nodo **data** genera su respuesta por su propio pipeline.

---

## 5. Modelos de clasificación (`orchestrator/classifier/models.py`)

Todos son `@dataclass` (no pydantic). El módulo es el **contrato tipado del grafo**: el
clasificador los construye con las señales crudas de `/predict`; el router consume
`RoutingSignals` y el nodo data consume `SeriesSignals`.

```mermaid
classDiagram
    class ClassificationResult {
        +RoutingSignals routing
        +SeriesSignals series
        +Optional~dict~ predict_raw
    }
    class RoutingSignals {
        +BinaryHeadPrediction macro
        +BinaryHeadPrediction scope
        +BinaryHeadPrediction data
        +BinaryHeadPrediction metodologia
        +BinaryHeadPrediction calendario
        +Optional~dict~ raw
        +scores() Optional~Dict~
    }
    class BinaryHeadPrediction {
        <<frozen>>
        +Optional~float~ p_true
        +Optional~int~ label
        +Optional~float~ confidence
        +from_payload(payload) BinaryHeadPrediction
    }
    class SeriesSignals {
        +HeadPrediction calc_mode
        +HeadPrediction activity
        +HeadPrediction region
        +HeadPrediction investment
        +HeadPrediction req_form
        +EntitySignals entities
    }
    class EntitySignals {
        +Dict raw
        +Dict normalized
    }
    class HeadPrediction {
        <<frozen>>
        +Optional~str~ label
        +Optional~float~ confidence
        +from_payload(payload) HeadPrediction
    }
    ClassificationResult *-- RoutingSignals
    ClassificationResult *-- SeriesSignals
    RoutingSignals *-- BinaryHeadPrediction : x5 cabezas
    SeriesSignals *-- EntitySignals
    SeriesSignals *-- HeadPrediction : x5 heads
```

### 5.1 Detalle por clase

**`HeadPrediction`** (`models.py:14-36`, `frozen=True`) — predicción de un head:

| Campo | Tipo | Nota |
|---|---|---|
| `label` | `Optional[str]` | |
| `confidence` | `Optional[float]` | confianza del label *predicho* |

**`BinaryHeadPrediction`** (`models.py:44-93`, `frozen=True`) — una cabeza binaria del árbol
de ruteo (mismo patrón que `HeadPrediction`, especializado para binarias):

| Campo | Tipo | Semántica |
|---|---|---|
| `p_true` | `Optional[float]` | señal **canónica**: P(clase 1); es lo único que el árbol compara contra τ |
| `label` | `Optional[int]` | 0\|1 crudo de la API (procedencia; `None` si el payload no traía label binario) |
| `confidence` | `Optional[float]` | confianza del label *predicho* |

`from_payload` absorbe la coerción que antes vivía en
`classifier_agent._coerce_router_score`: float directo, `{label, confidence}` (con la
inversión `1-c` si `label==0`), `{score|prob|probability}`, y las guardas anti-`bool`.

**`RoutingSignals`** (`models.py:95-121`) — insumo del árbol de ruteo, ahora **simétrico
a `SeriesSignals`**: 5 cabezas tipadas nombradas en `ROUTER_HEADS` (`models.py:41`):

| Campo | Tipo | Semántica |
|---|---|---|
| `macro`, `scope`, `data`, `metodologia`, `calendario` | `BinaryHeadPrediction` | una por cabeza binaria del setfit |
| `raw` | `Optional[dict]` | bloque `routing` crudo de la API (trazabilidad; incluye el `routing.intent` legacy) |
| `scores` *(propiedad)* | `Optional[Dict[str, float]]` | derivada: `{head: p_true}` solo con cabezas pobladas — es lo que consume el router, sin cambios en su código |

**`EntitySignals`** (`models.py:124-134`) — entidades NER:

| Campo | Tipo | Semántica |
|---|---|---|
| `raw` | `Dict[str, List[str]]` | slots tal cual la API — única fuente al clasificar |
| `normalized` | `Dict[str, Any]` | **vacío al clasificar**; lo llena el nodo data vía `normalize_classification` |

**`SeriesSignals`** (`models.py:137-155`) — parametriza la búsqueda de la serie en el nodo
data: los 5 heads finos (`calc_mode`, `activity`, `region`, `investment`, `req_form`,
cada uno `HeadPrediction`) + `entities` (`EntitySignals`).

> No existe head `intent` fino: la intención de la consulta la decide el **árbol de
> ruteo** sobre `RoutingSignals.scores` (la API 1.1.0 no expone un head
> value/variation/...; el `routing.intent` legacy quedó solo en `RoutingSignals.raw`
> para trazabilidad) — `models.py:144-148`.

**`ClassificationResult`** (`models.py:158-175`) — el contenedor raíz:

| Campo | Tipo | Consumidor |
|---|---|---|
| `routing` | `RoutingSignals` | nodo **router** (scores del árbol) |
| `series` | `SeriesSignals` | nodo **data** (heads + NER crudas) |
| `predict_raw` | `Optional[dict]` | payload completo de `/predict` (trazabilidad, telemetría, QA) |

### 5.2 Conversión a P(clase 1)

`_classify_via_predict_api` (`classifier_agent.py:93-100`) lee el bloque `routing` del
payload (formato API 1.1.0: `{head: {label: 0|1, confidence: c}}`) y construye las 5
cabezas **directo**, una por una, con `BinaryHeadPrediction.from_payload(routing_payload
.get(head))` — mismo patrón que los heads finos de `SeriesSignals`; los 5 nombres
(`ROUTER_HEADS` en `models.py`) son fijos y conocidos, así que no hace falta iterar ni
una función intermedia. La conversión por cabeza tiene una sutileza **crítica para el
gate de scope**: la confianza es del label *predicho*, no de la clase 1. Por eso:

```
P(clase 1) = c        si label == 1
P(clase 1) = 1 - c    si label == 0
```

Coercer `c` directo rompería el árbol: un *rechazo confiado* (`label=0, confidence=0.93`)
pasaría como aceptación (0.93 > τ). Solo se consultan las 5 cabezas de
`ROUTER_HEADS = ("macro", "scope", "data", "metodologia", "calendario")` — las entradas
legacy `intent`/`context` que trae el bloque `routing` (labels string, no cabezas de
ruteo) simplemente nunca se leen, porque no se itera el dict completo. (El bloque
alternativo `routing_tree` — contrato anterior a la API 1.1.0, `{head: float}` sin
procedencia — fue **retirado**: ya no se lee.)

---

## 6. Flujo de datos end-to-end

Cómo se va poblando el `AgentState` a lo largo del turno (las claves en cada caja son las
que **agrega o modifica** ese nodo):

```mermaid
flowchart TB
    IN["entrada del turno<br/>question, context?, session_id?,<br/>conversation_history?"]
    ING["ingest<br/>question (strip), session_id, context,<br/>conversation_history (ventana memoria),<br/>history (snapshot previo), entities=[ ],<br/>user_turn_id?"]
    CLS["classify<br/>classification: ClassificationResult crudo<br/>(unica fuente de verdad del modelo)"]
    RTR["router<br/>route_decision, router_scores,<br/>routing_reason, calendar_intent,<br/>fallback_case?, intent (envelope),<br/>entities (merge NER + backfill)"]
    DATA["data<br/>normalize_classification →<br/>series.entities.normalized,<br/>req_form coercionado,<br/>data_params, series_fetch_*, output"]
    RAG["rag<br/>output (deriva intent_label, entities y<br/>calendar_intent del estado → adapter)"]
    FBK["fallback<br/>output (según fallback_case)"]
    MEM["memory<br/>persist_agent_state (snapshot → checkpoint)"]

    IN --> ING --> CLS --> RTR
    RTR -->|"scores: macro≥τ, scope≥τ, data gana"| DATA
    RTR -->|"calendario o metodologia ganan"| RAG
    RTR -->|"macro o scope bajo umbral, o ambiguo"| FBK
    DATA --> MEM
    RAG --> MEM
    FBK --> MEM
```

Puntos clave del flujo:

1. **`ingest` no interpreta nada**: produce contexto de sesión. La única señal semántica
   que viaja hacia adelante es `question` limpia.
2. **`classify` es una función pura de `question`** (más el efecto del POST): no mira
   historial ni estado previo. Todo lo que sabe del turno cabe en `{"text": question}`.
3. **El estado transporta señales crudas** hasta que alguien las necesita canónicas:
   - el **router** consume `classification.routing.scores` (ya convertidos a P(clase 1))
     y umbralea con `τ_macro=0.5`, `τ_scope=0.7`, `τ_type=0.5`
     (`router.py:57-59`, override por env `ROUTER_TAU_*`);
   - el **nodo data** es el único que invoca `normalize_classification`
     (`orchestrator/graph/nodes/data.py:50-108`): llena `series.entities.normalized`,
     coerciona `req_form` (point→range si el período abarca más de un punto, conservando
     la confianza) y publica `interpretation.entities_normalized` en `predict_raw`.
     Es idempotente: si `normalized` ya está poblado, retorna sin recomputar.
4. **Excepción a la regla**: el override "primer dato" del router
   (`router.py:254-271`) necesita el indicador canónico *antes* de que data normalice,
   así que canonicaliza por su cuenta con `normalize_frequency`/`normalize_indicator`
   (`_canonical_indicator`, `router.py:209-225`). Ver propuesta §7.7.
5. **Degradación en cadena**: intent-api caída → `classification=None` →
   `router_scores` ausentes → `fallback/ambiguous` → el usuario recibe una petición de
   clarificación en vez de un error.

Ejemplo de payload de `/predict` (formato API 1.1.0) y a dónde va cada bloque:

```jsonc
{
  "text": "¿cuánto creció el PIB en 2024?",
  "routing": {                                  // → RoutingSignals.raw (trazabilidad)
    "macro":       { "label": 1, "confidence": 0.98 },   // ┐
    "scope":       { "label": 1, "confidence": 0.91 },   // │ BinaryHeadPrediction
    "data":        { "label": 1, "confidence": 0.83 },   // │ .from_payload x 5
    "metodologia": { "label": 0, "confidence": 0.93 },   // │   (p_true: 0.98, 0.91,
    "calendario":  { "label": 0, "confidence": 0.98 }    // ┘    0.83, 0.07, 0.02)
  },
  "interpretation": {
    "intents": {                                // → SeriesSignals (5 HeadPrediction)
      "calc_mode":  { "label": "yoy",      "confidence": 0.99 },
      "activity":   { "label": "none",     "confidence": 0.99 },
      "region":     { "label": "none",     "confidence": 0.99 },
      "investment": { "label": "none",     "confidence": 0.99 },
      "req_form":   { "label": "range",    "confidence": 0.99 }
    },
    "entities": { "indicator": ["pib"], "period": ["2024"] }  // → EntitySignals.raw
  }
  // payload completo → ClassificationResult.predict_raw
}
```

### 6.1 El objeto parseado, elemento por elemento

Así queda `state["classification"]` después de que la "aduana" de §4.2 procesa el
payload anterior — es exactamente lo que reciben router, data y rag:

```python
ClassificationResult(
    # ── Lo que consume el ROUTER ─────────────────────────────────────────────
    routing=RoutingSignals(
        # 5 cabezas tipadas (mismo patrón que SeriesSignals). p_true es el
        # canónico P(clase 1); label/confidence conservan la procedencia.
        macro=BinaryHeadPrediction(p_true=0.98, label=1, confidence=0.98),  # ≥ τ_macro=0.5 ✓
        scope=BinaryHeadPrediction(p_true=0.91, label=1, confidence=0.91),  # ≥ τ_scope=0.7 ✓
        data=BinaryHeadPrediction(p_true=0.83, label=1, confidence=0.83),   # gana el tipo → DATA
        metodologia=BinaryHeadPrediction(p_true=0.07, label=0, confidence=0.93),  # 1 - 0.93 (rechazo confiado)
        calendario=BinaryHeadPrediction(p_true=0.02, label=0, confidence=0.98),   # 1 - 0.98
        raw={                       # bloque `routing` tal cual la API (trazabilidad;
            "macro":       {"label": 1, "confidence": 0.98},   # aquí también quedan
            "scope":       {"label": 1, "confidence": 0.91},   # las entradas legacy
            "data":        {"label": 1, "confidence": 0.83},   # intent/context si la
            "metodologia": {"label": 0, "confidence": 0.93},   # API las manda)
            "calendario":  {"label": 0, "confidence": 0.98},
        },
    ),
    # routing.scores (propiedad derivada) → lo único que mira el árbol:
    #   {"macro": 0.98, "scope": 0.91, "data": 0.83, "metodologia": 0.07, "calendario": 0.02}
    # ── Lo que consume el nodo DATA (y rag para el prompt/filtro) ────────────
    series=SeriesSignals(
        calc_mode=HeadPrediction(label="yoy", confidence=0.99),      # variación anual
        activity=HeadPrediction(label="none", confidence=0.99),      # sin sector
        region=HeadPrediction(label="none", confidence=0.99),        # sin región
        investment=HeadPrediction(label="none", confidence=0.99),    # sin inversión
        req_form=HeadPrediction(label="range", confidence=0.99),     # pide un rango
        entities=EntitySignals(
            raw={"indicator": ["pib"], "period": ["2024"]},   # spans NER tal cual
            normalized={},   # ← VACÍO en este punto: lo llena el nodo data
        ),
    ),
    # ── Trazabilidad / QA / telemetría ────────────────────────────────────────
    predict_raw={
        "text": "¿cuánto creció el PIB en 2024?",
        "routing": {...},           # copia íntegra del payload de /predict
        "interpretation": {...},
    },
)
```

Claves de lectura del ejemplo:

- **`p_true` ya viene convertido**: las cabezas con `label=0` guardan
  `1 - confidence` (§5.2), y a diferencia del diseño anterior la procedencia
  (`label`, `confidence`) queda en la propia cabeza — auditar un score ya no exige
  bucear en `raw`. El router solo compara `scores` (propiedad derivada) contra
  umbrales.
- **`series.entities.normalized` está vacío** — es la marca de que la clasificación
  está cruda. Con estos scores el router decide `data`, y recién ahí
  `normalize_classification` lo llena. Para esta pregunta el resultado real es:

```python
# Después de que el nodo data invoca normalize_classification(classification):
entities.normalized = {
    "indicator":   ["pib"],                      # canónico
    "seasonality": ["nsa"],                      # default: serie original
    "frequency":   ["a"],                        # inferida del período "2024" (anual)
    "activity":    [], "region": [], "investment": [], "price": [],  # sin señal
    "period":      ["2024-01-01", "2024-12-31"], # span "2024" → rango [inicio, fin]
}
# Además publica interpretation.entities_normalized en predict_raw y, si el
# período abarca más de un punto, coerciona series.req_form (point → range).
```

  Todas las entidades salen como **listas** (`period` como rango `[inicio, fin]` o
  `None`) — output real de `normalize_entities` (`normalizer.py:540-545`).
- **`predict_raw` conserva el payload completo** aunque `scores` y los heads ya lo
  resuman: si la API cambia su contrato, la trazabilidad no se pierde.
- Si la pregunta hubiera ido por **rag** (p. ej. metodología), `normalized` quedaría
  vacío todo el turno y el adapter recibiría `entities.raw` para el filtro RAG (§4.4).

---

## 7. Propuestas de mejora de arquitectura

Cada propuesta indica el problema observado (con referencia al código), la mejora
sugerida y su trade-off. Están ordenadas por relación beneficio/esfuerzo estimada.

### 7.1 Estado de error explícito para la clasificación

- **Problema.** `classification=None` es ambiguo: puede significar "intent-api caída",
  "payload ilegible" o "aún no clasificado" (`classify.py:39-43`). El router solo ve
  ausencia de scores y reporta `router_scores ausentes` (`router.py:121-122`); la
  telemetría no puede distinguir un outage del modelo de una pregunta genuinamente
  ambigua, y el mensaje al usuario ("¿puedes aclarar?") es engañoso si el problema fue
  infraestructura.
- **Propuesta.** Agregar al `AgentState` un campo `classification_status`
  (`"ok" | "api_error" | "parse_error"`) y opcionalmente `classification_error` (mensaje
  corto), poblados por `classify_node`. El router puede entonces elegir un
  `fallback_case` específico (p. ej. `service_degraded` con un prompt honesto) y los
  dashboards pueden alertar sobre tasa de `api_error`.
- **Trade-off.** Una clave más en el estado y un caso más en el nodo fallback; mínimo.

### 7.2 Resiliencia del cliente HTTP

- **Problema.** `post_json` (`http_client.py:43-76`) usa `urllib` sin reintentos: un
  error transitorio de red (reset, 502 de un balanceador, cold start del microservicio)
  degrada el turno completo a fallback aunque el segundo intento hubiera funcionado.
- **Propuesta.** Reintento corto con backoff (p. ej. 2 intentos extra, 0.2 s/0.5 s) solo
  para errores transitorios (URLError, 5xx), manteniendo el presupuesto total bajo el
  timeout del turno. Si el tráfico crece, considerar sesión con keep-alive
  (`httpx`/`requests.Session`) para amortizar el handshake por request.
- **Trade-off.** Latencia extra en el peor caso (API realmente caída): hoy ~10 s de
  timeout, con retries podría casi duplicarse — conviene bajar el timeout por intento
  (p. ej. 5 s) al introducirlos.

### 7.3 Validar el contrato de `/predict` con un esquema único — ◐ avance parcial

- **Avance.** La coerción **por-valor** ya vive completa en `models.py`: los heads finos
  con `HeadPrediction.from_payload` y las cabezas de ruteo con
  `BinaryHeadPrediction.from_payload` (que absorbió `_coerce_router_score`). El contrato
  dual `routing_tree`/`routing` que existía para los scores de ruteo se simplificó
  (se retiró el soporte a `routing_tree`, legado que la API 1.1.0 en producción nunca
  manda) y la función intermedia `_extract_routing_signals` se eliminó por completo:
  las 5 cabezas se construyen directo en `_classify_via_predict_api`, una llamada a
  `BinaryHeadPrediction.from_payload` por head — mismo patrón que los heads finos de
  `SeriesSignals`, sin envoltorio de función ni normalización de mayúsculas/espacios
  no ejercida por ningún test. Queda pendiente el parser de **topología** del resto
  del payload.
- **Problema restante.** La detección de bloques sigue dispersa en
  `_classify_via_predict_api` (`classifier_agent.py`): `interpretation` vs payload
  plano, `_coerce_entities_payload`.
- **Propuesta.** Un parser único (pydantic o un `from_predict_payload` en `models.py`)
  que valide el payload completo y produzca `ClassificationResult` o un error tipado.
  Si la intent-api introduce un `schema_version` a futuro, el orquestador puede loguear
  y alertar sobre versiones inesperadas en lugar de degradar silenciosamente campo por
  campo.
- **Trade-off.** pydantic agrega dependencia y algo de latencia de validación
  (despreciable frente a los 10 s de presupuesto HTTP); la alternativa dataclass-parser
  mantiene cero dependencias.

### 7.4 Tipar `classification` en `AgentState`

- **Problema.** `classification: Any` (`state.py:48`) por un ciclo de imports
  (`graph.state` ↔ `classifier.models`). Se pierde autocompletado y chequeo estático en
  todos los consumidores; el router accede con `getattr(classification, "routing", None)`
  (`router.py:178`) en vez de atributos tipados.
- **Propuesta.** `classifier/models.py` ya no importa nada del grafo, así que el ciclo es
  evitable: importar bajo `if TYPE_CHECKING:` en `state.py` y anotar
  `classification: Optional["ClassificationResult"]`. (El import faltante de `Any` en
  `classify.py` que acompañaba a esta deuda ya quedó corregido en `c5e2591`.)
- **Trade-off.** Ninguno real; solo cuidar que `models.py` se mantenga sin dependencias
  del grafo (vale documentarlo en su docstring).

### 7.5 Homogeneizar el patrón de updates de los nodos

- **Problema.** `ingest` reconstruye y devuelve un estado casi completo (`next_state`,
  `ingest.py:45-55`) mientras `classify` devuelve un update parcial (`classify.py:44`).
  La mezcla de patrones es propensa a errores: si mañana un nodo previo a ingest agrega
  una clave, ingest la dejaría pasar solo porque LangGraph mergea — pero el lector del
  código no puede saber qué claves "sobreviven" sin conocer la semántica de merge; y si
  ingest algún día pisara una clave con un default (como hace con `entities: []`),
  silenciosamente destruiría estado ajeno.
- **Propuesta.** Estandarizar todos los nodos a updates parciales (devolver solo lo que
  producen) y documentarlo en `graph/README.md`. Para ingest el cambio es cosmético: su
  dict actual ya es de facto "lo que produce".
- **Trade-off.** Toque menor a varios nodos; riesgo bajo si se hace con la suite de
  regresión verde.

### 7.6 Reducir la duplicación `intent_info` ↔ `classification` — ✅ implementada

- **Problema (histórico).** `build_intent_info` copiaba a un dict `intent_info` datos que
  ya vivían tipados en `classification` (`entities`, `normalized`, `router_scores`,
  `predict_raw`) más placeholders (`intent="unknown"`, `score=0.0`) que el router pisaba
  después. Dos fuentes de verdad del mismo dato viajaban por el estado y se persistían
  ambas en el checkpoint.
- **Solución aplicada.** `intent_info` fue **eliminado** del grafo: `classify_node`
  produce solo `classification`; el `LLMAdapter` recibe señales explícitas
  (`intent_label`, `entities`, `calendar_intent`) que el nodo rag deriva del estado
  (`_intent_label_from_state` / `_entities_from_state`, `rag.py`); el router publica sus
  productos solo como claves de primer nivel (`router_scores`, `intent`, `calendar_intent`,
  `fallback_case`, `routing_reason`). Los campos muertos (`score=0.0` placeholder,
  `spans=[]`, `facts` legacy) desaparecieron con el dict.

### 7.7 Unificar la canonicalización puntual del router

- **Problema.** El override "primer dato" (`router.py:254-271`) necesita saber si el
  indicador es `pib`/`imacec` antes de que data normalice, así que replica normalización
  por su cuenta (`_canonical_indicator`, `router.py:209-225`, llama
  `normalize_frequency`/`normalize_indicator` span por span). Es lógica de normalización viviendo en el router, con riesgo de
  divergir de `normalize_classification`.
- **Propuesta.** Extraer un helper compartido en `orchestrator/normalizer` (p. ej.
  `canonical_indicator(spans, frequency_spans) -> Optional[str]`) usado por ambos. La
  alternativa mayor — normalizar todas las entidades entre classify y router — rompería
  la filosofía "crudo hasta DATA" y haría pagar el costo de normalización a las rutas
  rag/fallback que no la necesitan; no se recomienda.
- **Trade-off.** El helper agrega una pieza más al normalizer, pero elimina la
  duplicación sin tocar la arquitectura.

### 7.8 Paralelizar memoria y clasificación (opcional, si la latencia aprieta)

- **Problema.** El turno es estrictamente secuencial: primero el I/O de memoria de ingest
  (3 llamadas al adapter) y recién después el POST a `/predict`. Pero `classify` solo
  depende de `question` — no necesita nada de lo que ingest produce.
- **Propuesta.** Fan-out desde START a dos ramas paralelas (`ingest` ‖ `classify`) que
  convergen en `router` (LangGraph mergea los updates parciales sin conflicto: escriben
  claves disjuntas). El único acople es el strip de `question` — trivialmente movible a
  un pre-paso o duplicable.
- **Trade-off.** Complejidad real en el grafo (join, orden de merge, checkpointing de
  ramas) a cambio de ahorrar la latencia de memoria (normalmente milisegundos frente a
  los cientos de ms del modelo). Solo vale la pena con evidencia de latencia de memoria
  alta (p. ej. Redis/BD remota); medir antes de hacerlo.

### 7.9 Inmutabilidad de `ClassificationResult`

- **Problema.** `normalize_classification` **muta in place** el objeto compartido del
  estado (`data.py:91-105`): llena `series.entities.normalized`, reemplaza
  `series.req_form` y escribe dentro de `predict_raw`. Un objeto que cruza checkpoints
  y telemetría cambia de forma a mitad del turno; cualquier consumidor que lo leyó antes
  (o un snapshot serializado temprano) ve una versión distinta del "mismo" dato, y la
  idempotencia por bandera (`if normalized: return`) es frágil ante `normalized`
  parcialmente poblado.
- **Propuesta.** Volver `SeriesSignals`/`EntitySignals`/`ClassificationResult` frozen (como
  ya lo es `HeadPrediction`) y que `normalize_classification` devuelva un
  `ClassificationResult` nuevo (`dataclasses.replace`) que el nodo data escriba como
  update de `classification`. El estado pasa a tener historia clara: crudo hasta router,
  normalizado desde data.
- **Trade-off.** Toca el contrato de `normalize_classification` y a sus llamadores
  (nodo data y tests); además `predict_raw` es un dict anidado — congelarlo de verdad
  exigiría copias profundas o `MappingProxyType`. Con §7.6 ya implementada (una sola
  fuente de verdad), este es el siguiente paso natural para cerrar la trazabilidad.

### Resumen priorizado

| # | Propuesta | Esfuerzo | Impacto |
|---|---|---|---|
| 7.1 | `classification_status` explícito | Bajo | Telemetría y UX honesta ante outages |
| 7.4 | Tipar `classification` (`TYPE_CHECKING`) | Bajo | DX / chequeo estático |
| 7.2 | Retries con backoff en `post_json` | Bajo | Menos fallbacks por errores transitorios |
| 7.7 | Helper compartido de canonicalización | Bajo | Elimina duplicación router/normalizer |
| 7.5 | Updates parciales homogéneos | Medio | Previsibilidad del merge de estado |
| 7.3 | Esquema único del payload `/predict` | Medio | Contrato versionado con la intent-api |
| 7.6 | ~~`intent_info` derivado en un solo lugar~~ | — | ✅ Implementada: `intent_info` eliminado |
| 7.9 | `ClassificationResult` inmutable | Alto | Trazabilidad de checkpoints |
| 7.8 | Paralelizar ingest ‖ classify | Alto | Latencia (solo con evidencia) |
