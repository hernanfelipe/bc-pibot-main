# Reglas de negocio FUERA de `orchestrator/rules/`

> Inventario exhaustivo de las reglas de negocio del orchestrator que **no** viven en el
> paquete canónico [`orchestrator/rules/`](../orchestrator/rules/README.md), levantado sobre
> el working tree de la rama `smena/rules-merge-hfc` (2026-07-10). Complementa a
> [`BUSINESS_RULES_README.md`](./BUSINESS_RULES_README.md) y
> [`detallado/03-reglas-de-negocio.md`](./detallado/03-reglas-de-negocio.md), que documentan
> las reglas que SÍ están en `rules/` (Rule01–Rule18 + ruteo).
>
> **Qué cuenta como regla aquí**: regex sobre la pregunta del usuario, condicionales sobre
> variables del clasificador que cambian el comportamiento (overrides, defaults, floors),
> filtros de catálogo/data_store, selección de series BDE, e instrucciones que alteran la
> respuesta del chatbot (`orchestrator/data/response.py` y satélites).
>
> Cada regla indica: **Ubicación** (`archivo:línea`), **Trigger** (condición exacta),
> **Efecto** (qué cambia en la respuesta), **Variables** que lee/muta, **Overlap** con
> `rules/` y **Migración** recomendada.

---

## §0. Resumen ejecutivo

### 0.1 El flujo y dónde vive cada grupo de reglas

```
pregunta ─► classifier_agent (setfit 5 cabezas + NER)      [CLS-*  ~4 reglas]
             │
             ▼
           normalizer (entities_normalized)                 [N/V/P/T/RU-*  ~49 reglas]  ◄── mayor densidad pre-datos
             │
             ▼
           router árbol de decisión (scores)                [R-*  4 reglas]  ◄── NO usa rules/routing.py
             │
   ┌─────────┼──────────────┐
   ▼         ▼              ▼
 fallback   rag           data_node
 [F-* 5]   [RAG-* 5]        │ 1. apply_business_rules(ent)   ◄── ÚNICA delegación a rules/
 llm/       llm/            │ 2. _build_search_kwargs / filtros   [D-*  10 reglas]
 [LLM/SP]   [LLM-*]         │ 3. search_output_payloads (data_store)  [CDS-*  5 reglas]
                            ▼
                          response.py loop OpenAI            [RSP-*  8 reglas]
                            ├─ ~21 instrucciones dinámicas   [INS-*  ~30 reglas]  ◄── mayor densidad total
                            ├─ SYSTEM_PROMPT estático        [SP-*  ~18 bloques]
                            ├─ prefetch determinista         [PRE-*  7 reglas]
                            ├─ tools function-calling        [TL-*  8 reglas]
                            └─ export CSV + URL fuente       [EXP-* 8 / HLP-* ~10]
             │
             ▼
           memory (followups)                                [M-* 3 / SG-* 3]

 offline:  ingest_series (ETL BDE→data_store)                [ETL-* ~8]  +  bde_client [BDE-* 2]
 legacy:   _fetch.py, get_data_serie.py, catalog_lookup.py, utils/*_normalizer  [~30 reglas en código muerto/no-vivo]
```

**Total: ~185 reglas únicas fuera de `rules/`** (≈150 en el flujo vivo, ≈10 en ETL offline,
≈30 en código legacy/muerto). Para comparar: `rules/` contiene 16 reglas de datos + 3 de ruteo.

### 0.2 Estado de cada módulo (verificado por grep de importadores)

| Estado | Módulos | Implicancia |
|---|---|---|
| **Vivo** (request path) | `graph/nodes/*`, `normalizer/*`, `data/response.py`, `data/_instructions.py`, `data/_prefetch.py`, `data/_prompt.py`, `data/_tools.py`, `data/_export.py`, `data/_helpers.py`, `data/catalog_data_search.py` (único filtro de catálogo vivo, importado en `graph/nodes/data.py:23`), `utils/component_normalizer.py` (usado en `graph/nodes/data.py:172`), `classifier/classifier_agent.py`, `llm/llm_adapter.py`, `llm/system_prompt.py`, `graph/suggestions.py` | Sus reglas afectan cada respuesta |
| **Offline / ETL** | `catalog/ingest_series.py`, `api/bde_client.py` | Definen los números precalculados que el LLM lee del data_store |
| **Legacy / solo tests o tools** | `catalog/catalog_lookup.py` (solo `tests/test_series_search_hist_family.py`), `data/get_data_serie.py` (solo tools/tests), `catalog/catalog_search.py` y `catalog/catalog_data_search.py` (CLIs duplicados de la versión de `data/`), `utils/indicator_normalizer.py`, `utils/period_normalizer.py`, `utils/seasonality_normalizer.py`, `utils/followups.py` | No corren en producción; candidatos a eliminar o rescatar |
| **Muerto** (0 importadores) | `data/_fetch.py` | Contiene reglas valiosas que hoy NO se ejecutan (ver §8.1) |

### 0.3 Los 5 focos de duplicación entre capas (detalle en §9)

1. Defaults de indicador/frecuencia/estacionalidad aplicados **dos veces**: normalizer (pre) y `rules/` (post).
2. Política de alcance "solo PIB/IMACEC" codificada en **tres lugares**: `rules/routing.py` (Rule05), `graph/nodes/fallback.py` (blocklist regex) y `llm/system_prompt.py` (texto).
3. Floors históricos 1996/1960 en **cuatro lugares**: `rules/historical.py`, `data/response.py`, `data/_instructions.py` (textos), `data/_helpers.py` (años 2025/2015 de URL).
4. Detección "nominal / precios corrientes" repetida en 5 puntos (normalizer, Rule09, `_instructions` ×3, `_export`).
5. Detección "per cápita" repetida en 5 puntos (normalizer, `data.py` D4, `_instructions`, `_prefetch`, `_export`).

### 0.4 Convención de IDs y de "Migración"

IDs por archivo: `N`=normalizer, `V`=_vocab, `P`=_period, `T`=_text, `RU`=routing_utils,
`CLS`=classifier_agent, `R`=router, `D`=nodo data, `CDS`=catalog_data_search, `CMP`=component_normalizer,
`RSP`=response, `INS`=_instructions, `SP`=_prompt, `PRE`=_prefetch, `TL`=_tools, `EXP`=_export,
`HLP`=_helpers, `F`=fallback, `RAG`=rag, `M`=memory, `SG`=suggestions, `LLM`=llm_adapter,
`SPT`=system_prompt (llm), `ETL`=ingest_series, `BDE`=bde_client, `LGC`=legacy.

Valores de **Migración**:
- **→ pipeline**: mover a `_RULES_PIPELINE` (muta `ResolvedEntities` antes de la búsqueda; no depende de `observations`).
- **→ response-rules**: mover a una **nueva fase de reglas post-búsqueda** (requieren `observations`/data_store; no caben en el pipeline actual). Propuesta: módulos `rules/response_*.py` con trazabilidad `_trace` CATxx.
- **→ consolidar**: duplica una Rule existente u otra capa; elegir fuente única.
- **mantener**: infraestructura/formato; documentar pero no mover.
- **eliminar/rescatar**: código legacy/muerto; decidir si se rescata la regla antes de borrar.

---

## §1. Normalización (mutación de entidades ANTES del router y de rules/)

El normalizador corre dentro del clasificador (vía `classifier_agent`) y **muta las mismas
variables que después tocan las Rule01–18**: indicator, frequency, seasonality, price,
activity, region, investment, period, req_form. Es, en la práctica, un segundo sistema de
reglas paralelo a `rules/`.

### 1.1 `orchestrator/normalizer/normalizer.py` — 16 reglas

| ID | Regla | Ubicación | Trigger | Efecto |
|---|---|---|---|---|
| N1 | Inferencia de indicador | `normalizer.py:284-303` | indicador genérico o ausente; regex `\bimacec\b` / `\bpib\b` / "producto interno bruto"; fuzzy vocab | `indicator` = imacec/pib; fallback por frecuencia `{"m":imacec,"q":pib,"a":pib}` (default imacec) |
| N2 | Seasonality desde calc_mode | `normalizer.py:306-319` | sin match fuzzy sa/nsa | `seasonality = "sa" if calc_mode=="prev_period" else "nsa"` |
| N3 | "no minero" no existe en PIB-contribución | `normalizer.py:342-345` | `indicator=="pib"` ∧ `calc_mode=="contribution"` ∧ token `no` ∧ regex `\bminer(?:o\|a\|ia)\b` | descarta la actividad (`None`) → abre el desglose completo |
| N4 | Vocabulario de actividad por contexto | `normalizer.py:132-140` | indicador + contexto regional | elige `ACTIVITY_TERMS_PIB_REGIONAL` / `ACTIVITY_TERMS_PIB` / `ACTIVITY_TERMS_IMACEC` |
| N5 | Per cápita → indicador propio | `normalizer.py:143-171,457-459,653-669` | señal en `PER_CAPITA_TERMS` sobre activity/indicator crudos | `indicator="pib_per_capita"`, `activity="per_capita"`, y si no hay frecuencia explícita → `frequency=["a"]` |
| N6 | Price nominal desde texto | `normalizer.py:425-435` | `price is None` ∧ blob matchea `\bnominal(?:es\|mente)?\b\|\bprecios?\s+corrientes?\b` | `price="co"` |
| N7 | Región/inversión sin indicador → PIB | `normalizer.py:438-440` | sin `indicator_raw` ∧ (región o inversión presentes) | `indicator="pib"`; si sin frecuencia → `"q"` |
| N8 | PIB regional fuerza `nsa` | `normalizer.py:174-182,444-445,636-639` | `indicator=="pib"` ∧ (región o label regional specific/general) | `seasonality="nsa"` |
| N9 | Cascada indicador+frecuencia | `normalizer.py:569-631` | combinaciones de indicador genérico, freq inferida del período, actividades all_imacec/all_pib, región/inversión | fija pares (pib,q), (pib,a), (imacec,m) según la cascada |
| N10 | Skip de inferencia de freq (IMACEC range) | `normalizer.py:600-606` | `req=="range"` ∧ imacec explícito | NO infiere frecuencia desde el período |
| N11 | Ahorro externo → indicador propio | `normalizer.py:682-686` | `"ahorro_externo" in investment` | `indicator="ahorro_externo_pib"` (si co-menciona PIB) o `"ahorro_externo"` |
| N12 | Ajuste final de frecuencia | `normalizer.py:688-698` | imacec sin freq explícita → `["m"]`; PIB + año puntual sin freq explícita → `["a"]` | frecuencia final |
| N13 | Degradación specific→none | `normalizer.py:246-277` | cls `specific` pero entidad normalizada vacía | `activity_cls/region_cls/investment_cls = "none"` → cambia `has_*` del filtro de catálogo |
| N14 | point→range por amplitud | `normalizer.py:717-750` | `req_form ∈ {point,specific_point}` y el período cruza >1 unidad para la frecuencia | `req_form="range"` |
| N15 | División de conjunciones "X y Y" | `normalizer.py:193-218` | split por `\s+y\s+` salvo que la frase completa matchee ≥0.9 | activity/region/investment multivalor |
| N16 | Umbral de confianza → none | `normalizer.py:229-243` | `key ∈ LOW_CONFIDENCE_NONE_KEYS` ∧ `confidence < 0.65` | label → `"none"` |

