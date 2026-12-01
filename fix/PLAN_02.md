# PLAN 02 — Corrección consultas `fix/FIXED_2.xlsx` (plan por pregunta)

> Al ejecutar, **paso 0**: volcar este contenido a `fix/PLAN_02.md` (el archivo ya existe con la
> versión narrativa; se reemplaza por esta versión en tabla).

## Context

`fix/FIXED_2.xlsx` documenta 5 consultas con respuesta incorrecta. El diagnóstico se hizo contra
el servicio en vivo y los logs del contenedor. Son **3 problemas independientes**: ahorro externo
(3 preguntas), velocidad regional (1) y PIB comunal (1).

**Decisión tomada (tu indicación):** para ahorro externo **nunca se entrega un porcentaje ni una
variación** — siempre el **nivel en pesos a precios corrientes**, sin importar cómo se formule la
pregunta. El cuadro al que rutea hoy es el correcto; lo que cambia es la métrica reportada.

---

## Plan por pregunta

| # | Pregunta | Estado hoy | Causa raíz | Plan a ejecutar |
|---|---|---|---|---|
| **1** | `cual fue el ahorro externo en terminos del pib primer trimestre 2026` | ❌ entrega **−1,9%** | El NER co-emite `investment=ahorro_externo` + `indicator=pib`; `normalizer.py:680-686` mapea esa co-ocurrencia al indicador `ahorro_externo_pib` (cuadro "% del PIB") y se reporta el % en vez del nivel | **PLAN-A · Ahorro externo siempre en nivel.** En `Rule20`: si `indicator_ent ∈ {ahorro_externo, ahorro_externo_pib}` → forzar `indicator_ent='ahorro_externo'`, `calc_mode_cls='original'`, `price_ent='co'`, y fijar `answer_note` con la redacción exacta: *"el ahorro externo a precios corrientes registró un nivel de \<valor\> miles de millones de pesos"*. **Prohibido reportar % o variación.** |
| **2** | `ahorro externo a precios corrientes primer trimestre 2026` | ✅ correcta (`−1.700`) | — (es la respuesta de referencia) | **PLAN-A · Ahorro externo siempre en nivel.** Misma regla que #1. Aquí no cambia la salida: el objetivo es **protegerla con test de regresión** para que las otras dos converjan a esta forma y esta no se degrade. |
| **3** | `cual fue el ahorro externo del primer trimestre 2026` | ❌ entrega `−1.699,8` y redacta *"fue de"* | **No es bug de ruteo ni de datos**: el level-prefetch **sí se dispara** (log `level_prefetch_injected series_id=F033.AEX.FLU.N.CLP.EP18.0.T`), pero inyecta el registro crudo y el LLM redacta y redondea libre | **PLAN-A · Ahorro externo siempre en nivel.** Misma regla que #1: el `answer_note` fija la redacción y el monto se entrega ya formateado, eliminando la variabilidad del LLM. |
| **4** | `La velocidad del PIB de Atacama?` | ❌ entrega **−6,6%** como si fuera velocidad | Verificado sobre `data_store`: **0 cuadros regionales con `seasonality=sa`**. La "velocidad" (variación desestacionalizada) **no existe a nivel regional**. El clasificador mapea "velocidad"→`calc_mode=prev_period` y se reporta la variación **NSA**, contaminada por estacionalidad | **PLAN-B · Sin velocidad regional.** En `Rule20`: si `indicator=pib` + `region_cls='specific'` + (`calc_mode='prev_period'` o el texto trae "velocidad") → fijar `calc_mode_cls='yoy'` y `answer_note`: *"No existe PIB regional desestacionalizado; la velocidad solo se publica a nivel nacional. Indícalo explícitamente y reporta la variación respecto al mismo período del año anterior."* Aplica a **cualquier región**. |
| **5** | `PIB de melipilla` | ❌ entrega **−0,5%** (valor nacional) rotulado *"PIB de Melipilla"* | `REGION_TERMS` (`_vocab.py:199`) tiene las 16 regiones y **ninguna comuna**. El clasificador da `region_cls='specific'` pero `region_ent=None` → la búsqueda va con `has_region=1` **sin filtro de región** → toma `matches[0]`/`series[0]` arbitrarios y el LLM los rotula "Melipilla". Es una respuesta **engañosa**, no incompleta | **PLAN-C · Comuna/ciudad → región.** Disparador = **la combinación de la clasificación**: `region_cls=='specific'` **y** `region_ent is None` (el clasificador detectó un territorio que **no** es una de las 16 regiones). Con esa señal se busca el texto contra la tabla fija `_COMUNA_A_REGION` definida en `post_classifier.py`: si hay match → `region_ent=<región>` + `answer_note` (no hay PIB comunal, se reporta el de su región); si **no** hay match → `region_cls='none'` + `answer_note` que impide atribuir la cifra a ese territorio. Ver detalle abajo. |

