# Traspaso a PROD — bc-pibot-main (backend)

Versión: correcciones QA diciembre (A1–A8) + QA dic-2. Origen: rama
[`v2`](https://github.com/hernanfelipe/bc-pibot-main/tree/v2/traspaso) de `hernanfelipe/bc-pibot-main`, carpeta `traspaso/`.
Destino: repositorio de PROD `bc-pibot-main`.

**35 cambios:** 34 archivos (9 nuevos, 25 a reemplazar) + 1 bloque para pegar en `k8s/configmap.yaml`.

## Cómo pasar cada archivo (desde GitHub, sin mover archivos)
1. Abrir el enlace de la columna **Abrir en GitHub** (rama `v2`, carpeta `traspaso/`).
2. Botón **Copy raw file** (ícono de copiar, arriba a la derecha del archivo).
3. En el repo de PROD, ir a la ruta de la columna **Pegar en PROD**:
   - **Reemplazar**: abrir ese archivo, borrar TODO su contenido y pegar.
   - **Nuevo**: crear el archivo con ese nombre exacto en esa ruta (las carpetas se crean al escribir la ruta, p. ej.
     `src/pages/SyncPage.tsx`) y pegar.
4. Marcar ☐ en la tabla.

La carpeta `traspaso/` tiene la **misma estructura que el repo de PROD**: la ruta destino es la misma sin el prefijo
`traspaso/`. No hay archivos que eliminar en PROD.

## Paso 0 — Antes de empezar: credenciales BDE y rama
- **Secret `BDE_PASS`:** en el repo de PROD, Settings → Secrets and variables → Actions, actualízalo con la clave vigente. El build
  descarga las series y, con credenciales inválidas, **termina en rojo a propósito** con el mensaje "ERROR: credenciales BDE
  inválidas (Codigo -5)…". Así se evita publicar una imagen sin datos.
  - Recomendado: pasar también `BDE_USER` a un secret, para que el log de Actions lo enmascare.
- **Rama:** trabaja en una rama del repo de PROD y haz un solo PR a `main`. Cada push a `main` despliega.
- **Si ya pegaste antes `orchestrator/api/bde_client.py` y `orchestrator/catalog/ingest_series.py`:** vuelve a copiarlos.
  La versión actual corrige el error `No module named 'rules'` del build (actualizada el 2026-12-01).

## Paso 1 — Archivos

| ☐ | # | Abrir en GitHub (rama v2) | Pegar en PROD (ruta) | Acción | Qué trae |
|---|---|---|---|---|---|
| ☐ | 1 | [`traspaso/backend/admin_sync.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/backend/admin_sync.py) | `backend/admin_sync.py` | Nuevo | Panel /sync (API /api/admin/*), salud del sistema y reporte de debug |
| ☐ | 2 | [`traspaso/orchestrator/calendar.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/calendar.py) | `orchestrator/calendar.py` | Nuevo | Calendario de publicaciones administrado desde /sync |
| ☐ | 3 | [`traspaso/orchestrator/catalog/analyses.json`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/catalog/analyses.json) | `orchestrator/catalog/analyses.json` | Nuevo | Catálogo de análisis curados (datos) |
| ☐ | 4 | [`traspaso/orchestrator/catalog/sync.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/catalog/sync.py) | `orchestrator/catalog/sync.py` | Nuevo | Manifiesto, grupos y diferencias de la sincronización |
| ☐ | 5 | [`traspaso/orchestrator/classifier/hybrid.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/classifier/hybrid.py) | `orchestrator/classifier/hybrid.py` | Nuevo | Clasificador híbrido LLM (campos con evidencia verificada) y tabla de rutas |
| ☐ | 6 | [`traspaso/orchestrator/data/view.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/data/view.py) | `orchestrator/data/view.py` | Nuevo | Spec de gráficos, medida del turno y vista del turno |
| ☐ | 7 | [`traspaso/orchestrator/graph/nodes/hybrid.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/nodes/hybrid.py) | `orchestrator/graph/nodes/hybrid.py` | Nuevo | Nodo híbrido: multiserie, análisis, calendario, disponibilidad, historia |
| ☐ | 8 | [`traspaso/orchestrator/rag/admin.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/rag/admin.py) | `orchestrator/rag/admin.py` | Nuevo | Administración de documentos RAG y traza de recuperación |
| ☐ | 9 | [`traspaso/orchestrator/runtime.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/runtime.py) | `orchestrator/runtime.py` | Nuevo | Ajustes en caliente, tiempos por fase y etapas de progreso |
| ☐ | 10 | [`traspaso/backend/main.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/backend/main.py) | `backend/main.py` | Reemplazar | Monta el panel /sync, la salud y el streaming de etapas/gráficos |
| ☐ | 11 | [`traspaso/backend/requirements.txt`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/backend/requirements.txt) | `backend/requirements.txt` | Reemplazar | + pypdf (carga de documentos RAG) |
| ☐ | 12 | [`traspaso/config.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/config.py) | `config.py` | Reemplazar | Flags nuevas (workspace, gráficos, análisis) |
| ☐ | 13 | [`traspaso/orchestrator/api/bde_client.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/api/bde_client.py) | `orchestrator/api/bde_client.py` | Reemplazar | Cliente BDE con control de ritmo y presupuesto de solicitudes |
| ☐ | 14 | [`traspaso/orchestrator/catalog/catalog.json`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/catalog/catalog.json) | `orchestrator/catalog/catalog.json` | Reemplazar | Catálogo BDE sin series inexistentes |
| ☐ | 15 | [`traspaso/orchestrator/catalog/ingest_series.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/catalog/ingest_series.py) | `orchestrator/catalog/ingest_series.py` | Reemplazar | Carga del data_store por grupos y validación de series |
| ☐ | 16 | [`traspaso/orchestrator/classifier/classifier_agent.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/classifier/classifier_agent.py) | `orchestrator/classifier/classifier_agent.py` | Reemplazar | Clasificación BERT + híbrido en paralelo |
| ☐ | 17 | [`traspaso/orchestrator/data/_instructions.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/data/_instructions.py) | `orchestrator/data/_instructions.py` | Reemplazar | Instrucciones dinámicas del redactor |
| ☐ | 18 | [`traspaso/orchestrator/data/_prefetch.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/data/_prefetch.py) | `orchestrator/data/_prefetch.py` | Reemplazar | Prefetch de nivel con la medida resuelta |
| ☐ | 19 | [`traspaso/orchestrator/data/_tools.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/data/_tools.py) | `orchestrator/data/_tools.py` | Reemplazar | Herramientas del LLM: gráficos (frecuencia común, rango real, series punteadas), ranking regional |
| ☐ | 20 | [`traspaso/orchestrator/data/response.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/data/response.py) | `orchestrator/data/response.py` | Reemplazar | Bucle de herramientas con vista del turno y gráficos |
| ☐ | 21 | [`traspaso/orchestrator/graph/agent_graph.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/agent_graph.py) | `orchestrator/graph/agent_graph.py` | Reemplazar | Grafo con nodo híbrido y etapas |
| ☐ | 22 | [`traspaso/orchestrator/graph/nodes/__init__.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/nodes/__init__.py) | `orchestrator/graph/nodes/__init__.py` | Reemplazar | Exporta el nodo híbrido |
| ☐ | 23 | [`traspaso/orchestrator/graph/nodes/classify.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/nodes/classify.py) | `orchestrator/graph/nodes/classify.py` | Reemplazar | Nodo de clasificación con el híbrido |
| ☐ | 24 | [`traspaso/orchestrator/graph/nodes/data.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/nodes/data.py) | `orchestrator/graph/nodes/data.py` | Reemplazar | Nodo de datos: workspace (sólo si el cuadro sirve), gráficos, período publicado, primer dato, premisa |
| ☐ | 25 | [`traspaso/orchestrator/graph/nodes/ingest.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/nodes/ingest.py) | `orchestrator/graph/nodes/ingest.py` | Reemplazar | Ruta híbrida, seguimiento fuera de alcance, workspace |
| ☐ | 26 | [`traspaso/orchestrator/graph/nodes/llm.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/nodes/llm.py) | `orchestrator/graph/nodes/llm.py` | Reemplazar | Nodos RAG/general con trazas y respuestas fijas |
| ☐ | 27 | [`traspaso/orchestrator/graph/session.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/session.py) | `orchestrator/graph/session.py` | Reemplazar | Persiste el workspace de la sesión |
| ☐ | 28 | [`traspaso/orchestrator/graph/state.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/state.py) | `orchestrator/graph/state.py` | Reemplazar | Estado: workspace, híbrido, eventos de UI |
| ☐ | 29 | [`traspaso/orchestrator/graph/suggestions.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/graph/suggestions.py) | `orchestrator/graph/suggestions.py` | Reemplazar | Sugerencias de seguimiento |
| ☐ | 30 | [`traspaso/orchestrator/llm/llm_adapter.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/llm/llm_adapter.py) | `orchestrator/llm/llm_adapter.py` | Reemplazar | Prompts (PIBot no entrega valores de otros indicadores) |
| ☐ | 31 | [`traspaso/orchestrator/normalizer/_vocab.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/normalizer/_vocab.py) | `orchestrator/normalizer/_vocab.py` | Reemplazar | Vocabulario |
| ☐ | 32 | [`traspaso/orchestrator/normalizer/normalizer.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/normalizer/normalizer.py) | `orchestrator/normalizer/normalizer.py` | Reemplazar | Normalizador |
| ☐ | 33 | [`traspaso/orchestrator/utils/component_normalizer.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/orchestrator/utils/component_normalizer.py) | `orchestrator/utils/component_normalizer.py` | Reemplazar | Componentes del gasto |
| ☐ | 34 | [`traspaso/rules/post_classifier.py`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/rules/post_classifier.py) | `rules/post_classifier.py` | Reemplazar | Reglas de negocio (tipo de cálculo, primer dato) |

## Paso 2 — Bloque en `k8s/configmap.yaml` (NO reemplazar el archivo)

| ☐ | Abrir en GitHub (rama v2) | Pegar en PROD | Acción |
|---|---|---|---|
| ☐ | [`traspaso/k8s/configmap.BLOQUE.yaml`](https://github.com/hernanfelipe/bc-pibot-main/blob/v2/traspaso/k8s/configmap.BLOQUE.yaml) | `k8s/configmap.yaml` | Copiar su contenido y **pegarlo al final de `data:`** (con la misma sangría de 2 espacios) |

No cambiar `BDE_USER` / `BCCH_USER` (quedan los de PROD). El bloque no tiene secretos.

## Paso 3 — Verificar

| ☐ | Comprobación |
|---|---|
| ☐ | En PROD, el commit/PR muestra exactamente 35 archivos (34 + `k8s/configmap.yaml`) |
| ☐ | No hay cambios en `.github/workflows/`, `backend/Dockerfile` ni `k8s/backend.yaml` |
| ☐ | Tras el deploy: `GET /api/health` → 200; `/sync` → Clasificador "híbrido activo" |
| ☐ | `/sync` → Carga FULL (regenera el data_store con el catálogo nuevo) |
| ☐ | `/sync` → Calendario: cargar el calendario de publicaciones vigente |

## No se traspasa

| Archivo | Motivo |
|---|---|
| `pyproject.toml`, `uv.lock` | La imagen instala desde `backend/requirements.txt` |
| `.github/workflows/deploy-backend.yml` | Sólo cambia el usuario BDE de desarrollo |
| `orchestrator/memory/data_store/` | Se regenera con `/sync` |
| `tests/`, `tools/`, `docs/`, `qa/`, `fix/`, `classifier/`, `.env*`, `docker-compose.yml` | Sólo desarrollo |
| Repositorio `bc-pibot-db-main` | Sin cambios para esta versión |
