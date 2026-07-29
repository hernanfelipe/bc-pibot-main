# Reglas de negocio del post-clasificador (`orchestrator/rules/`)

Este documento explica **para qué sirve cada regla**, qué **lee** (input), qué
**modifica** (output) y **en qué nodo del grafo** se ejecuta.

---

## 1. Dos categorías de reglas

| Categoría | Dónde corre | Qué hace | Módulos |
| --- | --- | --- | --- |
| **Reglas de entidad** | Nodo `classify` ([`orchestrator/rules/entity_rules.py`](entity_rules.py), vía `resolve_entities`) | Deciden lo que el usuario **no dijo**: indicador, frecuencia, estacionalidad, período. Operan sobre `Dict[str, List[str]]`. Incluyen N14, la única regla que corrige un **head** (`req_form`). | `entity_rules` |
| **Reglas de datos** | Nodo `data` ([`orchestrator/graph/nodes/data.py`](../graph/nodes/data.py), vía `apply_business_rules`) | **Mutan** el contenedor `ResolvedEntities` (indicador, frecuencia, calc_mode, período, precio…) antes de buscar la serie. | `contribution`, `seasonality`, `imacec`, `pib_growth`, `prices`, `historical`, `pib_regional`, `pib_activity`, `catalog_overrides` |

El **ruteo** del grafo no vive en este paquete: lo decide el árbol de decisión
sobre las 5 cabezas del clasificador setfit en
[`orchestrator/graph/nodes/router.py`](../graph/nodes/router.py). Las antiguas
reglas de ruteo por regex (`Rule05_FueraDeAlcance`, `Rule06_Calendario`,
`RuleGreeting`) se eliminaron junto con el nodo `intent` que las consumía.

```mermaid
flowchart LR
   NER[spans del NER] --> NRM["normalize_entities()<br/>(normalizer — traduce)"]
   NRM --> AER["apply_entity_rules()<br/>(nodo classify — defaults)"]
   AER --> PRED[entities_normalized]
   PRED --> ENT[ResolvedEntities]
   ENT --> APR["apply_business_rules()<br/>(nodo data)"]
   APR --> SRCH[búsqueda de serie<br/>BCCh / catálogo]
```

---

## 1.1 Reglas de entidad ([`entity_rules.py`](./entity_rules.py))

**Segundo pipeline, independiente de `_RULES_PIPELINE`.** Son dos pasos —primero se
**normaliza** (traducir lo que el usuario dijo: `"santiago"` → `metropolitana`), después se
aplican **estas reglas** (decidir lo que no dijo)— pero el grafo los invoca con **una sola
llamada atómica**:

```python
from orchestrator.rules import resolve_entities
resolve_entities(classification)     # <- LO ÚNICO que llama el nodo classify
```

Por dentro:

```python
translated = normalize_entities(spans)                   # orchestrator/normalizer — LOCAL
final      = apply_entity_rules(spans, translated, ctx)  # este módulo — decide los defaults
series.entities.normalized = final                       # solo el FINAL se publica
```

> **Por qué atómica.** `normalize_entities` por sí sola devuelve una cáscara: `activity` vacía
> (su vocabulario depende del indicador **final**), `indicator` vacío si el span era genérico,
> `period` como fechas sueltas en vez de rango. Si eso se publicara y las reglas fallaran, el
> nodo `data` buscaría una serie con `activity: []` — **indistinguible** de *"el usuario no
> mencionó ninguna actividad"* — y correría con basura sin poder detectarlo. Así, un fallo deja
> `normalized` **vacío**: un estado que el nodo `data` sí sabe manejar.
>
> `apply_entity_rules` sigue siendo pública y testeable con dicts planos; lo que no debe hacerse
> es llamar a `normalize_entities` sobre una clasificación real y publicar el resultado.

`ctx` es un `HeadContext`: lo que el clasificador sabe de la **pregunta** (`calc_mode`,
`req_form`, `region_label`, `investment_label`), ya resuelto a strings.

