# Grafo LangGraph

Controla la orquestación completa de cada turno. Todos los nodos comparten un `AgentState`
centralizado y emiten chunks en vivo mediante LangGraph Topics + `StreamWriter`.

## Topología

```mermaid
flowchart TD
    START((START)) --> IN["<b>ingest</b><br/>sesión + turn_id<br/>memoria → conversation_history"]

    IN --> CL["<b>classify</b><br/>1 llamada HTTP a intent-api:<br/>setfit 5 cabezas → router_scores<br/>JointBERT NER → entidades"]

    CL --> RT{"<b>router</b><br/>árbol de decisión<br/>(función pura + umbrales)"}

    RT -->|"data"| DT["<b>data</b><br/>reglas de negocio + data_store<br/>function calling → cifras"]
    RT -->|"metodologia / calendario"| RG["<b>rag</b><br/>retrieval PGVector<br/>calendar_intent: inyecta calendario"]
    RT -->|"macro&lt;τ · scope&lt;τ · ambiguo"| FB["<b>fallback</b> unificado · 3 casos<br/>chitchat / econ OOS / ambiguo<br/>sin memoria · salida sanitizada"]

    DT --> MM["<b>memory</b><br/>persiste turno + checkpoint<br/>+ sugerencias followup"]
    RG --> MM
    FB --> MM
    MM --> FIN((END))

    classDef prep fill:#e8eef9,stroke:#5b7fb5,color:#1a2b4a
    classDef terminal fill:#e6f4e6,stroke:#5a9e5a,color:#1e3d1e
    classDef guard fill:#fbe9e7,stroke:#c0654f,color:#4a1f14
    class IN,CL,MM prep
    class DT,RG terminal
    class FB guard
```

Los tres primeros nodos (`ingest`, `classify`, `router`) son **deterministas y sin LLM**;
los tres terminales generan la respuesta y `memory` cierra el turno. La arista condicional
(`_route_from_router`, `agent_graph.py`) valida `route_decision` contra
`{data, rag, fallback, out_of_scope}` — `fallback` y `out_of_scope` conservan sus strings
(logs/memoria) pero **convergen en el nodo fallback unificado**, que diferencia el
comportamiento por `state["fallback_case"]`. Cualquier valor desconocido cae a `fallback`.

## Componentes principales (`agent_graph.py`)

- `AgentState` (`state.py`): `TypedDict` compartido. Campos clave y quién los escribe:

| Campo | Escrito por | Contenido |
| --- | --- | --- |
| `question`, `session_id`, `context`, `conversation_history`, `history`, `user_turn_id` | `ingest` | Pregunta saneada, sesión, ventana de memoria, snapshot del turno previo |
| `classification` | `classify` | `ClassificationResult` (incluye `router_scores`) — única fuente de verdad de las señales del modelo |
| `route_decision`, `routing_reason`, `calendar_intent`, `fallback_case`, `router_scores`, `intent`, `entities` | `router` | Decisión del árbol + razón auditable + flag calendario + caso del fallback + envelope + entidades enriquecidas |
| `output` | terminal → `memory` | Texto final (memory agrega el bloque `##FOLLOWUP_*`) |
| `stream_chunks` | terminales (vía writer) | Canal `Topic(str, accumulate=True)` para debug |

- `_ensure_backends()`: inicializa una sola vez los singletons `_MEMORY`,
  `_RAG_LLM`, `_FALLBACK_LLM`, `_CLASSIFY_STORE` (con degradación controlada si algún backend falla).
- `_emit_stream_chunk()`: escribe el fragmento en el writer recibido y en
  `get_runtime().stream_writer`, habilitando los eventos `custom` consumidos por el backend FastAPI.
- `build_graph()`: cablea nodos y aristas, y compila con el checkpointer de `_MEMORY` si existe.
- Cada nodo se crea con una factory `make_*_node(deps)` (inyección explícita de dependencias —
  facilita stubs en tests y en `tools/e2e_tree_router.py`).

## Nodos en detalle

### `ingest` (`nodes/ingest.py`)

