# Plan de Migración: Nuevas Entradas del Catálogo y Módulo metric_policy

**Fecha de análisis:** 2026-07-02  
**Origen (SOURCE):** `pibot/bc_pibot/` (proyecto monolítico, versión de referencia)  
**Destino (DESTINATION):** `bc-pibot-main/` (proyecto modular, versión de producción)

---

## Resumen Ejecutivo

El análisis comparativo de los catálogos y el código fuente entre ambos proyectos detectó **3 cambios** pendientes de migrar al proyecto destino (`bc-pibot-main`):

| # | Tipo | Archivo | Acción |
|---|------|---------|--------|
| 1 | Catálogo | `orchestrator/catalog/catalog.json` | Agregar entrada histórica (gastos a precios corrientes) |
| 2 | Catálogo | `orchestrator/catalog/catalog.json` | Agregar entrada PIB per cápita regional |
| 3 | Módulo Python | `orchestrator/data/metric_policy.py` | Crear archivo nuevo (copiar desde SOURCE) |

**Archivos confirmados como IDÉNTICOS** (no requieren cambios):
- `rules/post_classifier.py` — Rules 01–18 + RuleGreeting
- `orchestrator/graph/state.py`
- `orchestrator/data/_fetch.py`
- `orchestrator/catalog/catalog_lookup.py`
- `orchestrator/normalizer/normalizer.py` — ya maneja `pib_per_capita`
- `orchestrator/data/_instructions.py` — ya tiene funciones históricas
- `orchestrator/data/_prefetch.py` — ya maneja `pib_per_capita`

---

## Cambio 1: Catálogo — Entrada histórica (precios corrientes)

### Archivo
`bc-pibot-main/orchestrator/catalog/catalog.json`

### Descripción
Agregar el cuadro de Gasto del PIB en información histórica anual desde 1960, a **precios corrientes**. Esta entrada complementa la ya existente `"Gasto del PIB volumen a precios del año anterior encadenado, referencia 2018, información histórica"` (que usa `price: "enc"`).

### Dónde insertar
Inmediatamente después de la entrada `"Gasto del PIB volumen a precios del año anterior encadenado, referencia 2018, información histórica (miles de millones de pesos encadenados)"`, antes del cierre `}` del JSON raíz.

### JSON a agregar

```json
  ,
  "Gasto del producto interno bruto, información histórica, a precios corrientes (anual desde 1960)": {
    "classification": {
      "indicator": "pib",
      "calc_mode": ["original", "prev_period", "yoy"],
      "seasonality": "nsa",
      "frequency": "a",
      "price": "co",
      "has_activity": 0,
      "has_region": 0,
      "has_investment": [1, 0],
      "hist": 1
    },
    "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN_PIB_HIST_TOT/637159154009091991",
    "series": [
      {"id": "F032.PIB.FLU.N.CLP.HIST.Z.Z.0.A", "short_title": "PIB", "classification": {"indicator": "pib"}, "long_title": "Producto Interno Bruto (histórico, precios corrientes)"},
      {"id": "F033.DDI.FLU.N.CLP.HIST.0.A", "short_title": "Demanda interna", "classification": {"investment": "demanda_interna"}, "long_title": "Demanda interna (histórico, precios corrientes)", "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN_PIB_HIST_GDI/637159154217791991"},
      {"id": "F033.CTO.FLU.N.CLP.HIST.0.A", "short_title": "Consumo total", "classification": {"investment": "consumo_total"}, "long_title": "Consumo total (histórico, precios corrientes)", "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN_PIB_HIST_GCT/637159154896891991"},
      {"id": "F033.CPR.FLU.N.CLP.HIST.0.A", "short_title": "Consumo de hogares e IPSFL", "classification": {"investment": "consumo"}, "long_title": "Consumo de hogares e Instituciones Privadas Sin Fines de Lucro (histórico, precios corrientes)", "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN_PIB_HIST_GCHI/637159155114491991"},
      {"id": "F033.COG.FLU.N.CLP.HIST.0.A", "short_title": "Consumo Gobierno", "classification": {"investment": "consumo_gobierno"}, "long_title": "Consumo Gobierno (histórico, precios corrientes)", "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN_PIB_HIST_GCG/637159155356491991"},
      {"id": "F033.FKF.FLU.N.CLP.HIST.0.A", "short_title": "Formación bruta de capital fijo", "classification": {"investment": "inversion_fijo"}, "long_title": "Formación bruta de capital fijo (histórico, precios corrientes)", "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN_PIB_HIST_GFBCF/637159155559441991"},
      {"id": "F033.XBS.FLU.N.CLP.HIST.0.A", "short_title": "Exportaciones de bienes y servicios", "classification": {"investment": "exportacion"}, "long_title": "Exportaciones de bienes y servicios (histórico, precios corrientes)", "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN_PIB_HIST_GEBS/637159155773741991"},
      {"id": "F033.IBS.FLU.N.CLP.HIST.0.A", "short_title": "Importaciones de bienes y servicios", "classification": {"investment": "importacion"}, "long_title": "Importaciones de bienes y servicios (histórico, precios corrientes)", "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN_PIB_HIST_GIBS/637159155999991991"}
    ]
  }
```