| Regla | Qué decide |
| --- | --- |
| N1 | Indicador ausente o genérico ("la economía") → se infiere de la frecuencia; sin ella, default IMACEC. |
| N2 | Estacionalidad no dicha → `sa` si `calc_mode=prev_period`, si no `nsa`. |
| N3 | El cuadro de contribuciones del PIB no tiene desglose "no minero" → se descarta la actividad. |
| N5 | "per cápita" es un modificador del **indicador** (`pib_per_capita`), no una actividad; fuerza frecuencia anual. |
| N6 | "nominal" / "precios corrientes" absorbido en otro span → `price=co`. |
| N7 | Sin indicador pero con región/inversión → PIB trimestral. |
| N8 | PIB regional → siempre serie original (`nsa`). |
| N9/N10/N12 | Cascada indicador↔frecuencia (incluida la inferencia de frecuencia desde el período). |
| N11 | "ahorro externo" es un indicador propio, no un componente del Gasto del PIB. |
| — | Resolución del período a un rango `[inicio, fin]`, con la frecuencia **final**. |

**Por qué corren acá y no en el nodo `data`, con el resto de las reglas:** el **router** lee
`entities.normalized["indicator"]` (override "primer dato") y **rag** lee las entidades para el
prompt — ambos **antes** de que el nodo `data` exista. Los defaults tienen que estar resueltos
para entonces.

> ⚠️ **Solapamiento entre capas — y el criterio de ownership.** N2↔Rule02,
> N9/N12↔Rule03/Rule04/Rule16 y N6↔Rule09 tocan las mismas variables, pero en su mayoría son
> **complementarias, no duplicadas**: las reglas de entidad deciden *lo que el usuario no dijo*
> (defaults ante ausencia de span — por eso todas chequean `has_explicit_freq` o "sin span"),
> mientras las reglas de datos corrigen *lo que dijo pero es imposible o tiene otra política*
> ("IMACEC anual" → Rule03 fuerza `m` aunque la frecuencia fue explícita; nivel regional →
> Rule09 decide el precio). Lo que sí está duplicado con drift son los **patrones léxicos**
> (p. ej. `_PRICE_NOMINAL_RE` de N6 acepta "nominalmente" y `Rule09.NOMINAL_RE` no) —
> consolidarlos en una fuente única es trabajo pendiente de bajo riesgo.
>
> La traza (§1.3) también deja ver una duplicación **interna**: N7 y N9 deciden lo mismo
> ("hay región ⇒ PIB") en dos pasos distintos, y N5 se aplica dos veces porque la cascada N9
> pisa la primera promoción. Ambas son preexistentes.

### 1.2 Dónde vive cada regla

La numeración `Nxx` viene de una auditoría vieja en la que **todas** estas reglas vivían dentro de
`normalizer.py`. Se separaron: la **traducción** (span → valor canónico) quedó en
`orchestrator/normalizer/`, y la **decisión** (lo que el usuario no dijo) vino acá. La tabla es la
ubicación **actual**, verificada contra el código:

| Regla | Qué es | Vive en |
| --- | --- | --- |
| N1 | `infer_indicator` | `rules/entity_rules.py` |
| N2 | `default_seasonality` | `rules/entity_rules.py` |
| N3 | `resolve_activity` (drop "no minero" en contribución) | `rules/entity_rules.py` |
| **N4** | `_activity_vocab` — **selección de vocabulario, no decide nada** | `normalizer/normalizer.py` |
| N5 | promoción per cápita | `rules/entity_rules.py` |
| N6 | `infer_price` | `rules/entity_rules.py` |
| N7 | región/inversión ⇒ PIB | `rules/entity_rules.py` |
| N8 | PIB regional ⇒ `nsa` | `rules/entity_rules.py` |
| N9 | cascada indicador+frecuencia | `rules/entity_rules.py` |
| N10 | frecuencia desde el período | `rules/entity_rules.py` |
| N11 | ahorro externo ⇒ indicador propio | `rules/entity_rules.py` |
| N12 | ajuste final de frecuencia | `rules/entity_rules.py` |
| ~~N13~~ | ~~`specific`→`none` si la entidad quedó vacía~~ | **ELIMINADA** — ya no tenía llamadores; el caso lo cubre `data/_instructions.py` |
| N14 | `coerce_req_form_from_period_and_frequency` | `rules/entity_rules.py` |
| **N15** | `split_conjoined` — **tokenización, no decide nada** | `normalizer/normalizer.py` |
| ~~N16~~ | ~~gate de confianza de los heads (umbral 0.65 → `"none"`)~~ | **ELIMINADA** — el label predicho se respeta tal cual; `confidence` queda solo como trazabilidad |

**N4 y N15 se quedaron en el normalizer a propósito**: no *deciden* nada. N4 elige contra qué
vocabulario matchear y N15 parte `"comercio y transporte"` en dos — son vocabulario y
tokenización. Todo lo que **rellena un hueco que el usuario dejó** está acá.

