# 02 · Clasificación y ruteo: classify → router (árbol de decisión)

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [01 · Grafo LangGraph](01-grafo-langgraph.md) · Siguiente: [03 · Reglas de negocio](03-reglas-de-negocio.md)

Este documento explica cómo PIBot entiende una pregunta y decide por qué rama del grafo responderla. Cubre el nodo `classify` (trae la predicción del microservicio clasificador y la guarda **cruda** en `ClassificationResult`) y el nodo `router`, que implementa el **árbol de decisión** sobre los scores de las 5 cabezas binarias del clasificador setfit. La **normalización de entidades NO ocurre aquí**: corre recién en el nodo DATA (`normalize_classification`), ver §2.

> **Cambio de arquitectura (2026-07):** el antiguo nodo `intent` — con sus gates
> regex (`RuleGreeting`, `Rule05_FueraDeAlcance`, `Rule06_Calendario`, override
> valor-desestacionalizado) y la resolución `standalone_rules`/`followup_rules` —
> fue **eliminado**. Todo el ruteo lo decide ahora el árbol del nodo `router`
> leyendo los scores del modelo. El seguimiento (followup) explícito quedó
> pospuesto para una fase 2: todo turno se trata como `standalone` y solo
> persiste el backfill de entidades desde la memoria.

| Archivos que cubre | Rol |
|---|---|
| `orchestrator/graph/nodes/classify.py` | Nodo classify + registro en intent store |
| `orchestrator/classifier/classifier_agent.py` | Cliente del microservicio `PREDICT_URL`, `ClassificationResult` (+ `router_scores`) |
| `orchestrator/graph/nodes/router.py` | **Árbol de decisión**: `resolve_tree_route` + `make_router_node` |
| `orchestrator/normalizer/normalizer.py` (+ `_vocab.py`, `_text.py`, `_period.py`) | Normalización de entidades |
| `orchestrator/graph/nodes/ingest.py` | Nodo ingest (sesión + memoria) |

---

## 1. El clasificador remoto (`PREDICT_URL`)

PIBot **no clasifica localmente**: los modelos viven en un microservicio aparte (`intent-api`) y se consumen por HTTP. `_classify_via_predict_api` (`orchestrator/classifier/classifier_agent.py`) hace `POST PREDICT_URL {"text": question}` con timeout `PREDICT_TIMEOUT_SECONDS` (default 10 s) y parsea una respuesta con dos bloques de modelos distintos:

- **`routing`** — las 5 cabezas binarias del modelo **setfit** (`bc_pibot_intent_setfit`: encoder mpnet multilingüe fine-tuned multi-task; router HF `smenaaliaga/pibot-intent-router-v2`). Es el único insumo de **ruteo**.
- **`interpretation`** — el JointBERT de NER/intents finos. Parametriza el nodo **DATA** (no rutea).

```json
{
  "text": "...",
  "routing": {
    "macro":       { "label": 1, "confidence": 0.98 },
    "scope":       { "label": 1, "confidence": 0.91 },
    "data":        { "label": 1, "confidence": 0.83 },
    "metodologia": { "label": 0, "confidence": 0.93 },
    "calendario":  { "label": 0, "confidence": 0.98 }
  },
  "interpretation": {
    "intents": {
      "calc_mode":  { "label": "yoy",      "confidence": 0.99 },
      "activity":   { "label": "specific", "confidence": 0.99 },
      "region":     { "label": "none",     "confidence": 0.99 },
      "investment": { "label": "none",     "confidence": 0.99 },
      "req_form":   { "label": "range",    "confidence": 0.99 }
    },
    "entities":            { "indicator": ["pib"], "period": ["2024"] },
    "entities_normalized": { "...": "lo publica el nodo DATA al normalizar, ver §2" }
  }
}
```

Semántica de cada *head*:

