# Copilot Instructions – PIBot Workspace

## Architecture Overview

PIBot is a multi-repo economic assistant for Banco Central de Chile (BCCh). It answers queries about GDP, IMACEC, inflation using official data, RAG with internal documents, and conversational memory.

**Repos & Responsibilities:**
- `bc-pibot/` — Core backend: FastAPI + LangGraph orchestrator (SSE streaming), business rules, memory
- `bc-pibot-front/` — React SPA (Vite + TypeScript), consumes SSE from backend
- `bc-pibot-db/` — PostgreSQL (pgvector) + Redis infrastructure, init loaders, migrations
- `pibot-model-api/` — ML classification model API (intent router, series interpreter)

**Communication flow:** React UI → SSE POST `/api/chat` → FastAPI → LangGraph graph (ingest→classify→intent→route→[data|rag|fallback]→memory) → SSE chunks back

## Key Patterns

### LangGraph Orchestrator (`bc-pibot/orchestrator/`)
- Graph defined in `orchestrator/graph/agent_graph.py`, state in `graph/state.py`
- Nodes: `ingest`, `classify`, `intent`, `router`, `data`, `rag`, `fallback`, `memory`
- Streaming uses `_emit_stream_chunk` → `StreamWriter` with markers (`##CSV_DOWNLOAD_START`, `##CHART_START`)
- Routing decisions: `data` (BCCh API series), `rag` (PGVector retriever), `fallback` (LLM without retriever)

### Azure OpenAI Compatibility (`bc-pibot/config.py`)
- When `USE_AZURE=true`, env vars are rewritten so standard OpenAI SDK calls route to Azure transparently
- `_azure_request_hook` rewrites auth headers and injects `api-version` param
- All LLM calls go through `orchestrator/llm/LLMAdapter`

### Infrastructure as Code (`bc-pibot-db/k8s/`)
- K8s manifests use `${IMAGE_TAG}` and `${ACR_SERVER}` placeholders replaced by `envsubst` in CI
- Secrets injected via `kubectl create secret generic pibot-env-secrets ... --dry-run=client | kubectl apply`
- No Ingress for DB services — ClusterIP only

## Developer Workflows

```bash
# Backend (bc-pibot)
uv sync                          # Install Python deps
uvicorn backend.main:app --host 0.0.0.0 --port 8512 --reload --reload-dir backend --reload-dir orchestrator

# Frontend (bc-pibot-front)
npm install && npm run dev       # Vite dev server on :8513

# Tests
uv run pytest tests/             # In bc-pibot

# Debug streaming
python tools/debug_graph_stream.py
python tools/debug_llm_stream.py
```

## CI/CD Conventions
- ACR: `labbcch.azurecr.io`, namespace: `pibot`
- Images tagged with `github.sha` (short or full)
- Runners: `[self-hosted, dev, linux, preprod]`
- Use `kubectl` (not `/opt/bin/kubectl`) in new pipelines
- Secrets stored in GitHub Actions, not committed in `.env` files

## Coding Conventions
- Python 3.12 managed with `uv` (see `pyproject.toml`)
- Config via env vars loaded in `config.py` (dataclass-style module-level constants)
- Lazy singleton loading with `@lru_cache` + threading lock (`registry.py` pattern)
- Frontend: TypeScript strict, functional React components, SSE via fetch ReadableStream
