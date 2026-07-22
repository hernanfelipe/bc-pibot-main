# Flujo de datos: nodos `ingest` y `classify`

> Documento técnico standalone. Complementa la serie detallada:
> [01 · Grafo LangGraph](detallado/01-grafo-langgraph.md) (visión general del grafo) y
> [02 · Clasificación y ruteo](detallado/02-clasificacion-y-ruteo.md) (classify → router).
> Aquí el foco es el **flujo de datos**: qué claves del `AgentState` produce y consume cada
> nodo, el contrato tipado `ClassificationResult`, y propuestas de mejora de arquitectura.

Código analizado (branch `smena/rules`, actualizado tras mover la normalización de entidades
del nodo DATA al nodo CLASSIFY — ver §7.6/§7.7, ambas ahora implementadas):

| Archivo | Rol |
|---|---|
| `orchestrator/graph/agent_graph.py` | Cableado del grafo (edges, `_ROUTE_MAP`) |
| `orchestrator/graph/state.py` | `AgentState`, `IntentEnvelope`, `EntityPayload` |
| `orchestrator/graph/nodes/ingest.py` | Nodo ingest (sesión + memoria) |
| `orchestrator/graph/nodes/classify.py` | Nodo classify: orquestación pura (2 pasos, sin lógica propia) |
| `orchestrator/graph/nodes/router.py` | Árbol de decisión sobre los scores |
| `orchestrator/graph/nodes/data.py` | Reglas de negocio + búsqueda en el data_store |
| `orchestrator/graph/nodes/rag.py` | Deriva las señales del prompt desde el estado |
| `orchestrator/graph/session.py` | Carga/persistencia del snapshot de estado |
| `orchestrator/classifier/classifier_agent.py` | Fase 1: cliente de la intent-api (`PREDICT_URL`), fetch puro |
| `orchestrator/classifier/models.py` | `ClassificationResult` y dataclasses asociados. No deciden nada |
| `orchestrator/normalizer/normalizer.py` | Traducción de VALORES (span → canónico; sin heads, sin defaults): `normalize_entities` |
| `orchestrator/rules/entity_rules.py` | Fase 2 completa: reglas N1–N12 + N14. Entrada **única y atómica**: `resolve_entities` — aduana entre heads y entidades |
| `orchestrator/llm/llm_adapter.py` | Consumidor final: kwargs explícitos del prompt |
| `orchestrator/utils/http_client.py` | `post_json` (urllib) |

---

## 0. Resumen del cambio de arquitectura

Hasta el commit `c5e2591` (eliminación de `intent_info`) regía la filosofía **"crudo hasta
DATA"**: `classify` solo traía el payload de la intent-api tal cual, y el nodo `data` era el
único que invocaba `normalize_entities` — las rutas `rag`/`fallback` nunca veían entidades
canónicas. Esa filosofía se **revierte deliberadamente** en este cambio: la normalización de
entidades ahora corre en `classify`, inmediatamente después del fetch, para todas las rutas.

Dos motivaciones concretas para el cambio:

1. **`router` duplicaba normalización.** El override "primer dato" (§6, R2) necesitaba el
   indicador canónico *antes* de que `data` normalizara, así que reimplementaba su propia
   canonicalización llamando a `normalize_frequency`/`normalize_indicator` a mano
   (`_canonical_indicator`, antes en `router.py`). Con la normalización en `classify`, el
   router simplemente lee `series.entities.normalized` — cero lógica de normalización
   duplicada (antes propuesta §7.7, ahora implementada, ver §7).
2. **`rag` recibía spans NER crudos.** El prompt de metodología/calendario armaba su contexto
   con `entities.raw` (spans sin canonicalizar) porque `entities.normalized` solo se llenaba si
   la ruta pasaba por `data`. Ahora `rag` también recibe entidades canónicas.

El costo aceptado: `normalize_entities` (fuzzy matching + reglas de vocabulario, CPU puro, sin
I/O) corre en **todo** turno con clasificación válida, incluyendo `chitchat`/`fallback` donde
las entidades nunca se usan. Es un costo de microsegundos (no hay red ni disco de por medio),
así que se prefiere la simplicidad de "una sola fuente de entidades canónicas para todo el
grafo" sobre el ahorro marginal de saltárselo en rutas que no lo necesitan.

**Separación normalizer / head_rules.** Dentro de esta migración se identificó que
`orchestrator/normalizer/normalizer.py` no era puro: una de sus funciones,
`coerce_req_form_from_period_and_frequency`, no traduce un *valor* de entidad sino que **muta
un head del clasificador** (`series.req_form.label`, un `HeadPrediction`). Mezclar ambas cosas
en el mismo módulo oscurecía qué corría cuando y complicaba razonar sobre inmutabilidad
(§7.9). Esa función se extrajo a un módulo nuevo, `orchestrator/classifier/head_rules.py` —
"reglas que corrigen HEADS a partir de entidades ya normalizadas" — dejando `normalizer.py`
100% dedicado a traducir valores (indicator, frequency, seasonality, activity, region,
investment, price, period) sin tocar ninguna predicción del modelo.

**Ajuste posterior: `normalize_classification` sale de `classify.py`.** La función
orquestadora que junta `normalize_entities` + `coerce_req_form_from_period_and_frequency` y
muta el `ClassificationResult` (`normalize_classification`) vivió en un primer momento
definida directamente dentro del nodo de grafo `classify.py`, para no obligar a
`normalizer.py` a depender de `ClassificationResult`. Eso dejaba `classify.py` con ~50 líneas
de implementación en vez de ser un nodo trivial. Se movió a
`orchestrator/classifier/normalize.py` — el paquete que ya define `ClassificationResult`
y `classify_question`, y que puede depender de ambos sin comprometer la independencia de
`normalizer.py` (que sigue sin conocer el grafo ni el clasificador). `classify.py` quedó
reducido a dos llamadas + mapeo de errores a `classification_status` (§4, §7.7).

**Revisión: cada función a su paquete raíz.** El paso anterior dejaba en
`orchestrator/classifier/normalize.py` un cableado que hacía *parecer* que la normalización
"ocurría" en el clasificador, y obligaba a importar desde `orchestrator.classifier` algo que
conceptualmente pertenece al normalizer y a las reglas. Las dos funciones se movieron a sus
paquetes:

| Función | Antes | Ahora | Al lado de |
|---|---|---|---|
| `normalize_classification` | `classifier/normalize.py` | `normalizer/normalizer.py` | `normalize_entities` |
| `apply_classification_rules` | `classifier/normalize.py` | `rules/entity_rules.py` | `apply_entity_rules` |
| `coerce_req_form_from_period_and_frequency` | `classifier/head_rules.py` | `rules/entity_rules.py` (N14) | — |