| Head | Pregunta que responde | Para qué se usa |
|---|---|---|
| `routing.macro` | ¿Es una pregunta macroeconómica? | Nivel 1 del árbol: bajo umbral ⇒ fallback (saludo/off-topic) |
| `routing.scope` | ¿Es sobre PIB o IMACEC? (IPC/TPM/dólar ⇒ 0) | Nivel 2: bajo umbral ⇒ fallback caso `econ_out_of_scope` |
| `routing.data` | ¿Pide un dato/cifra? | Nivel 3: gana ⇒ nodo DATA |
| `routing.metodologia` | ¿Pide una explicación metodológica? | Nivel 3: gana ⇒ nodo RAG |
| `routing.calendario` | ¿Pregunta por fechas de publicación? | Nivel 3: gana ⇒ RAG + inyección del calendario |
| `intents.calc_mode` | `original`, `prev_period`, `yoy`, `contribution`, `share` | Métrica/cuadro que consultará el nodo DATA |
| `intents.activity` / `region` / `investment` | `specific`, `general`, `none` | Presencia y granularidad de desgloses |
| `intents.req_form` | `point`, `range`, `latest` | Forma temporal de la petición |
| NER (`entities`) | `indicator`, `frequency`, `period`, `seasonality`, `activity`, `region`, `investment`, `price` | Slots crudos extraídos del texto |

Los scores se convierten a **P(clase 1)** con `BinaryHeadPrediction.from_payload` (models), llamado directo una vez por cabeza en `_classify_via_predict_api` (classifier_agent — sin función intermedia: son 5 nombres fijos conocidos, mismo patrón que los heads finos de `intents`), y se materializan como **cabezas tipadas** en `classification.routing` (`macro`/`scope`/`data`/`metodologia`/`calendario`, cada una `BinaryHeadPrediction(p_true, label, confidence)`; el router consume la propiedad derivada `routing.scores = {head: p_true}`). La conversión es **label-aware**: `confidence` es la confianza del label *predicho*, así que `score = confidence si label==1, si no 1-confidence` — coercer la confianza cruda invertiría los rechazos confiados (p. ej. "dólar" con `scope={label:0, confidence:0.9997}` necesita score ≈ 0.0003, no 0.9997, para que el gate lo bloquee). Las entradas legacy de `routing` que no son cabezas (`intent`, `context`, con labels string) nunca se leen (solo se consultan las 5 claves conocidas, no se itera el dict). (El bloque alternativo `routing_tree` — contrato anterior a la API 1.1.0 — fue retirado.) Si la respuesta **no trae** cabezas de ruteo, el router lo loguea como error y rutea a **fallback** (default seguro; nunca crashea).

El resto del resultado se materializa en `ClassificationResult`, dividido en `routing` (`RoutingSignals`: 5 cabezas binarias tipadas + bloque crudo) y `series` (`SeriesSignals`: heads tipados `HeadPrediction(label, confidence)` — `calc_mode`, `activity`, `region`, `investment`, `req_form` — más `series.entities`, un `EntitySignals` con el NER crudo en `raw`; `normalized` queda **vacío** hasta que el nodo DATA invoque `normalize_classification`), junto al payload completo `predict_raw` tal cual lo entregó la API — autoritativo para **parametrizar el nodo DATA** (`interpretation.entities_normalized` se publica en `predict_raw` recién al normalizar). No hay head `intent`: la intención de la consulta la decide el árbol del router sobre `routing.scores` (el `routing.intent` legacy de la API vieja queda solo en `routing.raw` para trazabilidad).

El contrato central del sistema queda: *`routing` decide la rama; `interpretation` parametriza la rama DATA*.

Trazabilidad: el `predict_raw` completo se emite por logger (`[PREDICT_API] response=...` en DEBUG y `[CLASSIFIER_API] router_scores=...` en INFO); los parámetros resueltos se ven en los logs del nodo data (`[DATA_NODE] resolved entities (pre-rules)`). El antiguo log manual a fichero (`_append_classifier_file_log` / `RUN_MAIN_LOG`) fue eliminado — si se necesita persistir a archivo, configurar un `FileHandler` de logging.

---

