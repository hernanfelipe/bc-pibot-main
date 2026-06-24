# ──────────────────────────────────────────────────────────────
# PIBot Backend – Dockerfile
# FastAPI + LangGraph orchestrator (no frontend, no Streamlit)
# ──────────────────────────────────────────────────────────────

# ---------- stage 1: build ----------
FROM python:3.12-slim AS builder

# ENV PIP_INDEX_URL=http://SRVDEVOPS40.labbcch.local:8081/repository/pypi.org/simple \
#    PIP_TRUSTED_HOST=SRVDEVOPS40.labbcch.local \
#    UV_INDEX_URL=http://SRVDEVOPS40.labbcch.local:8081/repository/pypi.org/simple \
#   UV_NO_CACHE=1

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY backend/requirements.txt ./requirements.txt
RUN pwd && ls -la
RUN uv pip install --system --no-cache -r requirements.txt

# ---------- stage 2: ingest data_store ----------
FROM python:3.12-slim AS ingest

WORKDIR /app

COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

COPY orchestrator/ ./orchestrator/
COPY config.py registry.py ./

ARG BDE_USER
ARG BDE_PASS
ENV BDE_USER=${BDE_USER} BDE_PASS=${BDE_PASS}

RUN python -m orchestrator.catalog.ingest_series \
    --catalog orchestrator/catalog/catalog.json \
    --output orchestrator/memory/data_store

# ---------- stage 3: runtime ----------
FROM python:3.12-slim AS runtime

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        libpq5 \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# ── Source code (backend only) ──
COPY config.py registry.py ./
COPY backend/ ./backend/
COPY orchestrator/ ./orchestrator/
COPY rules/ ./rules/
COPY usrfb/ ./usrfb/

# ── Baked data_store from ingest stage ──
COPY --from=ingest /app/orchestrator/memory/data_store/ ./orchestrator/memory/data_store/

RUN mkdir -p /app/logs

EXPOSE ${BACKEND_PORT:-8512}

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD curl -f http://localhost:${BACKEND_PORT:-8512}/api/health || exit 1

CMD ["sh", "-c", "uvicorn backend.main:app --host 0.0.0.0 --port ${BACKEND_PORT:-8512}"]
