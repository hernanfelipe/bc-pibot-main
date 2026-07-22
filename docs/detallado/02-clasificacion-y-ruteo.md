# 02 · Clasificación y ruteo: classify → router (árbol de decisión)

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [01 · Grafo LangGraph](01-grafo-langgraph.md) · Siguiente: [03 · Reglas de negocio](03-reglas-de-negocio.md)

Este documento explica cómo PIBot entiende una pregunta y decide por qué rama del grafo responderla. Cubre el nodo `classify` — que trae la predicción del microservicio clasificador, **normaliza las entidades y aplica las reglas de entidad** (§2) — y el nodo `router`, que implementa el **árbol de decisión** sobre los scores de las 5 cabezas binarias del clasificador setfit. La predicción entra **cruda** a `ClassificationResult` y sale de `classify` con las entidades ya canónicas: el `router` y `rag` las leen, y el nodo DATA **ya no normaliza nada**.

> **Cambio de arquitectura (2026-07):** el antiguo nodo `intent` — con sus gates
> regex (`RuleGreeting`, `Rule05_FueraDeAlcance`, `Rule06_Calendario`, override
> valor-desestacionalizado) y la resolución `standalone_rules`/`followup_rules` —
> fue **eliminado**. Todo el ruteo lo decide ahora el árbol del nodo `router`
> leyendo los scores del modelo. El seguimiento (followup) explícito quedó
> pospuesto para una fase 2: todo turno se trata como `standalone` y solo
> persiste el backfill de entidades desde la memoria.

| Archivos que cubre | Rol |
|---|---|
| `orchestrator/graph/nodes/classify.py` | Nodo classify: orquesta 2 pasos (clasificar → `resolve_entities`), sin lógica propia |
| `orchestrator/classifier/classifier_agent.py` | Cliente del microservicio `PREDICT_URL`; guarda la predicción **cruda** en `ClassificationResult` |
| `orchestrator/classifier/models.py` | Dataclasses del contrato tipado (`ClassificationResult`, `HeadPrediction`…). No deciden nada |
| `orchestrator/normalizer/normalizer.py` (+ `_vocab.py`, `_text.py`, `_period.py`) | Traduce **valores** de entidad a su forma canónica (`normalize_entities`). No inventa defaults, y su salida sola **no es usable** |
| `orchestrator/rules/entity_rules.py` | Reglas N1–N12 (defaults) + N14. **`resolve_entities`: la única entrada del nodo**, atómica |
| `orchestrator/graph/nodes/router.py` | **Árbol de decisión**: `resolve_tree_route` + `make_router_node` |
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
    "entities_normalized": { "...": "lo publica el nodo classify al aplicar las reglas, ver §2" }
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

El resto del resultado se materializa en `ClassificationResult`, dividido en `routing` (`RoutingSignals`: 5 cabezas binarias tipadas + bloque crudo) y `series` (`SeriesSignals`: heads tipados `HeadPrediction(label, confidence)` — `calc_mode`, `activity`, `region`, `investment`, `req_form` — más `series.entities`, un `EntitySignals` con el NER crudo en `raw`; `normalized` lo llena el propio nodo classify en el paso 2), junto al payload completo `predict_raw` tal cual lo entregó la API — autoritativo para **parametrizar el nodo DATA** (`interpretation.entities_normalized` lo publica `resolve_entities`). No hay head `intent`: la intención de la consulta la decide el árbol del router sobre `routing.scores` (el `routing.intent` legacy de la API vieja queda solo en `routing.raw` para trazabilidad).

El contrato central del sistema queda: *`routing` decide la rama; `interpretation` parametriza la rama DATA*.

Trazabilidad: el `predict_raw` completo se emite por logger (`[PREDICT_API] response=...` en DEBUG y `[CLASSIFIER_API] router_scores=...` en INFO); los parámetros resueltos se ven en los logs del nodo data (`[DATA_NODE] resolved entities (pre-rules)`). El antiguo log manual a fichero (`_append_classifier_file_log` / `RUN_MAIN_LOG`) fue eliminado — si se necesita persistir a archivo, configurar un `FileHandler` de logging.

