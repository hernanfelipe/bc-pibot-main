# PLAN — Corrección consultas de HISTORIA del PIBot

> Entregable pedido: `fix/PLAN_01_HISTORIA.md`. En plan mode solo puedo editar este archivo, así que
> **el paso 0 de la ejecución es copiar este contenido a `fix/PLAN_01_HISTORIA.md`.**

## Context

`fix/FIXED.xlsx` documenta 10 consultas de HISTORIA con respuesta incorrecta. El diagnóstico
(código leído, no supuesto) muestra que **no es un problema, son tres causas raíz independientes**:

| # | Consulta | Causa raíz |
|---|---|---|
| 3,5,6,7,8,10 | "desde cuándo se publica X", "cuáles compilaciones" | **A · Footer duplicado + falta el enlace al cuadro** |
| 2,4,9 | "cuándo se publicó el primer PIB", "PIB más antiguo", "cuántas compilaciones" | **B · Ruteo: van a DATA (cifras) en vez de respuesta metodológica** |
| 1 | "cuál fue el primer PIB" → 12,3% vs 12,2% | **C · Dato desactualizado en `data_store` (NO es bug de código)** |

Resultado buscado: respuestas breves de historia con **un solo** enlace al cuadro correcto de la BDE,
sin doble referencia, sin tocar el clasificador ni la base vectorial.

### Decisiones tomadas (confirmadas contigo)
- **Sin cifras** en las respuestas de historia metodológica (literal a la columna RESPUESTA ESPERADA).
- Footer se suprime **cuando la respuesta ya contiene un enlace** (regla general, no solo historia).
- Mecanismo: **respuesta determinista en código** (predecible y testeable; no depende del LLM).

---

## Causa A — Footer de metodología duplicado

`orchestrator/graph/nodes/llm.py:236-239` (`make_rag_node`) concatena SIEMPRE el footer
`_build_methodology_footer(...)`, con solo 3 guards (footer vacío / error de generación / footer ya presente).
Ninguno contempla "la respuesta ya trae un enlace".

Ojo: hay que suprimir en **dos** puntos, si no el footer igual llega al cliente por streaming:
```python
result["output"] = f"{current_output}{footer}"   # línea 238
_emit_stream_chunk(footer, writer)               # línea 239
```
No existe utilidad genérica para detectar URLs (los regex de `llm.py:26-59` son específicos de calendario) → hay que crearla.

## Causa B — El override "earliest" manda consultas metodológicas a DATA

`orchestrator/graph/nodes/ingest.py:333-343`: si `intent ∈ {method, other}` + `req_form == "earliest"` +
indicador pib/imacec → fuerza `intent = "value"` → nodo DATA (respuesta con cifras).
Única válvula: `_is_calendar_intent`, cuyo regex exige `se publica` y **no matchea `se publicó`**
(`rules/post_classifier.py:570-579`). Por eso:
- fila 2 ("cuándo se **publicó** el primer pib") y fila 4 ("PIB más antiguo") → DATA.
- fila 9 ("**cuántas** compilaciones") → el clasificador la etiqueta `value` → DATA → el LLM contó las
  series del cuadro y respondió "5 compilaciones". No existe ningún regex de "compilaciones" en el repo.

## Causa C — 12,3% vs 12,2% NO se arregla con código

Verificado en `orchestrator/memory/data_store/gasto_del_producto_interno_bruto_informacion_historica_a_precios_corrientes_anual_desde_1960_A.json`:
serie `F032.PIB.FLU.N.CLP.HIST.Z.Z.0.A`, **rango 1960→2015** (el cuadro BDE llega a 2025).
1960 = 4.381696 · 1961 = 4.918944 → `(4.918944/4.381696-1)*100 = 12.261188` → redondeo a 1 decimal = **12,3**.
El cálculo y el redondeo son correctos; **el dato de origen es de un vintage antiguo**. El cuadro
`CCNN_HIST18_CORR` publica la serie nominal empalmada referencia 2018, que da 12,2. Esa serie anual
1960-2025 **no está en `data_store`** (la `EP18` nominal solo existe trimestral desde 1996).