### 1.3 Traza: por qué salió lo que salió

`apply_entity_rules(raw, normalized, ctx, trace)` acepta un colector **opcional**. Cada regla que
**efectivamente cambia algo** deja una entrada, y también sale por log (`[NRULE] …`, nivel INFO).
Es el equivalente de `_trace()` / `applied_rules` que ya tenían las reglas de datos (§3).

```python
trace = []
final = apply_entity_rules({"activity": ["mineria"], "region": ["atacama"]}, normalized, ctx, trace)
# indicator=['pib'] frequency=['q'] seasonality=['nsa']
#
#   N1  sin indicador explícito -> indicator=imacec
#   N2  sin estacionalidad explícita (calc_mode=-) -> seasonality=nsa
#   N7  sin indicador + region=atacama -> indicator=pib, frequency=q
#   N9  indicador genérico + contexto regional -> indicator=pib, frequency=q
#   N8  PIB regional: el cuadro solo existe en serie original -> seasonality=nsa
```

Se lee **cronológicamente**: el valor evoluciona y cada línea dice quién lo tocó. En producción la
traza se publica en `predict_raw.interpretation.entity_rules_applied`, al lado de
`entities_normalized` — **nunca dentro** del dict de entidades, que medio grafo itera por clave.

Dos criterios al agregar un punto de traza:

1. **Trazá donde la decisión es FINAL.** `_base_entities` calcula valores intermedios que los pasos
   3–5 pueden pisar (la cascada N9 revierte la promoción per cápita de N5, por ejemplo). Trazar el
   intermedio reporta una decisión que después se descarta.
2. **Un *default* que no dispara no se traza; una *restricción* que aplica, sí — aunque el valor ya
   la cumpla.** N8 es el caso: si `calc_mode≠prev_period`, N2 ya dejó `nsa` y N8 "no cambia nada" —
   pero callarla haría creer que la estacionalidad depende del `calc_mode`, cuando el PIB regional
   **solo existe** en serie original y N8 la forzaría igual.

> Los mensajes de traza deben ser **ASCII** (van a un `logger` que puede escribir sobre un stream
> cp1252 en Windows: un `⇒` o un `∅` levantan `UnicodeEncodeError` y voltean el nodo).

---

## 2. `ResolvedEntities` (contenedor mutable)

Definido en [`_shared.py`](./_shared.py). El nodo `data` lo construye desde
`predict_raw.interpretation.entities_normalized` y las reglas lo mutan en
cadena. Campos principales:

| Campo | Significado |
| --- | --- |
| `indicator_ent` | Indicador resuelto (`pib` / `imacec`). |
| `frequency_ent` | Frecuencia (`m` mensual, `q` trimestral, `a` anual). |
| `seasonality_ent` | `sa` (desestacionalizada) / `nsa` (original). |
| `price_ent` / `price` | Precio: `co` (corrientes) / `enc` (encadenado). |
| `period_ent` | Lista de períodos solicitados. |
| `activity_ent` / `activity_cls` / `activity_cls_resolved` | Actividad económica normalizada + su clase (`specific`/`general`). |
| `region_ent` / `region_cls` | Región normalizada + su clase. |
| `investment_ent` / `investment_cls` | Componente de inversión/demanda + su clase. |
| `calc_mode_cls` | Modo de cálculo: `yoy`, `prev_period`, `original`, `contribution`, `share`. |
| `req_form_cls` | Forma de la consulta: `latest`, `point`, `range`. |
| `intent_cls` | Head `intent` del clasificador (`value`, `variation`, …); usado por `response.py`. |
| `hist` / `historical_floor_instruction` | Flag de serie histórica + nota de piso histórico. |
| `date_direction` | `earliest` cuando se pide el primer dato disponible. |
| `region_alias_note` | Aviso de alias geográfico ambiguo (ej. `antartica_standalone`). |
| `has_activity_override` / `has_investment_override` / `drop_price_filter` | Overrides del filtro de catálogo (los fijan Rule19/Rule20; `_build_search_kwargs` solo los aplica). |
| `applied_rules` | Traza acumulada de reglas aplicadas (auditoría). Una regla que **lanza** deja una entrada `ERROR` (el pipeline es fail-open y sigue con la siguiente). |

