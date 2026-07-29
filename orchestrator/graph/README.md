# Grafo LangGraph

Controla la orquestación completa de cada turno. Todos los nodos comparten un `AgentState`
centralizado y emiten chunks en vivo mediante eventos custom del `StreamWriter`.

## Topología

```mermaid
flowchart TD
    START((START)) --> IN["<b>ingest</b><br/>sesión + registro del turno<br/>memoria → conversation_history"]

    IN --> CL["<b>classify</b><br/>1 llamada HTTP a intent-api:<br/>setfit 5 cabezas → router_scores<br/>JointBERT NER → entidades"]

    CL --> RT{"<b>router</b><br/>árbol de decisión<br/>(función pura + umbrales)"}

    RT -->|"data"| DT["<b>data</b><br/>reglas de negocio + data_store<br/>function calling → cifras"]
    RT -->|"rag / calendar"| RG["<b>rag</b><br/>retrieval PGVector<br/>ruta calendar: inyecta calendario"]
    RT -->|"chitchat / econ_out_of_scope<br/>/ ambiguous"| FB["<b>fallback</b> unificado · 3 rutas<br/>sin memoria · salida sanitizada"]

    DT --> MM["<b>memory</b><br/>persiste turno + facts<br/>+ sugerencias followup"]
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
(`_route_from_router`, `agent_graph.py`) valida `route_decision` contra las **seis rutas**
`{data, rag, calendar, chitchat, econ_out_of_scope, ambiguous}` y las mapea a tres nodos:
`rag`/`calendar` → nodo rag (que deriva la inyección del calendario de la propia decisión)
y `chitchat`/`econ_out_of_scope`/`ambiguous` → nodo fallback unificado (que las usa para
elegir su prompt). Cualquier valor desconocido cae a `ambiguous`.

## Componentes principales (`agent_graph.py`)

- `AgentState` (`state.py`): `TypedDict` compartido. Campos clave y quién los escribe:

| Campo | Escrito por | Contenido |
| --- | --- | --- |
| `question`, `session_id`, `conversation_history` | `ingest` | Pregunta saneada, sesión, ventana de memoria |
| `classification` | `classify` | `ClassificationResult` (incluye los scores de ruteo) — única fuente de verdad de las señales del modelo. Degradaciones observables sin campo extra: `None` si la intent-api falló, `series.entities.normalized` vacío si fallaron las reglas |
| `route_decision` | `router` | **Única clave que publica**: la decisión completa del árbol, seis valores (`data` \| `rag` \| `calendar` \| `chitchat` \| `econ_out_of_scope` \| `ambiguous`). El nodo fallback elige su prompt con ella, rag deriva la inyección del calendario, y el label de intent sale de `intent_label_for_route` |
| `output` | terminal → `memory` | Texto final (memory agrega el bloque `##FOLLOWUP_*`) |

**Nada de observabilidad vive en el estado ni en canales aparte.** Cada nodo la escribe
en su logger, que es la fuente autoritativa:

| Log | Qué trae |
| --- | --- |
| `[CLASSIFY_NODE] status=…` | `ok` \| `api_error` \| `normalize_error` |
| `[ROUTER_NODE] PIBOT_TREE_ROUTE` | decisión, razón (`scope=0.31<0.70`) y los 5 scores |
| `[DATA_NODE] resolved entities (post-rules)` | `ResolvedEntities` completo con `applied_rules` |
| `[DATA_NODE] cuadro=… / target_series=… / search_output_payloads kwargs=…` | cuadro elegido, serie objetivo y filtros de búsqueda |

El único canal `custom` es el del streaming de texto: `{"stream_chunks": texto}`
(`_emit_stream_chunk`). Herramientas que necesitan la traza estructurada
(`qa/run_detail.py`) instrumentan `stream_data_response` directamente; las demás
(`qa/qa.py`) enganchan el logger `orchestrator` a su propio archivo.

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
del usuario en memoria (`on_user_turn`) y carga la ventana de conversación
(`get_window_for_llm`, últimas 8 vueltas).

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
    Q1 -->|"no · saludo / off-topic"| F1["decision = chitchat<br/>(→ nodo fallback)"]
    Q1 -->|sí| Q2{"P(scope) ≥ τ_scope (0.7)<br/>¿es PIB o IMACEC?<br/>⚠ gate crítico"}
    Q2 -->|"no · IPC, TPM, dólar, UF, autoridades"| S1["decision = econ_out_of_scope<br/>(→ nodo fallback)"]
    Q2 -->|sí| Q3{"¿alguna cabeza de tipo ≥ τ_tipo (0.5)?<br/>max(data, metodologia, calendario)"}
    Q3 -->|"no · ambigua / continuación"| F2["decision = ambiguous<br/>(→ nodo fallback)"]
    Q3 -->|"gana calendario"| R1["decision = calendar<br/>(mapea al nodo rag)"]
    Q3 -->|"gana data"| D1["decision = data"]
    Q3 -->|"gana metodologia"| R2["decision = rag"]

    classDef gate fill:#fdf3d7,stroke:#c9a227,color:#4a3b0a
    classDef fb fill:#fbe9e7,stroke:#c0654f,color:#4a1f14
    classDef ok fill:#e6f4e6,stroke:#5a9e5a,color:#1e3d1e
    class Q1,Q2,Q3 gate
    class F1,F2,S1 fb
    class D1,R1,R2 ok