---

## 2. Normalización + reglas de entidad (nodo `classify`)

Las entidades crudas del NER se procesan **localmente** (no en el microservicio), en **dos pasos** que el nodo `classify` invoca con **una sola llamada atómica**:

```python
from orchestrator.classifier import classify_question
from orchestrator.rules      import resolve_entities

classification = classify_question(question)   # 1. predicción cruda de la intent-api
resolve_entities(classification)               # 2. traduce + aplica reglas (ATÓMICO)
```

Por dentro, `resolve_entities` corre los dos pasos —pero el intermedio **nunca se publica**:

```python
translated = normalize_entities(raw)                     # orchestrator/normalizer — LOCAL
resolved   = apply_entity_rules(raw, translated, ctx)    # orchestrator/rules — los defaults
series.entities.normalized = resolved                    # solo el FINAL sale
```

La separación es la idea central: **normalizar** es traducir lo que el usuario dijo (`"santiago"` → `metropolitana`); **las reglas** deciden lo que no dijo (si no mencionó estacionalidad, ¿cuál corresponde?). Son cosas distintas y por eso viven en paquetes distintos.

> **⚠️ Por qué es una sola llamada.** La traducción por sí sola devuelve una cáscara —`activity` vacía (su vocabulario depende del indicador **final**), `indicator` vacío si el span era genérico, `period` como fechas sueltas en vez de rango—. Si eso se publicara y las reglas fallaran, el nodo DATA buscaría una serie con `activity: []`, **indistinguible** de *"el usuario no mencionó ninguna actividad"*: correría con basura sin poder detectarlo. Con `resolve_entities`, un fallo deja `normalized` **vacío** (`classification_status = "normalize_error"`), que el nodo DATA sí sabe manejar.

Corre en `classify` —y no en `data`, junto al resto de las reglas— por una **restricción dura del grafo**: el `router` lee `entities.normalized["indicator"]` y `rag` lee las entidades para el prompt, ambos **antes** de que el nodo `data` exista.

### 2.1 Paso 2 — `orchestrator/normalizer/`: traduce valores

`normalize_entities(raw)` lleva cada span a su forma canónica y **nada más**. Si no hay señal devuelve `[]`; no inventa defaults. **Su salida sola no es usable** — la consume `resolve_entities`, que la completa con las reglas. El paquete:

- `_vocab.py` — vocabularios canónicos (única fuente de verdad): `INDICATOR_TERMS`, `SEASONALITY_TERMS`, `FREQUENCY_TERMS`, `ACTIVITY_TERMS_IMACEC`, `ACTIVITY_TERMS_PIB`, `ACTIVITY_TERMS_PIB_REGIONAL`, `REGION_TERMS`, `PRICE_TERMS`, `INVESTMENT_TERMS`, `MONTHS`, `MONTH_ALIASES`, `DECADE_WORDS`, `ROMAN_QUARTERS`, `SPANISH_NUMBER_WORDS`, …
- `_text.py` — normalización de texto (minúsculas, sin tildes) y **fuzzy matching** contra vocabulario (`fuzzy_match`, `best_vocab_key`), tolerante a faltas de ortografía. Prioriza variantes negativas cuando el input contiene "no" ("no minero" → `no_mineria`).
- `_period.py` — parseo y resolución de períodos: referencias relativas ("mes pasado", "último trimestre"), trimestres romanos, décadas, "últimos N meses/años", con ancla temporal `reference_now()`.

También separa conjunciones ("comercio y transporte" → dos subvalores), salvo que la frase completa ya matchee bien.

