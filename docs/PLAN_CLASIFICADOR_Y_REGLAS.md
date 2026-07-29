# Plan de mejoras: Clasificador ↔ Reglas de negocio

> Documento de trabajo (iterativo). Objetivo: **mover "percepción" al clasificador**
> (JointBERT multi-head / intent-api) y **reducir reglas regex/heurísticas**, dejando
> en `orchestrator/rules/` solo **política de dominio determinista**.
>
> Estado: borrador para discutir y priorizar. Fecha base: 2026-06-29 (rama `smena/rules`).

---

## 1. Contexto y motivación

PIBot resuelve cada consulta en dos etapas:

1. **Clasificador** (`orchestrator/classifier/`, servicio remoto `PREDICT_URL`): JointBERT
   multi-head que produce `routing` (`macro`, `intent`, `context`) + `interpretation`
   (`intents`: `calc_mode`, `activity`, `region`, `investment`, `req_form` + NER de
   entidades: `indicator`, `frequency`, `period`, `seasonality`, `activity`, `region`,
   `investment`, `price`).
2. **Reglas de negocio** (`orchestrator/rules/`, 18 reglas): post-procesan la salida del
   clasificador antes de consultar datos (resuelven `calc_mode`/serie/frecuencia/precio),
   y reglas de **ruteo** (`is_out_of_scope`, `is_calendar_intent`, `is_greeting`,
   `is_value_desestacionalizado`) que consume `ingest.py` para decidir
   `route_decision` (`data`/`rag`/`fallback`/`greeting`/`scope_block`).

**Problema:** una porción creciente de la "comprensión" del lenguaje vive en **regex y
heurísticas** dentro de las reglas (listas de bloqueo de tópicos, sinónimos de calendario,
verbos de saludo, "variación mensual/trimestral", "cuánto pesa", "primer dato"…). Eso:
- es **frágil** (cada paráfrasis nueva exige editar un regex),
- **duplica** señal que el clasificador podría dar con confianza,
- **mezcla** percepción del lenguaje con política de dominio,
- es difícil de evaluar y de mantener consistente entre indicadores.

**Principio rector del plan:**

> **Percepción → clasificador. Política → reglas.**
>
> El clasificador debe responder *"¿qué está pidiendo el usuario?"* (alcance, tipo de
> intención, métrica, semántica de cálculo) con etiqueta + confianza. Las reglas deben
> quedarse solo con *"dado eso, qué restricción de dominio aplica"* (IMACEC es mensual,
> PIB arranca en 1960, participación ⇒ anual, etc.), que es **conocimiento duro,
> determinista y auditable** que un modelo no debe "adivinar".

---

## 2. Mapa del estado actual

### 2.1 Heads del clasificador hoy
| Head | Valores típicos | Uso |
|------|-----------------|-----|
| `macro` | 0/1/2 (data vs metodología) | ruteo |
| `intent` | `value`, `methodology`, … | ruteo (`data`/`rag`) |
| `context` | `standalone`, `followup` | herencia de turno previo |
| `calc_mode` | `original`, `yoy`, `prev_period`, `contribution`, `share` | parametrizar DATA |
| `activity` | `specific`/`general`/`none` | parametrizar DATA |
| `region` | `specific`/`general`/`none` | parametrizar DATA |
| `investment` | `specific`/`general`/`none` | parametrizar DATA |
| `req_form` | `point`/`range`/`latest` | parametrizar DATA |
| NER slots | `indicator`, `frequency`, `period`, `seasonality`, `activity`, `region`, `investment`, `price` | entidades |

### 2.2 Las 18 reglas, clasificadas por disposición

Leyenda de **Disposición**:
- 🧠 **→ Clasificador (head nuevo)**: crear/extender un head.
- 🔁 **→ Clasificador (reentrenar)**: head ya existe; falta data/etiquetas para que cubra el caso.
- 🔤 **→ NER/normalizer**: mejorar extracción/normalización de entidades.
- 🔒 **Mantener regla (política)**: conocimiento de dominio determinista — **no** mover al modelo.