```

| Paso | Condición | `route_decision` | Nodo | Label derivado (`intent_label_for_route`) |
|---|---|---|---|---|
| 1 | `P(macro) < τ_macro` | `chitchat` | fallback | `other` |
| 2 | `P(scope) < τ_scope` | `econ_out_of_scope` | fallback | `out_of_scope` |
| 3 | gana `calendario` | `calendar` | rag | `calendar` |
| 3 | gana `data` | `data` | data | `value` |
| 3 | gana `metodologia` | `rag` | rag | `method` |
| 4 | ninguna cabeza de tipo ≥ τ_tipo, o scores ausentes/inválidos | `ambiguous` | fallback | `other` |

La decisión se materializa completa en `route_decision` — el nodo publica **esa única
clave**. No hay flags, envelopes ni casos derivados en el estado: quien necesita el label de
intención (memoria, prompt del rag) lo deriva 1:1 con `intent_label_for_route`, el nodo rag
deriva la inyección del calendario de `route_decision == "calendar"` y el nodo fallback
elige su prompt con las tres rutas que le llegan.

Propiedades del diseño:

- **Fallback absorbente**: score bajo, ausente o inválido en cualquier nivel **termina** en
  una ruta de fallback — nunca continúa árbol abajo. Llegar a `data`/`rag`/`calendar` exige
  ganar las tres decisiones con confianza.
- **Desempate determinista** en el nivel 3: `calendario > data > metodologia` a igual score
  (un score mayor siempre gana a la prioridad).
- **Umbrales por env**: `ROUTER_TAU_MACRO=0.5`, `ROUTER_TAU_SCOPE=0.7` (crítico: un falso
  scope=1 manda una pregunta fuera de alcance al nodo de datos), `ROUTER_TAU_TYPE=0.5`.
- **`routing_reason` auditable** en el log del nodo, junto a los scores
  (`[ROUTER_NODE] PIBOT_TREE_ROUTE | decision=... | reason=scope=0.31<0.70 | scores={...}`)
  — primera herramienta para depurar ruteo y calibrar umbrales con tráfico real.
- **Followup pospuesto (fase 2)**: todo turno es standalone. El backfill de entidades entre
  turnos fue eliminado junto con el checkpoint `agent_state`; si la fase 2 lo retoma, deberá
  reintroducir la persistencia de entidades.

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
`_dedup_calendar_refs`) y **footer metodológico** (máx. 2 fuentes). Cuando la ruta es
`calendar` (cabeza `calendario` — ya no regex), el adapter inyecta al prompt el
calendario de publicaciones 2026 filtrado a fechas futuras y el footer fuerza la referencia
canónica al calendario como primera fuente; el nodo deriva el flag de
`route_decision == "calendar"`.

### `fallback` (`nodes/fallback.py`) — nodo unificado de 3 rutas

Absorbe **todas** las rutas fuera de flujo del árbol; el comportamiento y el prompt los
selecciona `state["route_decision"]` (lo escribe el router):

| Ruta | Trigger | Respuesta |
|---|---|---|
| `chitchat` | `macro < τ` | Saludo cordial + invitación a consultar PIB/IMACEC (sin línea dura) |
| `econ_out_of_scope` | `scope < τ` | **Guardrail fijo determinista** `"Esta IA responde solamente consultas del PIB e IMACEC."` emitido primero (no depende del LLM) + sugerencia sanitizada |
| `ambiguous` | piso de tipo, scores ausentes/inválidos, o ruta desconocida (default) | Clarificación: ofrece las 3 capacidades (dato / metodología / fechas de publicación) |

Garantías compartidas por las tres rutas:

1. **Sin memoria (estructural)**: la generación es UNA invocación directa
   `_chat.invoke([system(caso), human(pregunta)])` — no pasa por `_build_messages`, no existe
   parámetro de historia; es imposible que se filtre conversación previa, facts o contexto RAG.
2. **Salida sanitizada**: se buferea completa (nada llega al stream sin sanear) y pasa por
   `_sanitize_scope_suggestion`: blocklist de temas prohibidos (IPC, TPM, dólar…), exige
   mención de PIB/IMACEC, sin markdown, truncado a 320 caracteres.
3. **Respaldo determinístico por caso**: `FALLBACK_SAFE_TEXT` / `OUT_OF_SCOPE_FALLBACK_SUGGESTION`
   / `AMBIGUOUS_SAFE_TEXT` si el LLM falla o la salida no sobrevive el saneo.

Los prompts por ruta viven en `llm/system_prompt.py` (`build_fallback_message(case)`,
**fuente única**; sus claves son exactamente los tres nombres de ruta). Las tres convergen
aquí vía el mapa de aristas condicionales.

### `memory` (`nodes/memory.py`)

Cierra el turno: persiste la respuesta (`on_assistant_turn`, con metadata de gráficos),
guarda facts de clasificación (label derivado de `route_decision` + entidades normalizadas
de `classification`), y agrega el bloque `##FOLLOWUP_*` con 3 sugerencias de seguimiento
(derivadas de las entidades normalizadas de `classification`).
Nota: el fallback **escribe** su turno aquí (continuidad de la conversación) aunque no **lea**
memoria al generar.

## Streaming

- Los nodos productores llaman `_emit_stream_chunk(chunk, writer)`; el backend recibe
  `{"stream_chunks": "texto"}` en el canal `custom` y lo reenvía como SSE tal cual llega.
  Es el **único** uso del canal: la observabilidad va por los logs (ver arriba).
- `graph.stream(..., stream_mode=["updates","custom"])` envía tanto cambios de estado como
  los chunks. Así lo consume `backend/main.py`.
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