### Características de clasificación
- `hist: 1` → activa routing a cuadros históricos en `Rule13_Historicos`
- `price: "co"` → precios corrientes (complementa la versión `"enc"` ya existente)
- `frequency: "a"` → solo frecuencia anual (serie desde 1960)
- `has_investment: [1, 0]` → admite consultas con y sin desagregación por componente de gasto

### Series (IDs clave)
| Serie ID | Descripción |
|----------|-------------|
| `F032.PIB.FLU.N.CLP.HIST.Z.Z.0.A` | PIB total histórico |
| `F033.DDI.FLU.N.CLP.HIST.0.A` | Demanda interna |
| `F033.CTO.FLU.N.CLP.HIST.0.A` | Consumo total |
| `F033.CPR.FLU.N.CLP.HIST.0.A` | Consumo hogares e IPSFL |
| `F033.COG.FLU.N.CLP.HIST.0.A` | Consumo gobierno |
| `F033.FKF.FLU.N.CLP.HIST.0.A` | Formación bruta de capital fijo |
| `F033.XBS.FLU.N.CLP.HIST.0.A` | Exportaciones |
| `F033.IBS.FLU.N.CLP.HIST.0.A` | Importaciones |

---

## Cambio 2: Catálogo — PIB per cápita por región

### Archivo
`bc-pibot-main/orchestrator/catalog/catalog.json`

### Descripción
Agregar el cuadro de PIB per cápita **desagregado por región** (16 regiones, frecuencia anual, en USD). Esta entrada es distinta del cuadro de PIB per cápita nacional (`"PIB per capita, referencia 2018 (USD)"`) que ya existe en el catálogo con un único `indicator: "pib_per_capita"` y `has_region: 0`.

### Dónde insertar
Después del Cambio 1 (o inmediatamente después de `"Gasto del PIB volumen...información histórica"`), antes del cierre `}` del JSON raíz. Debe ser la última entrada del archivo.

### JSON a agregar

```json
  ,
  "PIB per cápita por región, referencia 2018 (USD)": {
    "classification": {
      "indicator": "pib_per_capita",
      "calc_mode": ["original", "prev_period", "yoy"],
      "seasonality": "nsa",
      "frequency": "a",
      "price": "enc",
      "has_activity": 0,
      "has_region": 1,
      "has_investment": 0
    },
    "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_ESTADIST_REGIONAL/MN_REGIONAL1/CCNN2018_PIB_REGIONAL_PERCAPITA",
    "series": [
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.15.0.A", "short_title": "Región de Arica y Parinacota", "classification": {"region": "arica_parinacota"}, "long_title": "PIB per cápita para la Región de Arica y Parinacota"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.01.0.A", "short_title": "Región de Tarapacá", "classification": {"region": "tarapaca"}, "long_title": "PIB per cápita para la Región de Tarapacá"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.02.0.A", "short_title": "Región de Antofagasta", "classification": {"region": "antofagasta"}, "long_title": "PIB per cápita para la Región de Antofagasta"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.03.0.A", "short_title": "Región de Atacama", "classification": {"region": "atacama"}, "long_title": "PIB per cápita para la Región de Atacama"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.04.0.A", "short_title": "Región de Coquimbo", "classification": {"region": "coquimbo"}, "long_title": "PIB per cápita para la Región de Coquimbo"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.05.0.A", "short_title": "Región de Valparaíso", "classification": {"region": "valparaiso"}, "long_title": "PIB per cápita para la Región de Valparaíso"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.13.0.A", "short_title": "Región Metropolitana de Santiago", "classification": {"region": "metropolitana"}, "long_title": "PIB per cápita para la Región Metropolitana de Santiago"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.06.0.A", "short_title": "Región del Libertador General Bernardo OHiggins", "classification": {"region": "ohiggins"}, "long_title": "PIB per cápita para la Región del Libertador General Bernardo OHiggins"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.07.0.A", "short_title": "Región del Maule", "classification": {"region": "maule"}, "long_title": "PIB per cápita para la Región del Maule"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.16.0.A", "short_title": "Región de Ñuble", "classification": {"region": "nuble"}, "long_title": "PIB per cápita para la Región de Ñuble"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.08.0.A", "short_title": "Región del Biobío", "classification": {"region": "biobio"}, "long_title": "PIB per cápita para la Región del Biobío"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.09.0.A", "short_title": "Región de La Araucanía", "classification": {"region": "araucania"}, "long_title": "PIB per cápita para la Región de La Araucanía"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.14.0.A", "short_title": "Región de Los Ríos", "classification": {"region": "los_rios"}, "long_title": "PIB per cápita para la Región de Los Ríos"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.10.0.A", "short_title": "Región de Los Lagos", "classification": {"region": "los_lagos"}, "long_title": "PIB per cápita para la Región de Los Lagos"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.11.0.A", "short_title": "Región de Aysén del General Carlos Ibáñez del Campo", "classification": {"region": "aysen"}, "long_title": "PIB per cápita para la Región de Aysén del General Carlos Ibáñez del Campo"},
      {"id": "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.12.0.A", "short_title": "Región de Magallanes y de la Antártica Chilena", "classification": {"region": "magallanes"}, "long_title": "PIB per cápita para la Región de Magallanes y de la Antártica Chilena"}
    ]
  }
```