| Regla | Qué hace | Disposición | Detalle |
|-------|----------|-------------|---------|
| **R01** ContribucionGrupal | contribution + investment=specific sin entidad → general; demanda_interna → general | 🧠 + 🔒 | "ámbito de contribución" (grupal vs individual) es un head nuevo o mejor NER de `investment`; el side-effect a `general` es política. |
| **R02** VariacionesDesest | "variación mensual/trimestral" → `prev_period`; `sa` ambiguo → `prev_period`; ruteo "valor desestacionalizado" | 🔁gitgith + 🧠 | `calc_mode` debe distinguir `prev_period` de `yoy` nativamente (reentrenar). El ruteo value-vs-method desest → head `metric_intent`/`level_query`. |
| **R03** ValidacionPeriodoIMACEC | IMACEC ⇒ frecuencia mensual | 🔒 | Constraint de disponibilidad. Tabla de validez de frecuencia. |
| **R04** CrecimientoPIB | PIB mensual → trimestral (PIB no es mensual) | 🔒 | Constraint de disponibilidad. |
| **R05** FueraDeAlcance | allowlist/blocklist regex + NER nombres propios → `scope_block` | 🧠 ⭐ | **Mayor ganancia.** Head `scope` (in/out). El blocklist (dólar/IPC/tasas/personas…) es regex enumerativo frágil. |
| **R06** Calendario | regex "cuándo se publica / próxima publicación…" → ruteo method/RAG | 🧠 | Valor `calendar` en head `intent` (o head propio). |
| **R07** ContribucionIndividual | IMACEC + sin actividad → `activity=imacec` | 🔒 | Default de anclaje determinista (normalizer). |
| **R09** NivelesNominales | precio co/enc; "pib real"/"economía+años" → PIB | 🔤 + 🔁 + 🔒 | NER de `price` (nominal/corrientes/real); desambiguación de `indicator` (reentrenar); el default co/enc es política. |
| **R10** Participaciones | `share` por clasificador **o** regex "cuánto pesa/participación"; +freq=a +price=co | 🔁 + 🔒 | Subir recall de `calc_mode=share` → eliminar fallback regex. Side-effects freq/price = política. |
| **R12** PibRegional | "antártica" sin "magallanes" → nota de aclaración | 🔒 | Edge case geográfico raro; anotación de respuesta. |
| **R13** Historicos | pisos PIB 1960 / IMACEC 1996, flag `hist`, reescritura de período; intención "primer dato" | 🔒 + 🧠 | Pisos/hist/aritmética = política dura. "earliest/desde cuándo" → slot `temporal_direction`. |
| **R14** PibRegionalDefaultYoY | PIB regional + original + point → `yoy` (salvo nivel explícito) | 🔁 + 🧠 | `calc_mode` por defecto dado contexto regional (reentrenar) o head `level_query`. |
| **R15** CrecimientoChileToPIB | "crecimiento de Chile en N años" → PIB (no IMACEC) | 🔁 + 🔤 | Desambiguación de `indicator` (reentrenar/NER). |
| **R16** PibLargoPlazoAnual | PIB + "N años/última década" → frecuencia anual; limpia período bug | 🔁 + 🔒 | Inferencia de `frequency` (reentrenar); limpieza de período = aritmética (mantener). |
| **R17** PibRegionalRanking | "región que más/menos creció" → region=general + PIB + yoy | 🔁 + 🧠 | `region=general` debe dispararse (reentrenar) + intención `ranking`. |
| **R18** PibActivityDefaultYoY | PIB por actividad + original → `yoy` (salvo nivel explícito) | 🔁 + 🧠 | Igual que R14 pero por actividad. |
| **RGreet** Greeting | regex de saludos → `greeting` | 🧠 | Valor `greeting` en `intent`/`macro`. |

**Resumen de la clasificación:**
- 🔒 **Mantener como regla (política):** R03, R04, R07, R12, partes de R09/R10/R13/R16.
- 🧠 **Heads nuevos:** `scope` (R05), `intent: calendar` (R06), `intent: greeting` (RGreet),
  `intent: ranking` (R17), `level_query`/`metric_intent` (R02, R14, R18), slot
  `temporal_direction` (R13).
