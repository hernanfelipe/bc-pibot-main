# PIBot — Resumen Ejecutivo

> Asistente económico conversacional del Banco Central de Chile (BCCh).
> Documento de visión general — arquitectura, tecnologías y flujos.

---

## 1. ¿Qué es?

**PIBot** es el asistente económico conversacional del **Banco Central de Chile (BCCh)**. Responde consultas en lenguaje natural sobre indicadores económicos chilenos (**PIB, IMACEC, inflación**, etc.) combinando tres fuentes:

1. **Datos oficiales** de las series del BCCh (API BDE).
2. **RAG** sobre documentos metodológicos internos.
3. **Memoria conversacional** para mantener contexto entre turnos.

Versión actual: `0.4.x`. El proyecto está migrando de un monolito Streamlit a una arquitectura de **microservicios** (React + FastAPI), descrita en [ARCHITECTURE_PROPOSAL.md](ARCHITECTURE_PROPOSAL.md).

---

## 2. Stack tecnológico

| Capa | Tecnología |
|---|---|
| **Frontend** | React + Vite (SPA), servido con nginx. Streaming vía SSE con efecto *typewriter* (~240 chars/s) |
| **Backend** | FastAPI + uvicorn, endpoint SSE ([backend/main.py](../backend/main.py)) |
| **Orquestación** | **LangGraph** (grafo de agentes con estado compartido) |
| **LLM** | OpenAI (`gpt-4.1` por defecto) vía `langchain-openai` + function calling |
| **Clasificación** | Modelo **JointBERT** local (servicio `intent-api`) + heurísticas deterministas |
| **Datos** | API de series BCCh (BDE), con cache en **Redis** |
| **RAG** | **PGVector** (también FAISS / Azure AI Search), embeddings OpenAI |
| **Memoria/Estado** | **PostgreSQL** (pgvector): `session_facts`, `session_turns`, `intents` + checkpoints LangGraph |
| **Infra** | Docker Compose; Postgres/Redis viven en repo separado `bc-pibot-db` |

---

## 3. Flujo principal (el grafo LangGraph)

Cada turno del usuario recorre nodos que comparten un `AgentState` y emiten texto en streaming:

```
ingest → classify → intent → router ─┬─ DATA         ─┐
                                     ├─ RAG          ─┤
                                     ├─ FALLBACK     ─┼→ memory → respuesta
                                     └─ OUT_OF_SCOPE ─┘
```

1. **ingest** — Normaliza la pregunta, asegura `session_id`, recupera la ventana de conversación reciente desde memoria.
2. **classify** — Combina **JointBERT** (clasifica `macro` / `intent` / `context` y extrae entidades como indicador, estacionalidad, región, período) con heurísticas regex. Produce un `ClassificationResult` tipado.
3. **intent** — Resuelve entidades faltantes con el historial y decide la ruta (`data`, `rag`, `fallback`).
4. **router** — Valida y dirige hacia el nodo final.
5. **Nodos terminales:**
   - **DATA** → consulta series oficiales (ver sección 4).
   - **RAG** → responde con documentos metodológicos recuperados de PGVector.
   - **FALLBACK** → LLM sin retriever, para consultas fuera de dominio.
   - **OUT_OF_SCOPE** → bloquea consultas no pertinentes.
6. **memory** — Persiste la respuesta y el checkpoint del grafo en Postgres.

---

## 4. El nodo DATA (lo más distintivo)

En lugar de pasarle al LLM la serie completa, PIBot usa **OpenAI function calling** con 6 herramientas que devuelven *solo* los registros necesarios (minimiza contexto y errores):

| Herramienta | Para qué |
|---|---|
| `list_series` | Listar series disponibles del cuadro BDE |
| `get_series_data` | Datos de una serie (período / rango / últimos N) |
| `search_periods` | "¿Cuándo ocurrió…?" — filtros por umbral o top-N temporal |
| `rank_series` | Rankear componentes en un período dado |
| `get_extrema` | Máximo/mínimo histórico compacto |
| `get_metadata` | Unidad, frecuencia, último período disponible, URL fuente |

Características clave del flujo DATA:

- **Prefetch determinista** para consultas de nivel/participación (evita tool calls redundantes).
- Hasta **21 instrucciones dinámicas** inyectadas según contexto (estacionalidad, períodos incompletos, PIB anual, etc.).
- **Reglas de negocio** ([orchestrator/rules/](../orchestrator/rules/README.md)) que resuelven `calc_mode` (yoy / prev_period / original), validan publicación de PIB anual, eligen la serie correcta y deciden respuesta *general* vs *específica*.
- **Convención de porcentajes como strings** (`"3.42%"`) para evitar que el LLM multiplique por 100.
- Genera **exportación XLSX** y *markers* (`##CSV_DOWNLOAD_START`, `##CHART_START`) que el frontend interpreta para botones de descarga y gráficos.

---

## 5. Protocolo de streaming

```
POST /api/chat  →  text/event-stream
data: {"type": "chunk", "content": "El PIB"}
data: {"type": "chunk", "content": " de 2024..."}
data: {"type": "done",  "content": "...", "session_id": "uuid"}
```

El backend ejecuta el grafo en un thread y reenvía los canales `custom` (chunks de texto) y `updates` (estado) de LangGraph al cliente como SSE.

---

## 6. Persistencia

- **PostgreSQL**: memoria estructurada por sesión (`session_facts`), historial (`session_turns`), histórico de intents (`intents`), catálogo de series (`series_metadata`), embeddings (`series_embeddings`) y tablas de checkpoint de LangGraph.
- **Redis**: cache de respuestas de la API BCCh con clave `bcch:series:{id}:{firstdate}:{lastdate}:{freq}:{agg}`.

---

## 7. Estado de la migración

El repositorio está en transición de **monolito Streamlit (~2.5 GB)** a **microservicios**:

| Servicio | Imagen | Puerto | Propósito |
|---|---|---|---|
| **frontend** | `pibot-frontend` | 8513 / 3000 | React SPA (nginx) |
| **backend** | `pibot-backend` (~600 MB) | 8512 / 8000 | FastAPI + LangGraph orchestrator |
| **intent-api** | `pibot-intent` (~2 GB) | 8001 | JointBERT aislado (torch/transformers) |
| **postgres** | `pibot-postgres` | 5432 | PostgreSQL 16 + pgvector |
| **redis** | `redis:8` | 6379 | Cache de series |
| **init** | one-shot | — | Carga `series_metadata` + embeddings RAG |

El estado del repo muestra que se eliminó el JointBERT embebido (`classifier/jointbert/`), las reglas se movieron a `orchestrator/rules/`, y el backend ya corre sobre FastAPI — coherente con las Fases 1–3 del plan de migración.

---

## 8. Documentación relacionada

- [README raíz del proyecto](../README.md)
- [README del orquestador](../orchestrator/README.md)
- [README del grafo LangGraph](../orchestrator/graph/README.md)
- [README del nodo DATA](../orchestrator/data/README.md)
- [README del clasificador](../orchestrator/classifier/README.md)
- [Reglas de negocio](BUSINESS_RULES_README.md)
- [Propuesta de arquitectura (microservicios)](ARCHITECTURE_PROPOSAL.md)
