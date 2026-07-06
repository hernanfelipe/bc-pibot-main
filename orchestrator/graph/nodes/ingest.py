"""Ingest node for the PIBot LangGraph.

Prepara el estado inicial del turno: resuelve la sesión, registra el turno
de usuario en memoria y carga la ventana de conversación + el snapshot del
estado previo.

Los nodos legacy ``intent``/``router`` que vivían aquí (gates regex de
saludo/fuera-de-alcance/calendario y resolución standalone/followup) fueron
reemplazados por el router de árbol en ``nodes/router.py``, que lee los
scores de las 5 cabezas del clasificador setfit.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import uuid

from ..state import (
    AgentState,
    _ensure_list,
    _ensure_text,
)
from ..session import load_previous_agent_state

logger = logging.getLogger(__name__)


def make_ingest_node(memory_adapter: Any):
    def ingest_node(state: AgentState) -> AgentState:
        question = _ensure_text(state.get("question", "")).strip()
        incoming_history = _ensure_list(state.get("conversation_history") or state.get("history"))
        context = dict(state.get("context") or {})
        session_id = context.get("session_id") or state.get("session_id") or f"graph-{uuid.uuid4().hex}"
        context["session_id"] = session_id
        conversation_history: List[Dict[str, str]] = incoming_history
        previous_agent_state: Optional[AgentState] = None
        user_turn_id: Optional[int] = None
        if memory_adapter and session_id:
            try:
                if question:
                    user_turn_id = memory_adapter.on_user_turn(session_id, question)
                memory_history = memory_adapter.get_window_for_llm(session_id)
                if memory_history:
                    conversation_history = memory_history
                previous_agent_state = load_previous_agent_state(memory_adapter, session_id)
            except Exception:
                logger.debug("[GRAPH] Unable to prime memory for ingest", exc_info=True)
        next_state: AgentState = {
            "question": question,
            "history": previous_agent_state,
            "conversation_history": conversation_history,
            "context": context,
            "session_id": session_id,
            "intent": {
                "macro_cls": None,
                "intent_cls": None,
                "context_cls": None,
                "intent": None,
                "context_mode": None,
            },
            "entities": [],
        }
        if user_turn_id is not None:
            next_state["user_turn_id"] = user_turn_id
        return next_state

    return ingest_node


__all__ = [
    "make_ingest_node",
]