- **Variables**: todas las entidades normalizadas que luego consumen `rules/` y el nodo data.
- **Overlap fuerte**: N2↔Rule02 (`prev_period→sa`), N9/N12↔Rule03 (IMACEC mensual) y Rule04/16
  (PIB q/a), N6↔Rule09 (price co), N5/N11 no tienen Rule equivalente (solo el override D4/D5 del nodo data).
- **Migración**: N3 → **→ consolidar** con Rule01/Rule07 (contribution); N5, N7, N11 →
  **→ pipeline** (son reglas de negocio puras sobre entidades; hoy invisibles para la traza
  `applied_rules`); N2, N9, N12 → **→ consolidar** con Rule02/03/04/16 (decidir capa dueña:
  o el normalizer solo normaliza sinónimos y `rules/` decide defaults, o viceversa);
  N13, N14, N16 → **mantener** (coerciones de calidad del clasificador, pre-entidades);
  N1, N4, N10, N15 → **mantener** (normalización propiamente tal).

### 1.2 `orchestrator/normalizer/_vocab.py` — 15 bloques de vocabulario (sinónimo → canónico)

Fuente única de verdad viva de los mapeos: `INDICATOR_TERMS` (L17-20), `SEASONALITY_TERMS`
(L24-44, ~31 sinónimos sa/nsa; nota: "estacional" → `nsa`), `FREQUENCY_TERMS` (L48-59),
`PER_CAPITA_TERMS` (L67-70), `ACTIVITY_TERMS_IMACEC` (L74-87, incluye negativo `no_mineria`),
`ACTIVITY_TERMS_PIB` (L89-182, ~26 claves con sub-actividades de industria), 
`ACTIVITY_TERMS_PIB_REGIONAL` (L185-195), `REGION_TERMS` (L199-300, 16 regiones con romanos/
ordinales/alias; "santiago"→metropolitana; alias de antártica→magallanes), `PRICE_TERMS`
(L304-322: enc/co), `INVESTMENT_TERMS` (L326-362, incluye typo "cosnumo", ahorro_externo/interno),
`PERIOD_LATEST_TERMS`+`PERIOD_LATEST_REGEX` (L366-393), `PERIOD_PREVIOUS_REGEX` (L395-404),
mapas temporales (L408-434: `DECADE_WORDS` sesenta→1960, `ROMAN_QUARTERS`, etc.),
`GENERIC_INDICATOR_TERMS` (L438-444: "economia", "banco central"… fuerzan inferencia),
`REFERENCE_TIMEZONE = America/Santiago` (L448).

- **Efecto**: cada entrada decide a qué serie/cuadro se llega. P. ej. que "estacional" mapee a
  `nsa` o que "santiago" mapee a `metropolitana` cambia la serie respondida.
- **Overlap**: `utils/component_normalizer.py` (§3.3) duplica parcialmente `ACTIVITY_TERMS_IMACEC`.
- **Migración**: **mantener** en el normalizer (es la capa de vocabulario), pero es LA fuente
  que `rules/` debería referenciar en lugar de duplicar keywords en sus regex.

### 1.3 `orchestrator/normalizer/_period.py` — 10 reglas de parsing de períodos

| ID | Regla | Ubicación | Efecto |
|---|---|---|---|
| P1 | Now en `America/Santiago` | `_period.py:46-53` | ancla temporal de todas las referencias relativas |
| P2 | Período futuro sin año → año anterior | `_period.py:295-297,341-342,685-686` | "IMACEC de noviembre" preguntado en julio → noviembre del año pasado |
| P3 | Detección latest/previous/current | `_period.py:135-155` | regex `\beste\b\|\bactual\b\|\ben\s+curso\b` + vocab latest/previous |
| P4 | "hace N meses/trimestres/años" | `_period.py:418-437` | shift relativo |
| P5 | Offsets de años ("último(s) N años", "antepasado", "par de años") | `_period.py:440-492` | rango relativo de años |
| P6 | Décadas ("los 90s", "los sesenta") | `_period.py:372-401` | 2 dígitos ≥30→1900s, <30→2000s; `DECADE_WORDS` |
| P7 | Granularidad en texto | `_period.py:555-582` | mes gana sobre "año" ("mayo del año pasado"→mensual) |
| P8 | Frecuencia inferida desde el período | `_period.py:625-661` | cascada current→relative→shift→quarter/month/decade/year-only |
| P9 | Resolución principal del período | `_period.py:703-891` | rangos abiertos "desde X en adelante"→hoy; "este trimestre/año"→período actual; year-only→rango de año completo; anchors prev_* para latest |
| P10 | `is_year_only_ref` | `_period.py:406-413` | año sin mes/trimestre explícito (alimenta N12) |

- **Migración**: **mantener** (parsing temporal), pero P2 y P9 son decisiones de negocio
  (no gramática) que conviene documentar junto a Rule13/histórico.

### 1.4 `orchestrator/normalizer/_text.py` — 3 reglas

- **T1** `normalize_text` (`_text.py:26-33`): minúsculas + sin tildes (ñ→n).
- **T2** `best_vocab_key` con preferencia de negativos (`_text.py:63-103`): si el input contiene
  token `no`, evalúa PRIMERO sinónimos negativos ("no minero"→`no_mineria`) con umbral propio.
  **Efecto**: evita el falso positivo mineria en "IMACEC no minero".
- **T3** `is_generic_indicator` (`_text.py:108-122`): fuzzy contra imacec/pib con umbral 0.72;
  todo lo demás es "genérico" y fuerza la inferencia N1/N9.
- **Migración**: **mantener**.

### 1.5 `orchestrator/normalizer/routing_utils.py` — 5 reglas

- **RU1** `INTENT_CONFIDENCE_THRESHOLD = 0.65` (`routing_utils.py:7`, env `PIBOT_INTENT_CONFIDENCE_THRESHOLD`) — consumido por N16 y por D1 (nodo data).
- **RU2** `LOW_CONFIDENCE_NONE_KEYS = {activity, region, investment}` (`routing_utils.py:8`).
- **RU3** `normalize_intent_label`: `"methodology"→"method"` (`routing_utils.py:38-42`).
- **RU4** Semántica de vacío: `"none"/"null"` y colecciones vacías cuentan como vacío (`routing_utils.py:21-35`).
- **RU5** `has_explicit_indicator` (`routing_utils.py:66-80`): busca indicador en entities/normalized/`slot_tags` con `b-indicator`.
- **Migración**: **mantener** (RU1/RU2 son el "gate de calidad" del clasificador; documentar el umbral).

### 1.6 `orchestrator/classifier/classifier_agent.py` — 4 reglas

- **CLS1** `ROUTER_HEADS` = {macro, scope, data, metodologia, calendario} (vive en `classifier/models.py`, junto a `RoutingSignals`; `_classify_via_predict_api` en `classifier_agent.py` construye directo una `BinaryHeadPrediction` por cada nombre fijo, sin función intermedia ni iterar el dict).
- **CLS2** `BinaryHeadPrediction.from_payload` (`classifier/models.py`, absorbió `_coerce_router_score`): `p_true` = `confidence` si `label==1`, si no `1-confidence` (P(clase 1)); conserva `label`/`confidence` como procedencia. **Crítica**: usar `confidence` crudo rompería el gate de scope del router.
- **CLS3** El clasificador ya NO invoca al normalizer: `coerce_req_form_from_period_and_frequency` (N14) corre en el nodo data dentro de `normalize_classification`. `coerce_specific_class_labels` (N13) no se invoca (su resultado se descartaba); el caso `specific` con entidad vacía lo cubren las instrucciones prevalidadas del nodo data (`data/_instructions.py`).
- **CLS4** `PREDICT_TIMEOUT_SECONDS=10` (`classifier_agent.py:31`).
- **Nota**: el antiguo `intent_store.py` (e `intent_memory.py`) fue ELIMINADO — solo era almacenamiento, nunca contuvo reglas de herencia de entidades (la herencia real está en el router, §2 R3).
- **Migración**: **mantener** (contrato con el servicio setfit).

---

## §2. Ruteo — árbol de decisión (`graph/nodes/router.py`)

**Hallazgo clave**: el router **no llama a `rules/routing.py`**. El árbol sobre los scores del
setfit reemplazó funcionalmente a Rule05 (fuera de alcance), Rule06 (calendario) y RuleGreeting,
pero vive inline en el nodo. `rules/routing.py` quedó como código consumido solo por
`graph/nodes/ingest.py` legacy/aliases y tests.

| ID | Regla | Ubicación | Trigger | Efecto |
|---|---|---|---|---|
| R1 | Árbol de decisión sobre scores | `router.py:103-168` (umbrales L53-55, env L78-90) | `TAU_MACRO=0.5`, `TAU_SCOPE=0.7`, `TAU_TYPE=0.5` (env `ROUTER_TAU_MACRO/SCOPE/TYPE`). Jerarquía: scores ausentes→fallback/ambiguous; `macro<0.5`→fallback/chitchat; `scope<0.7`→out_of_scope/econ_out_of_scope; mejor cabeza tipo ≥0.5 entre (calendario, data, metodologia) con desempate por orden de especificidad; ninguna ≥0.5→fallback/ambiguous; mapeo calendario→rag(+calendar_intent), metodologia→rag, data→data | decide `route_decision`, `calendar_intent`, `intent_label`, `fallback_case` — es decir, TODO el ruteo del grafo |
| R2 | Override earliest rag→data | `router.py:231-248` | `decision=="rag"` ∧ `req_form_label=="earliest"` ∧ `first_indicator ∈ {pib, imacec}` (declarativo, sin regex) | re-enruta a data con `intent_label="value"`, `calendar_intent=False` (la consulta "primer dato del PIB" iba a metodología) |
| R3 | Herencia de entidades entre turnos | `router.py:250-280` + `session.py:95-106` + `state.py:185-198` | hay entidad en el historial del checkpoint (profundidad máx 5) | backfill SIN overwrite de indicator/activity/seasonality/region/investment/price/frequency/period; luego el NER del turno actual PISA indicator/activity/seasonality/region/period/frequency. **`investment` y `price` se heredan pero NO los pisa el turno actual.** `indicator` se espeja en `indicador` |
| R4 | `context_cls="standalone"` forzado | `router.py:283-308` (L291-292) | siempre | deshabilita el modo followup (fase 2 pospuesta); `macro_cls = 1 if score>=τ else 0` |

- **Variables**: route_decision, intent_label, calendar_intent, fallback_case, entities.
- **Overlap**: R1 reemplaza Rule05/Rule06/RuleGreeting (que siguen existiendo en `rules/routing.py`
  sin ser llamadas por el router). La blocklist textual de Rule05 reaparece en `fallback.py` (§6.1 F2).
- **Migración**: R1 → **→ consolidar**: mover `resolve_tree_route` + umbrales a
  `rules/routing.py` (nueva RuleTree) y retirar (o marcar legacy) los predicados regex de
  Rule05/06/Greeting, para que el ruteo vuelva a tener una sola casa. R2 → **→ pipeline**
  o RuleTree (es una regla de negocio declarativa). R3/R4 → **mantener** en el grafo
  (mecánica de estado), pero documentar el contrato de herencia (los campos que pisa el turno).

