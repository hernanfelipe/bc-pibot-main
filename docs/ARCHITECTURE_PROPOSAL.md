# Propuesta de Arquitectura: PIBot Microservicios

> **Documento de diseño — no implementar aún.**
> Fecha: 2026-05-14

---

## 1. Estado actual (monolito)

```
┌─────────────────────────────────────────────┐
│              pibot (streamlit)               │
│                                              │
│   main.py ─► orchestrator/ ─► LangGraph     │
│   app.py  ─► config.py, registry.py         │
│   rules/  ─► qa/run_detail.py               │
│                                              │
│   Streamlit UI + Backend + LLM + RAG + Data  │
│   Todo en un solo proceso Python             │
│                                              │
│   Puerto: 8503                               │
└──────────┬──────────────┬────────────────────┘
           │              │
     ┌─────▼──┐     ┌─────▼──┐     ┌──────────────────┐
     │postgres│     │ redis  │     │ intent-api (ext.) │
     │pgvector│     │ cache  │     │ JointBERT :8000   │
     │ :5432  │     │ :6379  │     │ (repo separado)   │
     └────────┘     └────────┘     └──────────────────┘
```

### Problemas del monolito

| Problema | Impacto |
|----------|---------|
| Streamlit ejecuta el backend LangGraph en su propio event loop | No escala — cada tab del browser crea un hilo Streamlit con su propia instancia del grafo |
| No se puede cambiar el frontend sin afectar el backend | Acoplamiento: `app.py` importa directamente `MemoryAdapter` |
| El intent-api (JointBERT) vive en un repo separado sin orquestación conjunta | Se despliega manualmente, no comparte red Docker |
| `config.py` mezcla settings del backend (PG_DSN, BDE creds) con settings del UI (BOT_NAME, tema) | Imposible separar sin refactorizar |
| Las 43 dependencias Python (torch, transformers, langchain, streamlit) van todas en una imagen de ~2.5GB | Build lento, imagen enorme |

---

## 2. Arquitectura propuesta (microservicios)

```
                         ┌──────────────────┐
                         │     frontend     │
                         │   React/Next.js  │
                         │     :3000        │
                         │   (nginx prod)   │
                         └────────┬─────────┘
                                  │ HTTP/SSE
                                  ▼
                         ┌──────────────────┐
                         │     backend      │
                         │  FastAPI/uvicorn  │
                         │     :8000        │
                         │                  │
                         │  orchestrator/   │
                         │  rules/          │
                         │  config.py       │
                         │  registry.py     │
                         │  LangGraph       │
                         └──┬─────┬────┬────┘
                            │     │    │
               ┌────────────┘     │    └────────────┐
               ▼                  ▼                  ▼
        ┌────────────┐   ┌──────────────┐   ┌──────────────┐
        │  postgres   │   │    redis     │   │  intent-api  │
        │  pgvector   │   │    cache     │   │  JointBERT   │
        │   :5432     │   │   :6379      │   │   :8001      │
        └─────────────┘   └──────────────┘   └──────────────┘
               ▲
        ┌──────┴──────┐
        │    init     │
        │  (one-shot) │
        │  loaders    │
        └─────────────┘
```

### 6 servicios

| Servicio | Imagen | Puerto | Propósito |
|----------|--------|--------|-----------|
| **postgres** | `pibot-postgres:latest` | 5432 | PostgreSQL 16 + pgvector (memoria, checkpoints, RAG) |
| **redis** | `redis:8` | 6379 | Cache de series, intent store |
| **init** | `pibot-postgres:latest` | — | One-shot: carga series_metadata + RAG embeddings |
| **backend** | `pibot-backend:latest` | 8000 | FastAPI: orchestrator + LangGraph + RAG + data |
| **intent-api** | `pibot-intent:latest` | 8001 | JointBERT classifier (repo externo) |
| **frontend** | `pibot-frontend:latest` | 3000 | React/Next.js UI |

---

## 3. Estructura de carpetas propuesta

