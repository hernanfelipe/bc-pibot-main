# PIBot — Documentación técnica y funcional detallada

> Manual de referencia integral de **PIBot v0.4.x**, el asistente económico conversacional del Banco Central de Chile.
> Escrito a partir del código fuente como conocimiento primario; cada afirmación relevante cita `archivo:línea`.

## ¿Qué es PIBot?

PIBot responde en lenguaje natural preguntas **de datos** ("¿cuánto creció el IMACEC en enero?", "¿qué actividad impulsó el PIB?") y **metodológicas** ("¿qué mide el IMACEC?", "¿cuándo se publica el próximo PIB?") sobre el **PIB** y el **IMACEC** de Chile, combinando tres fuentes:

1. **Series oficiales del BCCh** (API BDE), pre-procesadas en un *data_store* de cuadros con métricas derivadas.
2. **RAG metodológico** sobre documentos internos indexados en PGVector.
3. **Memoria conversacional** en PostgreSQL (turnos, hechos de sesión, intents, checkpoints), que habilita seguimientos multi-turno ("¿y el de 2023?").

Su rasgo arquitectónico central: cada turno se procesa como una pasada por un **grafo de nodos LangGraph** con estado tipado compartido, donde la *percepción* del lenguaje la hace un clasificador ML remoto y la *política de dominio* la aplican reglas deterministas auditables.

## Stack tecnológico