Prepara el estado del turno: resuelve `session_id` (o genera `graph-<uuid>`), registra el turno
del usuario en memoria (`on_user_turn` → `user_turn_id`), carga la ventana de conversación
(`get_window_for_llm`, últimas 8 vueltas) y el snapshot del `AgentState` del turno anterior
(`load_previous_agent_state` → `state["history"]`, sustrato del backfill de entidades).

### `classify` (`nodes/classify.py` + `classifier/classifier_agent.py`)

**Una** llamada HTTP a `PREDICT_URL` que devuelve dos bloques de modelos distintos:

- `routing` — las **5 cabezas binarias del setfit** (`macro`, `scope`, `data`,
  `metodologia`, `calendario`), cada una `{label: 0|1, confidence}`. Se convierten a
  P(clase 1) con `p_true = confidence si label==1, si no 1-confidence` y se materializan
  como cabezas tipadas `BinaryHeadPrediction` en `classification.routing` (el router
  consume la propiedad derivada `routing.scores`). Es el único insumo de ruteo.
- `interpretation` — el JointBERT de NER/intents finos (`calc_mode`, `activity`, `region`,
  `investment`, `req_form` + slots). El fetch lo guarda **crudo**, y acto seguido el mismo nodo
  corre dos pasos separados, cada uno desde su paquete raíz:
  `orchestrator.rules.resolve_entities` — **una sola llamada atómica**: adentro traduce los
  spans (vía `orchestrator/normalizer`) y decide los defaults (`entity_rules`), pero el
  intermedio a medio cocinar nunca se publica. Sale resuelto **antes** del router — que lo necesita para el override
  "primer dato". **No rutea.**

Si la respuesta no trae cabezas de ruteo, el router lo detecta y rutea a fallback (default seguro).

### `router` (`nodes/router.py`) — el árbol de decisión

Reemplaza a los antiguos gates regex (`RuleGreeting`, `Rule05_FueraDeAlcance`,
`Rule06_Calendario`, override valor-desestacionalizado). Su núcleo es
`resolve_tree_route(scores, thresholds)`, una **función pura** (sin LLM, sin regex, sin IO)
que lee los scores en orden jerárquico y **corta en cuanto una decisión resuelve**:

```mermaid
flowchart TD
    A["router_scores<br/>{macro, scope, data, metodologia, calendario}"] --> Q1{"P(macro) ≥ τ_macro (0.5)<br/>¿es macroeconómica?"}
    Q1 -->|"no · saludo / off-topic"| F1["decision = fallback<br/>caso: chitchat"]
    Q1 -->|sí| Q2{"P(scope) ≥ τ_scope (0.7)<br/>¿es PIB o IMACEC?<br/>⚠ gate crítico"}
    Q2 -->|"no · IPC, TPM, dólar, UF, autoridades"| S1["decision = out_of_scope<br/>caso: econ_out_of_scope"]
    Q2 -->|sí| Q3{"¿alguna cabeza de tipo ≥ τ_tipo (0.5)?<br/>max(data, metodologia, calendario)"}
    Q3 -->|"no · ambigua / continuación"| F2["decision = fallback<br/>caso: ambiguous"]
    Q3 -->|"gana calendario"| R1["decision = rag<br/>+ calendar_intent = True"]
    Q3 -->|"gana data"| D1["decision = data"]
    Q3 -->|"gana metodologia"| R2["decision = rag"]

    classDef gate fill:#fdf3d7,stroke:#c9a227,color:#4a3b0a
    classDef fb fill:#fbe9e7,stroke:#c0654f,color:#4a1f14
    classDef ok fill:#e6f4e6,stroke:#5a9e5a,color:#1e3d1e
    class Q1,Q2,Q3 gate
    class F1,F2,S1 fb
    class D1,R1,R2 ok
```

