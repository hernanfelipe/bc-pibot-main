# 04 · Nodo DATA: function calling sobre el data_store

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [03 · Reglas de negocio](03-reglas-de-negocio.md) · Siguiente: [05 · Pipeline de datos](05-pipeline-datos.md)

El nodo DATA es la pieza más distintiva de PIBot: responde consultas de cifras (variaciones, niveles, contribuciones, rankings, extremos) ejecutando un **loop de function calling de OpenAI** contra un cuadro de series precalculado (payload del *data_store*). El LLM nunca ve el dataset completo: pide exactamente los registros que necesita a través de 6 herramientas.

| Archivos que cubre | Rol |
|---|---|
| `orchestrator/graph/nodes/data.py` | El nodo del grafo: entidades → reglas → búsqueda de cuadro → respuesta |
| `orchestrator/data/response.py` | Loop de streaming con function calling |
| `orchestrator/data/_tools.py` | Definición y ejecución de las 6 herramientas |
| `orchestrator/data/_prompt.py` | `SYSTEM_PROMPT` base del agente de datos |
| `orchestrator/data/_instructions.py` | ~20 instrucciones system dinámicas por contexto |
| `orchestrator/data/_prefetch.py` | Prefetch determinista para nivel/participación |
| `orchestrator/data/_export.py` | Fuente BDE + marcador de descarga XLSX |
| `orchestrator/data/_helpers.py` | Helpers de período/URL |
| `orchestrator/data/catalog_data_search.py` | Búsqueda de cuadros en el data_store |

---

## 1. Flujo del nodo

`make_data_node` (`orchestrator/graph/nodes/data.py:311-406`) implementa cuatro pasos:

```mermaid
flowchart TD
    A["1. _extract_entities_from_state\n(lee las entidades ya normalizadas por classify → ResolvedEntities)"] --> B["2. apply_business_rules(ent)\n(pipeline CAT01–CAT18, ver doc 03)"]
    B --> C["3. search_output_payloads(data_store, **kwargs)\nselección del cuadro JSON"]
    C -->|0 matches| N["handle_no_series\nmensaje amigable + link Catálogo BDE"]
    C -->|match| D["_filter_series_by_entities\n(price/seasonality/calc_mode)"]
    D --> E["4. stream_data_response(payload)\nloop function calling OpenAI (streaming)"]
    E --> F["footer Fuente BDE + marcador ##CSV_DOWNLOAD (XLSX)"]
    F --> G["retorno: {output}\n(trazabilidad → logs [DATA_NODE])"]
```

### 1.1 Extracción de entidades (`data.py:42-181`)

Construye el `ResolvedEntities` inicial combinando dos fuentes:

- **Heads del clasificador** (`classification.series.calc_mode/.activity/.region/.investment/.req_form`), leídos por su `label` (`data.py:88-92`). El label predicho **se respeta tal cual**: la `confidence` de cada head es trazabilidad, no se consulta para decidir (el gate de confianza 0.65 que existía se eliminó).
- **Entidades normalizadas**: este nodo **ya no normaliza**. La clasificación llega con las entidades canónicas desde el nodo `classify`, que invoca `rules.resolve_entities` justo después de clasificar — eso llena `classification.series.entities.normalized`, coerciona `req_form` (point→range) y publica `predict_raw.interpretation.entities_normalized`. Acá solo se **lee**, priorizando `predict_raw.interpretation.entities_normalized` sobre `classification.series.entities.normalized` (cubre el caso en que la fase local falló y la API trajo la suya). `resolve_entities` es **atómica**: si falla, `normalized` llega **vacío**, nunca a medio cocinar — los fallbacks de este nodo lo manejan. El backfill de entidades del turno previo (indicador/período/región heredados desde la memoria) lo aplica el nodo `router` en `entities[0]` antes de llegar aquí.

Fallback conservador: si `activity_cls='specific'` pero no hay actividad normalizada, se intenta derivar desde las entidades crudas y se normaliza con `normalize_component` (`orchestrator/utils/component_normalizer.py`).

### 1.2 Selección del cuadro (`_build_search_kwargs`, `data.py:188-233`)