## 2. Normalización de entidades (`orchestrator/normalizer/`)

Las entidades crudas del NER se **normalizan localmente** con `normalize_entities(...)`, de modo que la lógica de normalización queda versionada junto al bot y no en el microservicio. El punto de entrada es `normalize_classification(classification)`, que vive en el propio **nodo DATA** (`orchestrator/graph/nodes/data.py`) — el único consumidor que necesita valores canónicos; el clasificador guarda solo las señales crudas y las rutas rag/fallback nunca normalizan. El paquete está dividido en:

- `_vocab.py` — vocabularios canónicos (única fuente de verdad): `INDICATOR_TERMS`, `SEASONALITY_TERMS`, `FREQUENCY_TERMS`, `ACTIVITY_TERMS_IMACEC`, `ACTIVITY_TERMS_PIB`, `ACTIVITY_TERMS_PIB_REGIONAL`, `REGION_TERMS`, `PRICE_TERMS`, `INVESTMENT_TERMS`, `MONTHS`, `MONTH_ALIASES`, `DECADE_WORDS`, `ROMAN_QUARTERS`, `SPANISH_NUMBER_WORDS`, …
- `_text.py` — normalización de texto (minúsculas, sin tildes) y **fuzzy matching** contra vocabulario (`fuzzy_match`, `best_vocab_key`), tolerante a faltas de ortografía.
- `_period.py` — parseo y resolución de períodos: referencias relativas ("mes pasado", "último trimestre"), trimestres romanos, décadas, "últimos N meses/años", con ancla temporal `reference_now()`.

Reglas de negocio del normalizador, en orden (docstring de `normalizer.py:21-41`):

1. **Fuzzy matching** por entidad contra su vocabulario; se priorizan variantes negativas cuando el input contiene "no" ("no minero" → `no_mineria`).
2. **Separación compuesta**: "comercio y transporte" se divide en subvalores, salvo que la frase completa ya matchee bien.
3. **Inferencia indicator/frequency**: (a) frequency explícita ⇒ deriva indicator; (b) hay region/investment ⇒ `indicator=pib`; (c) hay period ⇒ frequency según granularidad; (d) **fallback: `imacec`/`m`** (default que luego corrigen varias reglas de negocio, ver [03](03-reglas-de-negocio.md)).
4. **Inferencia seasonality**: `prev_period` ⇒ `sa`; `yoy`/`original`/`contribution`/vacío ⇒ `nsa`; PIB regional ⇒ siempre `nsa`.
5. **Resolución de period**: siempre rango `[inicio, fin]` en `YYYY-MM-DD`.

Una coerción posterior (también dentro de `normalize_classification`, en el
nodo DATA) ajusta los heads del clasificador con lo normalizado:

- `coerce_req_form_from_period_and_frequency` — si el período resuelto cubre varios sub-períodos, fuerza `req_form='range'` (conservando la confianza del modelo).

El caso `specific` sin entidad normalizada que lo respalde NO se coerciona
aquí: lo maneja el nodo DATA con las instrucciones prevalidadas de
`orchestrator/data/_instructions.py`.

**Umbral de confianza**: `INTENT_CONFIDENCE_THRESHOLD = 0.65` (`routing_utils.py:7`, configurable con `PIBOT_INTENT_CONFIDENCE_THRESHOLD`). El nodo DATA lo aplica a los heads `activity`/`region`/`investment`: bajo el umbral, el label se trata como `none` (`orchestrator/graph/nodes/data.py:68-82`).

```mermaid
sequenceDiagram
    participant CN as nodo classify
    participant API as intent-api (PREDICT_URL)
    participant DN as nodo data
    participant NR as normalizer

    CN->>API: POST {"text": pregunta}
    API-->>CN: routing + interpretation (heads + NER)
    CN->>CN: ClassificationResult (crudo)
    Note over CN,DN: router decide la rama con routing.scores (sin normalizar)
    DN->>NR: normalize_classification → normalize_entities(entities, calc_mode, req_form, intents)
    NR-->>DN: entities_normalized (canónicas + period rango ISO)
    DN->>DN: coerce_req_form + publica entities_normalized en predict_raw
```