| Paso | Condición | Decisión | `fallback_case` | `intent_cls` derivado |
|---|---|---|---|---|
| 1 | `P(macro) < τ_macro` | `fallback` (saludo / off-topic) | `chitchat` | `other` |
| 2 | `P(scope) < τ_scope` | `out_of_scope` → nodo fallback | `econ_out_of_scope` | `out_of_scope` |
| 3 | gana `calendario` | `rag` + `calendar_intent=True` | — | `calendar` |
| 3 | gana `data` | `data` | — | `value` |
| 3 | gana `metodologia` | `rag` | — | `method` |
| 4 | ninguna cabeza de tipo ≥ τ_tipo, o scores ausentes/inválidos | `fallback` | `ambiguous` | `other` |

Propiedades del diseño:

- **Fallback absorbente**: score bajo, ausente o inválido en cualquier nivel **termina** en
  el nodo fallback (con el caso que corresponda) — nunca continúa árbol abajo. Llegar a
  `data`/`rag` exige ganar las tres decisiones con confianza.
- **Desempate determinista** en el nivel 3: `calendario > data > metodologia` a igual score
  (un score mayor siempre gana a la prioridad).
- **Umbrales por env**: `ROUTER_TAU_MACRO=0.5`, `ROUTER_TAU_SCOPE=0.7` (crítico: un falso
  scope=1 manda una pregunta fuera de alcance al nodo de datos), `ROUTER_TAU_TYPE=0.5`.
- **`routing_reason` auditable** en state y logs
  (`[ROUTER_NODE] PIBOT_TREE_ROUTE | decision=... | reason=scope=0.31<0.70`) — primera
  herramienta para depurar ruteo y calibrar umbrales con tráfico real.
- **Entidades**: fusiona en `entities[0]` la entidad del turno previo
  (`extract_latest_entity_from_history`) sin sobreescribir, y encima aplica el NER del turno
  actual **con** sobreescritura (la pregunta vigente manda sobre lo heredado).
- **Followup pospuesto (fase 2)**: todo turno se clasifica `standalone`; del multi-turno solo
  persiste el backfill de entidades anterior.

El árbol vive como lógica del router y **no** como topología del grafo: los 5 scores llegan
juntos de una sola llamada, así que niveles intermedios como nodos solo agregarían saltos y
checkpoints sin información nueva. Tests table-driven en `tests/test_tree_router.py`.

### `data` (`nodes/data.py`)

Consulta de cifras. **Ya no normaliza**: la clasificación llega con las entidades canónicas
desde `classify`. Construye `ResolvedEntities` leyendo el `label` de los heads
(se respeta tal cual: la confianza no se consulta) + las entidades normalizadas,
aplica las **reglas de negocio**
CAT01–CAT18 (`orchestrator/rules/apply_business_rules`), selecciona el cuadro del `data_store`
y responde con un loop de function calling (streaming) — tablas, markers de CSV/gráfico y footer
con fuente BDE. Detalle en [`../data/README.md`](../data/README.md).

### `rag` (`nodes/rag.py` + `llm/llm_adapter.py`)

Metodología y calendario. `LLMAdapter` en modo `rag` recupera del corpus (PGVector, filtro por
`topic`/`sector`/`seasonality`) con **guardrail de evidencia**: si `docs < RAG_MIN_DOCS` o el
contexto es corto, responde el texto seguro sin llamar al LLM. Post-procesado determinista de
la salida: higiene de URLs del calendario (`_fix_calendar_url`, `_strip_calendar_from_body`,
`_dedup_calendar_refs`) y **footer metodológico** (máx. 2 fuentes). Cuando el router marcó
`calendar_intent=True` (cabeza `calendario` — ya no regex), el adapter inyecta al prompt el
calendario de publicaciones 2026 filtrado a fechas futuras y el footer fuerza la referencia
canónica al calendario como primera fuente.

### `fallback` (`nodes/fallback.py`) — nodo unificado de 3 casos

Absorbe **todos** los casos fuera de flujo del árbol; el comportamiento y el prompt los
selecciona `state["fallback_case"]` (lo escribe el router):