Reglas menores asociadas al grafo: `agent_graph.py:95-99` — `route_decision` desconocida →
`fallback` (default seguro) y convergencia `out_of_scope`→nodo fallback (**mantener**);
`session.py:15-78` — whitelist de claves persistidas en el checkpoint (**mantener**);
`classify.py:44-50` — score default 1.0 al registrar intent-event (**mantener**).

---

## §3. Nodo DATA — filtrado de catálogo y selección de series

El nodo (`graph/nodes/data.py`) es el único que delega a `rules/` (`apply_business_rules(ent)`,
L366), pero antes y después aplica **10 reglas propias** que alteran qué cuadro y qué series
se responden.

### 3.1 `orchestrator/graph/nodes/data.py` — 10 reglas

| ID | Regla | Ubicación | Trigger | Efecto |
|---|---|---|---|---|
| D1 | Umbral de confianza → "none" | `data.py:68-83` (aplicado L92-96) | cabeza con `confidence < 0.65` (RU1), solo para activity/region/investment (`apply_threshold=True`); calc_mode y req_form quedan exentos | la label pasa a `"none"` → cambia `has_*` del filtro y por tanto el cuadro elegido |
| D2 | Fallback de actividad desde entidades crudas | `data.py:158-177` | `activity_cls=="specific"` ∧ sin `activity_ent` normalizada | `activity_ent = normalize_component(raw)` (usa `utils/component_normalizer`, §3.3) |
| D3 | Mapeo cls → flags de catálogo | `data.py:209-236` | `activity_cls ∈ {general,specific}`→`has_activity=1`; `=="none"`→`0`; ídem region/investment | define el TIPO de cuadro (agregado vs desglose) |
| D4 | **Override per cápita** | `data.py:220-221` | `indicator_ent=="pib_per_capita"` | fuerza `has_activity=0` aunque el clasificador haya marcado specific — los cuadros per cápita no se desglosan por actividad; sin esto no matchea el cuadro regional per cápita |
| D5 | **Override ahorro externo** | `data.py:247-249` | `indicator_ent ∈ {ahorro_externo, ahorro_externo_pib}` | fuerza `has_investment=0` y elimina `price` de los kwargs (la serie solo existe a corrientes; Rule09 pone `enc` por defecto y dejaría la búsqueda sin match — interacción explícita con Rule09) |
| D6 | Propagación entidad→kwargs de búsqueda | `data.py:188-254` | presencia de cada entidad | qué campos filtran el data_store: indicator, calc_mode, seasonality, frequency, price (fijado por Rule09), region, hist (fijado por Rule13) |
| D7 | Filtro fuerte por región | `data.py:277-290` | `region_ent` presente y el payload agrupa series multi-región (`classification_series.region`) | reduce `observations["series"]` a la región pedida (target_series/URL correctos) |
| D8 | Filtro por price/seasonality/calc_mode | `data.py:292-347` | constraints presentes. **Regla estricta**: si se pidió seasonality y la serie NO la declara (`None`) → se descarta (L313-315). Si el filtro deja 0 → se ignora (fail-open) | el LLM no puede elegir la variante equivocada (enc vs co, sa vs nsa) |
| D9 | Primer match / primera serie | `data.py:396-397,431-432` | `matches` no vacío | `observations = matches[0]`; `target_id = series[0].series_id` (no hay scoring: el orden del data_store decide) |
| D10 | parsed_point/parsed_range según req_form | `data.py:427-428,442-443` | `req_form!="range"` → point = último período | qué punto/rango temporal reporta el contrato de salida |

- **Overlap**: D4/D5 son "parches de compatibilidad" entre el clasificador y el catálogo, análogos
  en espíritu a Rule01/Rule07 pero operando sobre los kwargs de búsqueda, no sobre `ResolvedEntities`.
  D1 duplica N16 (mismo umbral, distinta capa).
- **Migración**: D4, D5 → **→ pipeline** (son mutaciones de negocio puras: pueden expresarse como
  reglas que fijan `has_activity`/`has_investment`/price en `ResolvedEntities`, con `_trace`; riesgo
  bajo, cubierto por `tests/test_per_capita_regional_routing.py` y `tests/test_ahorro_externo_routing.py`).
  D2 → **→ consolidar** con el normalizer (la actividad debería llegar ya normalizada). D8 (la
  sub-regla de seasonality estricta) → **→ response-rules** o documentar en `rules/seasonality`.
  D1, D3, D6, D7, D9, D10 → **mantener** (mecánica de búsqueda), documentadas aquí.

### 3.2 `orchestrator/data/catalog_data_search.py` — 5 reglas (filtro vivo del data_store)

- **CDS1** `region` implica `has_region=1` (`catalog_data_search.py:49-50`).
- **CDS2** Normalización de frecuencia `Q→T` (`catalog_data_search.py:19-26`).
- **CDS3** `hist` ausente en el payload cuenta como `hist=0` al filtrar (`catalog_data_search.py:79-81`) — así los cuadros no-históricos matchean `hist=0` sin declararlo.
- **CDS4** `region` puede vivir en `classification` (cuadro mono-región) o en `classification_series` por serie (multi-región) (`catalog_data_search.py:93-104`).
- **CDS5** Match por contención si el payload declara lista, igualdad si escalar (`catalog_data_search.py:29-37`).
- **Overlap**: CDS3 complementa Rule13 (que fija `ent.hist`); existe copia CLI duplicada en `catalog/catalog_data_search.py`.
- **Migración**: **mantener** (motor de búsqueda declarativo) + **eliminar** el duplicado de `catalog/`.

### 3.3 `orchestrator/utils/component_normalizer.py` — 2 reglas (vivo vía D2)

- **CMP1** `component_patterns` (`component_normalizer.py:24-110`): dict regex sinónimo→canónico
  de componentes ("no minero" ANTES que "minero" para evitar falso positivo; "produccion de bienes"
  incluye "pib bienes"; "industria" incluye "manufacturera"; "servicios" incluye "sector terciario";
  `^imacec$|^total$|^general$`→"imacec"; etc., con typos).
- **CMP2** Fuzzy `SequenceMatcher` umbral 0.7 si no hay match regex (`component_normalizer.py:112-166`).
- **Overlap**: duplica parcialmente `ACTIVITY_TERMS_IMACEC` de `_vocab.py` (V5).
- **Migración**: **→ consolidar** con `_vocab.py`/`best_vocab_key` (una sola fuente de sinónimos
  de actividad); D2 pasaría a usar el normalizer.

---

## §4. Nodo DATA — generación de respuesta (`data/response.py` y satélites)

Es el mayor concentrador de reglas del sistema: el loop de function-calling OpenAI inyecta
hasta **21 instrucciones dinámicas** (mensajes system condicionales) más un SYSTEM_PROMPT
estático con ~18 bloques de reglas. Todas cambian directamente la redacción, métrica, período
y prohibiciones de la respuesta.

### 4.1 `orchestrator/data/response.py` — 8 reglas de orquestación

| ID | Regla | Ubicación | Trigger | Efecto |
|---|---|---|---|---|
| RSP1 | Orden determinista de inyección | `response.py:355-506` | siempre | el orden de los ~21 system messages define precedencia efectiva entre reglas (lo que se inyecta después "gana" en la práctica) |
| RSP2 | `effective_calc_mode="share"` | `response.py:374-376` | `_is_participation_level_query` (cuadro share sin verbo de variación) | la instrucción de métrica pasa a la rama share aunque el clasificador no haya dicho share |
| RSP3 | Supresión de métrica genérica | `response.py:369-385` | `_is_specific_contribution_query` o `date_direction=="earliest"` | NO se inyecta `_build_metric_priority_instruction` (su ejemplo de "período analizado" reciente competía con la regla earliest y causaba el bug IMACEC desest./PIB trimestral) |
| RSP4 | **`activity_unavailable_mode`** | `response.py:428-431,523-546` | activa alguna de las 2 instrucciones de "actividad no disponible" (INS8/INS9) | descarta cualquier prefetch y fuerza `tool_choice="none"` en TODAS las llamadas → el LLM no puede mezclar la negativa con cifras de otra serie |
| RSP5 | Prioridad de prefetch | `response.py:516-519` | ambos prefetch aplican | share gana sobre level |
| RSP6 | Selección del CSV de fallback | `response.py:635-684` | tipo de consulta | contribution→`_contribuciones.xlsx`; share/participación→`_participaciones.xlsx`; `price_ent=="co"`→`_nominales.xlsx`; si no: historial completo de la serie seleccionada → markers por serie → cuadro completo |
| RSP7 | Seasonality SA pre-1996 → mensaje especial | `response.py:264-285` (en `handle_no_series`) | `seasonality_ent=="sa"` ∧ `indicator ∈ {pib,imacec}` ∧ año extraído con regex `((?:19\|20)\d{2})` < **1996** (floor hardcodeado) | respuesta fija: "La serie **X desestacionalizada** solo está disponible desde 1996… la serie histórica (sin ajuste) está disponible **desde 1960**" + link Catálogo BDE |
| RSP8 | Config del modelo | `response.py:341-346` | env | `OPENAI_MODEL` (default gpt-4.1), `DATA_RESPONSE_TEMPERATURE` (default **0.0** — con temperatura >0 el modelo violaba reglas nivel vs yoy), `MAX_TOOL_LOOPS=16` |

- **Migración**: RSP2/RSP3/RSP4/RSP7 → **→ response-rules** (son reglas de negocio con trigger
  y efecto claros; RSP7 duplica el floor de Rule13). RSP1/RSP5/RSP6/RSP8 → **mantener** (mecánica
  del loop), documentadas aquí.

### 4.2 `orchestrator/data/_instructions.py` — predicados + 21 instrucciones dinámicas (~30 reglas)

#### Constantes y predicados (deciden qué instrucción se activa)

| ID | Elemento | Ubicación | Contenido/Trigger |
|---|---|---|---|
| INS-C1 | `_BDE_SERIES_BROWSER_URL` | `_instructions.py:56-58` | URL fija al cuadro IMACEC del explorador BDE, usada como "Catálogo BDE" en mensajes de no-disponibilidad |
| INS-C2 | `_PREFERRED_ACTIVITY_KEYWORDS` | `_instructions.py:82-89` | orden de prioridad al sugerir actividades: servicios* → industria → minería (del cobre) → comercio → construcción |
| INS-C3 | **`_VARIATION_REQUEST_RE`** | `_instructions.py:92-97` | `\bvariaci[oó]n\|crecimient\|cayo\|ca[ií]da\|aceleraci\|respecto\s+al\s+a[nñ]o\s+anterior\|en\s+el\s+margen\b\|\b(?:cuanto\|cu[aá]nto)\s+crec\|\b(?:cuanto\|cu[aá]nto)\s+(?:cay\|bajo\|subi)` — el "detector de variación" que bloquea todos los caminos de NIVEL |
| INS-C4 | `_humanize_activity_label` | `_instructions.py:120-156` | mapa hardcodeado actividad técnica→etiqueta natural ("admin publica"→"Administración pública", "cobre"→"Minería del cobre", "electricidad"→"Electricidad, gas y agua"…) |
| INS-P1 | `_is_specific_contribution_query` | `_instructions.py:302-319` | `calc_mode=="contribution"` ∧ (`activity_cls=="specific"` ∨ (texto contiene `contribuy` ∧ `imacec\|pib`)) |
| INS-P2 | `_is_participation_cuadro` | `_instructions.py:322-335` | `classification.calc_mode=="share"` ∨ cuadro_name contiene "porcentaje sobre el pib"/"participacion" |
| INS-P3 | `_is_participation_level_query` | `_instructions.py:338-346` | INS-P2 ∧ NO `_VARIATION_REQUEST_RE` |
| INS-P4 | **`_is_level_only_query`** | `_instructions.py:349-397` | jerarquía de 5 niveles: (1) `_VARIATION_REQUEST_RE`→False; (2) `intent_cls=="variation"` o `calc_mode ∈ {contribution,share,prev_period}`→False; (3) `price_ent=="co"` / per cápita / `\bnominal(?:es)?\b` / "precios corrientes"/"a cuanto asciende"→True; (4) `intent_cls=="value"` ∧ calc_mode neutro ∧ indicador≠imacec→True; (5) regex `\bnivel(?:es)?\s+de[l]?\s+(?!variaci\|crecimient\|ca[ií]da\|aceleraci\|alza\|subid\|bajad)\w+`→True |
| INS-P5 | `_question_has_explicit_period` | `_instructions.py:265-299` | años/trimestres/meses/semestres por regex + tokens relativos ("año pasado", "este trimestre"…) |
| INS-P6 | `_extract_requested_semester` | `_instructions.py:251-262` | regex `\b(primer\|1er\|1ro)\s+semestre(?:\s+de)?\s+((?:19\|20)\d{2})\b` (y 2do) |