Cada regla registra su efecto con `_trace(...)`, que loguea `[RULE] CATxx …` y
agrega una entrada a `applied_rules`.

---

## 3. Orden del pipeline (`_RULES_PIPELINE`)

Definido en [`pipeline.py`](./pipeline.py). El **orden es significativo** (hay
dependencias entre reglas) y **no debe reordenarse sin tests de regresión** —
`tests/test_rules_pipeline_order.py` lo pinnea:

1. `Rule10` · detect_share_intent
2. `Rule02` · natural_freq_is_prev_period
3. `Rule02` · sa_implies_prev_period
4. `Rule01` · force_general
5. `Rule03` · force_monthly
6. `Rule15` · force_pib_for_crecimiento_anual  *(antes de Rule07/09)*
7. `Rule07` · default_activity
8. `Rule09` · assign_price
9. `Rule13` · apply_floor
10. `Rule01` · demanda_interna
11. `Rule04` · redirect_pib_monthly_to_quarterly
12. `Rule16` · force_annual_frequency  *(después de Rule04)*
13. `Rule17` · force_regional_ranking  *(antes de Rule14)*
14. `Rule14` · force_yoy
15. `Rule18` · force_yoy
16. `Rule12` · flag_antartica_standalone
17. `Rule19` · force_no_activity  *(al final: lee el indicator_ent FINAL)*
18. `Rule20` · force_own_cuadro  *(ídem)*

---

## 4. Reglas de datos (mutan `ResolvedEntities`)

### Rule01 — Contribución grupal · [`contribution.py`](./contribution.py)
- **Propósito:** cuando se pide la contribución de *grupos* ("qué actividades contribuyeron al PIB") pero el clasificador detectó una inversión *específica* sin región, abrir el desglose completo. Si la inversión es `demanda_interna`, reabrir el ranking por componentes.
- **Input:** `calc_mode_cls=='contribution'`, `investment_cls=='specific'`.
- **Output:** `activity_cls_resolved='general'` / `investment_cls='general'`.

### Rule07 — Contribución individual (default activity IMACEC) · [`contribution.py`](./contribution.py)
- **Propósito:** si el indicador es IMACEC y no se especificó actividad, fijar `activity='imacec'` para que el catálogo resuelva la serie agregada.
- **Input:** `indicator_ent=='imacec'`, `activity_ent is None`.
- **Output:** `activity_ent='imacec'`.

### Rule10 — Participaciones (share) · [`contribution.py`](./contribution.py)
- **Propósito:** detectar intención de participación ("cuánto pesa", "qué porcentaje", "participación", "peso del/en") con contexto de inversión PIB y redirigir a modo `share`.
- **Input:** `question`, `indicator_ent`, `investment_cls`/`investment_ent`.
- **Output:** `calc_mode_cls='share'`, `frequency_ent='a'`, `price_ent='co'` (y `investment_cls='general'` si era `none`).

### Rule02 — Variaciones / desestacionalizado · [`seasonality.py`](./seasonality.py)
- **Propósito:** la variación en frecuencia natural ("variación mensual" IMACEC, "variación trimestral" PIB) refiere al período anterior (t-1), no a la interanual. También: una serie `sa` con modo ambiguo implica `prev_period`.
- **Input:** `question`, `indicator_ent`, `seasonality_ent`.
- **Output:** `calc_mode_cls='prev_period'`, `seasonality_ent='sa'` (e indicador inferido del verbo).
- **Extra (ruteo):** expone `is_value_desestacionalizado(question)`, usado por el nodo `intent` para enrutar a `data` (no metodología).

### Rule03 — Validación de período IMACEC · [`imacec.py`](./imacec.py)
- **Propósito:** el IMACEC solo se publica mensualmente; corregir cualquier otra frecuencia.
- **Input:** `indicator_ent=='imacec'`, `frequency_ent != 'm'`.
- **Output:** `frequency_ent='m'`.

### Rule04 — Crecimiento PIB (no mensual) · [`pib_growth.py`](./pib_growth.py)
- **Propósito:** el PIB no se publica mensualmente; redirigir a trimestral y descartar el mes pedido.
- **Input:** `indicator_ent=='pib'`, `frequency_ent=='m'`.
- **Output:** `frequency_ent='q'`, `period_ent=[]`, `req_form_cls='latest'`.