---

## 3. Nodo `router`: el árbol de decisión

El nodo `router` (`orchestrator/graph/nodes/router.py`) es el **cerebro del ruteo**. Su núcleo es `resolve_tree_route(scores, thresholds)`, una **función pura** (sin LLM, sin regex, sin IO) que lee los 5 scores del setfit en orden jerárquico y **corta en cuanto una decisión resuelve**. Su salida es `route_decision` ∈ {`data`, `rag`, `fallback`, `out_of_scope`} más `routing_reason` (auditable), `calendar_intent`, el `intent` envelope y las `entities` enriquecidas.

```mermaid
flowchart TD
    A["router_scores (setfit 5 cabezas)"] --> B{"P(macro) ≥ τ_macro (0.5)\n¿es macroeconómica?"}
    B -- "no · saludo / off-topic" --> FB1["decision='fallback'\ncaso: chitchat"]
    B -- sí --> C{"P(scope) ≥ τ_scope (0.7)\n¿es PIB o IMACEC?"}
    C -- "no · IPC, TPM, dólar, UF…" --> SC["decision='out_of_scope'\ncaso: econ_out_of_scope"]
    C -- sí --> D{"¿alguna cabeza de tipo ≥ τ_tipo (0.5)?\nmax(data, metodologia, calendario)"}
    D -- "no · ambigua / continuación" --> FB2["decision='fallback'\ncaso: ambiguous"]
    D -- "gana data" --> DT["decision='data'"]
    D -- "gana metodologia" --> RG["decision='rag'"]
    D -- "gana calendario" --> RGC["decision='rag'\n+ calendar_intent=True"]
```

Las decisiones `fallback` y `out_of_scope` convergen en el **nodo fallback
unificado** ([06 §5](06-nodos-llm.md)); `fallback_case` determina el
comportamiento (saludo / guardrail / clarificación).

### 3.1 La tabla del árbol

| Paso | Condición | Decisión | `fallback_case` | Etiqueta derivada (`intent_cls`) |
|---|---|---|---|---|
| 1 | `P(macro) < τ_macro` | `fallback` (saludo / off-topic) | `chitchat` | `other` |
| 2 | `P(scope) < τ_scope` | `out_of_scope` → nodo fallback | `econ_out_of_scope` | `out_of_scope` |
| 3 | gana `calendario` (≥ τ_tipo) | `rag` + `calendar_intent=True` | — | `calendar` |
| 3 | gana `data` | `data` | — | `value` |
| 3 | gana `metodologia` | `rag` | — | `method` |
| 4 | ninguna cabeza de tipo ≥ τ_tipo, o scores ausentes/inválidos | `fallback` (ambigua / continuación / degradación) | `ambiguous` | `other` |

- **Desempate determinista** en el nivel 3: `calendario > data > metodologia` (a igual score gana la más específica; un score mayor siempre gana a la prioridad).
- **Umbrales por entorno** (`get_router_thresholds`): `ROUTER_TAU_MACRO=0.5`, `ROUTER_TAU_SCOPE=0.7`, `ROUTER_TAU_TYPE=0.5`. `τ_scope` es el **gate crítico** — un falso positivo ahí manda una pregunta fuera de alcance al nodo de datos — por eso exige más confianza.
- **Propiedad de seguridad**: score bajo, ausente o inválido en cualquier nivel **termina** en el nodo fallback (con el caso que corresponda) — nunca continúa árbol abajo. Llegar a `data`/`rag` exige ganar las tres decisiones con confianza. Si las cabezas de ruteo (`routing`/`routing_tree`) no vinieron en la respuesta del API ⇒ `fallback` caso `ambiguous` con log de error.
- **`routing_reason`**: cada decisión queda explicada en el state y en logs (`[ROUTER_NODE] PIBOT_TREE_ROUTE | decision=... | reason=scope=0.31<0.70`). Es la herramienta de primera línea para depurar ruteo y, a futuro, calibrar los umbrales con tráfico real.

