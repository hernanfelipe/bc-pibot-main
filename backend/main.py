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
import uuid
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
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

# â”€â”€ User Feedback router â”€â”€
from usrfb import feedback_router  # noqa: E402
app.include_router(feedback_router)

# Build graph once at startup
_graph = None


def _get_graph():
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph


# â”€â”€ Request / Response models â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


class ChatMessage(BaseModel):
    role: str  # "user" | "assistant"
    content: str


class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None
    conversation_history: Optional[List[ChatMessage]] = None


# â”€â”€ Endpoints â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€


@app.get("/api/health")
async def health():
    return {"status": "ok", "service": "pibot-backend"}


@app.post("/api/chat")
async def chat_stream(request: ChatRequest):
    """
    Streaming chat endpoint.
    Returns Server-Sent Events (SSE) with incremental text chunks.
    
    Event types:
      - data: {"type": "chunk", "content": "..."}  â€” partial text
      - data: {"type": "done", "content": "..."}   â€” full final response
      - data: {"type": "error", "content": "..."}  â€” error message
    """
    import json

    session_id = request.session_id or str(uuid.uuid4())
    history = []
    if request.conversation_history:
        history = [{"role": m.role, "content": m.content} for m in request.conversation_history]

    input_state: AgentState = {
        "question": request.message,
        "session_id": session_id,
        "conversation_history": history,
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

    session_id = request.session_id or str(uuid.uuid4())
    history = []
    if request.conversation_history:
        history = [{"role": m.role, "content": m.content} for m in request.conversation_history]

    input_state: AgentState = {
        "question": request.message,
        "session_id": session_id,
        "conversation_history": history,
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