| Capa | Tecnología | Dónde |
|---|---|---|
| Frontend | React + Vite (SPA, nginx), streaming SSE con efecto typewriter | repo hermano [`bc-pibot-front`](https://github.com/BancoCentraldeChile) |
| Backend API | FastAPI + uvicorn, SSE | `backend/main.py` |
| Orquestación | **LangGraph 1.x** (StateGraph + checkpointer Postgres) | `orchestrator/graph/` |
| Clasificación | Microservicio **JointBERT multi-head** (`intent-api`, vía `PREDICT_URL`) + normalización local | `orchestrator/classifier/`, `orchestrator/normalizer/` |
| Reglas de negocio | 18 reglas deterministas post-clasificador | `orchestrator/rules/` |
| Respuesta de datos | OpenAI **function calling** (`gpt-4.1`, 6 tools, temp 0) sobre payloads precalculados | `orchestrator/data/` |
| RAG | PGVector (fallback FAISS/Chroma) + embeddings OpenAI + guardrail de evidencia | `orchestrator/rag/`, `orchestrator/llm/` |
| Persistencia | PostgreSQL 16 + pgvector; Redis (intent store fallback / cache legacy) | repo hermano [`bc-pibot-db`](https://github.com/BancoCentraldeChile/bc-pibot-db) |
| LLM providers | OpenAI directo o **Azure OpenAI transparente** (override de env + hooks httpx) | `config.py` |
| Infra | Docker Compose · AKS (ACR + GitHub Actions) | `docker-compose.yml`, `k8s/`, `.github/workflows/` |

## Arquitectura de servicios

```mermaid
flowchart LR
    subgraph Cliente
        UI["React SPA :8513\n(typewriter ~240 c/s)"]
    end
    subgraph "Backend :8512 (este repo)"
        API["FastAPI\nPOST /api/chat (SSE)"]
        subgraph "Grafo LangGraph"
            IN[ingest] --> CL[classify] --> RT{"router (árbol)"}
            RT -->|data| DT[data]
            RT -->|rag| RG[rag]
            RT -->|"fallback / out_of_scope"| FB["fallback (3 casos)"]
            DT --> MM[memory]
            RG --> MM
            FB --> MM
        end
    end
    subgraph Servicios
        IA["intent-api /predict\nsetfit routing_tree (5 cabezas)\n+ JointBERT NER"]
        DS[("data_store\nJSON precalculados\n(horneado en la imagen)")]
        PV[("PGVector\ndocs metodológicos")]
        PG[("Postgres\nturnos·facts·intents·checkpoints")]
        OAI[("OpenAI /\nAzure OpenAI")]
    end

    UI -->|SSE| API --> IN
    MM -->|chunks| API
    CL -.-> IA
    DT -.-> DS
    DT -.-> OAI
    RG -.-> PV
    RG -.-> OAI
    IN -.-> PG
    MM -.-> PG
```

## Ciclo de vida de un turno

```mermaid
sequenceDiagram
    autonumber
    participant U as Usuario
    participant B as backend (SSE)
    participant I as ingest
    participant C as classify
    participant N as router (árbol)
    participant D as nodo terminal
    participant M as memory

    U->>B: POST /api/chat {message, session_id}
    B->>I: graph.stream(state, thread_id=session_id)
    I->>I: registra turno usuario, carga ventana (8 turnos)\ny snapshot AgentState del turno previo
    I->>C: state
    C->>C: POST PREDICT_URL → routing_tree (setfit) + interpretation (NER)\nnormalize_entities → ClassificationResult\nregistra en tabla intents
    C->>N: state
    N->>N: árbol con umbrales: macro? → scope? → tipo\n(data | metodologia | calendario)\nbackfill de entidades del turno previo\n→ route_decision + routing_reason
    N->>D: data | rag | fallback (caso: chitchat/econ_oos/ambiguo)
    alt DATA
        D->>D: reglas CAT01–18 → cuadro del data_store\n→ loop function calling (6 tools) en streaming
    else RAG
        D->>D: PGVector (filtro topic) + guardrail evidencia\n→ LLM streaming + footer fuentes
    end
    D-->>B: chunks (modo custom) → SSE al usuario
    D->>M: state con output
    M->>M: persiste turno+facts+checkpoint\nagrega ##FOLLOWUP con 3 sugerencias
    B-->>U: data:{type:done, content, session_id}
```

Las cuatro rutas terminales:

| Ruta | Cuándo (árbol) | Cómo responde |
|---|---|---|
| **data** | gana la cabeza `data` (consulta de cifras) | Function calling sobre un cuadro del data_store; footer Fuente BDE + descarga XLSX |
| **rag** | gana `metodologia` o `calendario` | Recuperación PGVector + LLM con guardrail de evidencia; con `calendar_intent` inyecta el calendario de publicaciones; footer con fuentes |
| **fallback** (unificado, 3 casos por `fallback_case`) | `chitchat`: `macro<τ` (saludos/off-topic) · `econ_out_of_scope`: `scope<τ` (IPC, TPM, dólar…) · `ambiguous`: piso de tipo o degradación | **Sin memoria** (invocación directa: solo prompt del caso + pregunta) y salida saneada con blocklist. Saluda + invita / guardrail fijo "Esta IA responde solamente consultas del PIB e IMACEC" + sugerencia / clarificación (dato, metodología o fechas) |

## Índice de la documentación

| Documento | Qué encontrarás |
|---|---|
| [01 · El grafo LangGraph](01-grafo-langgraph.md) | `AgentState` campo a campo, cableado de nodos, canal de streaming (`Topic` + `StreamWriter`, modos `custom`/`updates`), checkpointing por `thread_id`, bootstrap de backends con fallbacks y por qué el árbol vive como lógica del router y no como topología |
| [02 · Clasificación y ruteo](02-clasificacion-y-ruteo.md) | Contrato JSON del microservicio `PREDICT_URL` (`routing_tree` setfit vs `interpretation` NER), `ClassificationResult`, pipeline del normalizador (vocabularios fuzzy, períodos, inferencias, umbral 0.65), y **el árbol de decisión del router**: tabla, umbrales `ROUTER_TAU_*`, desempates, `routing_reason` y qué regex reemplazó cada rama |
| [03 · Reglas de negocio](03-reglas-de-negocio.md) | `ResolvedEntities`, la traza `applied_rules`, el pipeline ordenado de 16 pasos y la ficha completa de cada regla CAT01–CAT18 (trigger → efecto → racional económico) |
| [04 · Nodo DATA](04-nodo-data.md) | Selección del cuadro en el data_store, el loop de function calling (streaming, 16 iteraciones máx.), las 6 herramientas y sus convenciones anti-error, el `SYSTEM_PROMPT`, las ~20 instrucciones dinámicas, el prefetch determinista de nivel/participación y el contrato de salida (fuente + XLSX) |
| [05 · Pipeline de datos](05-pipeline-datos.md) | `catalog.json`, cliente API BDE, `ingest_series.py` (fórmulas, agregaciones M→T→A, extrema/rankings), esquema completo del payload, generación en el build de Docker y la capa legacy Redis/BCCh |
| [06 · Nodos LLM](06-nodos-llm.md) | `LLMAdapter`, factory del retriever (PGVector→FAISS→Chroma), filtros de metadata, guardrail de evidencia, inyección del calendario de publicaciones, footer metodológico, y el nodo fallback unificado (3 casos) con su diseño de doble barrera |
| [07 · Memoria y persistencia](07-memoria-y-persistencia.md) | Modelo de datos Postgres (ER), `MemoryAdapter` (turnos/facts/checkpoints con fallbacks), el nodo memory, sugerencias `##FOLLOWUP`, feedback de usuario y retención |
| [08 · Backend, API y streaming](08-backend-api-streaming.md) | Endpoints FastAPI, el puente hilo+cola→SSE, formato de eventos y el **contrato de marcadores** que interpreta el frontend |
| [09 · Configuración y despliegue](09-configuracion-despliegue.md) | `config.py` (modo Azure transparente, SSL), inventario de variables de entorno, Docker/K8s/CI, tests, QA automatizado con juez LLM y herramientas de debug |

## Estructura del repositorio

```
bc-pibot/
├── backend/            FastAPI + Dockerfile multi-stage (ingesta data_store en build)
├── orchestrator/
│   ├── graph/          grafo LangGraph: estado, nodos, sesión, sugerencias, backends
│   ├── classifier/     cliente PREDICT_URL + intent store
│   ├── normalizer/     vocabularios, fuzzy matching, períodos, reglas de ruteo followup
│   ├── rules/          reglas de negocio CAT01–CAT18 + reglas de ruteo
│   ├── data/           nodo DATA: tools, prompt, instrucciones, prefetch, export
│   ├── catalog/        catalog.json + pipeline de ingesta (ingest_series.py)
│   ├── rag/            factory del retriever
│   ├── llm/            LLMAdapter (RAG/fallback)
│   ├── memory/         MemoryAdapter (+ data_store/ generado, no versionado)
│   ├── api/            cliente API BDE
│   └── utils/          normalizadores auxiliares, http, logging PG
├── usrfb/              endpoint de feedback 👍/👎
├── tests/ · qa/ · tools/  pruebas, QA con juez LLM, debug y mantenimiento
├── k8s/ · cron/ · docs/   manifiestos AKS, limpieza SQL, documentación
├── config.py           configuración central (Azure/SSL/env)
└── docker-compose.yml  backend + frontend (Postgres/Redis en repo bc-pibot-db)
```

**Repos hermanos:** [`bc-pibot-front`](https://github.com/BancoCentraldeChile) (SPA React) · [`bc-pibot-db`](https://github.com/BancoCentraldeChile/bc-pibot-db) (Postgres+pgvector, Redis, indexación RAG) · servicio `intent-api`/`pibert-api` (JointBERT, desplegado aparte).

## Otra documentación del repo

- [`docs/RESUMEN_EJECUTIVO.md`](../RESUMEN_EJECUTIVO.md) — visión ejecutiva de una página.
- [`docs/PLAN_CLASIFICADOR_Y_REGLAS.md`](../PLAN_CLASIFICADOR_Y_REGLAS.md) — plan de evolución clasificador↔reglas ("percepción → clasificador, política → reglas").
- [`docs/ARCHITECTURE_PROPOSAL.md`](../ARCHITECTURE_PROPOSAL.md) — propuesta de migración a microservicios.
- [`docs/DEPLOY_DOCKER.md`](../DEPLOY_DOCKER.md) — guía operativa de despliegue.
- READMEs por paquete: [`orchestrator/`](../../orchestrator/README.md), [`graph/`](../../orchestrator/graph/README.md), [`classifier/`](../../orchestrator/classifier/README.md), [`rules/`](../../orchestrator/rules/README.md), [`data/`](../../orchestrator/data/README.md), [`backend/`](../../backend/README.md).