```
bc-pibot/
├── .env.example
├── .gitignore
├── docker-compose.yml              ← raíz (ya no dentro de docker/)
│
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt            ← solo deps del backend (sin streamlit, sin torch)
│   ├── pyproject.toml
│   ├── main.py                     ← FastAPI app (uvicorn entrypoint)
│   ├── config.py                   ← settings backend-only
│   ├── registry.py
│   ├── orchestrator/               ← se mueve tal cual
│   │   ├── graph/
│   │   ├── classifier/
│   │   ├── data/
│   │   ├── llm/
│   │   ├── memory/
│   │   ├── normalizer/
│   │   ├── rag/
│   │   ├── catalog/
│   │   ├── api/                    ← bde_client
│   │   └── utils/
│   ├── rules/                      ← se mueve tal cual
│   └── qa/                         ← run_detail, tracing
│
├── frontend/
│   ├── Dockerfile
│   ├── package.json
│   ├── next.config.js              ← (o vite.config.ts)
│   ├── public/
│   │   └── logo.png                ← desde assets/
│   └── src/
│       ├── app/                    ← páginas Next.js
│       ├── components/
│       │   ├── ChatWindow.tsx
│       │   ├── MessageBubble.tsx
│       │   ├── SuggestionChips.tsx
│       │   └── DataChart.tsx
│       ├── hooks/
│       │   └── useChat.ts          ← hook SSE para streaming
│       ├── lib/
│       │   └── api.ts              ← cliente HTTP al backend
│       └── styles/
│
├── intent-api/                     ← git submodule o monorepo
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── app/
│   │   ├── main.py                 ← FastAPI existente
│   │   └── ...
│   └── models/                     ← pesos JointBERT
│
├── postgres/
│   ├── Dockerfile
│   ├── init.sql
│   ├── migrations/
│   ├── populate.sh
│   ├── requirements-loader.txt
│   ├── load_txt_rag.py
│   ├── load_excel_facts.py
│   ├── docs/                       ← documentos RAG
│   └── data/                       ← series_metadata JSON
│
├── tests/                          ← tests de integración
│
└── docs/
    └── ARCHITECTURE_PROPOSAL.md    ← este documento
```

### Cambios clave respecto a la estructura actual

| Antes | Después | Razón |
|-------|---------|-------|
| `docker/` contiene Dockerfiles y compose | `docker-compose.yml` en raíz; cada servicio tiene su Dockerfile dentro de su carpeta | Convención estándar: cada microservicio es autónomo |
| `orchestrator/` en raíz | `backend/orchestrator/` | El orchestrator es lógica del backend |
| `rules/`, `qa/` en raíz | `backend/rules/`, `backend/qa/` | Dependencias del backend |
| `main.py` = Streamlit entrypoint | `backend/main.py` = FastAPI app | Separación de responsabilidades |
| `app.py` = Streamlit UI | Eliminado → reemplazado por `frontend/` (React) | Nuevo frontend |
| `config.py` compartido | `backend/config.py` solo backend | Frontend no necesita PG_DSN |
| Intent API en repo separado | `intent-api/` como submodule dentro del monorepo | Deploy unificado |
| `Dockerfile` monolítico (2.5GB) | 3 Dockerfiles livianos | Imágenes más pequeñas, builds más rápidos |

---

## 4. Docker Compose propuesto

```yaml
# docker-compose.yml (raíz del repo)

services:
  # ── Infraestructura ──────────────────────────────────────────
  postgres:
    build: ./postgres
    image: pibot-postgres:latest
    environment:
      POSTGRES_USER: postgres
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-postgres}
      POSTGRES_DB: pibot
    volumes:
      - pgdata:/var/lib/postgresql/data
      - ./postgres/init.sql:/docker-entrypoint-initdb.d/001-init.sql:ro
      - ./postgres/migrations:/docker-entrypoint-initdb.d/migrations:ro
    ports:
      - "${PG_PORT:-5432}:5432"
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres -d pibot"]
      interval: 5s
      timeout: 5s
      retries: 10
    restart: unless-stopped

  redis:
    image: redis:8
    command: >
      redis-server
        --appendonly yes
        --save 60 1
        --requirepass ${REDIS_PASS}
    volumes:
      - redisdata:/data
    ports:
      - "${REDIS_PORT:-6379}:6379"
    healthcheck:
      test: ["CMD-SHELL", "redis-cli -a ${REDIS_PASS} ping | grep PONG"]
      interval: 10s
      timeout: 5s
      retries: 5
    restart: unless-stopped

  # ── Data loader (one-shot) ──────────────────────────────────
  init:
    image: pibot-postgres:latest
    entrypoint: ["sh", "/loaders/populate.sh"]
    env_file: .env
    environment:
      PG_DSN: postgresql://postgres:${POSTGRES_PASSWORD:-postgres}@postgres:5432/pibot
    depends_on:
      postgres:
        condition: service_healthy
    restart: "no"

  # ── Backend API ──────────────────────────────────────────────
  backend:
    build: ./backend
    image: pibot-backend:latest
    env_file: .env
    environment:
      PG_DSN: postgresql://postgres:${POSTGRES_PASSWORD:-postgres}@postgres:5432/pibot
      REDIS_URL: "redis://default:${REDIS_PASS}@redis:6379/0"
      PREDICT_URL: "http://intent-api:8001/predict"
    ports:
      - "${BACKEND_PORT:-8000}:8000"
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_healthy
      init:
        condition: service_completed_successfully
    healthcheck:
      test: ["CMD-SHELL", "curl -f http://localhost:8000/health || exit 1"]
      interval: 15s
      timeout: 5s
      retries: 3
    restart: unless-stopped

  # ── Intent classifier API ────────────────────────────────────
  intent-api:
    build: ./intent-api
    image: pibot-intent:latest
    ports:
      - "${INTENT_PORT:-8001}:8001"
    volumes:
      - models:/app/models       # pesos del modelo persistidos
    healthcheck:
      test: ["CMD-SHELL", "curl -f http://localhost:8001/health || exit 1"]
      interval: 15s
      timeout: 5s
      retries: 3
    restart: unless-stopped

  # ── Frontend ─────────────────────────────────────────────────
  frontend:
    build:
      context: ./frontend
      args:
        NEXT_PUBLIC_API_URL: "http://backend:8000"
    image: pibot-frontend:latest
    ports:
      - "${FRONTEND_PORT:-3000}:3000"
    depends_on:
      backend:
        condition: service_healthy
    restart: unless-stopped

volumes:
  pgdata:
  redisdata:
  models:
```