Las entidades post-reglas se traducen a filtros de clasificación: `indicator`, `calc_mode`, `seasonality`, `frequency`, `price`, `region`, `hist`, y los tri-estados `has_activity`/`has_region`/`has_investment` (1 si el head es `general|specific`, 0 si `none`, ausente si indefinido).

`search_output_payloads` (`orchestrator/data/catalog_data_search.py:40-116`) recorre los JSON de `orchestrator/memory/data_store/` y devuelve los cuadros cuya `classification` matchea todos los filtros (los campos lista del payload matchean por pertenencia; `frequency` se compara a nivel raíz normalizando `q→T`; `region` puede vivir en la clasificación del cuadro o en `classification_series` de alguna serie; `hist` ausente se trata como 0). Se usa **el primer match** (`matches[0]`).

### 1.3 Filtrado de series (`_filter_series_by_entities`, `data.py:236-304`)

Dentro del cuadro elegido pueden convivir variantes (p. ej. encadenado y corriente). Si hay restricciones resueltas de `price`/`seasonality`/`calc_mode`, se filtran las series incompatibles antes de dárselas al LLM. Regla estricta: si se pidió estacionalidad, la serie debe declararla explícitamente (evita mezclar SA/NSA por metadata omitida). Si el filtro dejaría 0 series, se omite (mejor un cuadro amplio que ninguno).

### 1.4 Sin resultados: `handle_no_series` (`response.py:233-302`)

Mensaje amigable construido por `build_no_series_message`, con tres variantes: actividad no encontrada, indicador no encontrado, y el caso especial **"desestacionalizado pre-1996"** (pide serie SA para un año < 1996 ⇒ explica que la versión SA existe solo desde 1996 y ofrece la serie NSA desde 1960). Siempre agrega el link al [Catálogo BDE].

---

## 2. El loop de function calling (`stream_data_response`)

`response.py:309-687`. Parámetros: modelo `OPENAI_MODEL` (default `gpt-4.1`), `temperature=0.0` (`DATA_RESPONSE_TEMPERATURE` — con temperatura >0 el modelo violaba reglas de formato entre ejecuciones idénticas), `MAX_TOOL_LOOPS=16`. Usa el **SDK crudo de OpenAI** (`client.chat.completions.create(stream=True)`), no LangChain.

```mermaid
sequenceDiagram
    participant D as data_node
    participant R as stream_data_response
    participant O as OpenAI (gpt-4.1)
    participant T as handle_tool_call (local)

    D->>R: payload {question, observations, entities}
    R->>R: SYSTEM_PROMPT + contexto clasificación + instrucciones dinámicas
    opt consulta de nivel/participación
        R->>R: prefetch: inyecta assistant(tool_calls)+tool(result) sintéticos
        Note over R,O: primera llamada con tool_choice="none"
    end
    loop hasta 16 iteraciones
        R->>O: chat.completions.create(messages, TOOLS, stream=True)
        alt el modelo emite texto
            O-->>R: deltas de contenido
            R-->>D: yield chunk (streaming al usuario)
        end
        alt el modelo pide tools
            O-->>R: tool_calls (acumulados por índice)
            R->>T: handle_tool_call(name, args, observations)
            T-->>R: JSON (sanitizado si es contribución)
            R->>R: append assistant(tool_calls) + tool(result)
        else sin tool calls → respuesta final
            R-->>D: yield footer Fuente BDE
            R-->>D: yield marcador ##CSV_DOWNLOAD (XLSX)
        end
    end
```

Detalles del loop (`response.py:527-687`):

- Los `tool_calls` llegan fragmentados en deltas del stream; se reensamblan por índice (`tool_calls_by_idx`) antes de ejecutarlos.
- Cada resultado de `get_series_data` se trackea en `fetched_series` y fija `selected_series_ctx` (serie/frecuencia elegida) — insumos del XLSX y de la URL de fuente filtrada.
- Al terminar sin tool calls: (1) se resuelve la serie seleccionada (`_resolve_selected_series_context`), (2) se construye la URL de fuente parametrizada (`_build_filtered_source_url`) y el footer `**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)](…)`, (3) se elige el marcador XLSX según el tipo de consulta (contribución / participación / nominal / historial completo de la serie usada / fallback del cuadro).
- Presupuesto agotado (16 iteraciones): mensaje "(Se alcanzó el límite de consultas internas…)".