El normalizer **no conoce al clasificador en runtime**: nada de `HeadPrediction` ni umbrales de confianza, y la anotación de `ClassificationResult` vive bajo `TYPE_CHECKING`, así que ese import nunca se ejecuta. Sigue siendo una librería de vocabulario y parsing que solo importa stdlib y sus propios submódulos.

### 2.2 Paso 3 — `orchestrator/rules/`: decide los defaults

`apply_entity_rules(raw, normalized, ctx)` (`entity_rules.py`) rellena lo que el usuario **no dijo**; `resolve_entities` (mismo archivo) es la entrada atómica que lo aplica al `ClassificationResult`. Son las reglas **N1–N12**, catalogadas en [`REGLAS_FUERA_DE_RULES.md`](../REGLAS_FUERA_DE_RULES.md) (ese catálogo describe bien **qué hace** cada regla, pero su columna `Ubicación` es **previa a este refactor**: hoy N1–N12 viven en `rules/entity_rules.py`, no en `normalizer.py`):

1. **Inferencia indicator/frequency** (N1, N7, N9, N10, N12): indicador genérico o ausente ⇒ se deriva de la frecuencia `{"m":imacec, "q":pib, "a":pib}`; hay región/inversión ⇒ `indicator=pib` (trimestral); hay período ⇒ frecuencia según granularidad; **fallback `imacec`/`m`**.
2. **Default de seasonality** (N2, N8): `prev_period` ⇒ `sa`; `yoy`/`original`/`contribution`/vacío ⇒ `nsa`; PIB regional ⇒ siempre `nsa`.
3. **Actividad** (N3): se re-traduce contra el indicador **final** (el vocabulario cambia entre IMACEC / PIB nacional / PIB regional); "no minero" se descarta en PIB-contribución, que no tiene ese desglose.
4. **Price nominal** (N6): si el NER absorbió "nominales" / "precios corrientes" dentro de otro span, `price="co"`.
5. **Promoción a indicador propio** (N5, N11): per cápita ⇒ `pib_per_capita` (+ frecuencia anual); ahorro externo ⇒ `ahorro_externo` / `ahorro_externo_pib`.
6. **Resolución de period**: con la frecuencia **final**, siempre a rango `[inicio, fin]` en `YYYY-MM-DD` (`_period.resolve_period`).

El contexto de la pregunta llega en un `HeadContext` (`entity_rules.py:73`) con los labels **ya resueltos a string**: este módulo tampoco ve `HeadPrediction` ni umbrales.

> ⚠️ Varias de estas reglas **duplican** reglas del pipeline de datos (N2↔Rule02, N9/N12↔Rule03/04/16, N6↔Rule09) y **hoy corren las dos capas**. Ver [03 · Reglas de negocio](03-reglas-de-negocio.md).

### 2.3 Los HEADS: leerlos y corregirlos

- **Leer** un head es leer su `label`. Llega canónico (`strip().lower()`, en `HeadPrediction.from_payload`) y **se respeta tal cual**: la `confidence` que viene con cada head es trazabilidad —se guarda y se loguea— pero nadie la consulta para decidir. Los dos lugares que leen heads son `resolve_entities` (al armar el `HeadContext`) y el nodo `data` (al armar `ResolvedEntities`); de ahí para abajo todos son strings.
- **Corregir** el head `req_form` — `coerce_req_form_from_period_and_frequency` (`rules/entity_rules.py`, regla **N14**). Si el período resuelto cubre varios sub-períodos, `point`/`specific_point` → `range` (conservando la confianza del modelo). Es la única regla que reescribe una predicción. Vive con las reglas porque opera sobre datos planos —un string y un dict—, no sobre un `HeadPrediction`.

El caso `specific` sin entidad normalizada que lo respalde NO se coerciona: lo maneja el nodo DATA con las instrucciones prevalidadas de `orchestrator/data/_instructions.py`.

