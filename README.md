# PIBot BCCh – Asistente Económico

Asistente del Banco Central de Chile que responde consultas sobre indicadores económicos (PIB, IMACEC, inflación)
combinando datos oficiales, RAG con documentos internos y memoria conversacional.

**Arquitectura:** React frontend + FastAPI backend con streaming SSE sobre LangGraph.

## Inicio rápido

### Requisitos
- Python 3.12 administrado con [`uv`](https://astral.sh/uv)
- Node.js 22+ (para el frontend)
- Cuenta BCCh (`BCCH_USER`, `BCCH_PASS`) con acceso a las APIs oficiales
- Credenciales de OpenAI (`OPENAI_API_KEY`) y servicios (Postgres, Redis)

### Instala dependencias

```bash
# Backend (Python)
pip install uv
uv python install 3.12
uv sync

# Frontend (Node.js)
cd frontend
npm install
```

**Dependencias clave:**
- `langchain`, `langgraph` — Orquestación de agentes
- `fastapi`, `uvicorn` — Backend API con SSE streaming
- `react`, `vite` — Frontend SPA
- `react-markdown` — Renderizado de respuestas

### Variables de entorno mínimas

Copia `.env.example` a `.env` y configura:

```bash
cp .env.example .env
```

| Variable | Descripción | Requerido |
| --- | --- | --- |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | Modelo y clave usados por `LLMAdapter` | ✓ |
| `BCCH_USER`, `BCCH_PASS` | Credenciales para API de series BCCh | ✓ |
| `PREDICT_URL` | Endpoint para clasificación `/predict` | ✓ |
| `PG_DSN`, `REQUIRE_PG_MEMORY` | Memoria conversacional y checkpoints | ✓ |
| `REDIS_URL`, `USE_REDIS_CACHE` | Cache para consultas BCCh | ✓ |
| `RAG_ENABLED`, `RAG_BACKEND`, `RAG_PGVECTOR_URL` | Retriever metodológico | ✓ |
| `CORS_ORIGINS` | Orígenes permitidos para el frontend | Opcional |

### Ejecuta la aplicación (desarrollo local)

```bash
# Terminal 1: Backend (FastAPI)
uvicorn backend.main:app --host 0.0.0.0 --port 8512 --reload --reload-dir backend --reload-dir orchestrator

# Terminal 2: Frontend (Vite dev server)
cd frontend
npm run dev
```

- **Frontend:** http://localhost:8513
- **Backend API:** http://localhost:8512
- **API docs:** http://localhost:8512/docs

### Ejecuta con Docker (producción)

```bash
docker compose up --build
```

| Servicio | Imagen | Puerto | Propósito |
|----------|--------|--------|-----------|
| **backend** | `pibot-backend:latest` | 8512 | FastAPI + LangGraph orchestrator |
| **frontend** | `pibot-frontend:latest` | 8513 | React SPA (nginx) |

> PostgreSQL y Redis se gestionan en [bc-pibot-db](https://github.com/BancoCentraldeChile/bc-pibot-db).

## Arquitectura

```mermaid
flowchart LR
    subgraph Frontend [React – port 8513]
        UI[Chat UI]
    end
    subgraph Backend [FastAPI – port 8512]
        API["/api/chat (SSE)"]
        subgraph LangGraph
            IN[ingest] --> CL[classify] --> IS[intent] --> RT{route}
            RT -->|DATA| DT[data]
            RT -->|RAG| RG[rag]
            RT -->|FALLBACK| FB[fallback]
            RT -->|OUT_OF_SCOPE| SC[scope_block]
            DT --> MM[memory]
            RG --> MM
            FB --> MM
            SC --> MM
        end
    end
    subgraph Services
        S[(BCCh API)]
        R[(PGVector)]
        M[(Postgres)]
        C[(Redis)]
    end

    UI -->|"SSE stream"| API --> IN
    MM -->|"chunks"| API
    DT -.-> S
    DT -.-> C
    RG -.-> R
    MM -.-> M
```

### Estructura de carpetas

```
bc-pibot/
├── docker-compose.yml          ← Orquestación de contenedores
├── backend/
│   ├── Dockerfile              ← Imagen Python (FastAPI + orchestrator)
│   ├── main.py                 ← FastAPI app, SSE streaming endpoint
│   └── requirements.txt        ← Deps backend-only
├── frontend/
│   ├── Dockerfile              ← Imagen Node build → nginx
│   ├── nginx.conf              ← Proxy /api → backend + SPA
│   ├── package.json
│   └── src/
│       ├── App.tsx             ← State + typewriter streaming
│       ├── lib/api.ts          ← SSE client (fetch + ReadableStream)
│       └── components/         ← ChatWindow, MessageBubble
├── orchestrator/               ← LangGraph graph, nodes, LLM, RAG, memory
├── rules/                      ← Business rules post-processing
└── config.py                   ← Shared settings
```

## Streaming Protocol

El frontend se comunica con el backend via **Server-Sent Events (SSE)**:

```
POST /api/chat
Content-Type: application/json
{"message": "...", "session_id": "...", "conversation_history": [...]}

Response: text/event-stream
data: {"type": "chunk", "content": "El PIB"}
data: {"type": "chunk", "content": " de 2024..."}
data: {"type": "done", "content": "El PIB de 2024...", "session_id": "uuid"}
```

El frontend usa un **typewriter effect** para revelar el texto gradualmente (~240 chars/sec).

## Servicios de infraestructura (Postgres + Redis)

Los contenedores de PostgreSQL (con pgvector) y Redis se gestionan en un repositorio separado:

👉 [BancoCentraldeChile/bc-pibot-db](https://github.com/BancoCentraldeChile/bc-pibot-db)

Asegúrate de que estén corriendo antes de iniciar el backend.

## Flujo de datos + RAG
1. **Series BCCh**: `get_series.py` usa credenciales BCCh con cache Redis.
2. **RAG metodológico**: PGVector, FAISS o Azure AI Search. Indexa con `docker/postgres/load_txt_rag.py`.
3. **Memoria**: `memory/MemoryAdapter` lee/escribe `session_facts` y checkpoints en Postgres.

## Flujo de trabajo para desarrolladores
- **Debug streaming**: `tools/debug_graph_stream.py`, `tools/debug_llm_stream.py`
- **Pruebas**: `uv run pytest tests/`
- **Build frontend**: `cd frontend && npm run build` (output en `dist/`)

## Documentación relacionada
- `orchestrator/README.md`: detalle del grafo, intents y configuración
- `backend/README.md`: endpoints API y protocolo SSE
- `frontend/README.md`: setup del frontend React
- `docker/README.md`: stack local (Postgres, Redis)
