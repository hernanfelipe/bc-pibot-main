# 03 · Reglas de negocio del post-clasificador (`orchestrator/rules/`)

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [02 · Clasificación y ruteo](02-clasificacion-y-ruteo.md) · Siguiente: [04 · Nodo DATA](04-nodo-data.md)

Entre el clasificador y la consulta de datos hay una capa de **política de dominio determinista**: reglas que corrigen, completan y restringen las entidades según el conocimiento duro del negocio (el IMACEC es mensual, el PIB parte en 1960, participaciones se miran en anual a precios corrientes, etc.). Este documento es la referencia completa de esa capa.

| Archivos que cubre | Rol |
|---|---|
| `orchestrator/rules/_shared.py` | `ResolvedEntities`, `norm`, `_trace`/`ntrace` y helpers comunes |
| `orchestrator/rules/_lexicon.py` | Regex compartidos (única fuente léxica de ambas capas de reglas) |
| `orchestrator/rules/pipeline.py` | Orden de ejecución (`_RULES_PIPELINE`) + `apply_business_rules` |
| `orchestrator/rules/calc_mode.py`, `indicator.py`, `activity.py`, `prices.py`, `regional.py`, `historical.py`, `catalog_overrides.py` | Reglas de datos: **funciones planas** agrupadas por el campo que deciden |

El paquete reemplaza al antiguo monolito `rules/post_classifier.py` (refactor commit `0358514`). El principio rector, formalizado en [`docs/PLAN_CLASIFICADOR_Y_REGLAS.md`](../PLAN_CLASIFICADOR_Y_REGLAS.md): **percepción → clasificador, política → reglas**.

---

## 1. `ResolvedEntities`: el contenedor mutable

Todas las reglas de datos operan mutando una única dataclass (`_shared.py:42-98`):

```python
@dataclass
class ResolvedEntities:
    # Entidades normalizadas (del NER + normalizer)
    indicator_ent, seasonality_ent, frequency_ent, activity_ent,
    region_ent, investment_ent, price_ent: Optional[str]
    period_ent: List[Any]                       # rango [inicio, fin] o []

    # Heads del clasificador
    calc_mode_cls, activity_cls, activity_cls_resolved,
    region_cls, investment_cls, req_form_cls: Any
    intent_cls: Any            # head "intent" (value/variation/share/...) — señal
                               # SEMÁNTICA de nivel usada por _is_level_only_query

    # Salidas de las reglas
    price: Optional[str]                        # co | enc (CAT09)
    hist: Optional[int]                         # flag cuadro histórico (CAT13)
    historical_floor_instruction: Optional[str] # instrucción system para el LLM
    date_direction: Optional[str]               # "earliest" (primer dato disponible)
    region_alias_note: Optional[str]            # "antartica_standalone"
    has_activity_override: Optional[int]        # override del filtro (CAT19)
    has_investment_override: Optional[int]      # override del filtro (CAT20)
    drop_price_filter: bool                     # retira price de los kwargs (CAT20)
    question: Optional[str]                     # texto original (para regex léxicas)
    applied_rules: List[Dict]                   # traza de reglas aplicadas
```

Cada regla que dispara registra su traza con `_trace(ent, "CATxx", nombre, mensaje)` (`_shared.py`): loguea `[RULE] CATxx nombre | detalle` **y** apila `{category, name, trace}` en `ent.applied_rules` — de modo que la respuesta final lleva en `data_classification` la lista exacta de reglas que la moldearon (auditable en tests y QA).

Léxico compartido relevante: `LEVEL_HINTS_RE` (`_lexicon.py`) detecta que el usuario pide explícitamente **nivel/monto** ("monto", "valor en pesos", "miles de millones", "a cuánto asciende") — es la guarda que impide que CAT14 fuerce `yoy` cuando el usuario sí quería el nivel. Todos los regex sobre el texto viven en `_lexicon.py`, compartidos entre las reglas de entidad (`Nx`) y las de datos (`CATxx`).