#### Las 21 instrucciones (orden real de inyección en `response.py`)

| # | ID | Función | Ubicación | Trigger | Qué ordena al LLM (efecto en la respuesta) |
|---|---|---|---|---|---|
| 1 | INS1 | `_build_metric_priority_instruction` | `_instructions.py:479-619` | según `effective_calc_mode` (4 ramas) | **contribution**: apertura del agregado en % + ranking en `pp` con signo pegado (`+0,5pp`), orden por valor absoluto, grupos positivo/negativo, mínimo 5 actividades, flujo obligatorio list_series→rank_series, ~12 cláusulas de "RESPUESTA INVÁLIDA si…". **prev_period**: SOLO `pct`, prohibido yoy/nivel/frecuencia, máx 2 oraciones. **share**: `value` como participación en pp del PIB, prohibido % y "variación". **default**: SOLO `yoy_pct`, prohibidos niveles salvo pesos/dólares/per cápita/corrientes; "el valor/la cifra/cuánto fue" NO es nivel |
| 2 | INS2 | `_build_seasonality_strict_instruction` | `_instructions.py:622-646` | `seasonality` sa/nsa (entidades u observations) | sa→escribir "desestacionalizado" en la primera oración; nsa→prohibido mencionarlo |
| 3 | INS3 | `_build_incomplete_period_instruction` | `_instructions.py:649-711` | freq M/T; semestre (INS-P6) o año pedido incompleto vs `latest_available`; excepción si el token es sub-período puntual disponible (len>4, L684-696) | frase obligatoria "Los datos de X aún no han sido publicados en su totalidad… El último dato disponible corresponde a Y" + get_series_data de Y |
| 4 | INS4 | `_build_relative_period_fallback_instruction` | `_instructions.py:714-782` | NO latest; tokens "año pasado"/"este año"/"hace dos años"/"trimestre pasado"/"este trimestre"/"mes pasado"/"este mes"/regex `\b[uú]ltimo\s+(trimestre\|mes)\b`; período objetivo (aritmética con `date.today()`) > `latest_available` | fallback obligatorio "Los datos de [objetivo] aún no han sido publicados… último disponible [Y]" + cifra de Y con variación anual |
| 5 | INS5 | `_build_no_explicit_period_latest_instruction` | `_instructions.py:785-838` | NO earliest; NO contribution; sin período explícito (INS-P5); NO consulta de valor original (pesos/corrientes/nominal/per cápita/`price=="co"`) | usar `latest_available`; insertar literalmente "La serie se reporta con frecuencia [mensual/trimestral/anual]"; redacción yoy sin redundancia "interanual"; estructura 3 bloques |
| 6 | INS6 | `_build_prevalidated_missing_specific_activity_instruction` | `_instructions.py:841-904` | `activity_cls=="specific"` ∧ `activity_ent` vacía | respuesta literal de 2 párrafos: "Esta actividad no se encuentra disponible en la Base de datos estadísticos para el indicador X" + "Las actividades disponibles en este cuadro son: …" (lista de INS-C2); PROHIBIDO absoluto cualquier número/proxy. Activa RSP4 |
| 7 | INS7 | `_build_missing_activity_instruction` | `_instructions.py:907-991` | `activity_cls=="specific"`; actividad ∉ {imacec,pib}; NO existe entre las actividades del cuadro (match por token o `best_vocab_key(ACTIVITY_TERMS_PIB, threshold=0.6)`) | misma respuesta de no-disponibilidad con lista sugerida. Activa RSP4 |
| 8 | INS8 | `_build_contribution_activity_focus_instruction` | `_instructions.py:994-1050` | `calc_mode=="contribution"` ∧ texto contiene `actividad\|impuls\|aporte\|contribu` | desglose obligatorio por actividades ancladas al último M (IMACEC) o T (PIB); EXACTAMENTE `RULE_CONTRIBUTION_TOP_N` (env, default 3) por grupo; plantilla "[Actividad]: disminuyó/creció **X,X%** respecto al mismo período del año anterior"; prohibido "a la baja" y porcentajes con signo "-" |
| 9 | INS9 | `_build_contribution_ranking_polarity_instruction` | `_instructions.py:1053-1301` | contribution; (regional ∨ indicador pib/imacec); NO activity specific; texto contiene `actividad\|afect\|impuls\|aporte\|contribu` | **calcula el valor real del agregado** en el período (lee los records de observations) y construye una **APERTURA LITERAL OBLIGATORIA** con la polaridad correcta ("aumentó/disminuyó **X,X%**" o "0,0%"); detecta la polaridad de la PREGUNTA (tokens `aumento\|aument\|alza\|subi\|impuls` vs `dismin\|caida\|cayo\|baja\|retroces`) y si está cruzada exige oración de rebate ("Aunque la pregunta sugiere una caída, el PIB aumentó…"); regla de pureza de signo por grupo; orden dictado por el agregado; top-N por env; frases prohibidas ("resultado mixto", "no creció"…) |
| 10 | INS10 | `_build_economy_wording_instruction` | `_instructions.py:1304-1325` | texto contiene "econom" ∧ indicador pib/imacec | frase literal obligatoria en la introducción: "El último dato disponible para el crecimiento de la economía, medida por el PIB/IMACEC," |
| 11 | INS11 | `_build_special_query_mapping_instruction` | `_instructions.py:1337-1440` | acumula casos | **NIVEL** (regex `\bnivel(?:es)?\s+de[l]?…\|\ba\s+cu[aá]nto\s+asciend\|\bvalor\s+en\s+(pesos\|d[oó]lares)\b\|\bcifra\s+en\s+pesos\b`): reportar `value`+unidad, una sola cifra. **IMACEC+"ultimo trimestre"**: frecuencia T, una variación (no desglose mensual). **"demanda interna"**: serie demanda interna trimestral + variación anual. **"inversion"**: usar FBCF, no PIB total. **"pib per capita"**: `value` sin decimales, miles con "."  . **corrientes/nominal/`price=="co"`**: `value` en pesos sin rescalar. **contribution+specific**: respuesta directa de esa actividad, sin ranking |
| 12 | INS12 | `_build_specific_contribution_directness_instruction` | `_instructions.py:1443-1460` | texto contiene `contribuy` ∧ `imacec\|pib` | respuesta directa de ESA actividad en `pp` con signo (`**-0,7 pp**`); prohibido ranking y conversión a "%" |
| 13 | INS13 | `_build_value_no_rescale_instruction` | `_instructions.py:1463-1493` | tokens pesos/corrientes/nominal/per cápita/"a cuanto asciende" ∨ `price=="co"` ∨ per cápita por entidades | prohibido multiplicar/dividir/convertir escala; ejemplo hardcodeado "57246,76 → 57.247, nunca 57.247.000" |
| 14 | INS14 | `_build_original_series_force_instruction` | `_instructions.py:1496-1559` | per cápita ∨ corrientes/nominal ∨ nivel (mismo regex de INS11) | "REGLA DE MAXIMA PRIORIDAD — SERIE ORIGINAL OBLIGATORIA": cifra principal SIEMPRE desde `value`; respuesta con yoy/pct es inválida y debe rehacerse |
| 15 | INS15 | `_build_recommendation_length_instruction` | `_instructions.py:1328-1334` | **siempre** (`response.py:475`) | bloque final de recomendación: una sola oración, mínimo 16 palabras, sin opiniones/proyecciones |
| 16 | INS16 | `_build_annual_pib_completeness_instruction` | `_instructions.py:1562-1626` | `indicator=="pib"` con año pedido; compara con `latest_available` A/T (regex `(\d{4})-Q([1-4])`) | año futuro→"Aún no se han publicado datos del PIB [año]"; año en curso con <4 trimestres→"NO está completo. Solo se dispone de N/4 trimestres"; solo yoy_pct, sin niveles |
| 17 | INS17 | `_build_historical_pib_yoy_instruction` | `_instructions.py:1629-1683` | PIB anual ∧ (hist=1 ∨ `historical_floor_instruction` ∨ range con regex `\b(desde\|en\s+adelante\|hist[oó]ric\|evoluci[oó]n)\b` ∨ ≥2 años con span ≥2) | reportar yoy_pct año por año; rango >~10 años → promedio/máx/mín; PROHIBIDO "no dispongo de los valores"; aclarar cobertura real si la serie parte después (PIB desde 1960) |
| 18 | INS18 | `_build_historical_imacec_instruction` | `_instructions.py:1686-1737` | IMACEC mensual ∧ range ∧ (mismo regex histórico ∨ ≥2 años span ≥2) | resumen (no mes a mes): párrafo de cobertura "**la serie empalmada del IMACEC parte en enero de 1996**" (floor hardcodeado en el texto) + extremos yoy; PROHIBIDO "n.d." |
| 19 | INS19 | `hist_floor` (viene de upstream) | `response.py:495-497` | `entities_ctx.historical_floor_instruction` presente (lo fija Rule13) | inyecta el texto del piso histórico generado por `rules/historical.py` |
| 20 | INS20 | `_build_earliest_data_instruction` | `_instructions.py:1740-1853` | `date_direction=="earliest"` | "REGLA DE DATO MÁS ANTIGUO — PRIORIDAD MÁXIMA": ancla al primer registro por frecuencia (`first_available` de observations o computado); dos variantes: cuadro prev_period→primera variación `pct`; resto→2 párrafos (value del primer período + primera variación interanual con first_yoy_period/first_yoy_pct); ANULA todas las reglas de "último período"; prohibidas frases "no tiene base de comparación" |
| 21 | INS21 | `_build_region_alias_note_instruction` | `_instructions.py:1856-1869` | `region_alias_note=="antartica_standalone"` (lo fija Rule12) | aclaración obligatoria al inicio: "'La Antártica Chilena' no existe como región independiente… es parte de la Región XII: Magallanes" + datos de Magallanes |

- **Variables leídas**: prácticamente todas las de `ResolvedEntities` (vía `entities_ctx`) +
  `observations` (latest_available, first_available, series, cuadro_name, classification).