---

## 5. Dockerfiles estimados

### 5.1 Backend (`backend/Dockerfile`)

```dockerfile
FROM python:3.12-slim AS builder
ENV PIP_INDEX_URL=http://SRVDEVOPS40.labbcch.local:8081/repository/pypi.org/simple \
    PIP_TRUSTED_HOST=SRVDEVOPS40.labbcch.local
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY . .
EXPOSE 8000
HEALTHCHECK CMD curl -f http://localhost:8000/health || exit 1
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

**Dependencias del backend** (sin streamlit, sin torch en producción si no se usa JointBERT local):
```
fastapi>=0.115
uvicorn[standard]>=0.30
sse-starlette>=2.0        # para streaming SSE
langchain>=1.1
langchain-openai>=1.1
langgraph[postgres]>=1.0
langchain-postgres==0.0.16
langgraph-checkpoint-postgres>=3.0
psycopg[binary]>=3
psycopg-pool>=3
redis>=5
httpx>=0.25
pandas>=2.0,<2.3
openpyxl>=3.1
python-dotenv>=1.2
pydantic>=2.6
pydantic-settings>=2.3
python-dateutil>=2.8
```

Estimación de imagen: **~600MB** (vs ~2.5GB actual con torch+streamlit).

### 5.2 Frontend (`frontend/Dockerfile`)

```dockerfile
# Build stage
FROM node:22-alpine AS builder
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

# Runtime stage
FROM node:22-alpine
WORKDIR /app
COPY --from=builder /app/.next/standalone ./
COPY --from=builder /app/.next/static ./.next/static
COPY --from=builder /app/public ./public
EXPOSE 3000
CMD ["node", "server.js"]
```

Estimación de imagen: **~150MB**.

### 5.3 Postgres (`postgres/Dockerfile`)

Se mantiene igual al actual. No cambia.

### 5.4 Intent API (`intent-api/Dockerfile`)

```dockerfile
FROM python:3.12-slim AS builder
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

FROM python:3.12-slim
WORKDIR /app
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
COPY . .
EXPOSE 8001
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8001"]
```

Este es el servicio pesado (~2GB con torch+transformers). Se aísla para que no impacte al backend.

---

## 6. Integración del repo intent-api

Tres opciones, en orden de recomendación:

### Opción A: Git submodule (recomendada)

```bash
git submodule add https://github.com/BancoCentraldeChile/pibot-intent-api.git intent-api
```

**Ventajas**: el repo mantiene su historial independiente, `docker-compose.yml` lo buildea junto con todo lo demás.

**Desventajas**: los submodules requieren `git submodule update --init` al clonar.

### Opción B: Copiar al monorepo

Copiar el código directamente a `intent-api/` y mantener todo en un solo repo.

**Ventajas**: simple, no hay que manejar submodules.

**Desventajas**: se pierde el historial del repo original; cambios al classifier deben hacerse en este repo.

### Opción C: Build desde registry

No incluir el código — publicar la imagen a un registry (GHCR/ACR) y referencia solo `image:` en compose.

```yaml
intent-api:
  image: ghcr.io/bancocentraldechile/pibot-intent:latest
```

**Ventajas**: máxima independencia entre repos.

**Desventajas**: requiere un CI/CD pipeline separado para publicar la imagen.

---

## 7. Comunicación entre servicios

```
frontend ──HTTP/SSE──► backend ──gRPC/HTTP──► intent-api
                          │
                          ├──TCP──► postgres
                          └──TCP──► redis