Cada función quedó **en el módulo raíz de su paquete, junto a la función que envuelve** — no en un
módulo aparte. Un primer intento las puso en sendos `classification.py` (uno por paquete) para que
el docstring de `normalizer.py` siguiera siendo literalmente cierto; se descartó: dos archivos
homónimos, en un repo que además tiene un paquete `classifier/`, confunden más de lo que aclaran, y
la propiedad que de verdad importa (no arrastrar el clasificador en runtime) la da el
`TYPE_CHECKING`, no el archivo separado.

Lo que hacía viable el movimiento —y por lo que antes se había descartado— es que
`coerce_req_form_from_period_and_frequency` tiene una firma **totalmente pura**
(`(req_form: str, normalized: dict) -> str`): no toca un `HeadPrediction`, solo datos planos, así
que encaja en el contrato de `entity_rules` sin más. Al mudarla desaparece la única arista
`classifier → normalizer` que quedaba (`head_rules.py` importaba `_period.parse_yyyymmdd`), y
recién ahí `normalizer/` y `rules/` pueden alojar las entradas sin cerrar un ciclo de imports.

`head_rules.py` queda con una sola responsabilidad —leer un head con su gate de confianza— y ya no
importa nada del normalizer. **Cierre:** esa última responsabilidad también se fue. El gate de
confianza se eliminó (§5.3) y leer un head volvió a ser leer su `label`, así que `head_rules.py`
ya no existe.

**Revisión final: la Fase 2 se vuelve ATÓMICA y `normalize_classification` desaparece.** Tener dos
llamadas separadas dejaba un **estado intermedio observable**, y eso era un bug esperando. La
traducción por sí sola devuelve una cáscara:

```
indicator   []                  <- "la economia" es generico: no se traduce
frequency   []                  <- el usuario no la dijo
activity    []                  <- ni se intenta: su vocabulario depende del indicador FINAL
period      ['2024-01-01']      <- una fecha suelta, NO un rango
```

Como `normalize_classification` **escribía** eso en `series.entities.normalized`, un fallo del paso
de reglas dejaba al grafo corriendo sobre la cáscara: `classification_status="normalize_error"` pero
el nodo DATA igual buscaba una serie con `activity: []` — **indistinguible** de "el usuario no
mencionó ninguna actividad". Corría con basura sin poder detectarlo.

Ahora hay **una sola entrada**, `rules.resolve_entities`, que corre los dos pasos y publica **solo
el resultado final**. El intermedio es una variable local. Si las reglas fallan, `normalized` queda
**vacío** — un estado que el nodo DATA sí sabe manejar (tiene fallbacks para actividad vacía).

`normalize_classification` se eliminó: su único trabajo era publicar ese intermedio. El normalizer
expone `normalize_entities` y nada más, y ya **no conoce al clasificador ni bajo `TYPE_CHECKING`**
(hay un test que lo verifica: `tests/test_normalizer_package_purity.py`).

| Función | Antes | Ahora |
|---|---|---|
| `normalize_classification` | `normalizer/normalizer.py` | **ELIMINADA** — publicaba el intermedio |
| `apply_classification_rules` | `rules/entity_rules.py` | renombrada a **`resolve_entities`**, ahora atómica |

---

## 1. Vista general del grafo

El grafo se construye en `build_graph()` (`orchestrator/graph/agent_graph.py`). El camino
`START → ingest → classify → router` es **fijo** — no hay edges condicionales entre `ingest` y
`classify` ni entre `classify` y `router`; toda la lógica de bifurcación vive después, en la
conditional edge del `router`:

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

- `_ROUTE_MAP` mapea la decisión del router al nodo destino; `fallback` y `out_of_scope`
  convergen en el mismo nodo `fallback` y se diferencian por `state["fallback_case"]`.
- `_route_from_router` lee `state["route_decision"]` y degrada a `"fallback"` ante cualquier
  valor desconocido.
- Las dependencias de cada nodo se inyectan una sola vez en `_make_nodes()`: `ingest` recibe el
  `memory_adapter` singleton; `classify` no recibe nada (su dependencia, `PREDICT_URL`, es
  configuración de módulo).