- **Overlap**: INS19↔Rule13 e INS21↔Rule12 son la "segunda mitad" de reglas que ya viven en
  `rules/` (la Rule detecta y marca; la instrucción ejecuta el efecto en la respuesta).
  INS16 duplica la validación anual muerta de `_fetch.py` (§8.1). INS-P4/INS11/INS13/INS14
  comparten el mismo cluster de triggers nominal/per cápita/nivel con N6, Rule09, EXP6.
- **Migración**: TODO el archivo → **→ response-rules**: es la familia natural
  `rules/response_metric.py`, `rules/response_activity.py`, `rules/response_historical.py`,
  `rules/response_contribution.py`… **Dependencia dura**: reciben `observations` (post-búsqueda),
  por lo que requieren un segundo pipeline (`apply_response_rules(ent, observations) -> [instrucciones]`)
  con orden explícito y `_trace`. Riesgo: el ORDEN de inyección (RSP1) es contrato de facto — migrar
  preservando el orden y cubrir con los tests existentes (`tests/test_earliest_*`, `test_nivel_*`, etc.).

### 4.3 `orchestrator/data/_prompt.py` — SYSTEM_PROMPT estático (~18 bloques)

`SYSTEM_PROMPT` (`_prompt.py:27-434`) e interpolación de fechas (`_build_initial_messages`,
`_prompt.py:441-471`: today/this_year/last_year/two_years_ago/current_quarter/prev_quarter/prev_month).

| ID | Bloque (líneas aprox.) | Regla |
|---|---|---|
| SP1 | L30-35 | referencias relativas ("año pasado", "este trimestre"…) YA vienen interpoladas; el LLM no debe calcularlas |
| SP2 | L37-42 | nunca inventar cifras; get_metadata no tiene valores |
| SP3 | L61-86 | flujo: list_series antes de get_series_data; NO inventar series_id ni cambiar sufijos .M/.T/.A; año completo→period_start/end; rangos plurianuales→frecuencia anual; verificación previa a redactar |
| SP4 | L97-112 | los % ya vienen formateados como string, nunca ×100; SIEMPRE redondear a 1 decimal |
| SP5 | L114-133 | unidades por nombre de cuadro: "encadenados"=volumen real ref. 2018; sin "encadenados"=nominal; "promedio 2018=100"=índice; **IMACEC es índice: no reportar su nivel salvo pedido explícito** |
| SP6 | L136-143 | sinonimia FBCF=inversión; no confundir con "Formación Bruta de Capital" |
| SP7 | L144-163 | mapeo keyword→métrica: "cuánto creció/variación/el valor/la cifra/cuánto fue"→yoy_pct; "en el margen/respecto al período anterior"→pct; "aceleró"→acceleration_pct; "cuál creció más"→rank_series; "máximo/mínimo/mejor/peor"→get_extrema |
| SP8 | L165-175 | formatos de período por frecuencia; sin fecha → `latest_available`, nunca un período arbitrario |
| SP9 | L177-195 | plantilla obligatoria de 2 frases para datos no publicados |
| SP10 | L197-214 | desambiguación: general→serie total; actividad inexistente→decirlo sin sustituir; para dato anual la referencia es PIB (no IMACEC); metodológicas→definición breve + web BCCh |
| SP11 | L216-233 | estructura del payload: primera serie=agregado; componentes no suman (encadenamiento); flags has_* |
| SP12 | L235-241 | estacionalidad: nsa→no mencionar; sa→mencionar SIEMPRE (refuerza INS2) |
| SP13 | L243-252 | valores nulos: primeros k registros sin yoy (k=12/4/1); series anuales pct≈yoy_pct |
| SP14 | L254-287 | "regla cardinal": toda respuesta con ≥1 cifra de tools; nunca preguntar "¿quieres que consulte?"; jerarquía: "REGLA DE MÁXIMA PRIORIDAD"/"CASO" ganan sobre el default yoy |
| SP15 | L289-411 | estilo: formato numérico español; negrita en variaciones; negativas sin verbo negativo + signo; contribuciones en pp; **estructura obligatoria INTRODUCCIÓN/DATOS/RECOMENDACIÓN**; rankings con positivos/negativos separados; sin opiniones/causas; sin nombres técnicos de campos |
| SP16 | L413-424 | REGLA ESTRICTA DE PIB ANUAL: dato anual válido solo con 4/4 trimestres (versión estática de INS16) |
| SP17 | L432-433 | no escribir línea de fuente (la agrega el sistema, EXP8) |
| SP18 | L441-471 | interpolación de fechas de referencia (base de SP1 e INS4) |

- **Migración**: **mantener** como prompt, pero es la "constitución" que las response-rules
  deben referenciar; al migrar INS-* conviene extraer a un solo lugar las constantes compartidas
  (jerarquía de precedencia SP14, estructura 3 bloques SP15).

### 4.4 `orchestrator/data/_prefetch.py` — prefetch determinista (7 reglas)

| ID | Regla | Ubicación | Trigger | Efecto |
|---|---|---|---|---|
| PRE1 | `_unit_from_cuadro_name` | `_prefetch.py:53-68` | substring del nombre del cuadro | unidad reportada: "miles de millones de pesos (encadenados)", "millones de dólares", "% del PIB"… |
| PRE2 | `_pick_level_target_series` | `_prefetch.py:75-234` | consulta de NIVEL | selección de serie en 7 capas: (1) per cápita→short_title "per capita"; (2) `hogares/ipsfl` + `consumo` (incl. typo "cosnumo")→"consumo de hogares"; (3) match por todos los tokens del short_title; (4) `_GENERIC_INVESTMENT_OVERRIDES` (L158-169): "consumo"→"consumo total" (excluye hogares/gobierno), "inversion"→"formacion bruta de capital fijo" (excluye variación/existencias); (5) match `classification.investment`; (6) totales: `exportac`→"exportaciones de bienes y servicios", `importac`→"importaciones…"; (7) PIB total por short_title; (8) única serie con has_activity==0 → esa (cuadros regionales) |
| PRE3 | `_precompute_level_answer` | `_prefetch.py:241-384` | nivel + serie + período resolubles | redacta determinísticamente la oración del nivel (formato español, verbos alcanzó/alcanzaron, manejo per cápita/corrientes, sugerencia de desglose para export/import) |
| PRE4 | `_build_level_prefetch_messages` | `_prefetch.py:391-549` | NO earliest; `_is_level_only_query`; NO rango histórico; NO cuadro share | inyecta par sintético assistant(tool_call)+tool(result) con el record objetivo, **eliminando los campos de variación** (`pct, yoy_pct, delta_abs, yoy_delta_abs, acceleration_*`) y fuerza `tool_choice="none"` → el LLM SOLO puede redactar el nivel; `prefer_latest` si regex `\bultim[oa]s?\b` |
| PRE5 | `_SHARE_COMPONENT_MAPPINGS` | `_prefetch.py:558-594` | — | tabla hardcodeada (q_tokens, investment, activity, substring de short_title): consumo de hogares, fbcf/inversión, exportaciones, importaciones, minería/cobre, industria, demanda interna, bienes durables/no durables, agropecuario… |
| PRE6 | `_pick_share_target_series` | `_prefetch.py:601-631` | cuadro share | primera coincidencia de PRE5 gana |
| PRE7 | `_build_share_prefetch_messages` | `_prefetch.py:638-785` | NO `_VARIATION_REQUEST_RE`; cuadro share; componente seleccionable | prefetch sintético que inyecta SOLO `value` (participación en pp del PIB) con `metric_description` fijo |

- **Overlap**: PRE2/PRE5 son el equivalente "de series" del mapeo de vocabulario V10
  (INVESTMENT_TERMS); PRE4/PRE7 materializan INS-P4/INS-P3.
- **Migración**: PRE2 capas 4/6/7 y PRE5 → **→ response-rules** (mapeos componente→serie:
  son reglas de negocio puras, hoy invisibles y sin traza); el mecanismo de mensajes sintéticos →
  **mantener** (infraestructura del loop).

### 4.5 `orchestrator/data/_tools.py` — tools del function calling (8 reglas)

| ID | Regla | Ubicación | Efecto |
|---|---|---|---|
| TL1 | `TOOLS` (6 herramientas) | `_tools.py:91-330` | las descripciones embeben reglas de selección (guía de herramienta, enums metric `value/pct/yoy_pct`, "NO multiplicar por 100") |
| TL2 | `_FILTER_OPS` | `_tools.py:78-84` | operadores gt/gte/lt/lte/eq (eq con tolerancia 1e-9) |
| TL3 | `_add_display_fields` | `_tools.py:370-395` | convierte `pct/yoy_pct/acceleration_*` a strings `"X%"` para blindar contra ×100; alias `yoy→yoy_pct`, `prev_period→pct`, `yoy_pct→YTYPCT` |
| TL4 | **`_sanitize_contribution_record/_tool_result`** | `_tools.py:455-520` | si `calc_mode=="contribution"` (o rank_series con metric value): convierte value a magnitud ABSOLUTA e inyecta `value_signed`, `value_abs`, `contribution_direction` (alza/baja/neutral) y `contribution_sign` → el LLM no infiere la dirección desde el signo crudo (que varía por encadenamiento) |
| TL5 | `_canonicalize_period_token` | `_tools.py:523-590` | normaliza períodos por frecuencia (regex trimestre `((?:19\|20)\d{2})-Q([1-4])`, mes ISO, meses en español, año) |
| TL6 | `_handle_get_series_data` | `_tools.py:632-724` | prioridad de filtros: `period` exacto → `period_start/end` → `last_n`; errores con hint "no derives IDs cambiando sufijos" |
| TL7 | `_handle_search_periods` | `_tools.py:727-842` | defaults: `metric=yoy_pct`, `mode=top_n`, `order=desc`, límites 10/5 |
| TL8 | `_handle_rank_series` / `_handle_get_extrema` | `_tools.py:845-923` | usan rankings/extrema PRECALCULADOS en la ingesta (ETL-*); error si no existen para ese período |

- **Migración**: TL4 → **→ response-rules** (regla de negocio de contribuciones; hoy oculta en
  el sanitizador). Resto → **mantener** (contrato de tools).

---

## §5. Export, URL de fuente y descarga

### 5.1 `orchestrator/data/_export.py` — 8 reglas

| ID | Regla | Ubicación | Trigger/Efecto |
|---|---|---|---|
| EXP1 | `_CSV_EXCLUDE_COLS` | `_export.py:32` | excluye del XLSX `delta_abs, yoy_delta_abs, acceleration_pct, acceleration_yoy` |
| EXP2 | Renombre BDE + hoja Metadatos | `_export.py:86-143` | `yoy_pct`→`YTYPCT` (alias BDE) con glosas fijas |
| EXP3 | Markers de descarga | `_export.py:146-165,324-368,531-574` | bloque `##CSV_DOWNLOAD_START…END` (label "Descargar Excel"); sufijo del archivo según tipo: `_contribuciones/_participaciones/_nominales.xlsx` |
| EXP4 | `_pick_series_frequency` | `_export.py:172-189` | prioridad de frecuencia para exportar: preferida → M → T → A |
| EXP5 | `_find_series_records` | `_export.py:237-317` | si faltan variaciones las calcula con lag `{"M":12,"T":4,"A":1}` |
| EXP6 | **`_build_filtered_source_url`** | `_export.py:375-470` | overrides del cálculo en la URL BDE: per cápita (`indicator=="pib_per_capita"` ∨ `activity=="per_capita"`), corrientes (`price=="co"` ∨ tokens "precios corrientes"/"pib en pesos"/"a cuanto asciende el pib"/regex `\bnominal(?:es)?\b`), PIB regional nivel (`calc_mode=="original"`+región), ahorro externo → si `calc_mode=="original"` fuerza `calc_mode_for_url="none"` (serie original); cuadro participación + consulta de nivel → `"none"`; mapea frecuencia M/T/A→m/q/a |
| EXP7 | `_build_source_footer` | `_export.py:581-600` | footer fijo "**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)](url) del Banco Central de Chile." |
| EXP8 | Selección del CSV (consumido por RSP6) | `_export.py:531-574` | fallback por tipo de consulta |

