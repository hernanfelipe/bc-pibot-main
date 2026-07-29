"""Ingest node for the PIBot LangGraph.

Prepara el estado inicial del turno: resuelve la sesión, registra el turno
de usuario en memoria y carga la ventana de conversación.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

import uuid

from ..state import (
    AgentState,
    _ensure_list,
    _ensure_text,
)

logger = logging.getLogger(__name__)


def make_ingest_node(memory_adapter: Any):
    def ingest_node(state: AgentState) -> AgentState:
        question = _ensure_text(state.get("question", "")).strip()
        incoming_history = _ensure_list(state.get("conversation_history"))
        session_id = state.get("session_id") or f"graph-{uuid.uuid4().hex}"
        conversation_history: List[Dict[str, str]] = incoming_history
        if memory_adapter and session_id:
            try:
                if question:
                    memory_adapter.on_user_turn(session_id, question)
                memory_history = memory_adapter.get_window_for_llm(session_id)
                if memory_history:
                    conversation_history = memory_history
            except Exception:
                logger.debug("[GRAPH] Unable to prime memory for ingest", exc_info=True)
        next_state: AgentState = {
            "question": question,
            "session_id": session_id,
            "conversation_history": conversation_history,
        }
        return next_state

    return ingest_node


__all__ = [
    "make_ingest_node",
]
