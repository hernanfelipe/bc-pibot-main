# 09 · Configuración, despliegue, testing y QA

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [08 · Backend, API y streaming](08-backend-api-streaming.md)

Este documento cubre la configuración centralizada (`config.py`), el inventario de variables de entorno, los tres modos de despliegue (local, Docker Compose, Kubernetes con CI) y la infraestructura de pruebas y QA.

| Archivos que cubre | Rol |
|---|---|
| `config.py`, `.env.example` | Configuración y modo Azure |
| `docker-compose.yml`, `backend/Dockerfile` | Despliegue con contenedores |
| `k8s/*.yaml`, `.github/workflows/deploy-backend.yml` | AKS + CI/CD |
| `tests/`, `qa/`, `tools/` | Pruebas, QA automatizado y utilidades |
| `pyproject.toml`, `backend/requirements.txt` | Dependencias |

---

## 1. `config.py`

Módulo de configuración que se importa temprano en todo el proyecto (carga `.env` con `python-dotenv`). Tres responsabilidades no triviales:

### 1.1 Modo Azure OpenAI transparente (`config.py:21-141`)

Con `USE_AZURE=true`, **todo consumidor de OpenAI** (SDK crudo del nodo DATA, LangChain del RAG, embeddings) apunta a Azure sin cambiar su código:

- Se sobreescriben en `os.environ`: `OPENAI_API_KEY := AZURE_OPENAI_API_KEY` y `OPENAI_BASE_URL := {AZURE_OPENAI_ENDPOINT}/openai/deployments/{modelo}` — variables que ambos SDK leen automáticamente.
- `get_httpx_client()` / `get_async_httpx_client()` devuelven clientes httpx con un **event hook** (`_azure_request_hook`) que por request: convierte `Authorization: Bearer` → header `api-key`, agrega `?api-version=…`, y **redirige `/embeddings` al deployment de embeddings** cuando difiere del de chat. Por eso `LLMAdapter`, `OpenAIEmbeddings` y el cliente del nodo DATA se construyen siempre con `http_client=get_httpx_client()`.

### 1.2 SSL corporativo (`config.py:79-152`)

`SSL_VERIFY` acepta `true`/`false`/ruta a bundle CA. Con `false` (proxy corporativo con certificados self-signed) se parchea además el contexto HTTPS global de Python y se silencian los warnings de urllib3.

### 1.3 Constantes y `Settings`

Constantes a nivel de módulo consumidas por el resto del código (`PREDICT_URL`, `BDE_*`, `REDIS_URL`, `LOG_LEVEL`, …) y una dataclass `Settings`/`get_settings()` legacy (validación de `OPENAI_API_KEY`, nombre del bot) usada por scripts.

---

## 2. Variables de entorno (inventario operativo)