### Rule15 — Crecimiento + años de Chile → PIB · [`pib_growth.py`](./pib_growth.py)
- **Propósito:** "crecimiento de Chile en los últimos N años" corresponde al PIB, no al IMACEC (default del normalizer). Corrige el indicador y deja que Rule16 fije la frecuencia anual.
- **Input:** `question` (verbo crecer + horizonte en años), `indicator_ent=='imacec'`, sin actividad.
- **Output:** `indicator_ent='pib'` (y `frequency_ent='a'` si quedó mensual).

### Rule16 — PIB con horizonte de años → frecuencia anual · [`pib_growth.py`](./pib_growth.py)
- **Propósito:** "PIB de los últimos N años" sin mencionar trimestre/mes ⇒ frecuencia anual. Limpia el período si el normalizer lo colapsó a un solo trimestre.
- **Input:** `indicator_ent=='pib'`, `question` con horizonte plurianual.
- **Output:** `frequency_ent='a'`; `period_ent=[]` cuando el rango plurianual quedó en un único trimestre.

### Rule09 — Niveles / nominales (precio) · [`prices.py`](./prices.py)
- **Propósito:** determinar el parámetro de precio con precedencia explícita (precio del clasificador → nominal/corriente → PIB real → nivel explícito → fallback `enc`). También desambigua "crecimiento de la economía + años" y "PIB real" hacia PIB.
- **Input:** `price_ent`, `question`.
- **Output:** `price` (y `calc_mode_cls`/`indicator_ent`/`frequency_ent` en consultas de PIB real / economía).

### Rule13 — Datos históricos (pisos por indicador) · [`historical.py`](./historical.py)
- **Propósito:** aplicar pisos históricos (PIB 1960 con flag `hist=1` si año < 1996; IMACEC 1996). Detectar intención de "primer dato disponible".
- **Input:** `indicator_ent`, `period_ent`, `question`.
- **Output:** `hist`, `period_ent` reescrito al piso, `historical_floor_instruction`, `date_direction='earliest'`.

### Rule14 — PIB regional · default YoY · [`pib_regional.py`](./pib_regional.py)
- **Propósito:** la vista canónica del PIB regional es la variación interanual. Si no hubo señal variacional y la consulta es puntual, forzar `yoy` (salvo que se pida explícitamente el nivel/monto).
- **Input:** `indicator_ent`, `region_cls`, `region_ent`, `calc_mode_cls`, `req_form_cls`, `question`.
- **Output:** `calc_mode_cls='yoy'`.

### Rule12 — PIB regional · alias geográfico Antártica · [`pib_regional.py`](./pib_regional.py)
- **Propósito:** "La Antártica" no es región propia (es parte de Magallanes, Región XII). Si el usuario dijo "antártica" sin "magallanes", marcar la respuesta para aclararlo.
- **Input:** `region_ent`, `question`.
- **Output:** `region_alias_note='antartica_standalone'` (propagado a `response.py`).

### Rule17 — PIB regional · ranking (más/menos creció) · [`pib_regional.py`](./pib_regional.py)
- **Propósito:** "qué región creció más/menos" no nombra una región pero implica el cuadro regional. Forzar el contexto regional para no caer al PIB nacional.
- **Input:** `question` con "región" + comparativo de crecimiento.
- **Output:** `region_cls='general'`, `indicator_ent='pib'`, `calc_mode_cls='yoy'`.

### Rule18 — PIB por actividad · default YoY (no regional) · [`pib_activity.py`](./pib_activity.py)
- **Propósito:** análogo a Rule14 pero para PIB por *actividad* sin región ("cuál es el PIB minero"). La interpretación natural es la variación interanual, salvo hint de nivel.
- **Input:** `indicator_ent=='pib'`, `activity_cls=='specific'`, `region_cls != 'specific'`, `calc_mode_cls=='original'`, `req_form_cls in {point, latest, range}`, sin hints léxicos de nivel.
- **Output:** `calc_mode_cls='yoy'`.

### Rule19 — Per cápita · cuadro sin desglose por actividad · [`catalog_overrides.py`](./catalog_overrides.py)
- **Propósito:** per cápita es un modificador del indicador, no una actividad: los cuadros per cápita tienen `has_activity=0`. El clasificador puede etiquetar "per cápita" como actividad specific (`has_activity=1`), lo que impediría el match. Corría inline en `data.py::_build_search_kwargs` (sin traza).
- **Input:** `indicator_ent=='pib_per_capita'`.
- **Output:** `has_activity_override=0`.