> **Histórico.** Existió un gate de confianza (`INTENT_CONFIDENCE_THRESHOLD = 0.65`, env `PIBOT_INTENT_CONFIDENCE_THRESHOLD`) que degradaba a `"none"` los heads de contexto (activity/region/investment) por debajo del umbral. Se eliminó: era una regla escondida en la capa de tipos, y el label predicho ahora se respeta siempre.

```mermaid
sequenceDiagram
    participant CN as nodo classify
    participant API as intent-api (PREDICT_URL)
    participant NR as normalizer
    participant RU as rules/entity_rules
    participant RT as nodo router

    CN->>API: POST {"text": pregunta}
    API-->>CN: routing + interpretation (heads + NER)
    CN->>CN: 1. ClassificationResult (crudo)
    CN->>RU: 2. resolve_entities (ATÓMICO)
    RU->>NR: normalize_entities(raw)
    NR-->>RU: traducción (LOCAL: no se publica)
    RU->>RU: apply_entity_rules → defaults N1–N12 + period como rango ISO
    RU->>RU: coerce req_form (N14)
    RU-->>CN: solo el resultado FINAL → entities.normalized + predict_raw
    CN->>RT: ClassificationResult ya resuelto
    Note over RT: el router decide la rama con routing.scores<br/>(y lee entities.normalized["indicator"])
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

- escribe `intent = {macro_cls (derivado de τ_macro), intent_cls (tabla §3.1), context_cls='standalone', context_mode:=decision}` — mantiene el contrato que consume la memoria (el intent store fue eliminado, ver §4);
- fusiona en `entities[0]` la entidad del turno previo (`extract_latest_entity_from_history`: indicator, activity, seasonality, region, investment, price, frequency, period) **sin sobreescribir**, y encima aplica los **spans NER crudos** (`entities.raw`) del turno actual **con sobreescritura** — la pregunta vigente manda sobre lo heredado. Que `entities[0]` lleve spans crudos y no canónicos es **por contrato** con `session.py`/`suggestions.py`, que heredan entre turnos (`router.py:238-241`), no por falta de normalización: los valores canónicos ya existen en `series.entities.normalized` desde `classify`, y el propio router los lee para el override "primer dato" (`_canonical_indicator`, `router.py:207-219`);
- publica en el state: `route_decision`, `routing_reason`, `calendar_intent`, `fallback_case`, `router_scores` y el envelope `intent` (el nodo RAG lee `calendar_intent`; el nodo fallback lee `fallback_case`).

La arista condicional del grafo (`_route_from_router`, `agent_graph.py`) solo valida la decisión contra el conjunto `{data, rag, fallback, out_of_scope}`; cualquier valor desconocido cae a `fallback`.

---

## 4. Persistencia de intents — ELIMINADA

El antiguo `intent_store` (backends PG/Redis/memoria, tabla `intents`, envs `INTENT_TABLE`/`INTENT_TTL_*`) fue **eliminado**: tras el refactor del árbol de ruteo el nodo classify solo podía grabar `intent="unknown"` (el intent definitivo lo deriva el router aguas abajo) y su único lector — el backfill de indicador para sugerencias — buscaba una estructura (`jointbert.normalized`) que ya no se escribía. Las sugerencias de seguimiento del nodo memory ahora se generan solo desde las `entities` del state. Si la fase 2 de followup necesita historial de intents, se rediseñará grabando el intent resuelto por el router.

## Documentos relacionados

- [03 · Reglas de negocio](03-reglas-de-negocio.md) — las reglas CAT01–CAT18 que ajustan las entidades después de clasificar.
- [04 · Nodo DATA](04-nodo-data.md) — cómo se consumen `interpretation` y las entidades normalizadas.
- READMEs existentes: [`orchestrator/classifier/README.md`](../../orchestrator/classifier/README.md), [`docs/PLAN_CLASIFICADOR_Y_REGLAS.md`](../PLAN_CLASIFICADOR_Y_REGLAS.md) (plan de evolución clasificador↔reglas).