### 2.1 Prefetch determinista (nivel y participación)

Para consultas de **nivel** ("PIB a precios corrientes", "PIB per cápita") y de **participación** ("cuánto pesa la inversión en el PIB"), el sistema no confía la selección de serie/período al LLM: `_build_level_prefetch_messages` / `_build_share_prefetch_messages` (`orchestrator/data/_prefetch.py`) resuelven la serie objetivo y el registro exacto **en Python**, inyectan un par sintético `assistant(tool_calls)+tool(result)` como si el LLM ya hubiera llamado `get_series_data`, y la primera llamada real se hace con `tool_choice="none"` para que solo redacte. `_pick_level_target_series` selecciona la serie por capas (cuadro per cápita dedicado → match por título → serie agregada), estrategia *data-driven* sin hard-codes por serie.

Excepción: en modo "actividad no disponible" (ver instrucciones 6–7 abajo) se descarta cualquier prefetch y se fuerza `tool_choice="none"` en todas las llamadas — el LLM no debe recibir números que pueda mezclar con la negativa (`response.py:414-425, 517-519`).

---

## 3. Las 6 herramientas (`_tools.py`)

Definidas en `TOOLS` (`_tools.py:91-330`) y ejecutadas por `handle_tool_call` (`_tools.py:930-968`) — dispatcher que **nunca lanza excepciones**: todo error vuelve como `{"error": ...}` JSON para que el LLM pueda autocorregirse (con `hint` y catálogo compacto de series cuando aplica).

| Tool | Qué hace | Cuándo la usa el LLM |
|---|---|---|
| `list_series` | Catálogo del cuadro: `series_id`, títulos, clasificación por serie, frecuencias disponibles | Primero, para conocer IDs exactos (prohibido inventar/derivar IDs) |
| `get_series_data(series_id, frequency, period \| period_start/end \| last_n)` | Registros de UNA serie, filtrados por período exacto, rango o últimos N | Cuando ya sabe qué período necesita |
| `search_periods(series_id, frequency, metric, mode=filter\|top_n, op/threshold, order, limit)` | Filtra o rankea períodos de una serie | "¿cuándo creció más?", "períodos sobre 10%", "los 5 peores trimestres" |
| `rank_series(frequency, period, metric, order)` | Rankea TODAS las series del cuadro en un período (usa rankings precalculados en la ingesta) | "¿qué actividad aportó más en 2024-Q3?" |
| `get_extrema(frequency, metric, [series_id])` | Máximo y mínimo histórico compactos (precalculados) | "máximo histórico del PIB" |
| `get_metadata()` | Nombre/clasificación/unidad/`latest_available`/fuente del cuadro | Anclar "último dato disponible" y unidades |

Convenciones anti-error incorporadas a los datos:

- **Porcentajes pre-formateados**: `pct`, `yoy_pct`, `acceleration_*` se entregan como strings con `%` incluido (`_add_display_fields`, `_tools.py:370-395`) y cada resultado lleva `_units_note` recordando "cópialos tal cual, NO multipliques por 100" — mitiga un bug real de producción (LLM multiplicando por 100).
- **Períodos canónicos**: `_canonicalize_period_token` (`_tools.py:523-590`) acepta "2024-02-01", "febrero 2024", "2024-Q1", etc. y los normaliza al token del payload según frecuencia (M: `YYYY-MM`, T: `YYYY-QN`, A: `YYYY`).
- **Contribuciones sin trampa de signo**: `_sanitize_contribution_tool_result` (`_tools.py:475-520`) convierte los valores a magnitud absoluta e inyecta `value_signed`/`value_pp_abs`/`contribution_direction`/`contribution_sign`, para que el LLM tome la dirección de un campo semántico y no del signo numérico.

---

## 4. El `SYSTEM_PROMPT` base (`_prompt.py`)