### 3.2 Qué regex reemplazó cada rama

| Rama del árbol | Regex/heurística eliminada |
|---|---|
| Nivel 1 (macro) → fallback | `RuleGreeting` (saludos por regex) |
| Nivel 2 (scope) → fallback caso `econ_out_of_scope` | `Rule05_FueraDeAlcance` (blocklist/allowlist textual) |
| Nivel 3 `calendario` | `Rule06_Calendario` (ruteo) **y** `_CALENDAR_KEYWORDS` (inyección del calendario en el RAG, ahora por flag `calendar_intent`) |
| Nivel 3 `data`/`metodologia` | `resolve_standalone_route` + override "valor desestacionalizado" |
| Nivel 4 ("other" implícito) | La clase `other` entrenada del modelo viejo |

Las clases `Rule05`/`Rule06`/`RuleGreeting` siguen existiendo en `orchestrator/rules/routing.py` como código muerto (referencia histórica), pero **nada del camino de decisión las consume**.

### 3.3 Followup: pospuesto (fase 2)

El modelo setfit ya no tiene cabeza `context` y la resolución followup (`standalone_rules.py`/`followup_rules.py`) fue eliminada. En esta fase **todo turno se clasifica `standalone`**; lo único que persiste del multi-turno es el **backfill de entidades** (ver §3.4). Cuando se retome, la señal de followup volverá como cabeza del modelo o heurística sobre los scores (nivel 4 + turno previo in-scope).

### 3.4 Construcción de entidades y envelope

Al final, el nodo:

- escribe `intent = {macro_cls (derivado de τ_macro), intent_cls (tabla §3.1), context_cls='standalone', context_mode:=decision}` — mantiene el contrato que consumen memoria e intent store;
- fusiona en `entities[0]` la entidad del turno previo (`extract_latest_entity_from_history`: indicator, activity, seasonality, region, investment, price, frequency, period) **sin sobreescribir**, y encima aplica los **spans NER crudos** (`entities.raw`) del turno actual **con sobreescritura** — la pregunta vigente manda sobre lo heredado; los valores canónicos existen recién tras normalizar en el nodo DATA;
- publica en el state: `route_decision`, `routing_reason`, `calendar_intent`, `fallback_case`, `router_scores` y el envelope `intent` (el nodo RAG lee `calendar_intent`; el nodo fallback lee `fallback_case`).

La arista condicional del grafo (`_route_from_router`, `agent_graph.py`) solo valida la decisión contra el conjunto `{data, rag, fallback, out_of_scope}`; cualquier valor desconocido cae a `fallback`.

---

## 4. Persistencia de intents — ELIMINADA

El antiguo `intent_store` (backends PG/Redis/memoria, tabla `intents`, envs `INTENT_TABLE`/`INTENT_TTL_*`) fue **eliminado**: tras el refactor del árbol de ruteo el nodo classify solo podía grabar `intent="unknown"` (el intent definitivo lo deriva el router aguas abajo) y su único lector — el backfill de indicador para sugerencias — buscaba una estructura (`jointbert.normalized`) que ya no se escribía. Las sugerencias de seguimiento del nodo memory ahora se generan solo desde las `entities` del state. Si la fase 2 de followup necesita historial de intents, se rediseñará grabando el intent resuelto por el router.

## Documentos relacionados

- [03 · Reglas de negocio](03-reglas-de-negocio.md) — las reglas CAT01–CAT18 que ajustan las entidades después de clasificar.
- [04 · Nodo DATA](04-nodo-data.md) — cómo se consumen `interpretation` y las entidades normalizadas.
- READMEs existentes: [`orchestrator/classifier/README.md`](../../orchestrator/classifier/README.md), [`docs/PLAN_CLASIFICADOR_Y_REGLAS.md`](../PLAN_CLASIFICADOR_Y_REGLAS.md) (plan de evolución clasificador↔reglas).