- 🔁 **Reentrenar heads existentes:** `calc_mode` (R02 prev_period, R10 share, R14/R18 default-yoy),
  `indicator` (R09, R15), `frequency` (R16), `region` (R17).
- 🔤 **Mejorar NER/normalizer:** `price` (R09), `investment` (R01).

---

## 3. Heads/slots nuevos propuestos

### 3.1 `scope` — head binario in/out (⭐ prioridad alta) — reemplaza R05
- **Salida:** `in_scope` / `out_of_scope` (+ confianza).
- **Por qué:** hoy el alcance se decide con un `BLOCKLIST_RE` que enumera dólar, euro,
  IPC, IPOM, TPM, tasas, nombres de autoridades, etc. Cada tema nuevo fuera de alcance
  exige editar el regex. Un head entrenado generaliza a paráfrasis no vistas.
- **Datos:** positivos = corpus PIB/IMACEC actual; negativos = consultas de inflación,
  tipo de cambio, tasas, política, personas/instituciones, small talk no-saludo.
- **Política que queda en regla:** ninguna salvo el override de calendario (que pasa a su
  propio head) y el "followup macro" (heredar indicador previo).

### 3.2 Extender `intent` con `calendar`, `greeting`, `ranking` — reemplaza R06, RGreet, R17(parcial)
- **`calendar`:** "cuándo se publica / próxima publicación / calendario". Hoy regex en R06
  + override determinista en `ingest.py`. → ruta directa a RAG-calendario.
- **`greeting`:** saludos puros. Hoy `GREETING_RE`. → ruta a `greeting_node`.
- **`ranking`:** "qué región/actividad creció más/menos", "ranking de…". Habilita R17 y
  refuerza el ranking de contribuciones (R01).
- **Nota:** evaluar si `calendar`/`greeting` van mejor en `macro` que en `intent` (son
  decisiones de ruteo de alto nivel). Definir taxonomía antes de etiquetar.