`SYSTEM_PROMPT` (`_prompt.py:27-434`) son las instrucciones permanentes del agente de datos, interpoladas con la fecha actual por `_build_initial_messages()` (hoy, año pasado, trimestre/mes anterior — el LLM tiene prohibido calcular referencias relativas por sí mismo). Bloques principales:

| Bloque | Contenido |
|---|---|
| FECHA ACTUAL | Valores precalculados para "el año pasado", "este trimestre", etc. |
| HERRAMIENTAS / FLUJO | Obligación de usar tools para toda cifra; `list_series` antes de pedir datos; verificación final de que hubo `get_series_data`/`rank_series` |
| MÉTRICAS | Definición de `value/pct/yoy_pct/delta_abs/yoy_delta_abs/acceleration_*` |
| REGLA CRÍTICA % | Nunca multiplicar por 100; redondeo a 1 decimal en variaciones y contribuciones |
| UNIDADES | Lectura de la unidad desde el nombre del cuadro; IMACEC es índice (no reportar nivel salvo pedido explícito) |
| INTERPRETACIÓN | Sinonimia FBCF=inversión; default `yoy_pct`; "en el margen"→`pct`; aceleración sobre `pct`; jerarquía: una "REGLA DE MAXIMA PRIORIDAD" posterior gana al default |
| FALLBACK DE DATOS | Si el período pedido no está publicado: formato obligatorio "Los datos de X aún no han sido publicados… El último dato disponible corresponde a…" |
| ESTILO | Español, formato numérico español (coma decimal), negrita en variaciones, primera oración ancla el período, **estructura obligatoria de 3 bloques**: introducción / datos / recomendación |
| REGLA PIB ANUAL | Solo reportar un año de PIB si los 4 trimestres están publicados |
| OBJETIVIDAD | Sin opiniones, causas especulativas ni contexto externo; prohibido citar nombres técnicos de campos |

---

## 5. Instrucciones dinámicas de sistema

Antes de la primera llamada al LLM, `stream_data_response` añade mensajes system **condicionales al contexto** (`response.py:355-500`). Son la capa que adapta el prompt a cada tipo de consulta sin ensuciar el prompt base. Catálogo (todas en `orchestrator/data/_instructions.py`):

| # | Builder | Se activa cuando | Efecto en la respuesta |
|---|---|---|---|
| 1 | `_build_metric_priority_instruction` | según `calc_mode` efectivo | Reglas estrictas por modo: `contribution` (ranking en `pp` firmados, plantilla `[Actividad] **±X,Xpp**`, flujo obligatorio list_series→rank_series), `prev_period` (solo `pct`, prohibido yoy y niveles), `share` (nivel de participación en `pp`), default (solo `yoy_pct`) |
| 2 | `_build_seasonality_strict_instruction` | serie resuelta sa/nsa | `sa` ⇒ mencionar "desestacionalizado" en la primera oración; `nsa` ⇒ no mencionarlo |
| 3 | `_build_incomplete_period_instruction` | año/semestre pedido incompleto | Prohibido presentarlo como cerrado; redacción "en lo disponible de…" |
| 4 | `_build_relative_period_fallback_instruction` | referencia relativa sin datos | Formato de fallback con último dato disponible |
| 5 | `_build_no_explicit_period_latest_instruction` | sin período explícito | Usar `latest_available` |
| 6 | `_build_prevalidated_missing_specific_activity_instruction` | `activity_cls='specific'` con token vacío | Negativa temprana; **bloquea tools y prefetch** (modo actividad-no-disponible) |
| 7 | `_build_missing_activity_instruction` | actividad pedida no existe en el cuadro | Decirlo explícitamente; no sustituir por proxy (mismo bloqueo) |
| 8 | `_build_contribution_activity_focus_instruction` | pregunta de contribución | Desglose por actividades obligatorio |
| 9 | `_build_contribution_ranking_polarity_instruction` | ranking de contribución | Apertura literal y orden condicionados por polaridad agregado × polaridad de la pregunta |
| 10 | `_build_economy_wording_instruction` | pregunta genérica por "la economía" | Identificar explícitamente indicador/frecuencia usados |
| 11 | `_build_special_query_mapping_instruction` | casos especiales (per cápita, corrientes, nivel) | Mapeos dedicados |
| 12 | `_build_specific_contribution_directness_instruction` | contribución de UNA actividad | Respuesta directa, sin ranking completo |
| 13 | `_build_value_no_rescale_instruction` | valores originales | Prohibido re-escalar (multiplicar/dividir) |
| 14 | `_build_original_series_force_instruction` | PIB corrientes / per cápita / niveles | Forzar serie original |
| 15 | `_build_recommendation_length_instruction` | siempre | Largo mínimo del bloque de recomendación |
| 16 | `_build_annual_pib_completeness_instruction` | consulta anual de PIB | Validación 4/4 trimestres |
| 17 | `_build_historical_pib_yoy_instruction` | PIB rango histórico amplio | Reportar `yoy_pct` año a año |
| 18 | `_build_historical_imacec_instruction` | IMACEC rango amplio | Resumen con extremos y cobertura real |
| 19 | instrucción `historical_floor_instruction` | seteada por Rule09/Rule13 | Explicitar pisos 1960/1996 o salida PIB real |
| 20 | `_build_earliest_data_instruction` | `date_direction='earliest'` | Responder con el primer registro disponible (usa `_compute_first_available_from_observations`) |
| 21 | `_build_region_alias_note_instruction` | `region_alias_note='antartica_standalone'` | Aclaración geográfica Magallanes/Antártica |

