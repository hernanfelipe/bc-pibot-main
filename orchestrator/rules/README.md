# Reglas de negocio del post-clasificador (`orchestrator/rules/`)

Paquete modular que reemplaza al antiguo monolito `rules/post_classifier.py`.
Contiene **todas las reglas de negocio** que ajustan la interpretación de una
pregunta económica *después* de la clasificación y *antes* de consultar las
series del BCCh.

Este documento explica **para qué sirve cada regla**, qué **lee** (input), qué
**modifica** (output) y **en qué nodo del grafo** se ejecuta.

---

## 1. Dos categorías de reglas

| Categoría | Dónde corre | Qué hace | Módulos |
| --- | --- | --- | --- |
| **Reglas de datos** | Nodo `data` ([`orchestrator/graph/nodes/data.py`](../graph/nodes/data.py), vía `apply_business_rules`) | **Mutan** el contenedor `ResolvedEntities` (indicador, frecuencia, calc_mode, período, precio…) antes de buscar la serie. | `contribution`, `seasonality`, `imacec`, `pib_growth`, `prices`, `historical`, `pib_regional`, `pib_activity` |
| **Reglas de ruteo** | Nodo `intent` ([`orchestrator/graph/nodes/ingest.py`](../graph/nodes/ingest.py)) | **No mutan** entidades: devuelven un booleano que decide a qué nodo va el grafo (`data` / `rag` / `fallback` / `greeting` / `scope_block`). | `routing` |

```mermaid
flowchart LR
   PRED[predict_raw<br/>entities_normalized] --> ENT[ResolvedEntities]
   ENT --> APR["apply_business_rules()<br/>(nodo data)"]
   APR --> SRCH[búsqueda de serie<br/>BCCh / catálogo]
   Q[pregunta] --> RT["reglas de ruteo<br/>(nodo intent)"]
   RT -->|bool| DEC{route_decision}
```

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
| `applied_rules` | Traza acumulada de reglas aplicadas (auditoría). |

Cada regla registra su efecto con `_trace(...)`, que loguea `[RULE] CATxx …` y
agrega una entrada a `applied_rules`.

---

## 3. Orden del pipeline (`_RULES_PIPELINE`)

Definido en [`pipeline.py`](./pipeline.py). El **orden es significativo** (hay
dependencias entre reglas) y **no debe reordenarse sin tests de regresión**:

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

> Las reglas de **ruteo** (`Rule05`, `Rule06`, `RuleGreeting`) **no** están en
> este pipeline: las invoca directamente el nodo `intent` mediante los
> predicados `_is_out_of_scope`, `_is_calendar_intent`, `_is_greeting`.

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

---

## 5. Reglas de ruteo (devuelven `bool`) · [`routing.py`](./routing.py)

Estas reglas **no mutan** `ResolvedEntities`; el nodo `intent` las consume para
decidir el ruteo del grafo.

### Rule05 — Fuera de alcance
- **Propósito:** bloquear preguntas que no son sobre PIB/IMACEC (→ nodo `scope_block`).
- **Lógica (en orden):** 1) calendario PIB/IMACEC → en alcance; 2) NER detectó actividad/región/inversión → en alcance; 3) NER detectó persona/organización/lugar → fuera; 4) followup con indicador previo PIB/IMACEC → en alcance; 5) allowlist textual → en alcance; 6) indicador normalizado en {pib, imacec} → en alcance; 7) en caso contrario → fuera. Una blocklist textual (dólar, TPM, IPC, inflación, nombres propios…) tiene precedencia y bloquea siempre.
- **Input:** `question`, `current_norm`, `prev_indicator`, `context_label`.
- **Output:** `bool` (`True` = bloquear).

### Rule06 — Calendario de publicación
- **Propósito:** detectar intención de calendario/fechas de publicación. El nodo `intent` fuerza `intent='method'` para enviar la consulta al RAG de calendario.
- **Input:** `question`.
- **Output:** `bool`.

### RuleGreeting — Saludos
- **Propósito:** detectar saludos puros ("hola", "buenos días") → nodo `greeting`.
- **Input:** `question`.
- **Output:** `bool`.

---

## 6. Huecos de numeración (Rule08 / Rule11)

Las categorías **08** y **11** no existen como clase: son huecos históricos de
la numeración original. **No renumerar** las reglas existentes para no romper la
trazabilidad de `CATxx` en logs y tests.

---

## 7. Mapa de módulos

| Módulo | Contenido |
| --- | --- |
| [`_shared.py`](./_shared.py) | `ResolvedEntities`, helpers (`_ensure_text`, `_extract_year`…), `_trace`, hints de actividad, `_LEVEL_HINTS_RE`, logger. |
| [`contribution.py`](./contribution.py) | Rule01, Rule07, Rule10. |
| [`seasonality.py`](./seasonality.py) | Rule02. |
| [`imacec.py`](./imacec.py) | Rule03. |
| [`pib_growth.py`](./pib_growth.py) | Rule04, Rule15, Rule16. |
| [`prices.py`](./prices.py) | Rule09. |
| [`historical.py`](./historical.py) | Rule13. |
| [`pib_regional.py`](./pib_regional.py) | Rule12, Rule14, Rule17. |
| [`pib_activity.py`](./pib_activity.py) | Rule18. |
| [`routing.py`](./routing.py) | Rule05, Rule06, RuleGreeting. |
| [`pipeline.py`](./pipeline.py) | `_RULES_PIPELINE`, `apply_business_rules`, aliases planos de compatibilidad. |
| [`__init__.py`](./__init__.py) | API pública (`__all__`). |

### Aliases de compatibilidad
`pipeline.py` reexpone, a nivel de módulo, los regex (`_CALENDAR_INTENT_RE`,
`_VALUE_DESEST_RE`, `_GREETING_RE`, `_OUT_OF_SCOPE_ALLOWLIST_RE`, …), los
predicados de ruteo (`_is_calendar_intent`, `_is_out_of_scope`, `_is_greeting`,
`_is_value_desestacionalizado`) y wrappers `_rule_*`. Los consumen
`orchestrator.graph.nodes.ingest` y `tools/check_files_rules.py`; ante cualquier
renombrado, sincronizar con ese validador de contrato.

---

## 8. Cómo agregar o modificar una regla

1. Edita el módulo de la familia correspondiente (o crea uno nuevo si es una familia distinta).
2. Si la regla muta entidades, agrégala a `_RULES_PIPELINE` en la **posición correcta** (respeta las dependencias anotadas).
3. Usa `_trace(ent, CAT, nombre, mensaje)` para dejar traza auditable.
4. Si expones un símbolo público nuevo, añádelo a `__all__` en `__init__.py` y a `tools/check_files_rules.py`.
5. Agrega/actualiza tests en `tests/` (p. ej. `test_rule10_participaciones.py`, `test_followup_routing.py`).

## Documentación relacionada
- [README del orquestador](../README.md)
- [README del clasificador](../classifier/README.md)
- [README del nodo de datos](../data/README.md)
- [Reglas de negocio (visión de flujo)](../../docs/BUSINESS_RULES_README.md)
- [Reglas fuera de este paquete (inventario + plan de migración)](../../docs/REGLAS_FUERA_DE_RULES.md)