---

## Implementación — 2 archivos de código + 1 de tests

Reutiliza el patrón ya probado en el FIX 1: una regla en `post_classifier.py` fija un campo en
`ResolvedEntities`, y ese campo se inyecta verbatim como instrucción de sistema.

### 1. `rules/post_classifier.py`
- **Campo nuevo** en `ResolvedEntities`: `answer_note: Optional[str] = None`
  (análogo a `historical_floor_instruction`, línea 121).
- **Clase nueva** `Rule20_CoberturaTerritorialYMetrica`, con el patrón de
  `Rule19_HistoriaPublicacion` (CAT, regex de clase, classmethods), registrada en
  `_RULES_PIPELINE` y con su alias en el bloque backward-compat. Contiene PLAN-A, PLAN-B y
  PLAN-C.

#### PLAN-C en detalle — la señal es la combinación de la clasificación
El clasificador **no se toca**. Se aprovecha una combinación que hoy queda sin cubrir y que es
justamente la firma de "territorio sub-regional":

```python
# Rule20.resolve_territorio(ent)
region_cls  = 'specific'   # el clasificador SÍ detectó un territorio…
region_ent  = None         # …pero NO es ninguna de las 16 regiones  → comuna o ciudad
```

Con esa señal (y solo con ella) se consulta la **tabla fija** definida en el propio
`post_classifier.py`:

```python
_COMUNA_A_REGION: Dict[str, str] = {
    # Región Metropolitana
    "melipilla": "metropolitana", "puente alto": "metropolitana",
    "maipu": "metropolitana", "santiago": "metropolitana", "las condes": "metropolitana", …
    # Valparaíso
    "viña del mar": "valparaiso", "valparaiso": "valparaiso", "quilpue": "valparaiso", …
    # O'Higgins
    "rancagua": "ohiggins", "san fernando": "ohiggins", …
    # … capitales regionales + comunas/ciudades de mayor consulta de las 16 regiones
}
```

Dos ramas, ambas deterministas:

| Caso | Acción | Resultado |
|---|---|---|
| **Comuna/ciudad en la tabla** (`melipilla`) | `region_ent='metropolitana'` + `answer_note` | Responde el **PIB de la Región Metropolitana** e indica que no existe PIB comunal y que Melipilla pertenece a esa región |
| **Territorio NO en la tabla** | `region_cls='none'` + `answer_note` | Evita el bug de raíz: sin `region_ent`, la búsqueda ya no arrastra `has_region=1` sin filtro. Responde el agregado **rotulado como nacional** y aclara que no hay PIB comunal ni por ciudad para ese territorio |

> Esto elimina el riesgo de cobertura: la tabla da la respuesta **precisa** para las comunas
> conocidas, y el disparador por sí solo **impide la respuesta engañosa** para las 346 comunas
> que no estén en ella. Ampliar la tabla es agregar una línea.

**Prioridad ante homónimos** (Antofagasta, Valparaíso, Los Ríos son comuna *y* región): la rama
solo se activa cuando `region_ent is None`, es decir cuando el normalizador **ya descartó** que
sea una región. Por construcción, el match de región siempre gana.