| Grupo | Variable | Default | Uso |
|---|---|---|---|
| LLM | `OPENAI_API_KEY` / `OPENAI_MODEL` | — / `gpt-4.1` (adapters) | Todos los LLM |
| | `OPENAI_EMBEDDINGS_MODEL` | `text-embedding-3-large` | Embeddings RAG |
| | `USE_AZURE`, `AZURE_OPENAI_*` | false | Modo Azure (§1.1) |
| | `DATA_RESPONSE_TEMPERATURE`, `MAX_TOOL_LOOPS` | 0.0 / 16 | Nodo DATA |
| Clasificador | `PREDICT_URL` | `http://localhost:8000/predict` | Microservicio intent-api (setfit `routing_tree` + JointBERT NER) |
| | `PREDICT_TIMEOUT_SECONDS` | 10 | Timeout de clasificación |
| | `PIBOT_INTENT_CONFIDENCE_THRESHOLD` | 0.65 | Umbral heads activity/region/investment |
| Router (árbol) | `ROUTER_TAU_MACRO` | 0.5 | Nivel 1: bajo el umbral ⇒ fallback (saludo/off-topic) |
| | `ROUTER_TAU_SCOPE` | **0.7** | Nivel 2 (gate crítico): bajo el umbral ⇒ fallback caso `econ_out_of_scope` (guardrail) |
| | `ROUTER_TAU_TYPE` | 0.5 | Nivel 3: piso para data/metodologia/calendario; ninguna ⇒ fallback |
| Datos BDE | `BDE_USER`/`BDE_PASS` (alias `BCCH_USER`/`BCCH_PASS`) | — | API SieteRestWS (ingesta) |
| | `BDE_BASE_URL`, `BDE_TIMEOUT_SEC` | URL oficial / 15 | |
| Memoria | `PG_DSN` | `postgresql://postgres:postgres@localhost:5432/pibot` | Turnos, facts, intents, checkpoints |
| | `PG_FORCE_LOCALHOST` | **1** | Si 1, ignora `PG_DSN` y usa localhost (poner **0** en Docker/K8s) |
| | `REQUIRE_PG_MEMORY` | 0 | 1 ⇒ sin Postgres el backend no levanta |
| | `MEMORY_MAX_TURNS_PROMPT` / `_STORE` | 8 / 200 | Ventana LLM / tope fallback |
| | `LANGGRAPH_CHECKPOINT_NS`, `LANGGRAPH_AUTO_SETUP`, `PG_POOL_SIZE` | memory / 1 / 5 | Checkpointer |
| Intents | `INTENT_TABLE`, `INTENT_TTL_DAYS`, `INTENT_TTL_SECONDS` | intents / — / — | Intent store PG/Redis |
| RAG | `RAG_ENABLED`, `RAG_BACKEND` | true / pgvector | Retriever |
| | `RAG_PGVECTOR_URL` (o `PG_DSN`), `RAG_PGVECTOR_COLLECTION` | — / methodology | PGVector |
| | `RAG_TOP_K`, `RAG_CONTEXT_MAX_CHARS` | 20 / 8000 | Recuperación |
| | `RAG_MIN_DOCS`, `RAG_MIN_CONTEXT_CHARS` | 1 / 250 | Guardrail de evidencia |
| | `RAG_FAISS_PATH`, `RAG_CHROMA_PATH` | — | Backends alternativos |
| Redis | `REDIS_URL`, `USE_REDIS_CACHE` | — / true | Intent store fallback + capa legacy de series |
| Backend | `BACKEND_PORT`, `CORS_ORIGINS`, `LOG_LEVEL` | 8512 / localhost:8513,3000 / INFO | FastAPI |
| | `SSL_VERIFY` | true | §1.2 |
| Otros | `RUN_MAIN_LOG` | run_main.log | Log en fichero del clasificador |
| | `STREAM_CHUNK_LOGS` | 0 | Log de cada chunk (debug) |
| | `INGEST_ON_START` | 0 | **Declarada pero no cableada** (la ingesta ocurre en build, ver [05 §4](05-pipeline-datos.md#4-dónde-y-cuándo-se-genera-el-data_store)) |

`.env.example` es la plantilla mínima; el configmap de K8s (`k8s/configmap.yaml`) muestra la combinación de producción (Azure ON, `REQUIRE_PG_MEMORY=true`, `PREDICT_URL=http://pibert-api/predict`, `SSL_VERIFY=false`).

---

## 3. Despliegue

### 3.1 Mapa de servicios y repos

```mermaid
flowchart LR
    subgraph repo bc-pibot-front
        FE["frontend React+Vite\n(nginx) :8513"]
    end
    subgraph "repo bc-pibot (este)"
        BE["backend FastAPI+LangGraph\n:8512"]
    end
    subgraph repo bc-pibot-db
        PG[("pibot-postgres\nPostgres 16 + pgvector\n(memoria + RAG)")]
        RD[("redis-pibot")]
    end
    subgraph "servicio aparte"
        IA["intent-api (pibert)\nJointBERT /predict"]
    end
    EXT[("API BDE BCCh\n(solo en ingesta/build)")]
    AOAI[("Azure OpenAI /\nOpenAI")]

    FE -->|"SSE /api/chat"| BE
    BE --> PG
    BE --> RD
    BE -->|"POST /predict"| IA
    BE --> AOAI
    BE -.->|build de imagen| EXT
```

### 3.2 Local (desarrollo)

```bash
uv sync                       # Python 3.12 gestionado con uv
uvicorn backend.main:app --host 0.0.0.0 --port 8512 --reload \
  --reload-dir backend --reload-dir orchestrator
```

Requiere: Postgres+Redis del repo `bc-pibot-db` corriendo, `PREDICT_URL` apuntando a un intent-api accesible, `.env` completo y el data_store generado (ingesta manual, [05 §4](05-pipeline-datos.md#4-dónde-y-cuándo-se-genera-el-data_store)). El frontend se sirve desde `../bc-pibot-front` con `npm run dev` (puerto 8513).

### 3.3 Docker Compose (`docker-compose.yml`)

Dos servicios: `backend` (build de `backend/Dockerfile` con build-args `BDE_USER/BDE_PASS`) y `frontend` (build del repo hermano `../bc-pibot-front`). Claves:

- Red externa `bc-pibot-db-main_default` para alcanzar `pibot-postgres` y `redis-pibot` del otro compose.
- Overrides de entorno: `PG_FORCE_LOCALHOST=0`, `PG_DSN` y `REDIS_URL` con hostnames de contenedor.
- Healthcheck del backend contra `/api/health`.

El **Dockerfile multi-stage** (`backend/Dockerfile`) es parte del diseño de datos:

| Stage | Qué hace |
|---|---|
| 1 `builder` | `uv pip install -r backend/requirements.txt` (deps runtime, sin toolchain) |
| 2 `ingest` | Copia `orchestrator/` + `config.py` y ejecuta la **ingesta completa del data_store** contra la API BDE (usa los build-args de credenciales) |
| 3 `runtime` | python:3.12-slim + libpq5/curl; copia código (`backend/`, `orchestrator/`, `usrfb/`, `config.py`) y el **data_store horneado** desde el stage 2; `CMD uvicorn backend.main:app` |

### 3.4 Kubernetes y CI

- `k8s/backend.yaml`: Deployment `pibot-backend` (namespace `pibot`, imagen `labbcch.azurecr.io/pibot-backend:${IMAGE_TAG}`, 1 réplica, rolling update, requests 250m/512Mi, limits 1cpu/1Gi) + Service.
- `k8s/configmap.yaml` + secret `pibot-backend-secrets`: configuración de producción (§2).
- `k8s/ingress.yaml`: nginx ingress en `pibot.labbcch.local`, path `/api(/|$)(.*)` → servicio :8512, `proxy-read-timeout: 120`.
- CI (`.github/workflows/deploy-backend.yml`): en cada push a main/master, **job build** (docker build+push a ACR con tag = SHA — aquí se re-ingesta el data_store, refrescando los datos) y **job deploy** (runner self-hosted aplica manifiestos con `envsubst` del tag). El microservicio del clasificador se resuelve dentro del cluster como `http://pibert-api/predict`.

---

## 4. Testing, QA y herramientas

### 4.1 Tests (`tests/`)

`uv run pytest tests/`. La suite (~30 archivos) cubre: ruteo por árbol (`test_tree_router` — ramas, umbrales, desempates, scores ausentes, `fallback_case`), nodo fallback unificado (`test_out_of_scope_gate` — 3 casos, no-memoria estructural y sanitizador compartido), reglas de negocio (`test_rule01_contribution`, `test_rule10_participaciones`, `test_imacec_serie_selection`, `test_historical_pib_range`), normalizadores (`test_normalizer_*`, `test_period_normalizer_quarters`), clasificador (`test_classifier_agent`), instrucciones del nodo DATA (`test_response_metric_priority_instruction`, `test_calendar_injection` — inyección por flag `calendar_intent`, `test_rag_sources_footer`), memoria (`test_memory_adapter`, `test_intent_store_pg`, `test_memory_node_resolved_intent_persistence`) y streaming del grafo (`test_agent_graph_streaming`). Verificación end-to-end del ruteo con backends stub: `python tools/e2e_tree_router.py` (6 preguntas canónicas, una por rama del árbol). Los tests con dependencias externas (Postgres/Redis/data_store runtime) fallan en un entorno sin esos servicios — no requieren red OpenAI (mockean adapters).

### 4.2 QA automatizado (`qa/automator/`)

Evaluación end-to-end por **tipo de consulta** (`python -m qa.automator.cli`): carga `qa/input/tipos_consulta.yaml` (12 tipos), genera ~50 variantes por tipo (ejemplos → catálogo → LLM), ejecuta cada variante **sobre el mismo grafo** de producción (`graph_runner`), y califica cada respuesta contra la rúbrica del tipo con **OpenAI como juez** (`grader`), escribiendo reportes JSON/CSV/TXT a `qa/output/runs/<timestamp>/`. Requiere `OPENAI_MODEL` explícito (falla sin él, para que el juez use el mismo modelo del bot). Scripts más simples: `qa/qa.py`, `qa_batch.py`, `qa_interactive.py`.

### 4.3 Herramientas (`tools/`)

| Herramienta | Uso |
|---|---|
| `debug_graph_stream.py` / `debug_graph_invoke.py` / `debug_graph.py` | Ejecutar el grafo desde CLI (streaming/síncrono) |
| `debug_llm*.py`, `debug_data_response_stream.py` | Probar adapters y nodo DATA aislados |
| `check_files_rules.py` | Validador del contrato de símbolos del paquete rules ([03 §5](03-reglas-de-negocio.md#5-aliases-de-compatibilidad)) |
| `warm_redis_cache.py`, `test_bcch_connectivity.py` | Capa legacy BCCh/Redis |
| `setup_memory_tables.py`, `load_series_metadata.py`, `purge_pib_2013_series.py` | Mantenimiento de datos |
| `export_catalog_docx.py`, `extract_questions.py`, `run_small_tests.py`, `tester.py`, `clean.py` | Utilidades varias |

### 4.4 Dependencias clave (`pyproject.toml`)

Python ≥ 3.12 con `uv`. Núcleo: `langgraph[postgres] ≥ 1.0.4`, `langchain ≥ 1.1.2`, `langchain-openai`, `langchain-postgres 0.0.16`, `openai`, `fastapi` + `uvicorn[standard]`, `psycopg`/`psycopg-pool`/`psycopg2-binary`, `pgvector`, `redis`, `pandas`, `openpyxl` (XLSX), `pydantic 2`, `python-dotenv`, `dateparser`. `backend/requirements.txt` es el subconjunto para la imagen Docker.

## Documentos relacionados

- [05 · Pipeline de datos](05-pipeline-datos.md) — por qué la ingesta vive en el build.
- Docs existentes: [`docs/DEPLOY_DOCKER.md`](../DEPLOY_DOCKER.md), [`docs/RESUMEN_EJECUTIVO.md`](../RESUMEN_EJECUTIVO.md), [`qa/automator/README.md`](../../qa/automator/README.md).