- **Overlap**: EXP6 repite el cluster nominal/per cápita de INS11/INS13/INS14/N6/Rule09 (5ª repetición).
- **Migración**: EXP6 → **→ consolidar**: el cluster "consulta de valor original" debería ser UN
  predicado compartido (p. ej. en `rules/_shared.py`) que consuman instrucciones, export y prefetch.
  Resto → **mantener** (formato/salida).

### 5.2 `orchestrator/data/_helpers.py` — `build_target_series_url` (~10 sub-reglas)

Construcción del enlace BDE del footer (`_helpers.py:200-463`):

| ID | Sub-regla | Ubicación | Efecto |
|---|---|---|---|
| HLP1 | Flag SA por posición de token | `_helpers.py:229-237` | el PENÚLTIMO token del series_id BCCh es el flag de desestacionalización (`…Z.Z.1.M`→SA, `0`→original) |
| HLP2 | Ancla earliest | `_helpers.py:265-278` | `date_direction=="earliest"` → `cbFechaInicio`=año más antiguo observado, `cbFechaTermino`=año actual |
| HLP3 | Rango contribución degenerado | `_helpers.py:294` | si inicio==término → término = **"2025"** (hardcodeado) |
| HLP4 | Rango inválido | `_helpers.py:299-310` | inicio>término → término=2025; si sigue inválido → inicio=**2015** |
| HLP5 | `start_year` default | `_helpers.py:286-290` | si falta → `end_year - 10` |
| HLP6 | Frecuencia→param | `_helpers.py:312-316` | a→ANNUAL, q→QUARTERLY, m→MONTHLY |
| HLP7 | `cbCalculo` por calc_mode | `_helpers.py:318-348` | prev_period→PCT; contribution/none→NONE; resto→YTYPCT; earliest: SA→PCT, NSA→YTYPCT |
| HLP8 | Degradación a NONE | `_helpers.py:368-370` | si el cálculo pedido no existe en los datos (salvo earliest) |
| HLP9 | Anclaje fuera de rango | `_helpers.py:387-436` | sin overlap → ancla al último año con cálculo; caso especial PIB 1960 con YTYPCT sin variación en el primer punto |
| HLP10 | `id5/idSerie`/`cbFechaBase` | `_helpers.py:438-461` | solo si el enlace apunta a NONE (no a cálculo derivado) |

- **Migración**: **mantener** (formato de URL), pero HLP3/HLP4 (años 2025/2015 hardcodeados)
  deberían derivarse del año actual — deuda técnica que caducará en 2026+.

---

## §6. Nodos no-data (fallback, rag, memory, suggestions, llm)

### 6.1 `orchestrator/graph/nodes/fallback.py` — 5 reglas

| ID | Regla | Ubicación | Trigger | Efecto |
|---|---|---|---|---|
| F1 | Guardrail institucional determinista | `fallback.py:29,182-186` | `case=="econ_out_of_scope"` | emite el prefijo fijo **"Esta IA responde solamente consultas del PIB e IMACEC."** antes e independiente del LLM |
| F2 | **Blocklist regex de temas prohibidos** | `fallback.py:38-59` (aplicado L82) | regex: `d[oó]lar(es)?`, `euro`, `yuan`, `yen`, `tipo\s+de\s+cambio`, `paridad(es)?`, `tpm`, `tasa\s+de\s+pol[ií]tica`, `ipc`, `inflaci[oó]n`, `uf`, `utm`, `bitcoin\|cripto`, `presidenta?`, `consejer[oa]s?`, `divisi[oó]n(es)?`, `hern[aá]n\s+fern[aá]ndez` | descarta la sugerencia del LLM si menciona esos temas |
| F3 | Sanitizador de la sugerencia | `fallback.py:61-95` | siempre sobre el reply del LLM | elimina eco del guardrail; **exige** que la sugerencia mencione `\b(pib\|imacec)\b`; rechaza si empieza con markdown/viñeta; trunca a 320 chars en el último punto |
| F4 | Textos seguros por caso | `fallback.py:108-124` | reply vacío o LLM caído | textos fijos por caso: chitchat / econ_out_of_scope / ambiguous |
| F5 | Default de caso | `fallback.py:177-179` | `fallback_case` ausente o desconocido | → `ambiguous` |

- **Overlap**: F2 duplica la blocklist de Rule05 (`rules/routing.py`) y la lista textual de
  `llm/system_prompt.py` (SPT2) — tercera copia de la política de alcance.
- **Migración**: F2 → **→ consolidar** con Rule05 (una sola blocklist importable); F1/F3/F4/F5 →
  **mantener** (guardrail del nodo), documentadas.

### 6.2 `orchestrator/graph/nodes/rag.py` — 5 reglas

- **RAG1** Corrección de URL de calendario (`rag.py:25-43`): reemplaza URL antigua/alucinada o URL cruda por `CALENDAR_LINK_MD`.
- **RAG2** Strip de calendario en el cuerpo (`rag.py:46-74`): elimina frases/bullets del cuerpo que referencian el link "calendario" (marcador de footer: "para mayor información").
- **RAG3** Dedup body/footer (`rag.py:77-91`): si el link está en ambos, lo quita del footer.
- **RAG4** Footer de metodología (`rag.py:116-166`): si `calendar_intent` → calendario SIEMPRE primera fuente; dedup por (docname, link); **máximo 2 fuentes**.
- **RAG5** Gates del footer (`rag.py:246-249,94-113`): no se adjunta si el output es un error de generación o si ya hay footer.
- **Overlap**: complementan Rule06 (Rule06 detecta la intención de calendario→ruta; aquí se cura la salida).
- **Migración**: **mantener** (post-procesamiento del nodo RAG), documentadas.

### 6.3 `orchestrator/graph/nodes/memory.py` — 3 reglas

- **M1** Followups por defecto (`memory.py:46-66`): si no hay bloque `##FOLLOWUP_START` y `generate_suggested_questions` vino vacío → 3 preguntas fijas ("¿Quieres que busque los datos más recientes?"…).
- **M2** Extracción de payload de sesión (`memory.py:101-163`): gate `intent_cls=="other"` ∧ `context_cls=="standalone"`; extrae **nombre** por marcadores literales ("mi nombre es ", "me llamo ", "soy ") y **preferencia metodológica** por tokens ("solo quiero respuestas metodológicas"…) → persiste `profile.name` / `preference.methodology_only`.
- **M3** Whitelist de facts de clasificación persistidos (`memory.py:69-98`).
- **Migración**: **mantener**, documentadas.

### 6.4 `orchestrator/graph/suggestions.py` — 3 reglas

- **SG1** Followups contextualizados (`suggestions.py:119-189`): sin indicador→3 genéricas; con indicador: alterna desestacionalizado↔sin desestacionalizar; IMACEC total→"IMACEC minero"→"no minero"→"total" (ciclo); PIB sin componente→"variación por sectores"; siempre "¿Qué mide el X?"; si intent metodológico→antepone "¿Cuál es el último valor del X?"; dedup + top 3. (La rama `if period` L176-177 es código muerto.)
- **SG2** ~~Backfill de indicador desde `intent_store.history(k=25)`~~ — ELIMINADA junto con el intent_store (el camino de lectura buscaba `jointbert.normalized`, que ya no se escribía).
- **SG3** Extracción de metadata de gráfico `##CHART_START…END` (`suggestions.py`).
- **Migración**: **mantener**; SG1 reemplazó a `utils/followups.py` (legacy §8.4).

### 6.5 `orchestrator/llm/llm_adapter.py` — 6 reglas (nodos rag/fallback/greeting)

| ID | Regla | Ubicación | Efecto |
|---|---|---|---|
| LLM1 | **Calendario 2026 hardcodeado** | `llm_adapter.py:61-94` | `_CALENDAR_2026_ENTRIES`: fechas de publicación IMACEC/PIB/PIB regional embebidas en el código; `_build_calendar_text` (L97-124) filtra solo fechas futuras |
| LLM2 | Inyección de calendario | `llm_adapter.py` (`_build_messages`) | cuando el parámetro `calendar_intent` es True (leído de `state["calendar_intent"]`, fijado por el router R1) |
| LLM3 | Filtro RAG por metadatos | `llm_adapter.py:285-309` | keywords pib/imacec/estacionalidad/see100 → `topic`; refinado por entidades |
| LLM4 | Gate de suficiencia RAG | `llm_adapter.py:40-58,347-350,406-414` | `RAG_MIN_DOCS=1`, `RAG_MIN_CONTEXT_CHARS=250`; si insuficiente → respuesta segura "sin evidencia"; contexto cap 8000 chars |
| LLM5 | Ventana de historial | `llm_adapter.py:368-384` | últimos 8 turnos; el modo fallback IGNORA historial |
| LLM6 | Modelo/temperatura | `llm_adapter.py:217-224` | default gpt-4.1, temperature 0.0 |

- **Overlap**: LLM1/LLM2 complementan Rule06. **Riesgo**: el calendario 2026 caduca — regla de
  mantenimiento anual manual.
- **Migración**: LLM1 → **mantener pero externalizar** (datos, no código: archivo/config);
  resto → **mantener**.

### 6.6 `orchestrator/llm/system_prompt.py` — 2 bloques

- **SPT1** `_BASE`/`_GUARDS`/`_RAG_SUFFIX` (`system_prompt.py:13-34`): solo IMACEC/PIB; no inventar; en metodológicas no ofrecer "ampliar la información".
- **SPT2** `_FALLBACK_CASE_BODY` + reglas absolutas (`system_prompt.py:49-101`): NO responder IPC/inflación/TPM/tasas/dólar/tipo de cambio/UF/UTM; la respuesta DEBE mencionar PIB o IMACEC; máximo 2 oraciones, texto plano.
- **Overlap**: SPT2 es la versión-prompt de Rule05 y de F2 (tercera copia de la política de alcance).
- **Migración**: **→ consolidar** la lista de temas bloqueados con Rule05/F2 (fuente única que
  genere tanto el regex como el texto del prompt).

---

## §7. Datos precalculados (ETL offline) — definen los números que ve el LLM

### 7.1 `orchestrator/catalog/ingest_series.py` — ~8 reglas (construye el data_store)