---

## 2. El pipeline: orden histórico intocable

`apply_business_rules(ent)` ejecuta las 17 entradas de `_RULES_PIPELINE` en orden, con try/except por regla: un error en una regla se loguea, deja una entrada `ERROR` en `ent.applied_rules` y no aborta el resto. El comentario del módulo es explícito: **NO reordenar sin tests de regresión** — hay dependencias implícitas (p. ej. CAT15 debe correr antes que CAT07/09; CAT16 después de CAT04; CAT17 antes de CAT14; CAT19/CAT20 al final porque leen el `indicator_ent` final) — y `tests/test_rules_pipeline_order.py` pinnea el orden.

```mermaid
flowchart TD
    A[ResolvedEntities pre-reglas] --> R10["1. CAT10 detect_share_intent\n'cuánto pesa X' → share + freq=a + price=co"]
    R10 --> R2a["2. CAT02 natural_freq_is_prev_period\n'variación mensual/trimestral' → prev_period + sa"]
    R2a --> R2b["3. CAT02 sa_implies_prev_period\nsa + calc_mode ambiguo → prev_period"]
    R2b --> R1a["4. CAT01 contribution_force_general\ncontribución con investment specific vacío → activity general"]
    R1a --> R3["5. CAT03 imacec_force_monthly\nIMACEC → frequency=m"]
    R3 --> R15["6. CAT15 disambiguate_growth_to_pib\ncrecimiento+años / economía / pib real → pib"]
    R15 --> R7["7. CAT07 imacec_default_activity\nIMACEC sin actividad → activity=imacec"]
    R7 --> R9["8. CAT09 assign_price\nprecedencia de price co/enc"]
    R9 --> R13["9. CAT13 apply_historical_floor\npisos 1960/1996, flag hist, earliest"]
    R13 --> R1b["10. CAT01 contribution_demanda_interna\ninvestment=demanda_interna → general"]
    R1b --> R4["11. CAT04 pib_monthly_to_quarterly\npib+m → q + latest"]
    R4 --> R16["12. CAT16 pib_annual_horizon\nhorizonte plurianual → freq=a"]
    R16 --> R17["13. CAT17 pib_regional_ranking\n'región que más/menos creció' → region=general+yoy"]
    R17 --> R14["14. CAT14 default_yoy\nPIB regional / por actividad → yoy"]
    R14 --> R12["15. CAT12 antartica_standalone\nnota de alias geográfico"]
    R12 --> R19["16. CAT19 per_capita_cuadro\nhas_activity_override=0"]
    R19 --> R20["17. CAT20 ahorro_externo_cuadro\nhas_investment_override=0 + sin filtro price"]
    R20 --> Z[ResolvedEntities post-reglas\n→ búsqueda en data_store]
```

Quién lo invoca: el nodo DATA, inmediatamente después de extraer las entidades del estado (`orchestrator/graph/nodes/data.py:323`).

---

## 3. Ficha por regla (reglas de datos)

Formato: **Trigger** (condiciones AND) → **Efecto**. Todas las citas de comportamiento provienen del código fuente indicado.

### CAT10 — `detect_share_intent` (`calc_mode.py`)
- **Trigger** (dos caminos, ambos exigen `indicator ∈ {pib, vacío}` — IMACEC no tiene series de participación):
  - *Path 1*: el clasificador ya entregó `calc_mode='share'` (cubre paráfrasis: "proporción", "qué fracción").
  - *Path 2* (fallback léxico): regex `SHARE_INTENT_RE` ("cuánto pesa", "qué porcentaje", "participación", "peso del/en") **y** contexto de inversión (`investment_cls ∈ {specific, general}` o `investment_ent` presente).
- **Efecto**: `calc_mode='share'`, `frequency='a'`, `price='co'`; si `investment_cls='none'` → `'general'`. (Las participaciones del BCCh se publican como % del PIB anual a precios corrientes.)