### 2. `orchestrator/data/response.py` — 2 líneas
Junto al bloque existente de `historical_floor_instruction` (líneas 489-491):
```python
answer_note = entities_ctx.get("answer_note")
if answer_note:
    messages.append({"role": "system", "content": answer_note})
```
No se toca `_instructions.py` ni `_prompt.py`.

### 3. `tests/test_cobertura_territorial.py` (nuevo)
Convenciones de `tests/test_history_answers.py` (parametrize + ids, `ResolvedEntities` a mano,
sin mockear el modelo ML):

| Grupo | Casos |
|---|---|
| PLAN-A | las 3 preguntas de ahorro externo + paráfrasis ("ahorro externo del último trimestre", "cuánto fue el ahorro externo") → `indicator_ent='ahorro_externo'`, `calc_mode_cls='original'`, `answer_note` presente |
| PLAN-B | "velocidad del PIB de Atacama", "velocidad del pib del biobío", "variación desestacionalizada del pib de los lagos" → `calc_mode_cls='yoy'` + `answer_note` |
| PLAN-C · en tabla | "PIB de Melipilla", "pib de puente alto", "pib de viña del mar", "producto interno bruto de rancagua" → `region_ent` correcto + `answer_note` menciona comuna y región |
| PLAN-C · fuera de tabla | comuna inexistente/no mapeada con `region_cls='specific'` + `region_ent=None` → `region_cls='none'` + `answer_note`; **nunca** se rotula la cifra con ese territorio |
| **Negativos** | "PIB de la región de Atacama" y "pib de antofagasta" (homónimo que SÍ resuelve a región → `region_ent` presente, la rama no se activa) · "velocidad del PIB" (nacional, sin región) · "cuál es el PIB" → **ninguna** nota activada |

---

## Decisión menor ya aplicada
**Redondeo del monto.** El valor real es `−1.699,751322`. El xlsx espera `−1.700`; la regla del
FIX 1 (1 decimal para dinero) daría `−1.699,8`. Se adopta **sin decimales para montos ≥ 1.000**,
que es lo que muestra el xlsx y evita ruido en miles de millones. Si prefieres mantener 1 decimal,
es un cambio de una línea.

## Riesgos
- **Cobertura de comunas**: Chile tiene 346 y la tabla cubrirá las más consultadas. **Mitigado por
  diseño**: el disparador (`region_cls='specific'` + `region_ent=None`) actúa aunque la comuna no
  esté en la tabla, así que ninguna queda con la respuesta engañosa actual — solo pierden la
  precisión regional. Ampliar la tabla es agregar una línea.
- **Homónimos comuna/región** (Antofagasta, Valparaíso, Los Ríos): resuelto por construcción — la
  rama solo corre cuando `region_ent is None`, es decir cuando ya se descartó que sea región.
- **`calc_mode` forzado a `yoy`** en velocidad regional cambia la cifra principal → cubierto con
  tests negativos para no afectar consultas regionales normales.
- **Timeout del clasificador (10 s)**: durante el diagnóstico la pregunta #1 cayó a `fallback` por
  este timeout, no por lógica. Es **preexistente y ajeno a este fix**, pero enmascara resultados
  en las validaciones; conviene revisarlo aparte.

---

## RESULTADO FINAL — ejecutado, desplegado y validado

Backend reconstruido y en servicio (`Rule20` y `answer_note` confirmados dentro de la imagen,
health `ok`).

### Las 5 consultas de `FIXED_2.xlsx` — **5/5**

| # | Consulta | Respuesta desplegada |
|---|---|---|
| 1 | ahorro externo **en términos del PIB** | ✅ `…el ahorro externo a precios corrientes registró un nivel de **-1.700** miles de millones de pesos.` — ya no entrega el −1,9% |
| 2 | ahorro externo **a precios corrientes** | ✅ idéntica (era la referencia; se mantiene) |
| 3 | ahorro externo (sin calificar) | ✅ **converge** a la misma forma que #2 (antes `−1.699,8` y *"fue de"*) |
| 4 | velocidad del PIB de Atacama | ✅ *"Para Atacama no existe una 'velocidad' desestacionalizada del PIB regional; la referencia disponible es la variación respecto al mismo período del año anterior"* + **10,5%** interanual |
| 5 | PIB de Melipilla | ✅ *"no existe PIB comunal para Melipilla; el Banco Central publica la cifra de la Región Metropolitana de Santiago, a la que pertenece esa comuna"* + **1,0%** de la RM |