Función transversal clave: `_is_level_only_query` (`_instructions.py:349-397`) decide si la consulta es de **nivel** con jerarquía: override léxico de variación → override semántico del clasificador (`intent_cls='variation'`, calc_mode contribution/share/prev_period) → señales estructurales (price=co, per cápita, "nominal", "a cuánto asciende") → señal semántica (`intent_cls='value'` + calc_mode neutro, salvo IMACEC) → fallback léxico "nivel de X". El campo `intent_cls` reemplazó a regex frágiles sobre el texto (cubre paráfrasis "cifra", "monto", "cuánto fue" con confianza >0.99).

---

## 6. Salida y contrato con el frontend

Al final del stream, el nodo emite dos bloques que el frontend interpreta (detalle en [08 §4](08-backend-api-streaming.md#4-contrato-de-marcadores-en-el-texto)):

- **Footer de fuente** (`_build_source_footer`, `_export.py:567-586`): `**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)](<url parametrizada>)`, con la URL del cuadro ajustada a la serie/frecuencia efectivamente usada (`_build_filtered_source_url`).
- **Marcador de descarga** (`_build_csv_markers` / `_build_full_history_csv_marker` / `_build_fallback_csv_marker`): bloque

  ```
  ##CSV_DOWNLOAD_START
  path=<xlsx temporal>
  filename=serie_<id>.xlsx
  title=<título serie>
  label=Descargar Excel
  mimetype=application/vnd...sheet
  ##CSV_DOWNLOAD_END
  ```

  El XLSX (openpyxl, 2 hojas: Metadatos + Datos) contiene el historial de la serie usada, o el cuadro completo como fallback.

El retorno del nodo al grafo (`data.py`) es solo `{output}`. La trazabilidad va **a los logs**: `[DATA_NODE] resolved entities (pre-rules)/(post-rules)` con el `asdict(ResolvedEntities)` completo (incluye `applied_rules`), `search_output_payloads kwargs=…`, `cuadro=… freq=… series_count=…` y `target_series=… source_url=…`. `qa/run_detail.py`, que necesita esos datos estructurados para su reporte (incluido `_url_debug`), los obtiene instrumentando `stream_data_response` — el payload que recibe ya trae `entities` y `observations`.

## Documentos relacionados

- [05 · Pipeline de datos](05-pipeline-datos.md) — cómo se construyen los payloads que este nodo consume.
- [03 · Reglas de negocio](03-reglas-de-negocio.md) — el pipeline que ajusta las entidades antes de buscar.
- README existente (extenso) del paquete: [`orchestrator/data/README.md`](../../orchestrator/data/README.md).
