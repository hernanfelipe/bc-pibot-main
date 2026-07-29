# 05 · Pipeline de datos: del BDE al data_store

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [04 · Nodo DATA](04-nodo-data.md) · Siguiente: [06 · Nodos LLM](06-nodos-llm.md)

El nodo DATA no consulta la API del Banco Central en vivo: responde sobre **payloads JSON precalculados** (el *data_store*), generados offline por un pipeline de ingesta que descarga las series oficiales, computa todas las métricas derivadas y las empaqueta por cuadro y frecuencia. Este documento describe ese pipeline, el esquema del payload y la capa legacy de acceso en vivo que aún existe en el repo.

| Archivos que cubre | Rol |
|---|---|
| `orchestrator/catalog/catalog.json` | Catálogo curado de cuadros y series BDE |
| `orchestrator/api/bde_client.py` | Cliente HTTP de la API de series del BCCh |
| `orchestrator/catalog/ingest_series.py` | Pipeline de ingesta y cómputo de métricas |
| `orchestrator/data/catalog_data_search.py` | Búsqueda de payloads (consumidor, ver [04 §1.2](04-nodo-data.md#12-selección-del-cuadro)) |
| `backend/Dockerfile` (stage `ingest`) | Generación del data_store en build |
| `orchestrator/data/get_data_serie.py`, `_fetch.py` (legacy) | Acceso en vivo BCCh + cache Redis |

```mermaid
flowchart LR
    CAT["catalog.json\n(cuadros + series + classification\n+ source_url)"] --> ING["ingest_series.py\nrun_ingest()"]
    BDE[("API BDE\nSieteRestWS\nGetSeries")] --> ING
    ING -->|"1 JSON por cuadro × frecuencia"| DS[("orchestrator/memory/\ndata_store/*.json")]
    DS --> SRCH["search_output_payloads\n(catalog_data_search.py)"]
    SRCH --> DN["nodo DATA\n(observations = payload)"]
```

---

## 1. `catalog.json`: el catálogo curado

`orchestrator/catalog/catalog.json` es un dict `{nombre_de_cuadro: {classification, source_url, series[]}}` mantenido a mano. Es la **fuente de verdad** de qué cuadros conoce PIBot (~30 cuadros: IMACEC en sus 4 variantes, PIB por actividad/gasto/regional/per cápita, participaciones, contribuciones, series históricas empalmadas, etc.). Ejemplo de entrada:

```json
"IMACEC, volumen a precios del año anterior encadenado, series empalmadas (promedio 2018=100)": {
  "classification": {
    "indicator": "imacec",
    "calc_mode": ["original", "prev_period", "yoy"],
    "seasonality": "nsa",
    "frequency": ["m", "q", "a"],
    "price": "enc",
    "has_activity": [0, 1],
    "has_region": 0,
    "has_investment": 0
  },
  "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN2018_IMACEC_01_A",
  "series": [
    { "id": "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M", "short_title": "Imacec",
      "classification": { "indicator": "imacec" }, "long_title": "IMACEC" },
    { "id": "F032.IMC.IND.Z.Z.EP18.PB.Z.0.M", "short_title": "Producción de bienes",
      "classification": { "activity": "bienes" }, ... }
  ]
}
```

La `classification` del cuadro usa exactamente los mismos ejes que produce el clasificador + reglas (`indicator`, `calc_mode`, `seasonality`, `frequency`, `price`, `has_activity/region/investment`, `hist`, `region`) — por eso la selección del cuadro en runtime es un simple match de filtros ([04 §1.2](04-nodo-data.md#12-selección-del-cuadro)). Los campos lista expresan "este cuadro sirve para cualquiera de estos valores".

Cada serie lleva su `classification_series` propia (p. ej. `{"activity": "mineria"}`), que permite el filtrado fino dentro del cuadro y el match de región en cuadros multi-región.

---

## 2. `BDEClient`: la API de series del BCCh

`orchestrator/api/bde_client.py:11-120`. Consulta `GET {BDE_BASE_URL}?user=…&pass=…&function=GetSeries&timeseries=<id>` (default `https://si3.bcentral.cl/SieteRestWS/SieteRestWS.ashx`, credenciales `BDE_USER`/`BDE_PASS`, timeout `BDE_TIMEOUT_SEC`). `_extract_obs` normaliza los tres formatos de payload que puede recibir (lista simple, `{"obs": [...]}` local, y el formato BDE `{"Series": {"Obs": [{indexDateString, value, statusCode}]}}` filtrando `statusCode == "OK"`).

El fichero `orchestrator/catalog/data_store/timeseries.json` versionado en el repo es un **cache de observaciones crudas por series_id** (útil para desarrollo sin credenciales), no confundir con el data_store de payloads.

---

## 3. `ingest_series.py`: cómputo y empaquetado

Entry point: `run_ingest(catalog_path, output_dir)` (`ingest_series.py:796`) o CLI `python -m orchestrator.catalog.ingest_series --catalog … --output …`. Por cada cuadro del catálogo:

### 3.1 Por serie (`build_series_output`, `ingest_series.py:506-604`)

1. **Frecuencia nativa** desde el sufijo del `series_id` (`.M`/`.T`/`.A` → `detect_frequency`).
2. **Fetch** de observaciones vía `BDEClient`; fechas BDE `DD-MM-YYYY` → `period_id` normalizado (`M: YYYY-MM`, `T: YYYY-QN`, `A: YYYY`).
3. **Métricas derivadas** (`compute_derived`) sobre cada bloque, con redondeo a 6 decimales:

   | Campo | Fórmula |
   |---|---|
   | `pct` | `(value_t / value_t-1 − 1) × 100` |
   | `yoy_pct` | `(value_t / value_t-k − 1) × 100`, k=12 (M), 4 (T), 1 (A) |
   | `delta_abs` / `yoy_delta_abs` | diferencias absolutas equivalentes |
   | `acceleration_pct` | `pct_t − pct_t-1` |
   | `acceleration_yoy` | `yoy_pct_t − yoy_pct_t-1` |

   Los primeros k períodos quedan `null` (política `insufficient_history_or_division_by_zero`). En cuadros de **contribución** (`calc_mode='contribution'`) se omiten las tasas derivadas (`skip_derived=True`, flag `derived_rates_enabled=false`): una variación % de una contribución no tiene sentido económico.
4. **Agregaciones por suma** (regla default `sum`): M→T, M→A y T→A generan bloques adicionales `derived_from_M`/`derived_from_T` — así una serie mensual queda consultable también en trimestral y anual con sus propias métricas.
5. **Precalculados por bloque**: `latest_snapshot` (último registro) y `extrema` (`{metric}_max/_min` por métrica) — lo que hace baratas las tools `get_extrema` y las respuestas de "último dato".

### 3.2 Por cuadro (`build_cuadro_output`, `ingest_series.py:670-743`)

- `latest_available` por frecuencia (máximo entre series).
- `cuadro_summaries`: **rankings precalculados** de todas las series por período y frecuencia (consumidos por la tool `rank_series`) + `cuadro_extrema` global.
- Conversión de arrays paralelos a **records período-a-período** (`_convert_block_to_records`) — el formato que leen las tools.
- `notes` con las definiciones de las fórmulas y formatos de período (autodescriptivo para el LLM).

### 3.3 Split por frecuencia (`split_by_frequency`, `ingest_series.py:749-792`)

Cada cuadro se divide en **un JSON por frecuencia disponible** (manteniendo solo el bloque, snapshot, extrema y rankings de esa frecuencia). Resultado: archivos `<slug-del-cuadro>_M.json` / `_T.json` / `_A.json` en el directorio de salida (`run_ingest`, `ingest_series.py:822-828`), con `frequency` a nivel raíz — el campo por el que filtra `search_output_payloads`.

### 3.4 Esquema del payload final

```text
{
  dataset_meta: { generated_at_utc, pipeline_version, source: "BDE",
                  null_policy, rounding{...} },
  cuadro_id, cuadro_name, source_url,
  classification: { indicator, calc_mode, seasonality, frequency, price,
                    has_activity, has_region, has_investment, [hist], [region] },
  notes: { period_format, rates_definition, aggregation_rule_default, ... },
  frequency: "M" | "T" | "A",
  latest_available: { "<freq>": "<period>" },
  series: [
    {
      series_id, short_title, long_title,
      classification_series: { activity | region | ... },
      series_freq, aggregation_rule: "sum",
      is_contribution, derived_rates_enabled,
      data: { "<freq>": { records: [
        { period, value, pct, yoy_pct, delta_abs, yoy_delta_abs,
          acceleration_pct, acceleration_yoy }, ... ] } },
      latest_snapshot: { "<freq>": {...} },
      extrema: { "<freq>": { value_max, value_min, yoy_pct_max, ... } }
    }, ...
  ],
  cuadro_summaries: {
    rankings: { "<freq>": { "<period>": [ {series_id, value, pct, yoy_pct}, ... ] } },
    cuadro_extrema: { "<freq>": {...} }
  }
}
```

---

## 4. Dónde y cuándo se genera el data_store

El directorio runtime es `orchestrator/memory/data_store/` (`_DATA_STORE_DIR` en `orchestrator/graph/nodes/data.py:35`). **No está versionado en git** — un clone recién hecho no lo tiene (varios tests que lo requieren fallan localmente por eso). Se materializa así:

- **Build de Docker** (mecanismo oficial): el stage 2 `ingest` de `backend/Dockerfile:23-39` ejecuta `python -m orchestrator.catalog.ingest_series --catalog orchestrator/catalog/catalog.json --output orchestrator/memory/data_store` con las credenciales `BDE_USER`/`BDE_PASS` pasadas como build args, y el stage 3 `runtime` copia el resultado a la imagen (`COPY --from=ingest …`). El dataset queda **horneado en la imagen**: actualizar datos = reconstruir la imagen (el workflow de CI lo hace en cada push, ver [09 §4](09-configuracion-despliegue.md#4-kubernetes-y-ci)).
- **Manual en desarrollo**: el mismo comando desde la raíz del repo.
- La flag `INGEST_ON_START` existe en la configuración (`config.py:68-70`, `.env.example`, configmap K8s) pero **hoy ningún módulo la consume** — es una previsión no cableada; la ingesta en arranque no ocurre.

Herramienta de reparación relacionada: `scripts/fix_imacec_aggregate.py` reutiliza funciones de la ingesta para regenerar el agregado IMACEC de un payload existente.

---

## 5. Capa legacy: acceso en vivo BCCh + Redis

Antes del data_store, el nodo DATA consultaba la API BCCh en vivo con cache Redis. Ese código sigue en el repo pero **fuera del flujo activo**:

| Módulo | Estado | Notas |
|---|---|---|
| `orchestrator/data/get_data_serie.py` (1.786 líneas) | Legacy, usado solo por herramientas | `get_series_api_rest_bcch` (fetch + normalización + pct/yoy + resampleo D/M/Q/A) y `get_series_from_redis` (cache con clave `series_id+frecuencia+agg`). Lo usan `tools/warm_redis_cache.py` (precalentar cache) y `tools/test_bcch_connectivity.py` |
| `orchestrator/data/_fetch.py` | Legacy, **sin importadores activos** | Ramas de fetch por calc_mode de la arquitectura anterior (`fetch_contribution`, `fetch_general_breakdown`, `fetch_specific_series`) |
| `orchestrator/catalog/catalog_lookup.py`, `catalog_search.py` | Legacy | Búsqueda de series en el catálogo por texto; hoy solo los referencian tests (`tests/test_series_search_hist_family.py`) |
| Variables `USE_REDIS_CACHE`, `REDIS_URL` (para series) | Operativas solo para la capa legacy y el intent store | El flujo DATA activo no toca Redis |

La consecuencia arquitectónica del cambio: **frescura de datos = frescura de la imagen Docker** (o de la última ingesta manual), a cambio de latencia estable, cero dependencia runtime de la API BDE y métricas/extremos/rankings precalculados y auditables.

## Documentos relacionados

- [04 · Nodo DATA](04-nodo-data.md) — el consumidor del data_store.
- [09 · Configuración y despliegue](09-configuracion-despliegue.md) — build args, CI y credenciales BDE.