→ Requiere **re-ingesta de la serie correcta**, no un cambio de código. Se deja como fase aparte.
(No afecta la base vectorial: `data_store`/`catalog.json` son de series, no de RAG.)

---

## Solución propuesta

**3 archivos existentes modificados + 1 archivo de tests.** Sin archivos nuevos de lógica, sin tocar el
clasificador, sin tocar la base vectorial.

> Por qué 3 y no 1: la lógica de respuestas vive toda en `post_classifier.py` (como pediste), pero esa
> capa solo muta entidades — no tiene acceso al grafo. Reencaminar la consulta ocurre necesariamente en
> `ingest.py` (donde se calcula `normalized_intent`) y emitir el texto en `llm.py` (nodo RAG). Son los
> dos puntos de integración mínimos: **2 llamadas** a funciones de `post_classifier`.

### 1. MOD `rules/post_classifier.py` — toda la lógica de historia (fuente única)
Nueva clase `Rule19_HistoriaPublicacion` siguiendo **exactamente** el patrón de `Rule06_Calendario`
(líneas 564-601: `CAT`, regex de clase, classmethod `is_*_intent`):
- **URLs de cuadro** (constantes de clase): `CCNN_HIST18_CORR/637854521469707003` (PIB, inversión,
  demanda interna, exportaciones/importaciones), `CCNN_HIST18_PPAG/637854522309509846` (ahorro),
  `https://si3.bcentral.cl/siete/` (compilaciones). Ya validadas en `tests/test_earliest_reference_url.py`.
- **Tabla concepto → (etiqueta, año inicio, url)**: pib/imacec/inversión(FBCF)/demanda interna/ahorro/
  exportaciones-importaciones. IMACEC entra con piso 1996 y su propio cuadro.
- **`COMPILACIONES = [1977, 1986, 1996, 2003, 2008, 2013, 2018]`**.
- **`is_history_method_intent(q)`** — 3 disparadores acotados:
  - A: `(desde\s+cu[aá]ndo|desde\s+qu[eé]\s+a[nñ]o|cu[aá]ndo).*se\s+public[ao'oó]` → filas 2,3,5,6,7,8
  - B: `m[aá]s\s+antiguo` **y NO** `valor|cifra|cu[aá]nto` → fila 4
  - C: `compilaci[oó]n(?:es)?\s+de\s+referencia` → filas 9,10
- **`build_answer(q) -> Optional[str]`**: devuelve el texto final (frase + enlace) o `None`.
- **Alias al final del módulo** (bloque de líneas 1470-1503, junto a `_CALENDAR_INTENT_RE`):
  `_is_history_method_intent = Rule19_HistoriaPublicacion.is_history_method_intent` y
  `_build_history_answer = Rule19_HistoriaPublicacion.build_answer`.
  Verificado: `tools/check_files_rules.py` no fija una lista de reglas, así que agregar una no lo rompe.