### Rule20 — Ahorro externo · cuadro propio (CCNN2018_M3) · [`catalog_overrides.py`](./catalog_overrides.py)
- **Propósito:** ahorro externo es un indicador propio, no un componente del Gasto del PIB; su cuadro tiene `has_investment=0` y su serie solo existe a precios corrientes (Rule09 pone `enc` por defecto en consultas bare y dejaría la búsqueda sin match, por eso se retira el filtro de `price`). Corría inline en `data.py` (sin traza).
- **Input:** `indicator_ent ∈ {'ahorro_externo', 'ahorro_externo_pib'}`.
- **Output:** `has_investment_override=0`, `drop_price_filter=True`.

---

## 5. ¿Y las reglas de ruteo?

Ya no existen en este paquete. `Rule05_FueraDeAlcance`, `Rule06_Calendario` y
`RuleGreeting` (regex sobre la pregunta) fueron reemplazadas por el **árbol de
decisión** sobre las 5 cabezas binarias del clasificador setfit
(`macro`/`scope`/`data`/`metodologia`/`calendario`) que vive en
[`orchestrator/graph/nodes/router.py`](../graph/nodes/router.py), y se
eliminaron junto con el nodo `intent` que las consumía. La política de alcance
sobrevive como blocklist del nodo fallback y texto del system prompt (ver
`docs/REGLAS_FUERA_DE_RULES.md`, §6.1 y §6.6).

---

## 6. Huecos de numeración (Rule08 / Rule11)

Las categorías **08** y **11** no existen como clase: son huecos históricos de
la numeración original. **No renumerar** las reglas existentes para no romper la
trazabilidad de `CATxx` en logs y tests.

---

## 7. Mapa de módulos

| Módulo | Contenido |
| --- | --- |
| [`entity_rules.py`](./entity_rules.py) | `HeadContext`, `apply_entity_rules` (N1–N12). **Pipeline aparte**: corre en el nodo `classify`, no en `data`. Ver §1.1. |
| [`_shared.py`](./_shared.py) | `ResolvedEntities`, helpers (`_ensure_text`, `_extract_year`…), `_trace`, hints de actividad, `_LEVEL_HINTS_RE`, logger. |
| [`contribution.py`](./contribution.py) | Rule01, Rule07, Rule10. |
| [`seasonality.py`](./seasonality.py) | Rule02. |
| [`imacec.py`](./imacec.py) | Rule03. |
| [`pib_growth.py`](./pib_growth.py) | Rule04, Rule15, Rule16. |
| [`prices.py`](./prices.py) | Rule09. |
| [`historical.py`](./historical.py) | Rule13. |
| [`pib_regional.py`](./pib_regional.py) | Rule12, Rule14, Rule17. |
| [`pib_activity.py`](./pib_activity.py) | Rule18. |
| [`catalog_overrides.py`](./catalog_overrides.py) | Rule19, Rule20 (overrides del filtro de catálogo). |
| [`pipeline.py`](./pipeline.py) | `_RULES_PIPELINE`, `apply_business_rules`. |
| [`__init__.py`](./__init__.py) | API pública (`__all__`). |

### Contrato de símbolos
`tools/check_files_rules.py` valida que la API pública del paquete (entradas de
los dos pipelines + clases de reglas) exista antes de promover el código; ante
cualquier renombrado, sincronizar con ese validador.

---

## 8. Cómo agregar o modificar una regla

1. Edita el módulo de la familia correspondiente (o crea uno nuevo si es una familia distinta).
2. Si la regla muta entidades, agrégala a `_RULES_PIPELINE` en la **posición correcta** (respeta las dependencias anotadas).
3. Usa `_trace(ent, CAT, nombre, mensaje)` para dejar traza auditable.
4. Si expones un símbolo público nuevo, añádelo a `__all__` en `__init__.py` y a `tools/check_files_rules.py`.
5. Agrega/actualiza tests en `tests/` (p. ej. `test_rule10_participaciones.py`) y, si la regla entra al pipeline, actualiza el orden esperado en `tests/test_rules_pipeline_order.py`.

## Documentación relacionada
- [README del orquestador](../README.md)
- [README del clasificador](../classifier/README.md)
- [README del nodo de datos](../data/README.md)
- [Reglas de negocio (visión de flujo)](../../docs/BUSINESS_RULES_README.md)
- [Reglas fuera de este paquete (inventario + plan de migración)](../../docs/REGLAS_FUERA_DE_RULES.md)