### CAT02 — variaciones / desestacionalizado (`calc_mode.py`)
Dos reglas de datos:
- **`natural_freq_is_prev_period`**: si la pregunta pide "variación mensual" (IMACEC) o "variación trimestral" (PIB) **sin** keywords interanuales (`YOY_KEYWORDS_RE`: "interanual", "12 meses", "mismo período del año…") y `calc_mode ∉ {contribution, share, prev_period}` → `calc_mode='prev_period'`, `seasonality='sa'`, y si faltaba indicador lo infiere del verbo (mensual→imacec, trimestral→pib). Racional: la "variación mensual/trimestral" en frecuencia natural es contra t-1 sobre la serie desestacionalizada, no la interanual.
- **`sa_implies_prev_period`**: serie ya `sa` + `calc_mode ∈ {vacío, original}` + sin keywords yoy → `calc_mode='prev_period'` (la vista canónica de una serie SA es su variación marginal).

> El ex-predicado de ruteo `is_value_desestacionalizado` (regex `VALUE_DESEST_RE`)
> fue eliminado: el caso "valor desestacionalizado del X" lo rutea la cabeza
> `data` del clasificador setfit, y su resolución a `prev_period+sa` la cubren
> las dos reglas de arriba (validado por `tests/test_prev_period_200_variants.py`).

### CAT01 — contribución grupal (`activity.py`)
- **`contribution_force_general`** — Trigger: `calc_mode='contribution'` + `investment_cls='specific'` + `investment_ent` vacío + sin región. El clasificador marcó inversión específica pero no extrajo cuál ⇒ la pregunta es realmente de contribución grupal. Efecto: `activity_cls_resolved='general'` (abre el desglose completo).
- **`contribution_demanda_interna`** — Trigger: `calc_mode='contribution'` + `investment_ent='demanda_interna'`. Efecto: `investment_cls='general'` (la demanda interna se responde con el ranking de sus componentes).

### CAT03 — `imacec_force_monthly` (`indicator.py`)
- **Trigger**: `indicator='imacec'` y `frequency≠'m'`. **Efecto**: `frequency='m'`. El IMACEC solo se publica mensual.

### CAT15 — `disambiguate_growth_to_pib` (`indicator.py`)
Fusión de la antigua Rule15 con las dos desambiguaciones que vivían dentro de Rule09. Tres formulaciones donde el indicador correcto es el PIB, con guard común de mes/trimestre (`MES_O_TRIMESTRE_RE`):
- *"crecimiento/variación de la **economía**" + años* → `indicator='pib'`, `frequency='a'` (y limpia `activity='imacec'` heredada). Aplica sin importar el indicador actual.
- *"**PIB real**" clasificado como IMACEC* → `indicator='pib'`, frecuencia `a`/`q` según mencione años. (El precio y la instrucción de salida de "pib real" siguen siendo política de CAT09.)
- *"crecimiento de Chile en N años" genérico* → solo corrige el default IMACEC del normalizador sin actividad específica: `indicator='pib'`; si la frecuencia heredada era `m`, pasa a `a`. Debe correr **antes** de CAT07/CAT09.

### CAT07 — `imacec_default_activity` (`activity.py`)
- **Trigger**: `indicator='imacec'` y `activity_ent is None`. **Efecto**: `activity_ent='imacec'` (la serie agregada del cuadro IMACEC se identifica con esa etiqueta en el catálogo).

### CAT09 — `assign_price` (`prices.py`)
Resuelve el eje de **valoración** (`price`) con precedencia explícita — única responsabilidad (las desambiguaciones de indicador se movieron a CAT15):
- (1) precio explícito del clasificador (`price_ent ∈ {co, enc}`) se respeta; (2) "nominal"/"precios corrientes" (`NOMINAL_RE`) o "PIB real" → `price='co'` (para PIB real además `calc_mode='original'` + instrucción de salida que obliga a reportar nivel, no variación; regional no-pib-real → `'enc'`, sin cuadro nominal); (3) consulta de nivel explícita (`LEVEL_RE`) → `'co'` (regional `'enc'`) + `calc_mode='original'`; (4) fallback → `'enc'` (volumen encadenado, la vista real por defecto).