| Caso | Trigger | Respuesta |
|---|---|---|
| `chitchat` | `macro < τ` | Saludo cordial + invitación a consultar PIB/IMACEC (sin línea dura) |
| `econ_out_of_scope` | `scope < τ` | **Guardrail fijo determinista** `"Esta IA responde solamente consultas del PIB e IMACEC."` emitido primero (no depende del LLM) + sugerencia sanitizada |
| `ambiguous` | piso de tipo, scores ausentes/inválidos, o caso desconocido (default) | Clarificación: ofrece las 3 capacidades (dato / metodología / fechas de publicación) |

Garantías compartidas por los tres casos:

1. **Sin memoria (estructural)**: la generación es UNA invocación directa
   `_chat.invoke([system(caso), human(pregunta)])` — no pasa por `_build_messages`, no existe
   parámetro de historia; es imposible que se filtre conversación previa, facts o contexto RAG.
2. **Salida sanitizada**: se buferea completa (nada llega al stream sin sanear) y pasa por
   `_sanitize_scope_suggestion`: blocklist de temas prohibidos (IPC, TPM, dólar…), exige
   mención de PIB/IMACEC, sin markdown, truncado a 320 caracteres.
3. **Respaldo determinístico por caso**: `FALLBACK_SAFE_TEXT` / `OUT_OF_SCOPE_FALLBACK_SUGGESTION`
   / `AMBIGUOUS_SAFE_TEXT` si el LLM falla o la salida no sobrevive el saneo.

Los prompts por caso viven en `llm/system_prompt.py` (`build_fallback_message(case)`,
**fuente única**). Las decisiones `fallback` y `out_of_scope` del router convergen aquí vía el
mapa de aristas condicionales — los strings se conservan para logs y memoria.

### `memory` (`nodes/memory.py`)

Cierra el turno: persiste la respuesta (`on_assistant_turn`, con metadata de gráficos),
guarda facts de clasificación y el snapshot del `AgentState` (checkpoint vía `session.py`),
y agrega el bloque `##FOLLOWUP_*` con 3 sugerencias de seguimiento (derivadas de las
`entities` del state).
Nota: el fallback **escribe** su turno aquí (continuidad de la conversación) aunque no **lea**
memoria al generar.

## Streaming

- Los nodos productores llaman `_emit_stream_chunk(chunk, writer)`; el backend recibe
  `{"stream_chunks": "texto"}` en el canal `custom` y lo reenvía como SSE tal cual llega.
- `graph.stream(..., stream_mode=["updates","custom"])` envía tanto cambios de estado como
  eventos personalizados. Úsalo también en herramientas CLI (`tools/debug_graph_stream.py`).
- El nodo `fallback` es la excepción deliberada: buferea y emite un único chunk ya sanitizado
  (evita filtrar fragmentos prohibidos al stream).

## Extender el grafo

1. Agrega nodos en `build_graph()` usando `StateGraph.add_node` y `add_edge`.
2. Mantén los efectos secundarios contenidos: los nodos deberían leer/escribir en `state` y
   emitir chunks, evitando IO descontrolado.
3. Si necesitas backends adicionales (p. ej. otro retriever), extiende `_ensure_backends()` y
   actualiza los nodos que los usan.
4. Para tunear el ruteo, ajusta `ROUTER_TAU_*` (no requiere código); para cambiar la política
   del árbol, edita `resolve_tree_route` y sus tests table-driven.
5. Después de cambios estructurales corre `tests/test_tree_router.py`,
   `tests/test_agent_graph_streaming.py` y la verificación end-to-end con stubs:
   `python tools/e2e_tree_router.py`.

## Documentación relacionada

- [02 · Clasificación y ruteo](../../docs/detallado/02-clasificacion-y-ruteo.md) — el árbol en detalle (contrato `routing`, umbrales, qué regex reemplazó cada rama)
- [01 · Grafo LangGraph](../../docs/detallado/01-grafo-langgraph.md) — `AgentState` campo a campo, streaming, checkpointing
- [06 · Nodos LLM](../../docs/detallado/06-nodos-llm.md) — rag y fallback unificado en profundidad
- [README del orquestador](../README.md)
- [README raíz del proyecto](../../README.md)
- [README de datos](../data/README.md)
- [README del clasificador](../classifier/README.md)
- [README de pruebas](../../tests/README.md)