### Características de clasificación
- `indicator: "pib_per_capita"` → diferencia este cuadro del PIB per cápita nacional
- `has_region: 1` → habilita filtrado por región; el normalizer ya resuelve alias regionales
- `frequency: "a"` → solo frecuencia anual
- `price: "enc"` → volumen encadenado referencia 2018, en USD

### Distinción respecto al cuadro nacional ya existente
| Campo | Nacional (ya existe) | Regional (a agregar) |
|-------|---------------------|----------------------|
| `has_region` | `0` | `1` |
| Nº series | 1 (`F032.PIB.PP...`) | 16 (`F035.PPCP...`) |
| `source_url` | `PEM_ACTyDDA_IndMacA_2_2018` | `CCNN2018_PIB_REGIONAL_PERCAPITA` |

---

## Cambio 3: Nuevo módulo `metric_policy.py`

### Archivo
`bc-pibot-main/orchestrator/data/metric_policy.py`  *(crear desde cero)*

### Descripción
Copiar el módulo `metric_policy.py` que existe en el proyecto SOURCE (`pibot/bc_pibot/orchestrator/data/metric_policy.py`) al proyecto DESTINATION. Este módulo contiene la lógica centralizada de resolución de métricas de respuesta.

### Ruta origen
```
/Users/hernanfernandez/Documents/01 Workspace/Notebooks/pibot/bc_pibot/orchestrator/data/metric_policy.py
```

### Ruta destino
```
bc-pibot-main/orchestrator/data/metric_policy.py
```

### Funciones principales del módulo

| Función | Firma | Descripción |
|---------|-------|-------------|
| `resolve_response_metric` | `(intent_cls, calc_mode_cls, price_ent, indicator_ent) → str` | Tabla de verdad determinista para elegir la métrica de respuesta |
| `cuadro_supports` | `(cuadro, metric) → bool` | Verifica si un cuadro soporta una métrica dada |
| `cuadro_price_kind` | `(cuadro) → str` | Retorna `'nominal'`, `'real'` o `'mixed'` |
| `methodology_note_for_price_gap` | `(requested_price, cuadro) → str` | Genera nota metodológica cuando hay brecha de precio |

### Tabla de verdad de `resolve_response_metric`

| Condición | Métrica resultante |
|-----------|-------------------|
| `intent == "share"` | `"share"` |
| `intent == "contribution"` | `"contribution"` |
| `intent == "variation"` y `calc_mode == "prev_period"` | `"pct"` |
| `intent == "variation"` (cualquier otro) | `"yoy_pct"` |
| `intent == "value"` y `indicator == "imacec"` y `price != "co"` | `"yoy_pct"` |
| `intent == "value"` y `indicator == "pib"` y `price != "co"` | `"yoy_pct"` |
| resto | `"level"` |

### Estado actual
El módulo existe en SOURCE pero **no está conectado** a ningún flujo en producción (ni en SOURCE ni en DESTINATION). Debe copiarse al DESTINATION para futura integración.

### Pasos de integración futura (fuera del alcance de esta migración)
1. Importar en `orchestrator/data/_tools.py`:
   ```python
   from orchestrator.data.metric_policy import resolve_response_metric
   ```
2. Llamar a `resolve_response_metric(...)` dentro de `handle_tool_call` al construir el JSON de respuesta de cada tool call, añadiendo los campos `_response_metric` y `_methodology_note` al payload.
3. Actualizar el SYSTEM_PROMPT en `orchestrator/data/_prompt.py` para asegurarse de que el modelo use `_response_metric` cuando esté presente.

---