> Redacción: las respuestas esperadas del xlsx tienen redundancias ("puedes encontrar sus valores … los
> pueden encontrar") y un typo ("La ahorro"). Se redacta en español correcto **preservando el contenido
> y el enlace exacto**.

### 2. MOD `orchestrator/graph/nodes/ingest.py` — un solo bloque nuevo (3 líneas)
Importar `_is_history_method_intent` junto a `_is_calendar_intent` (línea 26) e insertar **después** de
la línea 343 (después del override earliest, para que gane sobre él):
```python
if _is_history_method_intent(question):
    normalized_intent = "method"     # → route_decision = "rag"
```
Esto reencamina filas 2, 4 y 9 sin tocar el clasificador. Las filas 3,5,6,7,8,10 ya llegan a RAG.

### 3. MOD `orchestrator/graph/nodes/llm.py` — dos cambios en `make_rag_node`
- **Short-circuit determinista** antes de `_run_llm` (línea 230): si `_build_history_answer(question)`
  devuelve texto → emitir ese texto y retornar. **No llama al LLM y no agrega footer** ⇒ cumple el
  requisito 3 por construcción.
- **Guard de footer** (línea 237): añadir 4ª condición `not _contains_link(current_output)`, con un
  `_CONTAINS_LINK_RE` nuevo (markdown `[x](http…)` o URL cruda) junto a los regex de las líneas 26-59.
  Regla general pedida: si la respuesta ya trae enlace, no se agrega el bloque "Para mayor información…".

### 4. NUEVO `tests/test_history_answers.py` — pruebas unitarias (requisito 4)
Siguiendo las convenciones de `tests/test_earliest_reference_url.py` (parametrize + ids, sin mockear el
modelo ML) y `tests/test_rag_sources_footer.py` (adapter falso + writer que captura chunks):
- **Positivos con paráfrasis** (que la pregunta se pueda hacer de otra forma): p.ej. "¿en qué año se
  publicó el primer PIB?", "¿desde qué año se publica el PIB?", "¿desde cuándo se publica la FBCF?",
  "¿qué compilaciones de referencia hay?", "¿cuántas compilaciones de referencia existen?".
  Assert: contiene el año correcto, contiene la URL correcta, y **contiene exactamente 1 URL**.
- **Ahorro → PPAG**: assert que usa `CCNN_HIST18_PPAG`, no `CORR`.
- **Negativos (regresión, deben seguir en DATA)**: "cuál fue el primer PIB", "cuál es el valor del imacec
  más antiguo", "desde cuándo hay datos disponibles del imacec en la serie histórica",
  "desde qué fecha está disponible el imacec" → `is_history_method_question(...) is False`.
- **Footer**: respuesta con enlace ⇒ sin bloque "Para mayor información"; respuesta sin enlace ⇒ footer
  se mantiene (protege el contrato vigente de `test_rag_sources_footer.py`).

### 5. Fase de datos — fila 1 · 12,3 → 12,2  ✅ EJECUTADA

**Causa raíz confirmada (dos problemas encadenados):**

1. **Vintage equivocado.** El cuadro `CCNN_HIST18_CORR` publica la serie nominal **empalmada
   referencia 2018** (`…HIST18…`). El catálogo apuntaba al vintage antiguo (`…HIST…`, 1960-2015).
   La API confirma que `F032.PIB.FLU.N.CLP.HIST.Z.Z.0.A` da 12,2612 → 12,3, mientras
   `F032.PIB.FLU.N.CLP.HIST18.Z.Z.0.A` da 12,1709 → **12,2**, idéntico a la BDE.
2. **Redondeo que destruía cifras significativas.** `ingest_series.py::rnd()` redondeaba a 6
   DECIMALES fijos. Los niveles HIST18 de 1960 son diminutos (FBCF = 0,000697655): al dejarlos en
   0,000698 y derivar las variaciones desde el valor ya almacenado, el yoy se desplazaba ±0,1 pp
   (FBCF 1961 daba 16,0 en vez de 16,1). Ahora, para |v| < 1 se redondea a 6 CIFRAS
   SIGNIFICATIVAS; valores ≥ 1 (la mayoría del catálogo) no cambian.

**Resultado:** las 6 series del cuadro coinciden **0/16 diferencias** con la BDE (1961-1976), los
niveles calzan (2010: 110.778 · 2013: 137.309 · 2015: 158.623) y la serie llega a **2025** (antes 2015).
Se agregó "Resto demanda interna" (`F033.DIR…HIST18`), la 6ª serie del cuadro que faltaba.
Se quitaron `CTO`/`CPR`/`COG`: no existen en HIST18 y nunca ingestaron.
`PIB` se mantiene como `series[0]` porque el sistema asume que la primera serie es el agregado.

---

## Riesgos y mitigación
- **Sobre-captura del regex** (el riesgo real): "más antiguo" también aparece en consultas del QA que
  **deben** seguir dando cifras ("cuál es el *valor* del imacec más antiguo"). Mitigado con el excluyente
  `valor|cifra|cuánto` y con tests negativos explícitos.
- **`tools/qa_post_classifier_diff.py:123`** replica el ruteo (`Rule06_Calendario.is_calendar_intent`) para
  su simulación. Es una herramienta de QA local (sin trackear), no producción: si se quiere que su
  simulación siga fiel, agregarle la nueva regla. Opcional, no bloquea.
- **Filas 1 vs 4 casi idénticas** ("primer PIB" → cifras; "PIB más antiguo" → metodológica). Es lo que
  especifica el xlsx; queda cubierto por tests en ambos sentidos.
- **Footer**: el guard general podría quitar el footer en consultas donde el LLM cite una URL cualquiera.
  Es exactamente la regla pedida; si se prefiere acotar, basta restringir el regex a `si3.bcentral.cl`.
- **Calendario**: `_strip_calendar_from_body` corre ANTES del footer, así que el body queda sin enlace y
  el footer de calendario se mantiene → `tests/test_calendar_injection.py` no se ve afectado.

### 6. Formato de montos — UN decimal siempre  ✅ EJECUTADA

`0,00463221 miles de millones de pesos` era ilegible. Reglas nuevas:

- **Todo monto se reporta con UN (1) decimal aproximado** (`339.977,7`, no `339.978` ni
  `339.977,710113`). Antes `_format_level_value` redondeaba a entero, lo que además anulaba
  los montos pequeños (el PIB de 1960 quedaba en `0`).
- **Si el monto es < 1 en la unidad del cuadro, se baja de escala**: `0,00463221 miles de
  millones de pesos` → **`4,6 millones de pesos`** (×1.000). Nunca `0,0`.
- Nuevo helper `format_money_amount(value, unit)` en `orchestrator/data/_helpers.py`
  (fuente única, junto a `unit_from_cuadro_name`, que se movió allí desde `_prefetch.py`).
- Se inyecta `value_formateado="4,6 millones de pesos"` en el ancla de `earliest`
  (`_instructions.py`) para que el LLM copie el texto ya formateado en vez del crudo, y se
  agregó la regla general al `SYSTEM_PROMPT` (`_prompt.py`).
- **Renombrado del cuadro**: el nombre no incluía la unidad, así que no era detectable.
  Ahora es `…, anual desde 1960 (miles de millones de pesos)`, igual que el título de la BDE.
  Cambia el slug → el archivo del data_store se renombró y **se eliminó el antiguo** (si no,
  quedarían dos cuadros compitiendo por el mismo match).
- Excepción existente: PIB per cápita se sigue reportando sin decimales.

---

## Reconstrucción del contenedor

**Solo hay que reconstruir `backend`.** Según `docker-compose.yml`:

| Cambio | ¿Va en la imagen? | ¿Rebuild? |
|---|---|---|
| `rules/post_classifier.py` | sí (`COPY rules/`) | **sí** |
| `orchestrator/**` (nodos, `_helpers`, `_instructions`, `_prefetch`, `_prompt`, `catalog/`) | sí (`COPY orchestrator/`) | **sí** |
| `orchestrator/memory/data_store/*.json` | **no** — montado como volumen `:ro` | **no** (ya está en vivo) |
| Frontend | sin cambios | **no** |

`backend/Dockerfile.dev` copia `config.py registry.py backend/ orchestrator/ rules/ usrfb/`; el
`data_store` se monta desde el host (`./orchestrator/memory/data_store:/app/…:ro`), por eso el
dato corregido ya se ve sin reconstruir, pero el código nuevo **no**.

```bash
cd bc-pibot-main
docker compose build backend
docker compose up -d backend
# verificar
docker compose logs -f backend | head -30
curl -s http://localhost:8512/api/health
```

Postgres y Redis viven en el repo `bc-pibot-db` (red externa `bc-pibot-db-main_default`) y no
se tocan. El frontend tampoco.

> Nota: hasta reconstruir, el servicio sigue respondiendo con el código antiguo — se nota
> porque "desde cuándo se publica el PIB" mantiene el footer duplicado y "cuántas
> compilaciones" responde contando las series del cuadro.

---

## RESULTADO FINAL (desplegado y validado)

Backend reconstruido y en servicio; código nuevo confirmado dentro del contenedor
(`Rule19_HistoriaPublicacion` y `format_money_amount` presentes, health `ok`).

| Fila | Consulta | Resultado |
|---|---|---|
| 1 | Cual fué el primer PIB | ✅ `0,005 miles de millones de pesos corrientes` + **12,2%** |
| 2 | Cuando se publico el primer pib | ✅ texto literal + URL `CCNN_HIST18_CORR` |
| 3 | Desde cuando se publica el PIB | ✅ ídem |
| 4 | Cual es el PIB mas antiguo | ✅ ídem |
| 5 | …la inversión en Chile | ✅ texto literal + URL `CCNN_HIST18_CORR` |
| 6 | …la demanda interna | ✅ ídem |
| 7 | …el ahorro | ✅ texto literal + URL **`CCNN_HIST18_PPAG`** |
| 8 | …las exportaciones o importaciones | ✅ ídem `CCNN_HIST18_CORR` |
| 9 | Cuantas compilaciones de referencia… | ✅ las 7 compilaciones + `si3.bcentral.cl/siete/` |
| 10 | Cuales compilaciones de referencia… | ✅ ídem |

**10/10.** Todas con **una sola referencia** (sin el bloque "Para mayor información…").
Las filas 2-10 son textualmente idénticas a la columna RESPUESTA ESPERADA (salvo dos
erratas del original que no se replican: la cláusula duplicada y "La ahorro").

Respuesta final de la fila 1, en el formato validado:
```
En 1960, el primer PIB anual disponible fue de 0,005 miles de millones de pesos corrientes.

La primera variación interanual disponible corresponde a 1961, cuando el PIB registró una
variación de **12,2%** respecto al mismo período del año anterior.

Puedes profundizar revisando la evolución histórica del PIB desde ese primer año disponible
hacia los siguientes.

**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)](…)
```

### Reglas de formato numérico (estado final)
| Tipo de cifra | Regla | Ejemplo |
|---|---|---|
| `value_formateado` (inyectado) | copiar literal, autoridad máxima | `0,005 miles de millones de pesos` |
| Dinero ≥ 1 | 1 decimal, unidad del cuadro | `339.977,7` |
| Dinero < 1 | decimales hasta la 1ª cifra significativa | `0,005` (nunca `0,0`) |
| **Índices (IMACEC)** | 2 decimales | `42,49` |
| Porcentajes / contribuciones | 1 decimal | `12,2%` |
| PIB per cápita | sin decimales | `17.298` |

### Suites
- Unitarias: **68 failed / 648 passed** → mismas 68 fallas pre-existentes de la línea base.
- Integración contra el contenedor: **11/11**.

---

## Verificación
```bash
cd bc-pibot-main
uv run pytest tests/test_history_answers.py -v          # nuevas
uv run pytest tests/test_rag_sources_footer.py tests/test_calendar_injection.py -v   # no regresión footer
uv run pytest tests/test_earliest_pib_imacec.py tests/test_earliest_reference_url.py \
              tests/test_hist_filter_logic.py tests/test_historical_pib_range.py -v  # no regresión historia
uv run pytest tests/ -q                                  # suite completa
```
End-to-end (con servicio arriba): correr las 10 consultas de `fix/FIXED.xlsx` y comparar contra la
columna RESPUESTA ESPERADA; verificar **una sola** referencia por respuesta.

## Pasos de ejecución
0. Copiar este documento a `fix/PLAN_01_HISTORIA.md`.
1. `rules/post_classifier.py`: agregar `Rule19_HistoriaPublicacion` (tabla + regex + builder) y sus 2 alias.
2. `orchestrator/graph/nodes/ingest.py`: import + override → `method` (tras línea 343).
3. `orchestrator/graph/nodes/llm.py`: short-circuit determinista + guard de footer con enlace.
4. Crear `tests/test_history_answers.py`.
5. Correr la verificación de arriba.
6. (Aparte, con aprobación) Fase de datos para la fila 1.

### Archivos tocados (resumen)
| Archivo | Acción |
|---|---|
| `rules/post_classifier.py` | MOD — toda la lógica de respuestas de historia |
| `orchestrator/graph/nodes/ingest.py` | MOD — 3 líneas de ruteo |
| `orchestrator/graph/nodes/llm.py` | MOD — short-circuit + guard de footer |
| `tests/test_history_answers.py` | NUEVO — solo pruebas (requisito 4) |