### CAT13 — `apply_historical_floor` (`historical.py`)
Disponibilidad histórica por indicador:
- *Intención "primer dato disponible"* (declarativa: head `req_form='earliest'`) → `date_direction='earliest'` + defaults earliest por indicador/estacionalidad, y termina (la instrucción dedicada del nodo DATA se encarga, ver [04 §5](04-nodo-data.md#5-instrucciones-dinámicas-de-sistema)).
- *IMACEC*: piso **1996** (series empalmadas). Si el período pedido es anterior, se reescribe al piso y se genera `historical_floor_instruction` para que el LLM lo explicite. `hist=0` siempre.
- *PIB*: piso **1960**; `hist=1` si el año pedido < 1996 (selecciona el cuadro "histórico" en el data_store). Excepción BUG-B1: PIB **regional** no tiene cuadro histórico ⇒ `region_cls='specific'` fuerza `hist=0`.

### CAT04 — `pib_monthly_to_quarterly` (`indicator.py`)
- **Trigger**: `indicator='pib'` + `frequency='m'`. **Efecto**: `frequency='q'`, `req_form='latest'`, `period=[]`. El PIB no existe mensual; se descarta el mes pedido y se responde el último trimestre.

### CAT16 — `pib_annual_horizon` (`indicator.py`)
- **Trigger**: `indicator='pib'` + horizonte plurianual en el texto (`HORIZONTE_PLURIANUAL_RE`: "N años", "últimos años", "última década") + sin mención de mes/trimestre.
- **Efecto**: `frequency='a'`; además **limpia el período bugueado** del normalizador: si el usuario pidió ≥2 años pero `period_ent` cubre menos años que eso (p. ej. "últimos 10" resuelto como un solo trimestre), lo vacía para que el nodo DATA use el rango por defecto.

### CAT17 — `pib_regional_ranking` (`regional.py`)
- **Trigger**: pregunta que combina "región" + comparativo (más/menos/mayor/menor) + "creci…", **sin** región específica ya resuelta (ese caso lo maneja CAT14).
- **Efecto**: `indicator='pib'`, `region_cls='general'`, `calc_mode='yoy'` (si no era ya yoy/prev_period). Garantiza que "¿qué región creció menos?" caiga en el cuadro regional y no en el PIB nacional.

### CAT14 — `default_yoy` (`calc_mode.py`)
Fusión de las antiguas Rule14 (regional) y Rule18 (actividad): misma cadena de guardas, ramas excluyentes.
- **Guardas comunes** (AND): `indicator='pib'`, `calc_mode='original'` (sin señal variacional), `req_form ∈ {point, latest, range}`, **sin** hints léxicos de nivel (`LEVEL_HINTS_RE`).
- **Rama regional**: `region_cls='specific'` con `region_ent` resuelta → `calc_mode='yoy'` (traza `pib_regional_default_yoy`). La convención canónica del cuadro PIB Regional del BCCh es la variación interanual; sin esta regla, "¿cuál es el PIB de Ñuble?" devolvería el monto en miles de millones.
- **Rama actividad** (no regional): `activity_cls='specific'` + `activity_ent`, `region_cls≠'specific'` → `calc_mode='yoy'` (traza `pib_activity_default_yoy`). Además de la semántica, evita un problema real de selección: la familia de cuadros de *nivel* organiza las series distinto y "pib minero" podía resolver a "pib no minero".

### CAT12 — `antartica_standalone` (`regional.py`)
- **Trigger**: `region_ent='magallanes'` (el normalizador mapea "antártica"→"magallanes") pero el texto menciona "antártica" **sin** "magallanes".
- **Efecto**: `region_alias_note='antartica_standalone'` — no cambia datos; el nodo DATA inyecta una aclaración ("La Antártica es parte de la Región de Magallanes y de la Antártica Chilena") vía `_build_region_alias_note_instruction`.

### CAT19 — `per_capita_cuadro` (`catalog_overrides.py`)
- **Trigger**: `indicator_ent='pib_per_capita'`.
- **Efecto**: `has_activity_override=0`. Los cuadros per cápita (nacional y regional) no se desglosan por actividad; el clasificador puede etiquetar "per cápita" como actividad specific (`has_activity=1`), lo que impediría el match con el cuadro. Migrada desde `data.py::_build_search_kwargs` (donde corría inline, sin traza).

### CAT20 — `ahorro_externo_cuadro` (`catalog_overrides.py`)
- **Trigger**: `indicator_ent ∈ {'ahorro_externo', 'ahorro_externo_pib'}`.
- **Efecto**: `has_investment_override=0` + `drop_price_filter=True`. Ahorro externo es un indicador propio (cuadro CCNN2018_M3), no un componente del Gasto del PIB; su serie solo existe a precios corrientes, y CAT09 fija `price='enc'` por defecto en consultas bare — el filtro de `price` se retira para no dejar la búsqueda sin match. Migrada desde `data.py` (inline, sin traza).

---

## 4. Reglas de ruteo — ELIMINADAS (reemplazadas por el router de árbol)

> **Estado actual:** `Rule05_FueraDeAlcance`, `Rule06_Calendario` y `RuleGreeting`
> fueron **eliminadas** junto con `orchestrator/rules/routing.py` y los aliases
> planos de `pipeline.py` que las sostenían (nada del camino de decisión las
> consumía desde la llegada del router de árbol). El ruteo lo decide el árbol de
> `graph/nodes/router.py` sobre las 5 cabezas del clasificador setfit (ver
> [02 §3](02-clasificacion-y-ruteo.md#3-nodo-router-el-árbol-de-decisión)):
> saludos/off-topic → cabeza `macro`; fuera-de-alcance → cabeza `scope`;
> calendario → cabeza `calendario` (ruteo e inyección). La política de alcance
> sobrevive como blocklist del nodo fallback y texto del system prompt.

Las reglas de **negocio** (CAT01–CAT20) siguen plenamente vigentes: operan
*después* del ruteo, dentro del nodo DATA.

---

## 5. Contrato de símbolos

Los aliases planos históricos de `pipeline.py` (regex `_CALENDAR_INTENT_RE`,
predicados `_is_*`, wrappers `_rule_*`) fueron eliminados junto con las reglas
de ruteo, y las clases `RuleXX_*` se convirtieron en **funciones planas**
agrupadas por el campo que deciden. `tools/check_files_rules.py` valida la API
pública viva del paquete (entradas de los dos pipelines + funciones-regla
enchufadas a `_RULES_PIPELINE`; debe quedar 2/2 tras cualquier refactor), y
`tests/test_rules_pipeline_order.py` pinnea el orden de `_RULES_PIPELINE`.

`orchestrator/graph/nodes/ingest.py` **ya no** importa nada de este paquete (el nodo intent que consumía los gates fue eliminado).

## Documentos relacionados

- [04 · Nodo DATA](04-nodo-data.md) — consumidor de `ResolvedEntities` post-reglas.
- READMEs existentes: [`orchestrator/rules/README.md`](../../orchestrator/rules/README.md) (guía del paquete), [`docs/BUSINESS_RULES_README.md`](../BUSINESS_RULES_README.md) (visión histórica), [`docs/PLAN_CLASIFICADOR_Y_REGLAS.md`](../PLAN_CLASIFICADOR_Y_REGLAS.md) (plan de evolución).
- Tests representativos: `tests/test_rule01_contribution.py`, `tests/test_rule10_participaciones.py`, `tests/test_tree_router.py` (árbol de ruteo), `tests/test_out_of_scope_gate.py` (nodos guardrail + sanitizador), `tests/test_imacec_serie_selection.py`.