## Impacto en la base de datos (`bc-pibot-db-main`)

Los nuevos IDs de series del catálogo deben estar presentes en la base de datos y en Redis para que el chatbot pueda recuperarlos. Es necesario ejecutar el proceso de carga para las nuevas series.

### Series nuevas a cargar

**Cambio 1 — Histórico precios corrientes (8 series):**
```
F032.PIB.FLU.N.CLP.HIST.Z.Z.0.A
F033.DDI.FLU.N.CLP.HIST.0.A
F033.CTO.FLU.N.CLP.HIST.0.A
F033.CPR.FLU.N.CLP.HIST.0.A
F033.COG.FLU.N.CLP.HIST.0.A
F033.FKF.FLU.N.CLP.HIST.0.A
F033.XBS.FLU.N.CLP.HIST.0.A
F033.IBS.FLU.N.CLP.HIST.0.A
```

**Cambio 2 — PIB per cápita regional (16 series):**
```
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.15.0.A  (Arica y Parinacota)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.01.0.A  (Tarapacá)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.02.0.A  (Antofagasta)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.03.0.A  (Atacama)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.04.0.A  (Coquimbo)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.05.0.A  (Valparaíso)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.13.0.A  (Metropolitana)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.06.0.A  (OHiggins)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.07.0.A  (Maule)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.16.0.A  (Ñuble)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.08.0.A  (Biobío)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.09.0.A  (Araucanía)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.14.0.A  (Los Ríos)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.10.0.A  (Los Lagos)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.11.0.A  (Aysén)
F035.PPCP.FLU.R.USD.2018.Z.Z.Z.12.0.A  (Magallanes)
```

### Comando de carga (bc-pibot-db-main)
```bash
# Dentro de bc-pibot-db-main/
python load_series_index.py   # reconstruye el índice de series
# o bien ejecutar el proceso completo:
bash populate.sh
```

---

## Checklist de implementación

### Fase 1 — Catálogo (sin restart de servicio)
- [ ] Hacer backup de `orchestrator/catalog/catalog.json` antes de editar
- [ ] Agregar Entrada 1 (`hist co`) al final del JSON del catálogo
- [ ] Agregar Entrada 2 (`pib_per_capita regional`) al final del JSON del catálogo
- [ ] Validar JSON con `python -c "import json; json.load(open('orchestrator/catalog/catalog.json'))"`
- [ ] Verificar que `catalog_lookup.py` resuelve correctamente las nuevas entradas

### Fase 2 — Módulo metric_policy
- [ ] Copiar `metric_policy.py` de SOURCE a `bc-pibot-main/orchestrator/data/`
- [ ] Verificar que el módulo importa sin errores: `python -c "from orchestrator.data.metric_policy import resolve_response_metric"`

### Fase 3 — Base de datos
- [ ] Ejecutar `load_series_index.py` en `bc-pibot-db-main/` con los 24 nuevos IDs
- [ ] Verificar carga en Redis (si está habilitado)
- [ ] Probar queries de prueba en QA para las nuevas series

### Fase 4 — Pruebas de regresión
- [ ] Ejecutar suite QA: `cd bc-pibot-main && python qa/qa_batch.py`
- [ ] Probar consulta: *"¿Cuál fue el PIB de Chile en 1970 a precios corrientes?"*
- [ ] Probar consulta: *"¿Cuál es el PIB per cápita de la región de Antofagasta?"*
- [ ] Verificar que las consultas existentes (PIB nacional, IMACEC, etc.) no se degradaron

---

## Archivos a modificar (resumen)

```
bc-pibot-main/
├── orchestrator/
│   ├── catalog/
│   │   └── catalog.json          ← MODIFICAR: agregar 2 entradas al final
│   └── data/
│       └── metric_policy.py      ← CREAR: copiar desde bc_pibot/
```

---

## Notas adicionales

### Sobre `REVISAR` en el catálogo SOURCE
El catálogo SOURCE contiene un cuadro marcado con `"################################ REVISAR ################################"` en sus campos `indicator` y `frequency`:
```
"Producto interno bruto por clase de actividad económica, contribución porcentual respecto al periodo anterior, desestacionalizado, referencia 2018"
```
Este cuadro **ya existe en el DESTINATION** (bc-pibot-main) con la misma anotación `REVISAR`. No se requiere acción.

### Sobre el cuadro de Gasto histórico encadenado (ya presente)
El cuadro `"Gasto del PIB volumen a precios del año anterior encadenado, referencia 2018, información histórica"` (`hist:1`, `price:"enc"`) **ya existe en bc-pibot-main**. El Cambio 1 de este plan agrega únicamente la variante a precios corrientes (`price:"co"`), que es la que faltaba.