| ID | Regla | Ubicación | Efecto en la respuesta |
|---|---|---|---|
| ETL1 | Frecuencia por sufijo del series_id | `ingest_series.py:231-234` | último carácter `.M/.T/.A` decide la frecuencia; default `T` |
| ETL2 | Formatos de period_id | `ingest_series.py:227-266` | `YYYY-MM`, `YYYY-QN`, `YYYY` + `MONTH_TO_QUARTER` |
| ETL3 | **Agregación por SUMA y solo períodos completos** | `ingest_series.py:344-401` | 3 meses→trimestre, 4 trimestres→año; un año sin 4 trimestres NO existe en frecuencia anual (sustrato de INS16/SP16) |
| ETL4 | Lag interanual | `ingest_series.py:276` | `k_yoy = {M:12, T:4, A:1}` — define TODOS los yoy_pct que reporta el bot |
| ETL5 | División por cero / redondeo | `ingest_series.py:40,162-173` | `prev==0`→None; `ROUND_DIGITS=6`; NaN/inf→None |
| ETL6 | Contribución/share sin tasas derivadas | `ingest_series.py:195-210,408-426,676` | si `calc_mode` es contribution/share → `skip_derived` (los valores YA son %; calcular pct sobre ellos sería doble derivación) |
| ETL7 | Skip de cuadros vacíos | `ingest_series.py:213-219` | series vacías no entran al data_store |
| ETL8 | Campos descartados del output | `ingest_series.py:50-56,473-499` | `_DROP_FIELDS` (`comparable_*`, `direction_*`) no llegan al LLM |

- **Migración**: **mantener** (ETL), pero ETL3/ETL4/ETL6 son decisiones de negocio que el README
  de `rules/` debería referenciar (explican por qué INS16 y TL4 existen).

### 7.2 `orchestrator/api/bde_client.py` — 2 reglas

- **BDE1** URL/params BDE (`bde_client.py:43-72`): `function=GetSeries&timeseries=<id>`; base default `si3.bcentral.cl/SieteRestWS`; timeout 15s.
- **BDE2** `_extract_obs` (`bde_client.py:85-120`): filtra `statusCode=="OK"`, convierte value→float, soporta 3 formatos de payload.
- **Nota de ausencias**: este cliente NO construye rangos de fechas (trae la serie completa), NO
  reintenta con otros parámetros, NO aplica floors — los pisos de año están en `rules/historical.py`
  y el filtrado fino en el ETL.
- **Migración**: **mantener**.

---

## §8. Legacy / muerto con reglas embebidas (decidir: rescatar o eliminar)

### 8.1 `orchestrator/data/_fetch.py` — **MUERTO** (0 importadores en el repo) — 5 reglas

- Adaptación por calc_mode (`_fetch.py:43-98`): `prev_period`→selected=pct, `yoy`→selected=yoy_pct.
- Filtros de contribución específica/general (`_fetch.py:271-477`).
- Default yoy en breakdown general (`_fetch.py:484-633`).
- **Validación de PIB anual completo con fallback** (`_fetch.py:640-814`): verifica 4 trimestres
  y si el año no está completo cae al último año completo con la nota **"Como la información de
  [año] aún no está completa, se informa el resultado de [año_fallback]."** — comportamiento que
  la vía viva solo aproxima vía instrucción al LLM (INS16); la versión determinista está muerta.
- Exclusión de valores genéricos al contar dimensiones (`_fetch.py:889-905`).
- **Recomendación**: **rescatar** la validación anual como response-rule determinista (o eliminarel archivo completo si INS16 se considera suficiente). Importa también a `get_data_serie` (único importador de ese módulo desde la vía viva — al eliminar `_fetch.py`, `get_data_serie.py` queda solo para tools).

### 8.2 `orchestrator/data/get_data_serie.py` — solo tools/tests — 7 reglas

Force quarterly para PIB (`get_data_serie.py:1472-1500`: `"PIB" in series_id` ∧ freq M → trimestral),
lag yoy `{M:12, Q/T:4, A:1, D:365}` (L736-790), `T→Q` (L632-638), alias español de frecuencia y
detección de calc_type por keywords (L1316-1467), expansión del rango para calcular variación,
optimización "período >180 días en el futuro → usar caché" (L1249-1288), frescura de caché +
scheduler diario `SERIES_UPDATES_DAILY_AT=09:10` (L300-541).
**Recomendación**: **mantener como tool de warm-cache** (así se usa hoy: `tools/warm_redis_cache.py`)
y excluirlo del refactor de reglas.

### 8.3 `orchestrator/catalog/catalog_lookup.py` — solo tests — ~10 reglas

Scoring de familia con pesos **indicator +100, region +30, activity/investment +20, resto +1**
(`catalog_lookup.py:269-308`); gating por has_* y por token exacto (L153-208); dimensión `hist`
(L165-170, 262-267); defaults por indicador (L536-624: IMACEC sin filtro de frecuencia/precio,
PIB no-contribución sin filtro de frecuencia, calc_mode default "original"); sentinel
`__missing_specific_activity__` para forzar no-match (L664-665); `hist==1` elimina el filtro
seasonality (L676-677, las históricas solo existen nsa); anti-fallback silencioso (L426-491:
con filtros y 0 matches → None, no "el primero").
**Recomendación**: era el motor de matcheo previo al data_store; **eliminar** tras portar el test
que lo usa, o documentarlo como referencia del diseño de scoring. Nota: la semántica del sentinel
sobrevive en la vía viva como INS6 (prevalidated missing activity).

### 8.4 `orchestrator/utils/*` legacy — ~13 reglas

- `indicator_normalizer.py` (~6, solo tests): regex con typos de IMACEC/PIB, desambiguación
  "índice de actividad económica"→imacec, fuzzy 0.7/0.66/85. Duplica N1.
- `period_normalizer.py` (~5, solo tests): parsers de períodos con typos, relativos hardcodeados. Duplica `_period.py`.
- `seasonality_normalizer.py` (1, sin importadores): devuelve "desestacionalizado"/"original" (ni siquiera sa/nsa). Duplica N2.
- `followups.py` (1, sin importadores): sugerencias por domain/metric. Reemplazado por SG1.
- **Recomendación**: **eliminar** los cuatro (portando a `normalizer/` cualquier sinónimo/typo
  que falte en `_vocab.py` — p. ej. los typos de IMACEC `ima[cs]e[cs]`).

### 8.5 Duplicados CLI de catálogo

`catalog/catalog_data_search.py` y `catalog/catalog_search.py` son copias CLI del filtro vivo
`data/catalog_data_search.py`. **Recomendación**: **eliminar** o reducir a un solo CLI que importe
el módulo vivo.

---

## §9. Duplicaciones y conflictos entre capas

| # | Regla de negocio | Copias | Riesgo |
|---|---|---|---|
| 1 | Defaults indicador/frecuencia/estacionalidad (`prev_period→sa`, IMACEC→m, PIB→q/a) | normalizer N2/N9/N12 (pre-rules) **y** Rule02/Rule03/Rule04/Rule16 (post) | doble aplicación: cambiar una capa sin la otra produce estados inconsistentes; las trazas `applied_rules` solo ven la mitad |
| 2 | Política de alcance "solo PIB/IMACEC" (blocklist dólar/TPM/IPC/UF/UTM…) | Rule05 (`rules/routing.py`) + F2 (`fallback.py:38-59`) + SPT2 (`llm/system_prompt.py:49-60`) — y el router R1 decide hoy el scope por score, sin usar Rule05 | cuatro definiciones de "fuera de alcance" que pueden divergir (agregar un término exige tocar 3 archivos) |
| 3 | Floors históricos 1996/1960 | Rule13 (`rules/historical.py`) + RSP7 (`response.py:264-285`, floor 1996 hardcodeado) + INS18 ("enero de 1996" en texto) + INS17 ("PIB desde 1960") + HLP3/HLP4 (años 2025/2015 de URL) | el piso vive como número en ≥4 lugares; mover el floor de una serie exige búsqueda manual |
| 4 | Cluster "valor original" (nominal / precios corrientes / per cápita / nivel) | N6 (price=co) + Rule09 + INS-P4 + INS11 + INS13 + INS14 + EXP6 + PRE2/PRE4 + D4 | es LA regla más repetida del sistema (~9 puntos); los regex difieren levemente entre copias (`\bnominal(?:es)?\b` vs `\bnominal(?:es\|mente)?\b`) |
| 5 | Detección de variación (keywords "creció/cayó/variación…") | INS-C3 `_VARIATION_REQUEST_RE` + SP7 (keywords→métrica en prompt) + `_YOY_KEYWORDS_RE`/`_VAR_*_RE` en `rules/pipeline.py` | tres vocabularios de "variación" con términos distintos |
| 6 | Validación PIB anual completo (4/4 trimestres) | INS16 (instrucción) + SP16 (prompt) + ETL3 (el dato anual no existe si el año no está completo) + `_fetch.py` (versión determinista, muerta) | cuatro implementaciones del mismo invariante |
| 7 | Ruteo | árbol R1 (vivo) vs Rule05/06/Greeting (`rules/routing.py`, ya no consumidas por el router) | `rules/routing.py` quedó desalineado del ruteo real → confunde al lector de `rules/README.md` |
| 8 | Sinónimos de actividad | `_vocab.py` V5/V6 + `component_normalizer.py` CMP1 + regex de hints en `rules/_shared.py` | tres vocabularios de actividades |

---

## §10. Tabla consolidada con recomendación de migración

El detalle (trigger exacto, efecto, variables) de cada ID está en su sección (§1–§8).
Leyenda de migración en §0.4.

