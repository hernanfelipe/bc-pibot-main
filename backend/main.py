"""
backend/main.py
---------------
FastAPI entrypoint for PIBot backend.
Exposes SSE streaming endpoint for the LangGraph agent.

Run with:
    uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import uuid
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

# Ensure the project root is on sys.path so orchestrator imports work
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from dotenv import load_dotenv

load_dotenv(os.path.join(_PROJECT_ROOT, ".env"))

from orchestrator.graph.agent_graph import build_graph
from orchestrator.graph.state import AgentState

logger = logging.getLogger(__name__)
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

app = FastAPI(
    title="PIBot Backend",
    version="0.4.0",
    description="LangGraph orchestrator API with SSE streaming",
)

# CORS - allow the React frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:8513,http://localhost:3000").split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── User Feedback router ──
from usrfb import feedback_router  # noqa: E402
app.include_router(feedback_router)

# Build graph once at startup
_graph = None


def _get_graph():
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph


# ── Admin: sync on-demand del data_store + modo debug + mantención (panel /sync) ──
from backend.admin_sync import (  # noqa: E402
    _split_followups,
    build_admin_router,
    get_maintenance,
    maybe_start_ingest_on_start,
)
app.include_router(build_admin_router(_get_graph))
maybe_start_ingest_on_start()


def _ui_events_enabled() -> bool:
    """Eventos SSE extra (tool/chart/suggestions). Se lee en cada request."""
    import config

    return bool(getattr(config, "UI_EVENTS_ENABLED", False))


# ── Request / Response models ──────────────────────────────────────────


class ChatMessage(BaseModel):
    role: str  # "user" | "assistant"
    content: str


class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None
    conversation_history: Optional[List[ChatMessage]] = None


# ── Endpoints ──────────────────────────────────────────────────────────


@app.get("/api/health")
async def health():
    return {"status": "ok", "service": "pibot-backend"}


@app.get("/api/status")
def status():
    """Estado público para el front: si el chat está en mantención."""
    state = get_maintenance()
    return {"maintenance": state["enabled"], "message": state["message"]}


def _maintenance_stream(message: str, session_id: str):
    import json

    async def gen():
        yield f"data: {json.dumps({'type': 'chunk', 'content': message})}\n\n"
        yield f"data: {json.dumps({'type': 'done', 'content': message, 'session_id': session_id, 'maintenance': True})}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.post("/api/chat")
async def chat_stream(request: ChatRequest):
    """
    Streaming chat endpoint.
    Returns Server-Sent Events (SSE) with incremental text chunks.
    
    Event types:
      - data: {"type": "chunk", "content": "..."}  — partial text
      - data: {"type": "done", "content": "..."}   — full final response
      - data: {"type": "error", "content": "..."}  — error message

    Con UI_EVENTS_ENABLED=1, además:
      - data: {"type": "stage", "key": "...", "title": "...", "icon": "...", "status": "start"|"end", "ok": bool, "ms": float}
      - data: {"type": "tool", "name": "...", "status": "start"|"end", "title": "...", "ok": bool}
      - data: {"type": "chart", "spec": {...}, "data": {"<series_id>": [["2020-01", 101.2], ...]}, "source_url": "..."}
      - data: {"type": "suggestions", "items": ["...", "..."]}  — preguntas sugeridas del turno
      - data: {"type": "sources", "citas": [...], "recuperados": [...]}  — fuentes RAG de la respuesta
    """
    import json

    from starlette.concurrency import run_in_threadpool

    session_id = request.session_id or str(uuid.uuid4())
    maintenance = await run_in_threadpool(get_maintenance)
    if maintenance["enabled"]:
        return _maintenance_stream(maintenance["message"], session_id)

    history = []
    if request.conversation_history:
        history = [{"role": m.role, "content": m.content} for m in request.conversation_history]

    input_state: AgentState = {
        "question": request.message,
        "session_id": session_id,
        "conversation_history": history,
        "context": {},
    }

    async def event_generator():
        import asyncio
        import queue
        import threading

        q: queue.Queue = queue.Queue()
        SENTINEL = object()

        def _run_graph():
            try:
                graph = _get_graph()
                config = {"configurable": {"thread_id": session_id}}
                for mode, event in graph.stream(input_state, config=config, stream_mode=["custom", "updates"]):
                    q.put((mode, event))
            except Exception as exc:
                q.put(("error", exc))
            finally:
                q.put(SENTINEL)

        thread = threading.Thread(target=_run_graph, daemon=True)
        thread.start()

        full_response = ""
        try:
            while True:
                # Non-blocking wait with asyncio sleep to yield control
                while q.empty():
                    await asyncio.sleep(0.01)
                item = q.get_nowait()

                if item is SENTINEL:
                    break

                mode, event = item

                if mode == "error":
                    raise event  # type: ignore[misc]

                if mode == "custom":
                    if isinstance(event, dict) and event.get("ui_event"):
                        if _ui_events_enabled():
                            ui = dict(event["ui_event"])
                            ui["type"] = ui.get("type") or "ui"
                            yield f"data: {json.dumps(ui, ensure_ascii=False, default=str)}\n\n"
                        continue
                    if isinstance(event, dict):
                        chunk = event.get("stream_chunks", "")
                    else:
                        chunk = str(event) if event else ""
                    if chunk:
                        full_response += chunk
                        yield f"data: {json.dumps({'type': 'chunk', 'content': chunk})}\n\n"

                elif mode == "updates":
                    if isinstance(event, dict):
                        for node_name, state_update in event.items():
                            if not isinstance(state_update, dict):
                                continue
                            output = state_update.get("output")
                            # El nodo memory agrega ##FOLLOWUP al output: con eventos UI se
                            # envían como "suggestions" (barra lateral) y nunca como texto.
                            if node_name == "memory" and output and _ui_events_enabled() \
                                    and "##FOLLOWUP_START" in output:
                                text, items = _split_followups(output)
                                if items:
                                    yield f"data: {json.dumps({'type': 'suggestions', 'items': items}, ensure_ascii=False)}\n\n"
                                if text and not full_response:
                                    full_response = text
                                    yield f"data: {json.dumps({'type': 'chunk', 'content': text})}\n\n"
                                continue
                            if output and not full_response:
                                full_response = output
                                yield f"data: {json.dumps({'type': 'chunk', 'content': output})}\n\n"

            yield f"data: {json.dumps({'type': 'done', 'content': full_response, 'session_id': session_id})}\n\n"

        except Exception as exc:
            logger.exception("Error in chat stream")
            yield f"data: {json.dumps({'type': 'error', 'content': str(exc)})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/chat/invoke")
async def chat_invoke(request: ChatRequest):
    """
    Non-streaming chat endpoint. Returns the full response at once.
    """
    import json

    from starlette.concurrency import run_in_threadpool

    session_id = request.session_id or str(uuid.uuid4())
    maintenance = await run_in_threadpool(get_maintenance)
    if maintenance["enabled"]:
        return {"response": maintenance["message"], "session_id": session_id, "maintenance": True}

    history = []
    if request.conversation_history:
        history = [{"role": m.role, "content": m.content} for m in request.conversation_history]

    input_state: AgentState = {
        "question": request.message,
        "session_id": session_id,
        "conversation_history": history,
        "context": {},
    }

    try:
        graph = _get_graph()
        config = {"configurable": {"thread_id": session_id}}
        result = graph.invoke(input_state, config=config)
        output = result.get("output", "")
        return {"response": output, "session_id": session_id}
    except Exception as exc:
        logger.exception("Error in chat invoke")
        return {"error": str(exc), "session_id": session_id}


_XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@app.get("/api/download")
async def download(path: str, filename: str = "descarga.xlsx"):
    """
    Sirve el XLSX temporal generado por el export (orchestrator/data/_export.py).
    El front navega a esta ruta con el `path` del marcador ##CSV_DOWNLOAD.

    Seguridad: el `path` proviene de texto del LLM, así que solo se sirven archivos
    .xlsx que estén dentro del directorio temporal del contenedor (evita traversal /
    lectura arbitraria de archivos).
    """
    tmp_root = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(path)
    if not real.startswith(tmp_root + os.sep) or not real.endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="ruta no permitida")
    if not os.path.isfile(real):
        raise HTTPException(status_code=404, detail="archivo no disponible")
    return FileResponse(real, media_type=_XLSX_MIMETYPE, filename=filename)