```

### Contrato frontend ↔ backend

| Endpoint | Método | Propósito |
|----------|--------|-----------|
| `POST /api/chat` | SSE stream | Enviar pregunta, recibir respuesta en streaming |
| `POST /api/chat/invoke` | JSON | Enviar pregunta, recibir respuesta completa |
| `GET /api/health` | JSON | Health check |
| `DELETE /api/sessions/{id}` | JSON | Limpiar sesión (reemplaza `MemoryAdapter.clear_session()`) |
| `GET /api/suggestions` | JSON | Followup suggestions |

### Streaming (SSE)

El backend envía chunks como Server-Sent Events:
```
POST /api/chat
Content-Type: application/json
{"question": "¿Cuál fue el IMACEC de marzo?", "session_id": "abc-123"}

---response---
event: chunk
data: {"text": "El IMACEC de "}

event: chunk
data: {"text": "marzo 2026 fue..."}

event: metadata
data: {"intent": "data", "series_id": "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"}

event: done
data: {}
```

---

## 8. Separación de dependencias

| Dependencia | Backend | Frontend | Intent API | Postgres/Init |
|-------------|---------|----------|------------|---------------|
| langchain, langgraph | ✓ | | | |
| openai, langchain-openai | ✓ | | | ✓ (embeddings) |
| psycopg, pgvector | ✓ | | | ✓ |
| redis | ✓ | | | |
| fastapi, uvicorn | ✓ | | ✓ | |
| torch, transformers | | | ✓ | |
| streamlit | | | | |
| react, next.js | | ✓ | | |
| pandas | ✓ | | | ✓ |

**Resultado**: el backend baja de ~2.5GB a ~600MB al no incluir torch/transformers/streamlit. La imagen pesada queda aislada en intent-api.

---

## 9. Migración paso a paso

Se recomienda una migración incremental, no big-bang:

### Fase 1: Extraer Backend API (mantener Streamlit)

1. Crear `backend/main.py` con FastAPI wrapping `build_graph()`
2. Exponer `POST /api/chat` con SSE
3. Mantener Streamlit temporalmente como frontend, pero que llame al backend via HTTP en vez de importar orchestrator directamente
4. docker-compose con: postgres + redis + init + backend + streamlit (5 servicios)

**Validación**: la app funciona igual pero Streamlit ya no importa orchestrator.

### Fase 2: Integrar intent-api

5. Agregar intent-api al docker-compose (submodule o copia)
6. Configurar `PREDICT_URL=http://intent-api:8001/predict` en el backend
7. Verificar clasificación end-to-end

**Validación**: `docker compose up` levanta 6 servicios, intent funciona.

### Fase 3: Reemplazar Streamlit por React

8. Crear `frontend/` con Next.js
9. Implementar chat UI con streaming SSE
10. Migrar la lógica de visualización de `app.py`:
    - Tabla Markdown → componente React con DataTable
    - Gráfico de líneas (actualmente con `st.line_chart`) → Chart.js o Recharts
    - Followup suggestions → chips clickeables
    - Logo y tema BCCh → CSS/Tailwind
11. Retirar Streamlit del compose

**Validación**: frontend React consume la misma API, misma funcionalidad.

### Fase 4: Cleanup

12. Eliminar `app.py`, `main.py` (Streamlit), dependencia `streamlit` de `pyproject.toml`
13. Eliminar `.streamlit/`, `assets/` de la raíz
14. Mover `docker-compose.yml` a la raíz
15. Actualizar README y guía de deploy

---

## 10. Red Docker y seguridad

```yaml
networks:
  internal:            # backend ↔ postgres ↔ redis ↔ intent-api
    internal: true     # sin acceso a internet
  public:              # frontend ↔ backend (expuesto)
```

| Servicio | Red `internal` | Red `public` |
|----------|:---:|:---:|
| postgres | ✓ | |
| redis | ✓ | |
| init | ✓ | |
| backend | ✓ | ✓ |
| intent-api | ✓ | |
| frontend | | ✓ |

Solo `frontend` y `backend` son accesibles desde fuera. Postgres, Redis e intent-api quedan en la red interna.

---

## 11. Resumen de beneficios

| Aspecto | Antes (monolito) | Después (microservicios) |
|---------|-------------------|--------------------------|
| **Imagen principal** | ~2.5GB (torch+streamlit+langchain) | Backend: ~600MB, Frontend: ~150MB |
| **Escalabilidad** | 1 proceso Streamlit = 1 thread por usuario | Backend stateless, escala con réplicas |
| **Frontend** | Streamlit (limitado en UX) | React/Next.js (control total) |
| **Deploy** | Todo o nada | Deploy independiente por servicio |
| **Build time** | ~5min (todo se reconstruye) | ~1min por servicio (cache por capas) |
| **Testing** | Tests acoplados al UI | Backend testeable via HTTP sin UI |
| **Intent API** | Externa, manual | Integrada en el compose, misma red |