### Regresión
| Suite | Resultado |
|---|---|
| `tests/test_cobertura_territorial.py` (nuevo) | **35/35** |
| Regresión FIX 1 (historia, earliest, niveles, hist) | **113/113** |
| Suite unitaria completa | **68 failed / 683 passed** → mismas 68 fallas preexistentes de la línea base |
| Integración contra el contenedor | **11/11** |
| Las **10** consultas de `FIXED.xlsx` (FIX 1) en el servicio | **10/10** — sin afectar |

### Test existente actualizado
`tests/test_ahorro_externo_routing.py::test_v2_en_terminos_del_pib_selects_pct_series` fijaba el
comportamiento **anterior** (`en términos del PIB` → serie de % del PIB, −1,92%). Se renombró a
`test_v2_en_terminos_del_pib_tambien_reporta_nivel_en_pesos` y se invirtió, documentando en el
docstring que es un **cambio de decisión de negocio** de `FIXED_2.xlsx`, no una corrección de bug.

### Nota operacional
Durante la validación, la consulta #1 cayó a `fallback` en varios intentos por un **timeout de
10 s del clasificador** (`ERROR al clasificar | error=timed out`); las demás clasifican en
0,8-0,9 s. Es **preexistente y ajeno a este fix**, pero afecta de forma intermitente a las
consultas más largas y conviene revisarlo por separado. Al reintentar, la respuesta es correcta.

---

## Verificación
```bash
cd bc-pibot-main

# 1. Tests nuevos
.venv/bin/python -m pytest tests/test_cobertura_territorial.py -v

# 2. REGRESIÓN DEL FIX 1 (requisito 3): las 10 consultas de historia no deben verse afectadas
.venv/bin/python -m pytest tests/test_history_answers.py tests/test_earliest_pib_imacec.py \
       tests/test_nivel_pib_nacional_regional.py tests/test_hist_filter_logic.py \
       tests/test_earliest_reference_url.py -q -m "not integration"

# 3. Suite completa → mantener la línea base 68 failed / 648 passed
.venv/bin/python -m pytest tests/ -q --continue-on-collection-errors -m "not integration"

# 4. Desplegar y validar end-to-end
docker compose build backend && docker compose up -d backend
.venv/bin/python -m pytest tests/test_earliest_pib_imacec.py -q -m integration   # 11/11
# + las 5 consultas de FIXED_2.xlsx y las 10 de FIXED.xlsx contra el servicio
```

## Pasos
1. Volcar este plan a `fix/PLAN_02.md`.
2. `rules/post_classifier.py`: `answer_note` + `Rule20_CoberturaTerritorialYMetrica` (PLAN-A/B/C).
3. `orchestrator/data/response.py`: inyectar `answer_note` (2 líneas).
4. `tests/test_cobertura_territorial.py`.
5. Verificación 1-3 (incluida la regresión del FIX 1).
6. `docker compose build backend && docker compose up -d backend`.
7. Validar las 5 consultas de `FIXED_2.xlsx` **y** las 10 de `FIXED.xlsx` en el servicio.
8. Registrar el resultado en `fix/PLAN_02.md`.

### Archivos a modificar
| Archivo | Acción |
|---|---|
| `rules/post_classifier.py` | `answer_note` + `Rule20_CoberturaTerritorialYMetrica` |
| `orchestrator/data/response.py` | Inyección de `answer_note` (2 líneas) |
| `tests/test_cobertura_territorial.py` | **Nuevo** — solo pruebas |

> No se toca el clasificador, ni `normalizer/_vocab.py`, ni la base vectorial, ni el `data_store`
> (los datos de los 3 casos ya están correctamente ingestados).