**División de responsabilidades del tramo inicial** (filosofía actual: "normalizado desde
CLASSIFY"):

| Nodo | Responsabilidad | Lo que NO hace |
|---|---|---|
| `ingest` | Sesión + memoria: resolver `session_id`, registrar el turno, cargar historial y snapshot previo | Cero semántica: no interpreta la pregunta |
| `classify` | Trae las señales de la intent-api **y** normaliza entidades + corrige `req_form` | No decide ruteo, no aplica reglas de negocio de `data` |
| `router` | Árbol de decisión sobre los scores de las 5 cabezas, lee entidades ya normalizadas | No normaliza (ya no le hace falta) |
| `data` | Reglas de negocio (`apply_business_rules`) + búsqueda en el data_store | No normaliza (ya no le hace falta) |

---

## 2. `AgentState`: el contrato del grafo

`AgentState` es un `TypedDict` con `total=False` (`orchestrator/graph/state.py`): todas las
claves son opcionales y los nodos pueden devolver **updates parciales** (dict con solo las
claves que producen), que LangGraph mergea sobre el estado acumulado.

Campos relevantes al tramo ingest/classify (productor → consumidor):

| Campo | Tipo | Producido por | Consumido por |
|---|---|---|---|
| `question` | `str` | entrada / **ingest** (coerción a texto + `strip`) | classify, router, data, LLM |
| `history` | `Optional[AgentState]` | **ingest** (snapshot del turno anterior) | router (backfill de entidades) |
| `conversation_history` | `List[Dict[str, str]]` | **ingest** (ventana de memoria o entrada) | nodos LLM (rag/fallback) |
| `context` | `Dict[str, Any]` | **ingest** (re-inyecta `session_id`) | varios |
| `session_id` | `str` | **ingest** (contexto → estado → uuid nuevo) | memory, data |
| `user_turn_id` | `int` | **ingest** (`memory_adapter.on_user_turn`) | memory |
| `entities` | `List[EntityPayload]` | **ingest** (siempre `[]`) → router (merge NER crudo + backfill) | data |
| `classification` | `Any` (†) | **classify** (`ClassificationResult` **ya normalizada**, o `None`) | router (scores + indicador canónico), data (heads + entidades normalizadas), rag (entidades para el prompt/filtro RAG) |
| `classification_status` | `str` | **classify** (`"ok"` \| `"api_error"` \| `"normalize_error"`) | telemetría/logs (§7.1, implementada) |
| `intent` | `IntentEnvelope` | router | memory, rag (label para el prompt) |
| `calendar_intent` | `bool` | router (cabeza `calendario`) | rag → adapter (inyección del calendario) |
| `route_decision` | `str` | router | conditional edge |
| `router_scores` | `Dict[str, float]` | router | telemetría |

(†) `classification` sigue anotado como `Any` con el comentario *"ClassificationResult, but
typed late to avoid cycle"*: tiparlo directamente crearía un ciclo de imports entre
`orchestrator.graph` y `orchestrator.classifier`. Ver propuesta de mejora §7.4 (sin cambios por
esta migración).

Tipos auxiliares en el mismo archivo:

- `IntentEnvelope`: taxonomía nueva (`macro_cls`, `intent_cls`, `context_cls`) + claves legacy
  (`intent`, `context_mode`). Lo produce el router.
- `EntityPayload`: slot de entidad mergeada con **spans crudos** (indicador, actividad, región,
  período, clasificadores `*_cls`, `timeseries`) — es un contrato distinto de
  `classification.series.entities.normalized` (ver nota en §4.4 sobre por qué siguen siendo
  spans crudos).

Helpers defensivos que usa ingest: `_ensure_text` (coerción a `str`) y `_ensure_list` (clona la
lista de mensajes).

---

## 3. Nodo `ingest`

**Archivo:** `orchestrator/graph/nodes/ingest.py`
**Fábrica:** `make_ingest_node(memory_adapter)` → closure `ingest_node(state: AgentState) ->
AgentState`.

Sin cambios respecto de la versión anterior de este documento: su única misión es dejar el
turno "listo para clasificar" (texto limpio, sesión resuelta, memoria conversacional cargada).
**No hay normalización semántica** aquí — solo `_ensure_text(...).strip()` sobre `question`.

### 3.1 Paso a paso

1. **Coerción del texto**: `question = _ensure_text(state.get("question", "")).strip()`.
2. **Clonado del historial entrante**: `_ensure_list(state.get("conversation_history"))`.
3. **Resolución de sesión**, en orden de prioridad: `context["session_id"]` →
   `state["session_id"]` → `f"graph-{uuid.uuid4().hex}"`. El valor resuelto se re-inyecta en
   `context["session_id"]`.
4. **Priming de memoria**, solo si hay `memory_adapter` y `session_id`, dentro de un único
   `try/except`:
   - `user_turn_id = memory_adapter.on_user_turn(session_id, question)` — registra el turno del
     usuario (solo si `question` no está vacía).
   - `memory_adapter.get_window_for_llm(session_id)` — si devuelve ventana, **reemplaza** el
     `conversation_history` entrante.
   - `load_previous_agent_state(memory_adapter, session_id)` — snapshot del estado del turno
     anterior → clave `history`.
   - Cualquier excepción se degrada en silencio: un fallo de memoria nunca tumba el grafo.
5. **Construcción del estado de salida**: devuelve un `AgentState` con `question`, `history`,
   `conversation_history`, `context`, `session_id`, `entities: []` (siempre vacío: el merge real
   lo hace el router) y, solo si existe, `user_turn_id`.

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

`load_previous_agent_state` (`orchestrator/graph/session.py`) llama
`memory_adapter.load_checkpoint(session_id)`, navega `checkpoint → agent_state` y filtra el
resultado con la **whitelist** de `_coerce_agent_state`: `question`, `session_id`, `intent`,
`classification`, `route_decision`, `entities`, `history`, `conversation_history`, `context`,
`user_turn_id`, `output`. Cada valor se `deepcopy`-a, así el snapshot es inmune a mutaciones
posteriores.

El simétrico `persist_agent_state` corre al final del turno (nodo memory) y guarda el mismo
contrato — por eso `history` puede anidar recursivamente (`history.history...`);
`extract_latest_entity_from_history` lo recorre con tope de 5 niveles.

---

## 4. Nodo `classify`

**Archivo del nodo:** `orchestrator/graph/nodes/classify.py` — pura orquestación, sin lógica
propia. **Fábrica:** `make_classify_node()` sin argumentos → closure
`classify_node(state: AgentState) -> Dict[str, Any]`.

`classify_node` orquesta **dos pasos**, cada uno implementado en `orchestrator/classifier/` (no
en el archivo del nodo) y con su propio manejo de errores:

1. `classify_question` (`orchestrator/classifier/classifier_agent.py`) — fetch crudo.
2. `resolve_entities` (`orchestrator/rules/entity_rules.py`) — **atómica**: traduce (vía el
   normalizer) y aplica los defaults + la corrección del head `req_form`. El intermedio a medio
   cocinar nunca se publica.

Todo el archivo `classify.py` se reduce, en la práctica, a:

```python
try:
    classification = classify_question(question)
except Exception:
    return {"classification": None, "classification_status": "api_error"}

try:
    normalize_classification(classification)
    status = "ok"
except Exception:
    status = "normalize_error"
```

(ver el archivo real para el logging y el `return` completo). Este diseño es intencional: un
nodo de grafo no debería cargar implementación — solo invocar y traducir resultados/errores a
claves del estado. La implementación de cada paso vive donde puede tipar correctamente sus
dependencias (ver §0, "Ajuste posterior").

### 4.1 Contrato

- **Lee del estado:** únicamente `question`. El historial conversacional **no participa** en la
  clasificación ni en la normalización (decisión explícita, sin cambios) — cada turno se
  clasifica standalone; el seguimiento (followup) quedó pospuesto a una fase 2.
- **Escribe:** `classification` (`ClassificationResult` con `series.entities.normalized`
  poblado, o `None` si el fetch falló) y `classification_status` (`"ok" | "api_error" |
  "normalize_error"`, ver §7.1 — implementada).
- **Errores — DOS niveles independientes, cada uno marca su propio status:**
  1. Si `classify_question` falla (intent-api caída, timeout, payload ilegible):
     `classification = None`, `classification_status = "api_error"`. El router no encuentra
     scores y decide `fallback/ambiguous`.
  2. Si `classify_question` tuvo éxito pero `normalize_classification` falla (bug de
     normalización, entrada inesperada del vocabulario): la excepción se atrapa **por
     separado**, `classification_status = "normalize_error"` y `classification` sigue siendo
     el objeto crudo con `series.entities.normalized == {}`. El router **sigue pudiendo
     rutear** (los scores de `routing` no dependen de la normalización) — solo se pierden las
     entidades canónicas para ese turno. Esta separación es deliberada: antes de esta migración
     un fallo de `normalize_entities` solo afectaba al nodo `data`; ahora que corre más arriba,
     un `try/except` compartido con `classify_question` habría convertido cualquier bug de
     normalización en una caída total del ruteo — inaceptable para un turno que iba a `rag` o
     `fallback` y nunca necesitaba las entidades.
  3. Si ambos pasos tienen éxito: `classification_status = "ok"`.

### 4.2 Paso a paso — Fase 1: fetch crudo (`classifier_agent.py`)

El trabajo real vive en `orchestrator/classifier/classifier_agent.py`, **sin cambios** respecto
de antes de esta migración (sigue siendo una función pura de fetch + parseo estructural, sin
normalizar):

1. `classify_question(question)` loguea, mide latencia y delega en `_classify_via_predict_api`.
2. **POST a la intent-api**: `post_json(PREDICT_URL, {"text": question}, timeout=
   PREDICT_TIMEOUT_SECONDS)`.
   - `PREDICT_URL`: `config.py` (default `http://localhost:8000/predict`).
   - `PREDICT_TIMEOUT_SECONDS`: env, default 10 s.
   - `post_json` (`orchestrator/utils/http_client.py`) usa `urllib.request` y convierte todo
     error HTTP/parse en `RuntimeError` — sin reintentos.
3. **Bloque `interpretation`**: se toma tal cual del payload (contrato único de la API 1.1.0:
   siempre `{routing, interpretation: {intents, entities}}`); si faltara o no fuera un dict, se
   trata como `{}`.
4. **Entidades NER crudas**: `interpretation["entities"]`, coaccionadas por
   `_coerce_entities_payload` al tipo garantizado `Dict[str, List[str]]` (escalar → lista, `None`
   fuera, `strip`, clave vacía descartada).
5. **Bloque `routing` crudo** → `RoutingSignals.raw` (solo trazabilidad).
6. **Cabezas de ruteo**: 5 nombres fijos conocidos (`ROUTER_HEADS`), construidos directo con
   `BinaryHeadPrediction.from_payload(routing_payload.get(head))` uno por uno.
7. **Heads finos**: del bloque `intents` se construyen `calc_mode`, `activity`, `region`,
   `investment` y `req_form` con `HeadPrediction.from_payload`.
8. Se arma el `ClassificationResult` con `predict_raw` = payload completo (trazabilidad, QA,
   telemetría). En este punto `series.entities.normalized` sigue vacío — la Fase 2 lo llena.

### 4.3 Paso a paso — Fase 2: dos pasos separados, cada uno en su paquete

**Normalizar y decidir defaults son cosas distintas**, y por eso son dos funciones, en dos
paquetes distintos, que el nodo classify invoca en orden — el nodo solo las cablea:

```python
from orchestrator.rules import resolve_entities   # rules/entity_rules.py — ATOMICA

normalize_classification(classification)     # 1. SOLO normaliza las entidades
apply_classification_rules(classification)   # 2. las reglas de negocio
```

#### Paso 1 — `normalize_classification`: solo normaliza

Traduce los spans del NER a sus valores canónicos (`orchestrator/normalizer.normalize_entities`)
y los deja en `series.entities.normalized`. **Nada más.** Es idempotente (si `normalized` ya está
poblado, retorna sin recomputar).

Lo que el usuario **no dijo, queda vacío** — y ahí se ve la separación:

```python
>>> normalize_entities({"indicator": ["imacec"]})
{'indicator': ['imacec'], 'frequency': [], 'seasonality': [], 'activity': [], ...}
#                          ↑ vacío: el usuario no dijo la frecuencia. Inventarla es una REGLA.
```

#### Paso 2 — `apply_classification_rules`: las reglas de negocio

1. **Resolver los heads a strings** — se lee el `label` de cada `HeadPrediction` (§5.3), que llega
   canónico desde `from_payload` y se respeta tal cual. **De acá para abajo nadie vuelve a ver un
   `HeadPrediction`.**
2. **Aplicar los defaults** — `rules.entity_rules.apply_entity_rules(raw, normalized, HeadContext(...))`
   (§5.4): decide lo que el usuario no dijo. Si no mencionó estacionalidad, ¿cuál corresponde?;
   si dijo "la economía", ¿PIB o IMACEC?; si no dio frecuencia, ¿cuál se asume?; ¿a qué rango de
   fechas equivale "el último trimestre"?
3. **Corregir el head `req_form`** — `entity_rules.coerce_req_form_from_period_and_frequency`
   (N14): si el período ya resuelto abarca más de un período para la frecuencia dada, convierte
   `point`/`specific_point` → `range`. Es la única regla que **muta** un head (`series.req_form`,
   vía `dataclasses.replace` — conserva la confianza original, no la reestima). Vive con las
   demás reglas y no con los heads porque opera sobre datos planos (un string y un dict), no
   sobre un `HeadPrediction`.
4. **Publica en `predict_raw`**: `interpretation.entities_normalized` (contrato que consumen
   memoria y QA) y refresca `interpretation.entities` con `series.entities.raw`.

#### La línea entre los dos

| | `normalizer/normalizer.py` | `rules/entity_rules.py` |
|---|---|---|
| Qué hace | **traduce** lo que el usuario dijo | **decide** lo que NO dijo |
| Ejemplo | `"santiago"` → `metropolitana` | sin estacionalidad + `prev_period` → `sa` |
| Si no hay señal | devuelve `[]` / `None` | inventa el default |
| Contexto | ninguno (sin `calc_mode`/`req_form`/heads) | `HeadContext` (labels ya resueltos) |
| Depende de | solo stdlib + sus submódulos | `normalizer/` |

El paquete `normalizer/` no importa **nada** del clasificador, del grafo ni de `rules/`: es una
librería de vocabulario y parsing, usable standalone.

> Las reglas **siguen llamando al normalizer** para dos entidades, y es inherente al dominio:
> `activity` se re-traduce con el indicador **final** (el vocabulario cambia entre IMACEC / PIB
> nacional / PIB regional) y `period` se resuelve con la frecuencia **final** — y ambos pueden
> ser inferidos por las reglas. Eso no es una violación: las reglas **usan** el normalizer como
> librería, y la dependencia va en un solo sentido.

### 4.4 Diagrama de secuencia

```mermaid
sequenceDiagram
    autonumber
    participant G as LangGraph
    participant C as classify_node (nodo, orquesta)
    participant A as classifier_agent.classify_question
    participant API as intent-api (/predict)
    participant N as normalizer (traduce)
    participant H as HeadPrediction (.label)
    participant R as rules.entity_rules (decide)

    G->>C: state (solo lee question)
    C->>A: classify_question(question)
    A->>API: POST {text: question} (timeout 10s)
    API-->>A: payload {routing, interpretation: {intents, entities}}
    A->>A: _coerce_entities_payload / HeadPrediction.from_payload x5 / BinaryHeadPrediction x5
    A-->>C: ClassificationResult (CRUDO, entities.normalized={})
    Note over C: try/except #1 — si classify_question falla: classification=None, FIN

    rect rgba(31,111,235,0.08)
    Note over C,N: PASO 1 — normalize_classification: SOLO normaliza
    C->>N: normalize_entities(entities.raw)
    N-->>C: entidades traducidas ([] donde el usuario no dijo nada)
    end

    rect rgba(90,158,90,0.10)
    Note over C,R: PASO 2 — apply_classification_rules: las reglas de negocio
    C->>H: lee .label (calc_mode, req_form, region, investment)
    H-->>C: labels (str) — el predicho, tal cual
    Note over C,H: de acá para abajo nadie ve un HeadPrediction
    C->>R: apply_entity_rules(entities.raw, normalized, HeadContext(...))
    R->>R: decide los defaults que el usuario NO dijo (N1-N12)
    R->>N: re-traduce activity (indicador final) / resuelve period (frecuencia final)
    N-->>R: valores canónicos
    R-->>C: entidades finales
    C->>H: coerce_req_form_from_period_and_frequency(req_form, final)
    H-->>C: req_form corregido (point→range si aplica)
    C->>C: series.entities.normalized = final; series.req_form = replace(...)
    C->>C: predict_raw.interpretation.entities_normalized = final
    end

    Note over C: try/except #2 — si los pasos 1/2 fallan: classification sigue<br/>siendo válida (routing scores intactos) y el router rutea igual
    C-->>G: {classification, classification_status}
```

Los tres helpers del parseo de la Fase 1 (`_coerce_entities_payload`, `HeadPrediction.from_payload`,
`BinaryHeadPrediction.from_payload`) siguen siendo la **aduana** entre el JSON flexible de la
intent-api y el contrato tipado del grafo — sin cambios. Lo nuevo es la Fase 2, que
`classify_node` invoca siempre a continuación (mismo turno, antes del router), pero cuya
implementación vive en `orchestrator/normalizer/` y `orchestrator/rules/` — no en `data`, ni en
el propio archivo del nodo.

### 4.5 Consumo aguas abajo: del resultado normalizado al prompt / al router

Con la normalización corriendo en `classify`, tanto **router** como **rag** como **data**
consumen `classification.series.entities.normalized` directamente — ya no existe la distinción
"normalizado si pasó por data, crudo si no":

| Consumidor | Qué lee | Antes de esta migración |
|---|---|---|
| **router** (`router.py::_canonical_indicator`) | `series.entities.normalized["indicator"]`, directo | Reimplementaba su propia canonicalización llamando `normalize_frequency`/`normalize_indicator` a mano (§7.7, ahora resuelta) |
| **rag** (`rag.py::_entities_from_state`) | `series.entities.normalized` (fallback a `raw` solo si la normalización falló ese turno) | Siempre `raw` (spans NER), porque `normalized` solo existía si la ruta pasaba por `data` |
| **data** (`data.py::_extract_entities_from_state`) | `series.entities.normalized`, sin normalizar nada | Invocaba `normalize_classification` él mismo, primer consumidor |

El `LLMAdapter` sigue recibiendo señales explícitas como kwargs keyword-only
(`_build_messages(question, history, *, intent_label, entities, calendar_intent)`), sin cambios
en esa interfaz — lo que cambió es que `entities` ahora es consistentemente el dict normalizado.

El nodo **fallback** sigue sin pasar por el adapter: invoca el chat directo con solo el prompt
del caso + la pregunta (garantía estructural de que no se filtra historia ni señales del
clasificador).

**Nota sobre `state["entities"]` (el `EntityPayload` que puebla el router):** este es un
contrato *distinto* de `classification.series.entities.normalized` y **sigue mergeando spans
crudos**, no valores canónicos. Es el slot que consumen `session.py` (backfill entre turnos) y
`suggestions.py` (followups); cambiar su contrato a valores normalizados es una migración aparte,
no cubierta aquí — ver nota en `router.py` (`# entities[0]... sigue mergeando los spans crudos
del turno actual, no los valores normalizados`).

---

## 5. Modelos de clasificación (`orchestrator/classifier/models.py`)

Todos son `@dataclass` (no pydantic). El módulo es el **contrato tipado del grafo**: el
clasificador los construye con las señales crudas de `/predict`; el nodo classify los normaliza
en el mismo turno; el router consume `RoutingSignals` y el nodo data consume `SeriesSignals` ya
normalizada.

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

**`HeadPrediction`** (`frozen=True`) — predicción de un head:

| Campo | Tipo | Nota |
|---|---|---|
| `label` | `Optional[str]` | Puede ser reescrito una vez por la regla N14 (`req_form`), vía `dataclasses.replace` — nunca mutado in place (el dataclass es frozen) |
| `confidence` | `Optional[float]` | confianza del label *predicho*; **solo trazabilidad** — se guarda y se loguea, pero nadie la lee para decidir |

**`BinaryHeadPrediction`** (`frozen=True`) — una cabeza binaria del árbol de ruteo (mismo
patrón que `HeadPrediction`, especializado para binarias). Sin cambios en esta migración:

| Campo | Tipo | Semántica |
|---|---|---|
| `p_true` | `Optional[float]` | señal **canónica**: P(clase 1); es lo único que el árbol compara contra τ |
| `label` | `Optional[int]` | 0\|1 crudo de la API (procedencia; `None` si el payload no traía label binario) |
| `confidence` | `Optional[float]` | confianza del label *predicho* |

**`RoutingSignals`** — insumo del árbol de ruteo, simétrico a `SeriesSignals`. Sin cambios.

**`EntitySignals`** — entidades NER:

| Campo | Tipo | Semántica |
|---|---|---|
| `raw` | `Dict[str, List[str]]` | slots tal cual la API — poblado en la Fase 1 de classify |
| `normalized` | `Dict[str, Any]` | poblado por `normalize_classification` (`orchestrator/normalizer/normalizer.py`) y refinado por `apply_classification_rules` (`orchestrator/rules/entity_rules.py`), ambas invocadas desde `classify_node` como Fase 2; vacío solo si esa fase falló para el turno |

**`SeriesSignals`** — parametriza la búsqueda de la serie en el nodo data: los 5 heads finos
(`calc_mode`, `activity`, `region`, `investment`, `req_form`, cada uno `HeadPrediction`) +
`entities` (`EntitySignals`).

> No existe head `intent` fino: la intención de la consulta la decide el **árbol de ruteo**
> sobre `RoutingSignals.scores`.

**`ClassificationResult`** — el contenedor raíz:

| Campo | Tipo | Consumidor |
|---|---|---|
| `routing` | `RoutingSignals` | nodo **router** (scores del árbol) |
| `series` | `SeriesSignals` | nodo **router** (indicador canónico para el override earliest), nodo **data** (heads + entidades normalizadas), nodo **rag** (entidades para el prompt) |
| `predict_raw` | `Optional[dict]` | payload completo de /predict (trazabilidad, telemetría, QA) |

### 5.2 Conversión a P(clase 1)

Sin cambios en esta migración. `_classify_via_predict_api` lee el bloque `routing` del payload
(formato API 1.1.0: `{head: {label: 0|1, confidence: c}}`) y construye las 5 cabezas directo con
`BinaryHeadPrediction.from_payload`. La sutileza crítica para el gate de scope:

```
P(clase 1) = c        si label == 1
P(clase 1) = 1 - c    si label == 0
```

Coercer `c` directo rompería el árbol: un *rechazo confiado* (`label=0, confidence=0.93`)
pasaría como aceptación (0.93 > τ).

### 5.3 Los HEADS: leerlos y corregirlos

**Leer** un head es leer su `label`. Sale canónico de `HeadPrediction.from_payload`
(`strip().lower()`, porque el dominio compara contra `"specific"`, `"none"`, `"contribution"`…)
y **se respeta tal cual**. La `confidence` viaja con el head, se guarda y se loguea, pero
**nadie la lee para decidir**. Los dos lugares que leen heads: `rules/entity_rules.py` (§4.3,
al armar el `HeadContext`) y `graph/nodes/data.py` (los 5 heads → `ResolvedEntities`).

**Corregir** un head es otra cosa, y es una sola regla:

| Función | Dónde | Qué hace |
|---|---|---|
| `coerce_req_form_from_period_and_frequency(req_form, normalized)` | `rules/entity_rules.py` (N14) | **Muta** el head `req_form`: `point`/`specific_point` → `range` si el período normalizado cruza más de una unidad de la frecuencia. Es la única regla que reescribe una predicción del modelo. Vive con las reglas porque opera sobre datos planos, no sobre un `HeadPrediction`. |

> **Nota histórica: el gate de confianza, y por qué ya no está.** Existió un umbral
> (`INTENT_CONFIDENCE_THRESHOLD = 0.65`, env `PIBOT_INTENT_CONFIDENCE_THRESHOLD`) que degradaba a
> `"none"` los heads de *contexto* (activity/region/investment) cuando la confianza no alcanzaba —
> `"none"` es indistinguible de "sin señal" (`catalog_lookup._EMPTY_CLS_VALUES`), así que los flags
> `has_*` caían a 0 y se respondía el agregado. `calc_mode`/`req_form` quedaban exentos por no tener
> un `"none"` al cual degradar.
>
> El gate se movió tres veces buscando dónde vivía bien: primero duplicado en dos implementaciones
> independientes (`normalizer._intent_label` y `data.py::_coerce_class_label` — la duplicación
> N16↔D1 de `REGLAS_FUERA_DE_RULES.md`), después unificado en un módulo propio
> (`classifier/head_rules.py::resolve_head_label`), después absorbido como método de
> `HeadPrediction` (`models.py::effective_label`). Ninguna de las tres respondía la pregunta de
> fondo: **es una regla de negocio**, y estaba escondida en la capa de tipos del clasificador,
> donde nadie la buscaría. Se eliminó. El label predicho se respeta siempre; si el gate hace falta
> de nuevo, entra como regla explícita en `rules/` con su `_ntrace`, no como un `if` en una
> dataclass.

### 5.4 `orchestrator/rules/entity_rules.py` — los defaults (N1–N12)

Las decisiones de negocio que el normalizer deliberadamente **no** toma:

`apply_entity_rules(raw, normalized, HeadContext(calc_mode, req_form, region_label, investment_label))`
recibe los spans crudos + la traducción del paso 1, y decide: indicador ausente o genérico → se
infiere de la frecuencia (N1); estacionalidad no dicha → `sa` si `calc_mode=prev_period`, si no
`nsa` (N2); per cápita y ahorro externo como indicadores propios (N5, N11); cascada
indicador↔frecuencia (N9/N10/N12); resolución del período con la frecuencia final.

Es el **segundo pipeline** del paquete `rules/`, independiente de `apply_business_rules`
(que opera sobre `ResolvedEntities` en el nodo `data`, con traza `CATxx`).

Corre en `classify` —y no en el nodo `data`, junto al resto de las reglas de negocio— por una
**restricción dura del grafo**: el router lee `entities.normalized["indicator"]` (override
"primer dato") y rag lee las entidades para el prompt, ambos **antes** de que el nodo data
exista. Los defaults tienen que estar resueltos para entonces.

> ⚠️ **Duplicación conocida (no resuelta)**: N2↔Rule02, N9/N12↔Rule03/Rule04/Rule16, N6↔Rule09
> expresan la misma política que reglas de `orchestrator/rules/`, y **hoy corren las dos capas**.
> Decidir cuál es la capa dueña de cada default es un trabajo aparte: cambia comportamiento y
> necesita su propio análisis de regresión. `defaults.py` es el lugar donde esa deuda queda
> visible y acotada — `orchestrator/rules/` **no se tocó** en este refactor.

**Código muerto retirado en el camino:** `normalizer/routing_utils.py` completo (8 de sus 10
símbolos no tenían ningún consumidor) y `normalizer.coerce_specific_class_labels` (degradaba
`specific`→`none`, sin llamadores; el caso lo cubren las instrucciones prevalidadas de
`data/_instructions.py`).

---

## 6. Flujo de datos end-to-end

Cómo se va poblando el `AgentState` a lo largo del turno (las claves en cada caja son las que
**agrega o modifica** ese nodo):

```mermaid
flowchart TB
    IN["entrada del turno<br/>question, context?, session_id?,<br/>conversation_history?"]
    ING["ingest<br/>question (strip), session_id, context,<br/>conversation_history (ventana memoria),<br/>history (snapshot previo), entities=[ ],<br/>user_turn_id?"]
    CLS["classify<br/>classification: ClassificationResult<br/>YA NORMALIZADA (series.entities.normalized<br/>+ req_form corregido)"]
    RTR["router<br/>route_decision, router_scores,<br/>routing_reason, calendar_intent,<br/>fallback_case?, intent (envelope),<br/>entities (merge spans crudos + backfill)"]
    DATA["data<br/>apply_business_rules →<br/>data_params, series_fetch_*, output"]
    RAG["rag<br/>output (deriva intent_label, entities YA<br/>normalizadas y calendar_intent del estado)"]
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

1. **`ingest` no interpreta nada**: produce contexto de sesión. La única señal semántica que
   viaja hacia adelante es `question` limpia.
2. **`classify` es una función pura de `question`** (más el efecto del POST y del cómputo local
   de `normalize_entities`): no mira historial ni estado previo. Todo lo que sabe del turno cabe
   en `{"text": question}`.
3. **El estado transporta señales normalizadas desde `classify` en adelante** — ya no hay una
   fase "cruda" intermedia entre classify y data:
   - el **router** consume `classification.routing.scores` (P(clase 1)) para el árbol, y
     `classification.series.entities.normalized["indicator"]` para el override "primer dato"
     (sin recanonicalizar);
   - el **nodo data** lee `series.entities.normalized` directo — ya no invoca
     `normalize_classification` (esa función vive en
     `orchestrator/normalizer/normalizer.py`, invocada por `classify_node`).
4. **Ya no hay "excepción a la regla" en el router.** Antes de esta migración, el override
   "primer dato" necesitaba el indicador canónico *antes* de que `data` normalizara, así que
   canonicalizaba por su cuenta (antigua propuesta §7.7). Con la normalización en `classify`,
   el router llega con las entidades ya resueltas — la excepción desaparece junto con el código
   que la manejaba.
5. **Degradación en cadena, con un matiz nuevo**: intent-api caída → `classification=None` →
   `router_scores` ausentes → `fallback/ambiguous`. Pero si el fetch funciona y solo falla la
   normalización, `classification` sigue siendo válida — el router rutea con normalidad y solo
   `data`/`rag` ven `entities.normalized` vacío para ese turno (degradación parcial, no total;
   ver §4.1).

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

Así queda `state["classification"]` **al salir del nodo classify** (ya con las dos fases
aplicadas) — es exactamente lo que reciben router, data y rag, sin ninguna transformación
intermedia:

```python
ClassificationResult(
    # ── Lo que consume el ROUTER ─────────────────────────────────────────────
    routing=RoutingSignals(
        macro=BinaryHeadPrediction(p_true=0.98, label=1, confidence=0.98),  # ≥ τ_macro=0.5 ✓
        scope=BinaryHeadPrediction(p_true=0.91, label=1, confidence=0.91),  # ≥ τ_scope=0.7 ✓
        data=BinaryHeadPrediction(p_true=0.83, label=1, confidence=0.83),   # gana el tipo → DATA
        metodologia=BinaryHeadPrediction(p_true=0.07, label=0, confidence=0.93),  # 1 - 0.93 (rechazo confiado)
        calendario=BinaryHeadPrediction(p_true=0.02, label=0, confidence=0.98),   # 1 - 0.98
        raw={"macro": {"label": 1, "confidence": 0.98}, "scope": {...}, ...},  # bloque `routing` crudo
    ),
    # routing.scores (propiedad derivada) → lo único que mira el árbol:
    #   {"macro": 0.98, "scope": 0.91, "data": 0.83, "metodologia": 0.07, "calendario": 0.02}
    # ── Lo que consume el nodo DATA (y rag para el prompt/filtro) — YA NORMALIZADO ──
    series=SeriesSignals(
        calc_mode=HeadPrediction(label="yoy", confidence=0.99),
        activity=HeadPrediction(label="none", confidence=0.99),
        region=HeadPrediction(label="none", confidence=0.99),
        investment=HeadPrediction(label="none", confidence=0.99),
        req_form=HeadPrediction(label="range", confidence=0.99),  # sin coerción: ya era range
        entities=EntitySignals(
            raw={"indicator": ["pib"], "period": ["2024"]},   # spans NER tal cual
            normalized={                                       # ← poblado por classify, no por data
                "indicator":   ["pib"],
                "seasonality": ["nsa"],
                "frequency":   ["a"],
                "activity": [], "region": [], "investment": [], "price": [],
                "period":      ["2024-01-01", "2024-12-31"],
            },
        ),
    ),
    # ── Trazabilidad / QA / telemetría ────────────────────────────────────────
    predict_raw={
        "text": "¿cuánto creció el PIB en 2024?",
        "routing": {...},
        "interpretation": {
            "intents": {...},
            "entities": {"indicator": ["pib"], "period": ["2024"]},
            "entities_normalized": {...},   # ← publicado por classify, mismo turno
        },
    },
)
```

Claves de lectura del ejemplo:

- **`series.entities.normalized` YA está poblado** al salir de `classify` — a diferencia de la
  versión anterior de este documento, no hay un estado intermedio "crudo" que el router o rag
  puedan observar. `predict_raw.interpretation.entities_normalized` también está presente desde
  este punto.
- **`p_true` ya viene convertido**: las cabezas con `label=0` guardan `1 - confidence` (§5.2), y
  la procedencia (`label`, `confidence`) queda en la propia cabeza.
- Todas las entidades salen como **listas** (`period` como rango `[inicio, fin]` o `None`) —
  output real de `normalize_entities`.
- **`predict_raw` conserva el payload completo** aunque `scores` y los heads ya lo resuman: si
  la API cambia su contrato, la trazabilidad no se pierde.
- Si la pregunta hubiera ido por **rag** (p. ej. metodología), `normalized` **igual estaría
  poblado** (a diferencia de antes de esta migración) — el adapter recibe entidades canónicas
  también en esa ruta.

---

## 7. Propuestas de mejora de arquitectura

Cada propuesta indica el problema observado, la mejora sugerida y su trade-off. Se conserva la
numeración del documento anterior; las resueltas por esta migración quedan marcadas ✅.

### 7.1 Estado de error explícito para la clasificación — ✅ implementada

- **Problema (histórico).** `classification=None` era ambiguo: podía significar "intent-api
  caída", "payload ilegible" o "aún no clasificado". Esta migración sumó un tercer estado que
  tampoco se distinguía explícitamente: "clasificación OK, normalización falló"
  (`classification` no-`None` pero `series.entities.normalized == {}`).
- **Solución aplicada.** `AgentState["classification_status"]` (`"ok" | "api_error" |
  "normalize_error"`), poblado por `classify_node` en cada uno de sus dos `try/except` (§4.1).
  No se incluyó `"parse_error"` como estado separado: un payload ilegible hoy revienta dentro
  de `classify_question` y cae en `"api_error"` — separarlo exigiría que
  `_classify_via_predict_api` distinga fallo de red de fallo de parseo, que no distingue hoy.
  Cubierto por `tests/test_agent_graph_streaming.py`
  (`test_classify_node_reports_api_error_status`,
  `test_classify_node_reports_normalize_error_status`).
- **Pendiente real.** El campo se escribe pero **nadie lo consume todavía** (ni router, ni
  dashboards) — es telemetría pura por ahora. El router podría, por ejemplo, elegir un
  `fallback_case` específico ante `"api_error"` (mensaje honesto de "servicio no disponible" en
  vez de pedir clarificación como si la pregunta fuera ambigua); no se implementó porque no era
  parte del pedido original y cambia UX, no solo observabilidad.
- **Trade-off.** Una clave más en el estado; mínimo.

### 7.2 Resiliencia del cliente HTTP

Sin cambios respecto del documento anterior — `post_json` sigue sin reintentos.

### 7.3 Validar el contrato de `/predict` con un esquema único — ◐ avance parcial

Sin cambios respecto del documento anterior.

### 7.4 Tipar `classification` en `AgentState`

Sin cambios respecto del documento anterior — sigue pendiente, sigue siendo de esfuerzo bajo.

### 7.5 Homogeneizar el patrón de updates de los nodos

Sin cambios respecto del documento anterior. `classify` sigue devolviendo un update parcial
(`{"classification": ...}`); `ingest` sigue devolviendo un `AgentState` casi completo.

### 7.6 Reducir la duplicación `intent_info` ↔ `classification` — ✅ implementada

Sin cambios respecto del documento anterior (ya estaba resuelta antes de esta migración).

### 7.7 Unificar la canonicalización puntual del router — ✅ implementada

- **Problema (histórico).** El override "primer dato" del router necesitaba saber si el
  indicador era `pib`/`imacec` antes de que `data` normalizara, así que replicaba
  normalización por su cuenta (`_canonical_indicator`, llamaba `normalize_frequency`/
  `normalize_indicator` span por span). Era lógica de normalización viviendo en el router, con
  riesgo de divergir de `normalize_classification`.
- **Solución aplicada (esta migración).** Al mover la normalización a `classify` — que corre
  *antes* del router en el grafo — el router deja de necesitar su propia canonicalización:
  `_canonical_indicator` ahora es una lectura directa de
  `classification.series.entities.normalized["indicator"]`. Se eliminó el import de
  `normalize_frequency`/`normalize_indicator` en `router.py` por completo.
- **Nota.** La alternativa que el documento anterior descartaba ("normalizar todas las
  entidades entre classify y router... rompería la filosofía crudo hasta DATA") es exactamente
  lo que terminó implementándose, una vez que se decidió abandonar esa filosofía (§0). El
  helper compartido que se proponía como alternativa menor ya no hace falta: no hay dos
  lugares que normalizar.

### 7.8 Paralelizar memoria y clasificación (opcional, si la latencia aprieta)

- **Problema.** El turno es estrictamente secuencial: primero el I/O de memoria de ingest y
  recién después el POST a `/predict` + la normalización local. `classify` sigue dependiendo
  solo de `question`.
- **Actualización por esta migración.** El costo de `classify` creció un poco (ahora incluye
  `normalize_entities`, CPU puro sin I/O — del orden de microsegundos, no cambia el análisis de
  fondo). La propuesta y su trade-off siguen siendo los mismos que en el documento anterior:
  fan-out `ingest ‖ classify` solo vale la pena con evidencia de latencia de memoria alta.

### 7.9 Inmutabilidad de `ClassificationResult` — sin resolver, ahora con una pieza más

- **Problema.** `normalize_classification` sigue **mutando in place** el objeto compartido del
  estado — solo que ahora lo hace en `classify`, más temprano en el turno, en vez de en `data`.
  Llena `series.entities.normalized`, reemplaza `series.req_form` (vía
  `dataclasses.replace`, ya que `HeadPrediction` es frozen — la mutación real es reasignar el
  atributo `series.req_form` de `SeriesSignals`, que no es frozen) y escribe dentro de
  `predict_raw`. La ventana en la que el objeto "cambia de forma a mitad del turno" se
  **acortó** (ocurre dentro del mismo nodo `classify`, no entre `classify` y `data`), pero el
  problema de fondo —dos fases, un objeto mutable compartido— sigue igual.
- **Propuesta.** Sin cambios respecto del documento anterior: volver
  `SeriesSignals`/`EntitySignals`/`ClassificationResult` frozen y que la normalización devuelva
  un `ClassificationResult` nuevo (`dataclasses.replace`) en vez de mutar. Con la separación
  `normalizer.py` (valores) / `head_rules.py` (heads) ya hecha en esta migración, ese refactor
  quedaría más simple: cada módulo tendría una firma clara `(ClassificationResult) ->
  ClassificationResult` en vez de mutar dos objetos distintos.
- **Trade-off.** Igual que antes: toca el contrato de `normalize_classification` y sus
  llamadores (`classify_node` y los tests), más `predict_raw` como dict anidado (congelarlo de
  verdad exigiría copias profundas o `MappingProxyType`).

### 7.10 (nueva) Costo de normalizar en rutas que no la usan

- **Problema.** `normalize_entities` corre en **todo** turno con clasificación válida,
  incluyendo `chitchat` (macro < τ) y `econ_out_of_scope` (scope < τ), donde las entidades
  normalizadas nunca se leen — el nodo fallback no las consume.
- **Evaluación.** Es CPU puro (fuzzy matching contra vocabularios en memoria, sin red ni disco),
  del orden de microsegundos por turno. Se acepta el costo a cambio de una sola fuente de
  entidades canónicas para todo el grafo (§0) — el trade-off se documenta aquí por completitud,
  no porque se considere un problema activo. Si telemetría futura mostrara que
  `normalize_entities` pesa más de lo esperado (p. ej. vocabularios que crecen mucho), la
  mitigación más simple sería que `classify_node` solo invoque la Fase 2 cuando
  `routing.scores` sugiera que el turno podría llegar a `data`/`rag` — pero eso reintroduce
  parte del acoplamiento classify↔router que esta migración buscaba evitar, así que no se
  recomienda sin evidencia.

### Resumen priorizado

| # | Propuesta | Esfuerzo | Impacto |
|---|---|---|---|
| 7.1 | ~~`classification_status` explícito~~ | — | ✅ Implementada: campo poblado, aún sin consumidores (telemetría pura) |
| 7.4 | Tipar `classification` (`TYPE_CHECKING`) | Bajo | DX / chequeo estático |
| 7.2 | Retries con backoff en `post_json` | Bajo | Menos fallbacks por errores transitorios |
| 7.7 | ~~Helper compartido de canonicalización~~ | — | ✅ Implementada: router lee entidades ya normalizadas, sin canonicalización propia |
| 7.5 | Updates parciales homogéneos | Medio | Previsibilidad del merge de estado |
| 7.3 | Esquema único del payload `/predict` | Medio | Contrato versionado con la intent-api |
| 7.6 | ~~`intent_info` derivado en un solo lugar~~ | — | ✅ Implementada: `intent_info` eliminado |
| 7.9 | `ClassificationResult` inmutable | Alto | Trazabilidad; ahora más simple de implementar (normalizer/head_rules ya separados) |
| 7.8 | Paralelizar ingest ‖ classify | Alto | Latencia (solo con evidencia) |
| 7.10 | Saltar normalización en rutas fallback | Bajo (si se justifica) | Ahorro marginal de CPU; no recomendado sin evidencia |
