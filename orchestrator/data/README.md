# orchestrator/data — Nodo DATA (PIBot)

Genera respuestas en streaming sobre series del **Banco Central de Chile (BDE)**
usando OpenAI function calling. El LLM no recibe la serie entera como contexto;
en cambio, llama herramientas que filtran y devuelven exactamente los registros
relevantes para la pregunta.

---

## Índice

1. [Arquitectura general](#1-arquitectura-general)
2. [Módulos](#2-módulos)
3. [Herramientas (TOOLS)](#3-herramientas-tools)
   - [list_series](#31-list_series)
   - [get_series_data](#32-get_series_data)
   - [search_periods](#33-search_periods)
   - [rank_series](#34-rank_series)
   - [get_extrema](#35-get_extrema)
   - [get_metadata](#36-get_metadata)
4. [Guía de selección de herramienta](#4-guía-de-selección-de-herramienta)
5. [Flujo de streaming](#5-flujo-de-streaming)
6. [Prefetch determinista](#6-prefetch-determinista)
7. [Instrucciones dinámicas](#7-instrucciones-dinámicas)
8. [Exportación XLSX y marcadores CSV](#8-exportación-xlsx-y-marcadores-csv)
9. [Convención de porcentajes](#9-convención-de-porcentajes)
10. [Cómo extender](#10-cómo-extender)

---

## 1. Arquitectura general

```
Usuario
  │
  ▼
response.py  ──────────────────────────────────────────────────────────────────
  │  stream_data_response(payload)
  │
  ├─► _prompt.py         → SYSTEM_PROMPT + _build_initial_messages()
  ├─► _instructions.py   → 21 instrucciones dinámicas inyectadas como system msgs
  ├─► _prefetch.py       → prefetch determinista (nivel / participación)
  │
  │   Loop OpenAI function calling (hasta MAX_TOOL_LOOPS=16)
  │     │
  │     ├─► LLM genera tool_call
  │     │     │
  │     │     └─► _tools.py: handle_tool_call(name, args, observations)
  │     │           ├─ list_series
  │     │           ├─ get_series_data   ← filtra por período/rango/últimos N
  │     │           ├─ search_periods    ← busca cuándo/dónde (umbral, top-N)
  │     │           ├─ rank_series       ← rankea series dentro de un período
  │     │           ├─ get_extrema       ← max/min histórico compacto
  │     │           └─ get_metadata      ← nombre, URL, latest_available
  │     │
  │     └─► LLM genera texto → yield fragmento
  │
  └─► _export.py         → footer BDE + marcador XLSX para descarga
```

El payload que llega a `stream_data_response` contiene:

| Clave | Tipo | Descripción |
|---|---|---|
| `question` | str | Pregunta original del usuario |
| `observations` | dict | Data store completo: series + metadatos + summaries |
| `entities` | dict | Entidades extraídas por el clasificador upstream |
| `_timing` | dict | Opcional — para métricas de latencia |

---

## 2. Módulos

| Archivo | Responsabilidad |
|---|---|
| [`response.py`](response.py) | Coordinador: `stream_data_response` + API pública (`format_period_labels`, `handle_no_series`) |
| [`_tools.py`](_tools.py) | Definiciones `TOOLS` + `handle_tool_call` + handlers individuales |
| [`_prompt.py`](_prompt.py) | `SYSTEM_PROMPT` (~400 líneas) + `_build_initial_messages` |
| [`_instructions.py`](_instructions.py) | 21 funciones `_build_*_instruction` que se inyectan según el contexto |
| [`_prefetch.py`](_prefetch.py) | Prefetch determinista para consultas de nivel y participación |
| [`_export.py`](_export.py) | CSV/XLSX, marcadores de descarga, footer de fuente BDE |
| [`_helpers.py`](_helpers.py) | Utilidades puras: parsing de fechas, `build_target_series_url` |

Dependencias entre módulos (sin imports circulares):

```
response.py
  → _tools.py, _prompt.py, _instructions.py, _export.py, _prefetch.py

_export.py
  → _tools.py (_add_display_fields), _instructions.py (_resolve_requested_frequency), _helpers.py

_prefetch.py
  → _tools.py (_canonicalize_period_token, _safe_float), _instructions.py

_instructions.py
  → _tools.py (_canonicalize_period_token), _helpers.py

_tools.py, _prompt.py, _helpers.py
  → stdlib únicamente
```

---

## 3. Herramientas (TOOLS)

Las herramientas son funciones que el LLM puede invocar durante el loop de
function calling. Cada una está diseñada para un **patrón de consulta específico**
y devuelve solo los datos necesarios para responder, reduciendo el contexto al mínimo.

Todas devuelven un **JSON string** (nunca fallan con excepción; los errores
se devuelven como `{"error": "..."}` para que el LLM pueda manejarlos).

---

### 3.1 `list_series`

**Para qué sirve:** Obtener el catálogo de series disponibles en el cuadro BDE
antes de saber qué `series_id` usar.

**Cuándo llamarla:**
- Primera llamada cuando aún no se conoce el `series_id` exacto.
- Cuando el LLM necesita listar las actividades/componentes disponibles.

**No recibe parámetros.**

**Devuelve:** Lista de objetos con:

| Campo | Tipo | Descripción |
|---|---|---|
| `series_id` | str | ID exacto para usar en las demás herramientas |
| `short_title` | str | Nombre corto de la serie |
| `long_title` | str | Nombre completo |
| `classification` | dict | Clasificación semántica (indicator, activity, etc.) |
| `series_freq` | str | Frecuencia nativa de la serie |
| `available_frequencies` | list | Frecuencias disponibles: `["M", "T", "A"]` |

**Ejemplo de uso:**
```
¿Qué componentes del gasto tiene el cuadro?
→ LLM llama list_series()
→ Recibe 12 series con sus IDs, títulos y clasificaciones
→ Elige el series_id correcto para la siguiente llamada
```

> **Importante:** El `series_id` debe copiarse **exactamente** desde `list_series`.
> No derivarlo cambiando sufijos `.M/.T/.A` ni desde el `cuadro_id`.

---

### 3.2 `get_series_data`

**Para qué sirve:** Recuperar registros de **una serie específica** cuando ya se
sabe el período o rango de interés.

**Cuándo llamarla:**
- Cuando se conoce el período exacto (`period`).
- Cuando se necesita un rango de fechas (`period_start` / `period_end`).
- Cuando se quiere los últimos N períodos (`last_n`).

**Parámetros:**

| Parámetro | Tipo | Requerido | Descripción |
|---|---|---|---|
| `series_id` | str | ✓ | ID exacto (de `list_series`) |
| `frequency` | `"M"/"T"/"A"` | ✓ | Frecuencia: M=mensual, T=trimestral, A=anual |
| `period` | str | — | Período exacto: `"2024"`, `"2024-Q3"`, `"2024-03"` |
| `period_start` | str | — | Inicio de rango inclusivo |
| `period_end` | str | — | Fin de rango inclusivo |
| `last_n` | int | — | Últimos N registros de la serie |

Los filtros son **mutuamente excluyentes** (por prioridad): `period` > `period_start/end` > `last_n`.
Sin filtro devuelve la historia completa (puede ser muy larga; preferir `last_n`).

**Devuelve:**
```json
{
  "series_id": "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M",
  "short_title": "IMACEC",
  "frequency": "M",
  "records": [
    {
      "period": "2024-03",
      "value": 105.2,
      "pct": "0.31%",
      "yoy_pct": "3.42%",
      "YTYPCT": "3.42%"
    }
  ],
  "_units_note": "pct, yoy_pct... YA son strings con %. Cópialos tal cual."
}
```

**Ejemplos de uso:**

```
"¿Cuánto creció el IMACEC en marzo 2024?"
→ get_series_data(series_id="...", frequency="M", period="2024-03")

"Datos del PIB de 2020 a 2022"
→ get_series_data(series_id="...", frequency="A", period_start="2020", period_end="2022")

"Últimos 4 trimestres del consumo"
→ get_series_data(series_id="...", frequency="T", last_n=4)
```

> **No uses `get_series_data` para buscar cuándo ocurrió algo** (máximo histórico,
> períodos sobre un umbral). Para eso existe `search_periods`.

---

### 3.3 `search_periods`

**Para qué sirve:** Encontrar **cuándo** ocurrió algo — períodos que cumplen una
condición o los N mejores/peores de la historia.

Esta herramienta es la clave para reducir contexto en preguntas temporales:
en lugar de traer toda la serie y filtrar mentalmente, el LLM recibe solo los
registros relevantes.

**Cuándo llamarla:**
- Preguntas del tipo "¿cuándo/en qué período...?" sobre una sola serie.
- Filtros por umbral: "períodos en que creció más de X%".
- Rankings temporales: "los N peores/mejores trimestres de la historia".

**Parámetros:**

| Parámetro | Tipo | Requerido | Descripción |
|---|---|---|---|
| `series_id` | str | ✓ | ID exacto (de `list_series`) |
| `frequency` | `"M"/"T"/"A"` | ✓ | Frecuencia |
| `metric` | `"value"/"pct"/"yoy_pct"` | ✓ | Métrica a filtrar/ordenar |
| `mode` | `"filter"/"top_n"` | ✓ | Modo de búsqueda (ver abajo) |
| `op` | `"gt"/"gte"/"lt"/"lte"/"eq"` | Solo `filter` | Operador de comparación |
| `threshold` | number | Solo `filter` | Valor de referencia (ej: `10` para 10%) |
| `order` | `"desc"/"asc"` | — | `desc`=mayor primero (default), `asc`=menor |
| `limit` | int | — | Máximo de resultados (default: 10 para filter, 5 para top_n) |
| `period_start` | str | — | Acotar búsqueda a partir de este período |
| `period_end` | str | — | Acotar búsqueda hasta este período |

#### Modo `filter` — filtro por umbral

Devuelve los registros donde `metric [op] threshold`, ordenados y acotados a `limit`.

Operadores:

| `op` | Significado | Caso de uso |
|---|---|---|
| `gt` | `>` | "creció **más** de 10%" |
| `gte` | `>=` | "creció **al menos** 10%" |
| `lt` | `<` | "**cayó**" (threshold=0) |
| `lte` | `<=` | "creció **a lo sumo** 0%" |
| `eq` | `=` | período con valor exacto |

> Para porcentajes, el `threshold` es el valor numérico directo: `10` para 10%, `-5` para −5%.

**Devuelve:**
```json
{
  "series_id": "...",
  "short_title": "PIB",
  "frequency": "A",
  "metric": "yoy_pct",
  "mode": "filter",
  "filter": {"op": "gt", "threshold": 5},
  "order": "desc",
  "total_matching": 8,
  "records": [...]
}
```

#### Modo `top_n` — ranking temporal

Devuelve los `limit` períodos con el mayor (`order=desc`) o menor (`order=asc`)
valor de la métrica en toda la historia de la serie.

**Devuelve:**
```json
{
  "series_id": "...",
  "short_title": "PIB",
  "frequency": "A",
  "metric": "yoy_pct",
  "mode": "top_n",
  "order": "asc",
  "limit": 5,
  "records": [...]
}
```

**Ejemplos de uso:**

```
"¿Cuándo creció más la economía?"
→ search_periods(series_id="...", frequency="A", metric="yoy_pct",
                 mode="top_n", order="desc", limit=1)

"Períodos en que el PIB cayó"
→ search_periods(series_id="...", frequency="A", metric="yoy_pct",
                 mode="filter", op="lt", threshold=0)

"Los 5 trimestres de mayor caída desde 2010"
→ search_periods(series_id="...", frequency="T", metric="yoy_pct",
                 mode="top_n", order="asc", limit=5, period_start="2010")

"¿Cuántos meses el IMACEC creció más del 5%?"
→ search_periods(series_id="...", frequency="M", metric="yoy_pct",
                 mode="filter", op="gt", threshold=5, limit=100)
```

---

### 3.4 `rank_series`

**Para qué sirve:** Ordenar **todas las series del cuadro** por una métrica
dentro de **un período específico**.

**Diferencia clave con `search_periods`:**
- `rank_series` → ¿qué componente/actividad fue el mayor en el Q3 2024?
- `search_periods` → ¿cuándo fue el período donde más creció una serie?

**Cuándo llamarla:**
- Preguntas del tipo "¿qué actividad aportó más/menos en el período X?".
- Desglose de contribuciones en un período dado.
- Comparación de todos los componentes en un momento específico.

**Parámetros:**

| Parámetro | Tipo | Requerido | Descripción |
|---|---|---|---|
| `frequency` | `"M"/"T"/"A"` | ✓ | Frecuencia |
| `period` | str | ✓ | Período a rankear: `"2024"`, `"2024-Q3"`, `"2025-01"` |
| `metric` | `"value"/"pct"/"yoy_pct"` | ✓ | Métrica de ordenamiento |
| `order` | `"desc"/"asc"` | — | `desc`=mayor primero (default) |

**Devuelve:**
```json
{
  "frequency": "T",
  "period": "2024-Q3",
  "metric": "yoy_pct",
  "order": "desc",
  "ranking": [
    {"series_id": "...", "short_title": "Minería", "yoy_pct": "12.4%"},
    {"series_id": "...", "short_title": "Construcción", "yoy_pct": "8.1%"},
    ...
  ]
}
```

> Usa `cuadro_summaries.rankings` pre-calculado en la ingesta, por lo que
> no itera sobre todos los registros en tiempo real.

**Ejemplo de uso:**

```
"¿Qué sector creció más en el tercer trimestre de 2024?"
→ rank_series(frequency="T", period="2024-Q3", metric="yoy_pct", order="desc")
```

---

### 3.5 `get_extrema`

**Para qué sirve:** Obtener el máximo y mínimo histórico de una métrica de forma
**muy compacta** (un registro por extremo, sin traer la serie completa).

**Cuándo llamarla:**
- Cuando solo se necesita saber el valor extremo puntual (un dato).
- Respuestas rápidas como "¿cuál fue el máximo histórico del PIB?".

**Cuándo NO llamarla:**
- Si se necesitan los N mejores/peores períodos → usar `search_periods(mode=top_n)`.
- Si se necesita contexto alrededor del extremo → usar `search_periods`.

**Parámetros:**

| Parámetro | Tipo | Requerido | Descripción |
|---|---|---|---|
| `frequency` | `"M"/"T"/"A"` | ✓ | Frecuencia |
| `metric` | `"value"/"pct"/"yoy_pct"` | ✓ | Métrica |
| `series_id` | str | — | Omitir para extrema del cuadro completo |

**Devuelve (por serie):**
```json
{
  "series_id": "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M",
  "short_title": "IMACEC",
  "yoy_pct_max": {"period": "2021-06", "value": 23.4},
  "yoy_pct_min": {"period": "2020-04", "value": -14.1}
}
```

**Devuelve (cuadro completo, sin `series_id`):**
```json
{
  "scope": "cuadro",
  "yoy_pct_max": {"period": "...", "value": ...},
  "yoy_pct_min": {"period": "...", "value": ...}
}
```

> Los extrema son **pre-calculados en la ingesta** del data store.
> Esta herramienta solo los lee; no itera sobre los registros.

**Ejemplo de uso:**

```
"¿Cuál fue la mayor caída mensual del IMACEC en la historia?"
→ get_extrema(frequency="M", metric="yoy_pct", series_id="...")
```

---

### 3.6 `get_metadata`

**Para qué sirve:** Obtener los metadatos del cuadro BDE: nombre, unidad de medida,
frecuencia nativa, último período disponible por frecuencia, URL fuente y fecha de
generación.

**Cuándo llamarla:**
- Cuando se necesita la unidad de medida (está en `cuadro_name`).
- Para conocer el último período disponible antes de pedir datos.
- Para obtener la URL del cuadro BDE.

**No recibe parámetros.**

**Devuelve:**
```json
{
  "cuadro_name": "Producto Interno Bruto (miles de millones de pesos encadenados)",
  "cuadro_id": "F032.PIB.IND.Z.Z.EP18.Z.Z.0",
  "classification": {"calc_mode": "yoy", "indicator": "pib"},
  "frequency": "T",
  "latest_available": {"M": "2025-02", "T": "2024-Q4", "A": "2024"},
  "series_count": 14,
  "source_url": "https://si3.bcentral.cl/...",
  "generated_at_utc": "2025-05-20T10:00:00Z"
}
```

**Ejemplo de uso:**

```
"¿Hasta qué período hay datos del PIB disponibles?"
→ get_metadata()  →  latest_available.A = "2024"
```

---

## 4. Guía de selección de herramienta

Esta tabla es la referencia rápida para saber qué herramienta corresponde a cada
tipo de pregunta.

| Pregunta | Herramienta | Parámetros clave |
|---|---|---|
| "¿Cuándo creció más la economía?" | `search_periods` | `mode=top_n, order=desc, limit=1` |
| "¿Cuándo cayó más?" | `search_periods` | `mode=top_n, order=asc, limit=1` |
| "Los 5 trimestres de mayor crecimiento" | `search_periods` | `mode=top_n, order=desc, limit=5` |
| "Períodos en que el PIB creció más de 5%" | `search_periods` | `mode=filter, op=gt, threshold=5` |
| "¿Cuántos años la economía cayó?" | `search_periods` | `mode=filter, op=lt, threshold=0, limit=100` |
| "Dato de marzo 2024" | `get_series_data` | `period="2024-03"` |
| "Datos de 2020 a 2023" | `get_series_data` | `period_start/end` |
| "Últimos 4 trimestres" | `get_series_data` | `last_n=4` |
| "¿Qué actividad aportó más en Q3 2024?" | `rank_series` | `period="2024-Q3", metric="value"` |
| "¿Cuál fue el máximo histórico?" | `get_extrema` | `metric="yoy_pct"` |
| "¿Qué series hay en el cuadro?" | `list_series` | — |
| "¿Hasta qué período hay datos?" | `get_metadata` | — |

### Reglas de prioridad

1. **Siempre `list_series` primero** si aún no se conoce el `series_id` exacto.
2. **`search_periods` en lugar de `get_series_data` completo** para preguntas que buscan cuándo/dónde.
3. **`get_extrema` solo para el dato puntual de max/min**; para los N mejores usar `search_periods(mode=top_n)`.
4. **`rank_series` para comparación entre series** en un período; `search_periods` para búsqueda temporal en una sola serie.

---

## 5. Flujo de streaming

`stream_data_response` sigue el patrón estándar de OpenAI function calling:

```
1. Construir messages:
   ├─ system: SYSTEM_PROMPT (con fecha actual interpolada)
   ├─ system: CONTEXTO DE CLASIFICACION (entities + calc_mode)
   ├─ system: instrucciones dinámicas (hasta 21, según contexto)
   └─ user:   pregunta original

2. Si aplica prefetch determinista (nivel/participación):
   ├─ assistant: tool_call sintético a get_series_data
   └─ tool:      resultado pre-calculado
   → tool_choice="none" en la primera llamada al LLM

3. Loop (hasta MAX_TOOL_LOOPS=16, env var):
   ├─ client.chat.completions.create(stream=True)
   ├─ Si delta.content → yield fragmento inmediatamente
   └─ Si tool_calls →
       ├─ Ejecutar handle_tool_call(name, args, observations)
       ├─ Sanitizar contributions si aplica
       └─ Agregar resultado al contexto, continuar loop

4. Cuando el LLM no emite tool_calls (respuesta final):
   ├─ Construir URL BDE filtrada por período/serie
   ├─ yield footer: "Fuente: [BDE](...)"
   └─ yield marcador XLSX: ##CSV_DOWNLOAD_START ... ##CSV_DOWNLOAD_END
```

**Variables de entorno que controlan el loop:**

| Variable | Default | Descripción |
|---|---|---|
| `OPENAI_MODEL` | `gpt-4.1` | Modelo a usar |
| `DATA_RESPONSE_TEMPERATURE` | `0.0` | Temperatura (0 = máxima reproducibilidad) |
| `MAX_TOOL_LOOPS` | `16` | Límite de iteraciones del loop de herramientas |

---

## 6. Prefetch determinista

Para consultas de **nivel** (precios corrientes, PIB nominal, per cápita) y
**participación** (% del PIB), el sistema inyecta un par de mensajes sintéticos
antes del loop:

```
assistant: { tool_calls: [{ name: "get_series_data", args: {...} }] }
tool:       { resultado pre-calculado sin variaciones yoy/pct }
```

Esto tiene dos efectos:
1. El LLM recibe los datos directamente y se fuerza `tool_choice="none"` en la
   primera iteración, evitando tool calls redundantes.
2. Los campos de variación (`pct`, `yoy_pct`) se eliminan del payload para que
   el LLM no reporte variaciones cuando el usuario preguntó por el nivel absoluto.

**Módulo:** [`_prefetch.py`](_prefetch.py)
**Funciones de entrada:** `_build_level_prefetch_messages`, `_build_share_prefetch_messages`

El prefetch se **omite** en estos casos (el LLM resuelve con las tools reales):
- Consultas de variación explícita (palabras como "creció", "cayó", "variación")
- Rangos históricos amplios de PIB o IMACEC
- Cuadros de participación cuando se pide variación del ratio
- Modo "actividad no disponible" (la instrucción ya indica que no hay datos)

---

## 7. Instrucciones dinámicas

Entre el SYSTEM_PROMPT base y el mensaje del usuario, se inyectan hasta 21
instrucciones adicionales como mensajes `role=system`. Cada una es una función
`_build_*_instruction` en [`_instructions.py`](_instructions.py) que devuelve
un string (la instrucción) o `None` si no aplica al contexto.

**Orden de inyección:**

| # | Función | Se activa cuando… |
|---|---|---|
| 1 | `_build_metric_priority_instruction` | Siempre (define yoy/pct/value/share como métrica por defecto) |
| 2 | `_build_seasonality_strict_instruction` | La serie tiene variante desestacionalizada |
| 3 | `_build_incomplete_period_instruction` | El período solicitado aún no está cerrado |
| 4 | `_build_relative_period_fallback_instruction` | Referencia relativa sin dato publicado |
| 5 | `_build_no_explicit_period_latest_instruction` | Pregunta sin período → usar latest |
| 6 | `_build_prevalidated_missing_specific_activity_instruction` | Actividad específica no encontrada |
| 7 | `_build_missing_activity_instruction` | Actividad solicitada no está en el cuadro |
| 8 | `_build_contribution_activity_focus_instruction` | Desglose por actividades |
| 9 | `_build_contribution_ranking_polarity_instruction` | Ranking de contribuciones con signo |
| 10 | `_build_economy_wording_instruction` | Pregunta sobre "la economía" en general |
| 11 | `_build_special_query_mapping_instruction` | Per cápita, PIB en pesos, etc. |
| 12 | `_build_specific_contribution_directness_instruction` | Contribución de una actividad específica |
| 13 | `_build_value_no_rescale_instruction` | Prohíbe multiplicar valores (niveles absolutos) |
| 14 | `_build_original_series_force_instruction` | PIB corrientes / per cápita → serie original |
| 15 | `_build_recommendation_length_instruction` | Siempre (largo mínimo de la respuesta) |
| 16 | `_build_annual_pib_completeness_instruction` | Validar 4 trimestres antes de reportar PIB anual |
| 17 | `_build_historical_pib_yoy_instruction` | PIB anual con rango histórico amplio |
| 18 | `_build_historical_imacec_instruction` | IMACEC mensual con rango histórico amplio |
| 19 | hist_floor (desde entities_ctx) | Piso histórico inyectado por upstream |
| 20 | `_build_earliest_data_instruction` | Primer dato disponible (`date_direction=earliest`) |
| 21 | `_build_region_alias_note_instruction` | Antártica → Magallanes (alias geográfico) |

---

## 8. Exportación XLSX y marcadores CSV

Al finalizar la respuesta, el sistema siempre emite un marcador de descarga:

```
##CSV_DOWNLOAD_START
path=/tmp/serie_F032.IMC.X.xlsx
filename=serie_F032.IMC.X_M.xlsx
title=IMACEC
label=Descargar Excel
mimetype=application/vnd.openxmlformats-officedocument.spreadsheetml.sheet
##CSV_DOWNLOAD_END
```

El frontend interpreta este marcador para renderizar el botón de descarga.

**Prioridad de selección del archivo:**

1. `_build_full_history_csv_marker` — XLSX de la serie completa que respondió la pregunta (2 hojas: Metadatos + Datos).
2. `_build_csv_markers` — XLSX de la primera serie obtenida vía `get_series_data`.
3. `_build_fallback_csv_marker` — XLSX del cuadro completo (todas las series, fallback siempre disponible).

El nombre del archivo de fallback varía según el tipo de consulta:
- Contribuciones → `cuadro_XXX_contribuciones.xlsx`
- Participación → `cuadro_XXX_participaciones.xlsx`
- Nominales → `cuadro_XXX_nominales.xlsx`

**Módulo:** [`_export.py`](_export.py)

---

## 9. Convención de porcentajes

**Todos los campos de porcentaje se devuelven como strings con `%`**, no como números:

```json
{ "pct": "0.31%", "yoy_pct": "3.42%", "YTYPCT": "3.42%" }
```

Esto es intencional. El LLM en producción multiplicaba los valores numéricos por 100
al formatearlos (ej: `3.42` → "342%"). Al convertirlos a strings antes de pasarlos
al LLM, se elimina ese bug.

**La nota `_units_note` en cada respuesta refuerza la convención:**
```
"pct, yoy_pct, acceleration_pct, acceleration_yoy YA son strings con %. Cópialos tal cual. NO multipliques por 100."
```

**Afecta a:** `_add_display_fields` en [`_tools.py`](_tools.py).

---

## 10. Cómo extender

### Agregar una nueva herramienta

1. Agregar la definición JSON a `TOOLS` en [`_tools.py`](_tools.py).
2. Implementar el handler `_handle_<nombre>(args, payload) → str`.
3. Registrar el handler en el dict `_HANDLERS` dentro de `handle_tool_call`.
4. Actualizar la guía de selección en este README y en el docstring del módulo.

### Agregar una instrucción dinámica

1. Implementar `_build_<nombre>_instruction(...) → Optional[str]` en [`_instructions.py`](_instructions.py).
2. Invocarla en el bloque de inyección de `stream_data_response` en [`response.py`](response.py).
3. Agregar la fila en la tabla de instrucciones del apartado 7.

### Agregar un nuevo modo de prefetch

1. Implementar la función `_build_<tipo>_prefetch_messages` en [`_prefetch.py`](_prefetch.py).
2. Invocarla en el bloque de prefetch de `stream_data_response`.
3. Documentar el criterio de activación.

### Modificar el SYSTEM_PROMPT

El prompt vive en [`_prompt.py`](_prompt.py). Contiene la fecha actual interpolada
en `_build_initial_messages()` para que los cálculos de "último trimestre" sean
correctos. Cualquier cambio estructural al prompt debe reflejarse en los tests
de regresión de respuestas.

---

## Documentación relacionada

- [README del orquestador](../README.md)
- [README de catálogo](../catalog/README.md)
- [README raíz del proyecto](../../README.md)