### 3.3 `level_query` / `metric_intent` — el eje nivel-vs-variación — reemplaza el `_LEVEL_HINTS_RE`
- **Problema:** el regex `_LEVEL_HINTS_RE` ("monto", "nivel", "valor en pesos", "miles de
  millones") y `is_value_desestacionalizado` deciden si el usuario quiere el **nivel**
  (value) o una **variación**. Esto aparece en R02, R14, R18 y en
  `_is_level_only_query` (`_instructions.py`).
- **Opción A (mínima):** head booleano `wants_level` (el usuario pide nivel/monto explícito).
- **Opción B (preferida):** unificar en un head `metric_intent` con valores
  `{level, yoy, prev_period, share, contribution}` que **subsuma** y reemplace gran parte
  de `calc_mode` + la decisión de nivel. Reduce la fricción de tener `calc_mode=original`
  y luego adivinar si "original" significa nivel o yoy-por-defecto.
- **Impacto:** elimina los guards `LEVEL_HINTS_RE` de R14/R18 y la heurística léxica de
  `_is_level_only_query`.

### 3.4 Slot `temporal_direction` — reemplaza R13 "earliest"
- **Salida:** `earliest` / `latest` / `specific` / `range` por consulta.
- **Por qué:** "primer dato", "desde cuándo", "más antiguo" hoy es `EARLIEST_RE` con un
  guard para "primer trimestre". Un slot temporal lo resuelve y además **refuerza
  `req_form`** (latest/range/point) de forma consistente.
- **Política que queda:** los pisos (1960/1996) y la reescritura de período siguen en R13.

---

## 4. Reentrenamiento de heads existentes (sin heads nuevos)

| Head | Casos a cubrir | Origen de etiquetas |
|------|----------------|---------------------|
| `calc_mode` | `prev_period` para "variación mensual/trimestral" y series `sa` (R02); `share` para paráfrasis de participación "cuánto pesa/qué fracción/proporción" (R10); `yoy` por defecto en consultas regionales/por-actividad sin pedir nivel (R14/R18) | tests `test_rule02_*`, `test_rule10_*`, `test_rule14_*`, `test_rule18_*` + corpus QA |
| `indicator` | "crecimiento de Chile en N años" → PIB (R15); "pib real"/"economía creció en años" → PIB (R09) | `test_rule15_*`, `test_rule09_*` |
| `frequency` | PIB + "N años/última década" → anual (R16) | `test_rule16_*` |
| `region` | "región que más/menos creció" → `general` (R17) | `test_rule17_*` |
| NER `price` | "nominal", "precios corrientes", "PIB real" → `co` (R09) | `test_rule09_*` |
| NER `investment` | desglose grupal sin entidad explícita (R01) | `test_rule01_*` |

> 💡 **Las pruebas de reglas son un dataset etiquetado listo.** Cada `tests/test_ruleNN_*`
> contiene pares (pregunta → entidades/calc_mode esperados) curados a mano. Minarlos para
> construir el set inicial de fine-tuning y de regresión del modelo.

---

## 5. Lo que **NO** se mueve (queda como regla — política dura)

Mover esto a un modelo sería un error (no determinista, no auditable, datos-dependiente):

- **Constraints de disponibilidad:** IMACEC mensual (R03), PIB no mensual (R04). → idealmente
  una **tabla declarativa** `indicador → frecuencias válidas` en vez de regla imperativa.
- **Pisos históricos y flag `hist`:** PIB 1960 / IMACEC 1996, reescritura de período,
  `historical_floor_instruction` (R13). Aritmética + hecho de dominio.
- **Side-effects deterministas de una intención ya clasificada:** participación ⇒ `freq=a`,
  `price=co` (R10); default co/enc de precio (R09).
- **Limpieza de período bugueado** (R16) y **anclaje** IMACEC→activity (R07).
- **Aclaración geográfica Antártica/Magallanes** (R12): anotación de respuesta, rara.

Estas reglas deberían **encogerse**: una vez que el clasificador entrega la percepción con
confianza, la regla pasa de "detectar con regex + actuar" a solo "aplicar el side-effect
determinista dado el label".

---

## 6. Arquitectura objetivo (híbrido por confianza)

```
        pregunta
           │
     ┌─────▼──────┐   labels + confianza por head
     │ Clasificador│──────────────┐
     │ (intent-api)│              │
     └─────┬───────┘              │
           │ entities_normalized   │
     ┌─────▼───────────────────────▼─────┐
     │  Capa de POLÍTICA (orchestrator/rules)│
     │  • aplica constraint de dominio       │
     │  • side-effects deterministas         │
     │  • fallback SOLO si confianza < umbral │
     └─────┬─────────────────────────────────┘
           │ ResolvedEntities
        nodo DATA / ruteo
```

**Reglas de oro de la migración:**
1. **Gate por confianza:** la regla solo "corrige" al clasificador cuando la confianza del
   head < umbral (configurable por head). Por encima del umbral, se confía en el modelo.
2. **Shadow mode primero:** antes de borrar un regex, loguear *clasificador vs regla* y medir
   acuerdo sobre tráfico real / corpus QA. Borrar el regex solo cuando el head iguala/supera.
3. **Las reglas quedan como red de seguridad** durante toda la migración; se eliminan una a
   una, con su test de regresión en verde.
4. **Política nunca al modelo:** los items de §5 no se tocan.

---

## 7. Roadmap por fases

### Fase 0 — Preparación (sin tocar el modelo)
- [x] Construir **dataset de regresión** minando `tests/test_rule*` + corpus QA (`qa/`).
  → Implementado en `tools/mine_rule_tests.py` (ver §12). Pendiente: correr con
  `--import-modules` en el venv para capturar las ~200 variantes generadas y
  fusionar con el corpus QA.
- [ ] Instrumentar **shadow logging** en `ingest.py`/reglas: registrar por consulta el label
  del clasificador, la decisión de la regla, y si coinciden (para R05, R06, R10, R02…).
- [ ] Definir **umbrales de confianza** por head y exponerlos como config.
- [ ] Refactor barato: convertir R03/R04 a **tabla declarativa** de frecuencias válidas.

### Fase 1 — Quick wins de ruteo (heads nuevos de alto impacto)
- [ ] Head **`scope`** (R05) — el mayor reductor de regex.
- [ ] `intent: calendar` (R06) y `intent: greeting` (RGreet).
- [ ] Migrar overrides deterministas de `ingest.py` (calendario/desest) a consumir los heads.
- [ ] Borrar `BLOCKLIST_RE`/`ALLOWLIST_RE`/`GREETING_RE`/`INTENT_RE` cuando el shadow valide.

### Fase 2 — calc_mode y métrica
- [ ] Head **`metric_intent`/`level_query`** (§3.3): elimina `_LEVEL_HINTS_RE` y simplifica
  `_is_level_only_query`.
- [ ] Reentrenar `calc_mode`: `prev_period` (R02), `share` (R10), default-yoy regional/actividad (R14/R18).
- [ ] Encoger R02/R10/R14/R18 a solo side-effects deterministas.

### Fase 3 — indicador, frecuencia, ranking, temporal
- [ ] Reentrenar `indicator` (R09, R15) y `frequency` (R16).
- [ ] `intent: ranking` + `region=general` (R17).
- [ ] Slot **`temporal_direction`** (R13 earliest).
- [ ] Mejorar NER `price` (R09) y `investment` (R01).

### Fase 4 — Consolidación
- [ ] Eliminar reglas vacías / aliases de compat en `pipeline.py` ya no consumidos.
- [ ] Actualizar `orchestrator/classifier/README.md` (aún menciona `_classify_with_jointbert`,
  hoy `_classify_via_predict_api`) y `rules/README.md`.
- [ ] Documentar la taxonomía final de heads y la tabla `indicador → constraints`.

---

## 8. Riesgos y consideraciones

- **El modelo vive en otro repo** (`pibot-model-api`/intent-api). Cada head nuevo implica
  ciclo de **etiquetado → fine-tuning → despliegue**; más lento que editar un regex.
  Coordinar versionado del contrato `PREDICT_URL` (campos nuevos) con `classifier_agent.py`.
- **Latencia/confianza:** más heads = más salida; vigilar p95 y calibración de confianza
  (un head mal calibrado que "gana" al regex puede degradar ruteo). De ahí el gate por umbral.
- **Datos desbalanceados:** `scope_out`, `greeting`, `calendar`, `ranking` son minoritarios;
  necesitan muestreo/aumento deliberado para no colapsar al label mayoritario.
- **Regresiones silenciosas:** mantener el set de regresión (Fase 0) como gate de CI del
  modelo. No borrar un regex sin su test de regla en verde apuntando ahora al head.
- **No sobre-mover:** resistir la tentación de modelar política dura (§5). Un head que
  "aprende" que IMACEC es mensual fallará en el caso raro; la tabla declarativa no.

---

## 9. Preguntas abiertas (para iterar)

1. ¿`calendar`/`greeting`/`ranking` van en `intent`, en `macro`, o en heads dedicados?
   (afecta el esquema de `routing` y el parseo en `classifier_agent.py`).
2. ¿Unificamos `calc_mode` + nivel en un solo `metric_intent` (§3.3 opción B) o agregamos
   un booleano `wants_level` (opción A, menos disruptivo)?
3. ¿Qué umbral de confianza por head dispara el fallback a regla? ¿Global o por head?
4. ✅ **RESUELTA (§11):** la *detección* de fuera-de-alcance pasa al head `scope`,
   pero se **mantiene el nodo `scope_block` separado** (guardrail determinista) —
   NO se rutea a `fallback`. El "followup macro" (heredar indicador previo) sigue
   en `ingest.py`.
5. ¿Hay presupuesto de etiquetado para construir negativos de `scope` y minoritarios, o
   priorizamos solo R05/R06/RGreet en una primera iteración?

---

## 10. Inventario de regex y estadísticas de migración

> Esta sección audita el **código real** de `orchestrator/rules/` (no solo la
> auto-clasificación de §2.2) y cuantifica qué porción de "percepción del
> lenguaje" vive hoy en regex y debe pasar al clasificador como
> **reentrenamiento/head nuevo** (NO como regla dura).

### 10.1 Universo

- **17 reglas distintas** (18 invocaciones en `_RULES_PIPELINE` + routing).
- **~28 patrones regex** repartidos en 8 archivos de `orchestrator/rules/`.

### 10.2 Tres buckets por disposición

| Bucket | Qué es | Reglas | # |
|--------|--------|--------|---|
| **① Percepción pura** → mover 100% al clasificador, **borrar** la regla | Ruteo que el modelo decide sin política asociada | R05, R06, RGreet | **3** |
| **② Híbrido** → mover la *detección* a head/slot, **conservar** solo el side-effect determinista | El regex percibe; el resto es política dura | R02, R09, R10, R13, R14, R15, R16, R17, R18, R01 | **10** |
| **③ Política dura** → **no tocar**, idealmente tabla declarativa | Constraint de disponibilidad / aritmética / hecho de dominio | R03, R04, R07, R12 | **4** |

**Titulares (lo que SÍ es reentrenamiento del clasificador, no regla dura):**

- **13 de 17 reglas (76%)** llevan un componente de percepción que debe pasar al
  clasificador (buckets ① + ②).
- **~20 de ~28 regex (≈70%) codifican percepción del lenguaje** y son candidatos
  a desaparecer. Los ~8 restantes son aritmética/guards/política (`N_ANIOS_RE`,
  `EARLIEST_GUARD_RE`, `YEAR_WORD_RE`, alias geográfico, pisos históricos) y se
  quedan.
- Solo **4 reglas (24%) son política pura** sin nada que mover.

### 10.3 Desglose de lo movible por tipo de cambio en el modelo

| Tipo de cambio en el clasificador | Reglas | # |
|-----------------------------------|--------|---|
| **Head nuevo** (`scope`; `intent: calendar/greeting/ranking`; `metric_intent`/`level_query`) | R05, R06, RGreet, R17, R02, R14, R18 | 7 |
| **Reentrenar head existente** (`calc_mode`, `indicator`, `frequency`, `region`) | R02, R10, R09, R15, R16, R17, R14, R18 | 8 |
| **Mejorar NER / slot nuevo** (`price`, `investment`, `temporal_direction`) | R09, R01, R13 | 3 |

(Suman >13 porque varias reglas tocan más de un head — p. ej. R02 necesita
reentrenar `calc_mode` *y* un head `metric_intent`.)

### 10.4 Inventario regex → percepción → destino (anclado al código)

| Regla (archivo) | Regex hoy | Qué percibe | Destino en el clasificador | Política que queda en la regla |
|-----------------|-----------|-------------|----------------------------|--------------------------------|
| **R05** `routing.py:40` | `ALLOWLIST_RE`, `BLOCKLIST_RE` + NER nombres propios | ¿dominio PIB/IMACEC o no? | **head `scope` {in/out}** | — (followup-macro queda en `ingest.py`) |
| **R06** `routing.py:164` | `INTENT_RE` (calendario) | "¿cuándo sale el dato?" | **`intent: calendar`** | — |
| **RGreet** `routing.py:202` | `GREETING_RE` | saludo puro | **`intent: greeting`** | — |
| **R02** `seasonality.py` | `VAR_MENSUAL_RE`, `VAR_TRIMESTRAL_RE`, `YOY_KEYWORDS_RE`, `VALUE_DESEST_RE` | variación t-1 vs interanual; nivel desest. | **reentrenar `calc_mode` (prev_period)** + **`metric_intent`** | semántica t-1 ⇒ `seasonality='sa'` |
| **R09** `prices.py` | `PIB_REAL_RE`, `ECONOMY_GROWTH_RE`, `NOMINAL_RE`, `LEVEL_RE`, `YEAR_WORD_RE` | "pib real"/"economía+años"→PIB; nominal→`co` | **reentrenar `indicator`** + **NER `price`** | default `co`/`enc`; `historical_floor_instruction` |
| **R10** `contribution.py:133` | `INTENT_RE` (share, solo Path 2) | paráfrasis "cuánto pesa/participación" | **subir recall `calc_mode=share`** (borrar Path 2) | side-effects `freq='a'`, `price='co'`, `investment='general'` |
| **R13** `historical.py` | `EARLIEST_RE`, `EARLIEST_GUARD_RE` | "primer dato / desde cuándo" | **slot `temporal_direction`** | pisos 1960/1996, flag `hist`, reescritura período |
| **R15** `pib_growth.py:69` | `CRECIMIENTO_RE`, `ANIOS_RE`, `GUARD_RE` | "crecimiento de Chile en N años"→PIB | **reentrenar `indicator`** | — |
| **R16** `pib_growth.py:137` | `HORIZON_RE`, `GUARD_RE`, `N_ANIOS_RE` | horizonte plurianual→anual | **reentrenar `frequency`** | limpieza de período bugueado (aritmética) |
| **R17** `pib_regional.py:144` | `REGION_RE`, `CRECI_RE`, `COMP_RE` | "región que más/menos creció" | **reentrenar `region=general`** + **`intent: ranking`** | side-effect `indicator=pib`, `calc_mode=yoy` |
| **R14** `pib_regional.py:48` | `_LEVEL_HINTS_RE` (guard) | nivel vs variación | **head `metric_intent`/`level_query`** | default yoy regional (o subsumido en head) |
| **R18** `pib_activity.py` | `_LEVEL_HINTS_RE` (guard) | nivel vs variación | **head `metric_intent`/`level_query`** | default yoy por actividad |
| **R01** `contribution.py:32` | (sin regex; class-labels) | gap NER: `specific` sin entidad | **mejorar NER `investment`** | side-effect a `general` |
| **R03** `imacec.py` | (sin regex) | — | **NO mover** | IMACEC mensual (constraint) → tabla declarativa |
| **R04** `pib_growth.py:28` | (sin regex) | — | **NO mover** | PIB no mensual (constraint) → tabla declarativa |
| **R07** `contribution.py:98` | (sin regex) | — | **NO mover** | default `activity=imacec` (normalizer) |
| **R12** `pib_regional.py:101` | `ANTARTICA_RE`, `MAGALLANES_RE` | alias geográfico raro | **NO mover** (edge case) | nota de aclaración en respuesta |

> ⚠️ `_LEVEL_HINTS_RE` (`_shared.py:126`) es **el regex más duplicado del repo**:
> lo usan R14, R18 y `_is_level_only_query` (`_instructions.py:349`). Un solo head
> `metric_intent` lo elimina de los tres sitios a la vez. Por eso §3.3 opción B
> es la de mayor retorno.

---

## 11. Decisión de diseño: `out_of_scope` (detección vs ruteo)

> Resuelve la pregunta abierta #4 y zanja la objeción "out_of_scope debería ir
> en el clasificador y caer a `fallback`".

Hay **dos decisiones distintas**, con respuestas opuestas:

**(a) La *detección* fuera-de-alcance → SÍ debe estar en el clasificador.**
Hoy vive en `Rule05_FueraDeAlcance.BLOCKLIST_RE` (`routing.py:67`): un regex
enumerativo (`dólar|euro|ipc|tpm|ministro|presidente…`) que el propio comentario
admite existir solo para "neutralizar el sesgo del clasificador". Es percepción
pura, frágil y no generaliza → **head `scope` {in/out}** (§3.1).

**(b) Rutear `out_of_scope` a `fallback` → NO. Sería una regresión.**
Los dos nodos NO son redundantes; son ejes **ortogonales**:

| Decisión | ¿en alcance? | ¿se pudo rutear? | Nodo | Respuesta |
|----------|--------------|-------------------|------|-----------|
| `out_of_scope` → `scope_block` | **no** (detectado) | n/a | `scope_block` (`llm.py:391`) | guardrail **determinista** fijo + sugerencia |
| `fallback` | sí / indeterminado | **no** | `fallback` (`llm.py:250`) | el LLM **intenta** responder (best-effort) |

`scope_block` existe precisamente para **no** mandar la pregunta a un LLM:
emite `"Esta IA responde solamente consultas del PIB e IMACEC."` y corta. Si
ruteas una pregunta fuera de alcance ("¿a cuánto está el dólar?") a `fallback`,
le pides al modelo que conteste algo deliberadamente fuera de dominio → pierdes
el guardrail y arriesgas alucinación. `fallback` es el **default operativo**
(`ingest.py:420`; `agent_graph.py:108`) para preguntas *dentro* de alcance que
no se supieron rutear a `data`/`rag`, no un rechazo temático.

**Conclusión de diseño:** cambiar la *fuente* de la decisión (regex → head
`scope`), **manteniendo el nodo `scope_block` separado**. Detección al modelo;
respuesta-guardrail determinista a la regla. No fusionar nodos.

---

## 12. Herramienta: minado del dataset etiquetado (`tools/mine_rule_tests.py`)

Implementa la Fase 0: convierte los `tests/test_rule*` (y otros tests con casos
curados) en un dataset texto→label para fine-tuning y regresión del clasificador.

**Qué hace** (AST estático, sin importar ni ejecutar los módulos → determinista
y sin dependencias del entorno):

1. `resolved_entities` — extrae `ResolvedEntities(question=..., <inputs>)` +
   los `assert ent.<attr> == <const>` hermanos. Produce `text` + `inputs` (lo que
   entrega el clasificador hoy) + `expected` (lo que deja la regla = etiqueta
   objetivo del head).
2. `string_list` — listas ALL_CAPS de strings (p. ej. `OUT_OF_SCOPE_QUESTIONS`,
   `IN_SCOPE_QUESTIONS`, `FOLLOWUP_QUESTIONS`), etiquetadas vía `VAR_LABEL_MAP`.
3. `parametrize` — listas inline en `@pytest.mark.parametrize("question", [...])`.

Cada registro mapea sus atributos a heads del clasificador vía `ATTR_TO_HEAD`
(p. ej. `calc_mode_cls→calc_mode`, `indicator_ent→indicator`, `date_direction→
temporal_direction`).

**Uso:**

```bash
python tools/mine_rule_tests.py                 # resumen + JSONL (default)
python tools/mine_rule_tests.py --head scope    # filtra por head objetivo
python tools/mine_rule_tests.py --only-rule      # solo test_rule*.py
python tools/mine_rule_tests.py --import-modules # incluye listas generadas (_gen)
python tools/mine_rule_tests.py --stats-only     # solo resumen
```

**Cosecha actual** (modo estático, sin venv): 170 registros / 169 textos únicos
— 78 `scope`, 15 `context`, 6 `frequency`, 5 `price`, 3 `calc_mode`, 2
`investment`, y 71 sin head (listas por etiquetar). Salida en
`tools/datasets/rule_tests_mined.jsonl`.

**Limitación conocida:** las listas **generadas en runtime** (`_gen(...)` en
`test_prev_period_200_variants.py` → ~200 variantes de `calc_mode=prev_period`)
NO se capturan por AST estático. Con `--import-modules` se importan, pero
requieren el venv del proyecto (`pip install -e . pytest dateparser`); sin él,
el script degrada con gracia al modo estático.

---

### Apéndice — punteros de código
- Clasificador: `orchestrator/classifier/classifier_agent.py`, `classifier/README.md`.
- Reglas: `orchestrator/rules/` (`pipeline.py` = orden; `routing.py` = R05/R06/Greeting;
  `_shared.py` = `_LEVEL_HINTS_RE` y `ResolvedEntities`).
- Ruteo: `orchestrator/graph/nodes/ingest.py` (overrides calendario/desest, gate scope,
  `resolve_followup_route`).
- Decisión de nivel: `orchestrator/data/_instructions.py::_is_level_only_query`.
- Normalizer/heads downstream: `orchestrator/normalizer/normalizer.py`.