| ID | Regla (resumen) | Ubicación | Estado | Overlap `rules/` | Migración |
|---|---|---|---|---|---|
| N1 | inferencia de indicador | `normalizer.py:284-303` | vivo | — | mantener |
| N2 | prev_period→sa / default nsa | `normalizer.py:306-319` | vivo | Rule02 | → consolidar |
| N3 | "no minero" en PIB-contribución | `normalizer.py:342-344` | vivo | Rule01/07 | → consolidar |
| N4 | vocabulario de actividad por contexto | `normalizer.py:132-140` | vivo | — | mantener |
| N5 | per cápita → pib_per_capita + freq a | `normalizer.py:653-669` | vivo | — (par de D4) | → pipeline |
| N6 | nominal/corrientes → price=co | `normalizer.py:425-435` | vivo | Rule09 | → consolidar (cluster §9.4) |
| N7 | región/inversión sin indicador → PIB | `normalizer.py:438-440` | vivo | — | → pipeline |
| N8 | PIB regional → nsa | `normalizer.py:636-639` | vivo | — | → pipeline |
| N9 | cascada indicador+frecuencia | `normalizer.py:569-631` | vivo | Rule03/04/16 | → consolidar |
| N10 | skip freq IMACEC range | `normalizer.py:600-606` | vivo | — | mantener |
| N11 | ahorro externo → indicador propio | `normalizer.py:682-686` | vivo | — (par de D5) | → pipeline |
| N12 | ajuste final de frecuencia | `normalizer.py:688-698` | vivo | Rule03/16 | → consolidar |
| N13 | specific→none si entidad vacía | `normalizer.py:246-277` | vivo | — | mantener |
| N14 | point→range por amplitud | `normalizer.py:717-750` | vivo | — | mantener |
| N15 | split de conjunciones "y" | `normalizer.py:193-218` | vivo | — | mantener |
| N16 | confianza <0.65 → none | `normalizer.py:229-243` | vivo | — (dup D1) | mantener |
| V1–V15 | vocabularios sinónimo→canónico | `_vocab.py` | vivo | hints de `_shared.py` | mantener (fuente única) |
| P1–P10 | parsing de períodos | `_period.py` | vivo | Rule13 (earliest) | mantener |
| T1–T3 | normalización texto + negativos + genérico | `_text.py` | vivo | — | mantener |
| RU1–RU5 | umbral 0.65 + coerciones de labels | `routing_utils.py` | vivo | — | mantener |
| CLS1–CLS4 | coerción de scores setfit | `classifier_agent.py` | vivo | — | mantener |
| R1 | árbol de decisión (τ 0.5/0.7/0.5) | `router.py:103-168` | vivo | reemplaza Rule05/06/Greeting | → consolidar en rules/routing |
| R2 | earliest rag→data | `router.py:231-248` | vivo | — | → consolidar en rules/routing |
| R3 | herencia de entidades del checkpoint | `router.py:250-280` | vivo | — | mantener (documentar contrato) |
| R4 | context standalone forzado | `router.py:283-308` | vivo | — | mantener |
| D1 | confianza <0.65 → none (nodo data) | `data.py:68-96` | vivo | dup N16 | mantener |
| D2 | fallback actividad cruda | `data.py:158-177` | vivo | — | → consolidar con normalizer |
| D3 | cls → has_* | `data.py:209-236` | vivo | — | mantener |
| D4 | per cápita → has_activity=0 | `data.py:220-221` | vivo | — | → pipeline |
| D5 | ahorro externo → has_investment=0, sin price | `data.py:247-249` | vivo | interactúa con Rule09 | → pipeline |
| D6 | entidades → kwargs de búsqueda | `data.py:188-254` | vivo | consume Rule09/13 | mantener |
| D7 | filtro de series por región | `data.py:277-290` | vivo | — | mantener |
| D8 | filtro price/seasonality/calc_mode (estricto) | `data.py:292-347` | vivo | Rule02 (dominio) | → response-rules (sub-regla seasonality) |
| D9 | primer match / primera serie | `data.py:396-432` | vivo | — | mantener |
| D10 | parsed_point/range | `data.py:427-443` | vivo | — | mantener |
| CDS1–CDS5 | filtro del data_store | `data/catalog_data_search.py` | vivo | CDS3↔Rule13 | mantener + eliminar duplicado CLI |
| CMP1–CMP2 | sinónimos de componentes | `component_normalizer.py` | vivo | dup V5 | → consolidar con _vocab |
| RSP1 | orden de inyección de instrucciones | `response.py:355-506` | vivo | — | mantener (contrato del futuro pipeline response) |
| RSP2 | effective share | `response.py:374-376` | vivo | Rule10 (dominio) | → response-rules |
| RSP3 | supresión métrica (earliest/contrib.) | `response.py:369-385` | vivo | — | → response-rules |
| RSP4 | activity_unavailable_mode (bloquea tools) | `response.py:428-431,523-546` | vivo | — | → response-rules |
| RSP5 | prioridad share>level prefetch | `response.py:516-519` | vivo | — | mantener |
| RSP6 | selección CSV por tipo | `response.py:635-684` | vivo | — | mantener |
| RSP7 | seasonality SA pre-1996 | `response.py:264-285` | vivo | Rule13 (floor) | → response-rules + consolidar floor |
| RSP8 | modelo/temperatura/loops | `response.py:341-346` | vivo | — | mantener |
| INS-C1–C4, INS-P1–P6 | constantes + predicados | `_instructions.py:56-397` | vivo | cluster §9.4/9.5 | → response-rules (predicados compartidos) |
| INS1 | métrica por calc_mode (4 ramas) | `_instructions.py:479-619` | vivo | Rule10/14/18 (dominio yoy/share) | → response-rules |
| INS2 | seasonality estricta | `_instructions.py:622-646` | vivo | Rule02 | → response-rules |
| INS3 | período incompleto | `_instructions.py:649-711` | vivo | — | → response-rules |
| INS4 | fallback fecha relativa | `_instructions.py:714-782` | vivo | P2/P9 (dominio) | → response-rules |
| INS5 | sin período → latest | `_instructions.py:785-838` | vivo | — | → response-rules |
| INS6 | actividad specific vacía (prevalidada) | `_instructions.py:841-904` | vivo | sentinel de catalog_lookup (†) | → response-rules |
| INS7 | actividad no existe en cuadro | `_instructions.py:907-991` | vivo | — | → response-rules |
| INS8 | contribución: desglose obligatorio | `_instructions.py:994-1050` | vivo | Rule01 (dominio) | → response-rules |
| INS9 | contribución: apertura literal + polaridad | `_instructions.py:1053-1301` | vivo | — | → response-rules |
| INS10 | wording "economía" | `_instructions.py:1304-1325` | vivo | Rule09 (economía→PIB) | → response-rules |
| INS11 | casos especiales (nivel/demanda interna/inversión/per cápita/nominal) | `_instructions.py:1337-1440` | vivo | cluster §9.4 | → response-rules |
| INS12 | contribución específica directa | `_instructions.py:1443-1460` | vivo | — | → response-rules |
| INS13 | no rescalar value | `_instructions.py:1463-1493` | vivo | cluster §9.4 | → response-rules |
| INS14 | serie original obligatoria | `_instructions.py:1496-1559` | vivo | cluster §9.4 | → response-rules |
| INS15 | largo de recomendación | `_instructions.py:1328-1334` | vivo | — | → response-rules |
| INS16 | PIB anual completo (4/4) | `_instructions.py:1562-1626` | vivo | §9.6 (SP16/ETL3/_fetch) | → response-rules + consolidar |
| INS17 | histórico PIB anual | `_instructions.py:1629-1683` | vivo | Rule13 | → response-rules |
| INS18 | histórico IMACEC mensual (floor 1996 en texto) | `_instructions.py:1686-1737` | vivo | Rule13 | → response-rules + consolidar floor |
| INS19 | hist_floor upstream | `response.py:495-497` | vivo | **es** Rule13 | mantener (ya delegada) |
| INS20 | earliest (dato más antiguo) | `_instructions.py:1740-1853` | vivo | Rule13 (date_direction) | → response-rules |
| INS21 | alias Antártica | `_instructions.py:1856-1869` | vivo | **es** Rule12 (efecto) | → response-rules |
| SP1–SP18 | SYSTEM_PROMPT estático | `_prompt.py:27-471` | vivo | SP16↔INS16; SP12↔INS2 | mantener (prompt), extraer constantes compartidas |
| PRE1 | unidad por nombre de cuadro | `_prefetch.py:53-68` | vivo | — | mantener |
| PRE2 | selección de serie de nivel (7 capas) | `_prefetch.py:75-234` | vivo | V10 (dominio) | → response-rules (capas semánticas) |
| PRE3 | respuesta de nivel precomputada | `_prefetch.py:241-384` | vivo | — | → response-rules |
| PRE4 | prefetch nivel (strip variaciones + tool_choice none) | `_prefetch.py:391-549` | vivo | — | mantener (mecanismo) |
| PRE5–PRE6 | mapeos share componente→serie | `_prefetch.py:558-631` | vivo | V10 | → response-rules |
| PRE7 | prefetch share (solo value) | `_prefetch.py:638-785` | vivo | Rule10 (dominio) | mantener (mecanismo) |
| TL1–TL3, TL5–TL8 | contrato de tools + display | `_tools.py` | vivo | — | mantener |
| TL4 | sanitizador de contribución (signo) | `_tools.py:455-520` | vivo | — | → response-rules |
| EXP1–EXP5, EXP7–EXP8 | XLSX/markers/footers | `_export.py` | vivo | — | mantener |
| EXP6 | overrides calc_mode de la URL fuente | `_export.py:375-470` | vivo | cluster §9.4 | → consolidar (predicado compartido) |
| HLP1–HLP10 | construcción URL BDE | `_helpers.py:200-463` | vivo | HLP3/4: años 2025/2015 | mantener (corregir años hardcodeados) |
| F1 | guardrail "solo PIB e IMACEC" | `fallback.py:29,182-186` | vivo | Rule05 (dominio) | mantener |
| F2 | blocklist regex fallback | `fallback.py:38-59` | vivo | **dup Rule05 + SPT2** | → consolidar |
| F3–F5 | sanitizador + safe texts + default case | `fallback.py:61-179` | vivo | — | mantener |
| RAG1–RAG5 | curación de calendario/footer RAG | `rag.py` | vivo | Rule06 (dominio) | mantener |
| M1–M3 | followups default + nombre/preferencia | `memory.py` | vivo | — | mantener |
| SG1–SG3 | followups contextualizados | `suggestions.py` | vivo | — | mantener |
| LLM1–LLM2 | calendario 2026 hardcodeado + inyección | `llm_adapter.py:61-135` | vivo | Rule06 | mantener + externalizar datos |
| LLM3–LLM6 | filtros/gates RAG, modelo | `llm_adapter.py` | vivo | — | mantener |
| SPT1–SPT2 | guardrails de prompt (blocklist) | `system_prompt.py` | vivo | **dup Rule05/F2** | → consolidar |
| ETL1–ETL8 | reglas del data_store | `ingest_series.py` | offline | ETL3↔INS16 | mantener (referenciar desde rules/README) |
| BDE1–BDE2 | cliente BDE | `bde_client.py` | offline | — | mantener |
| LGC (§8.1) | validación anual determinista + filtros contribución | `data/_fetch.py` | **muerto** | INS16 | **rescatar o eliminar** |
| LGC (§8.2) | force quarterly PIB, caché, lags | `data/get_data_serie.py` | tools | — | mantener como tool |
| LGC (§8.3) | scoring de familia +100/+30/+20, sentinel | `catalog/catalog_lookup.py` | tests | INS6 | eliminar (portar test) |
| LGC (§8.4) | normalizadores/followups utils | `utils/*` | tests/sin uso | N1/N2/_period/SG1 | eliminar (portar typos útiles) |
| LGC (§8.5) | CLIs duplicados de catálogo | `catalog/catalog*_search.py` | CLI | CDS | eliminar/unificar |

### Sugerencia de orden para la migración

1. **Quick wins de pipeline** (bajo riesgo, tests existentes): D4, D5, N5, N7, N8, N11 → nuevas
   reglas en `rules/` con `_trace`; el nodo data queda solo con mecánica.
2. **Consolidar duplicaciones** §9.2 (blocklist única) y §9.4 (predicado único "valor original"
   en `rules/_shared.py` consumido por INS/EXP/PRE).
3. **Fase response-rules**: definir `apply_response_rules(ent, observations)` que devuelva la
   lista ordenada de instrucciones (portando INS1–INS21 + RSP2/3/4/7 + TL4 + PRE2/3/5 como
   módulos `rules/response_*.py` con categoría CATxx y tests por instrucción). El orden actual
   de `response.py:355-506` es el contrato a preservar.
4. **Ruteo**: mover `resolve_tree_route` a `rules/routing.py` y marcar Rule05/06/Greeting como
   legacy (o reciclarlas como capa de respaldo del árbol).
5. **Limpieza legacy** §8 (decisión previa: rescatar la validación anual de `_fetch.py`).

---

*Documento generado el 2026-07-10 sobre la rama `smena/rules-merge-hfc` (working tree con
cambios sin commitear). Las líneas citadas corresponden a ese estado del código.*


