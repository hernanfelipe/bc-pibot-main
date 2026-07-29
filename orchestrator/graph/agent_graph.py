"""LangGraph agent graph wiring for PIBot orchestration."""

from __future__ import annotations

import logging
from typing import Any, Optional

from langgraph.graph import END, START, StateGraph
from langgraph.types import StreamWriter

from .backends import (
    _safe_llm,
    _safe_memory_adapter,
    _safe_retriever,
)
from .nodes import (
    make_classify_node,
    make_data_node,
    make_fallback_node,
    make_ingest_node,
    make_memory_node,
    make_rag_node,
    make_router_node,
)
from .state import (
    AgentState,
    _emit_stream_chunk,
    _yield_openai_stream_chunks,
)

logger = logging.getLogger(__name__)

# Singletons de proceso; se inicializan una sola vez en `_ensure_backends()`.
_MEMORY: Optional[Any] = None
_RAG_LLM = None
_FALLBACK_LLM = None


def _ensure_backends() -> None:
    """Crea una sola vez los backends singleton (memoria, LLM RAG, LLM
    fallback). Idempotente: cada uno se inicializa solo si sigue en
    ``None``, así se puede llamar sin recrear conexiones."""
    global _MEMORY, _RAG_LLM, _FALLBACK_LLM
    if _MEMORY is None:
        _MEMORY = _safe_memory_adapter()
    if _RAG_LLM is None:
        _RAG_LLM = _safe_llm(retriever=_safe_retriever(), mode="rag")
    if _FALLBACK_LLM is None:
        _FALLBACK_LLM = _safe_llm(retriever=None, mode="fallback")


def _make_nodes() -> dict[str, Any]:
    """Construye las closures de nodo con los backends singleton.

    Única fuente de verdad del cableado nodo→dependencias: la comparten
    ``build_graph`` y los wrappers de módulo para que no se desincronicen.
    """
    _ensure_backends()
    return {
        "ingest": make_ingest_node(_MEMORY),
        "classify": make_classify_node(),
        "router": make_router_node(),
        "data": make_data_node(_MEMORY),
        "rag": make_rag_node(_RAG_LLM),
        "fallback": make_fallback_node(_FALLBACK_LLM),
        "memory": make_memory_node(_MEMORY),
    }


def ingest_node(state: AgentState) -> AgentState:
    return _make_nodes()["ingest"](state)


def classify_node(state: AgentState) -> AgentState:
    return _make_nodes()["classify"](state)


def router_node(state: AgentState) -> AgentState:
    return _make_nodes()["router"](state)


def data_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
    return _make_nodes()["data"](state, writer=writer)


def rag_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
    return _make_nodes()["rag"](state, writer=writer)


def fallback_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
    return _make_nodes()["fallback"](state, writer=writer)


def memory_node(state: AgentState) -> AgentState:
    return _make_nodes()["memory"](state)


# Contrato de ruteo: decisión del router → nodo destino. Seis decisiones
# sobre tres nodos: `rag`/`calendar` convergen en rag (el nodo deriva la
# inyección del calendario de la propia decisión) y las tres rutas de
# fallback convergen en el nodo unificado, que las usa para elegir su
# prompt. Única fuente de verdad de las rutas válidas.
_ROUTE_MAP = {
    "data": "data",
    "rag": "rag",
    "calendar": "rag",
    "chitchat": "fallback",
    "econ_out_of_scope": "fallback",
    "ambiguous": "fallback",
}


def _route_from_router(state: AgentState) -> str:
    decision = str(state.get("route_decision") or "ambiguous").strip().lower()
    return decision if decision in _ROUTE_MAP else "ambiguous"


def build_graph():
    nodes = _make_nodes()
    builder = StateGraph(AgentState)
    for name, node_fn in nodes.items():
        builder.add_node(name, node_fn)

    # Camino fijo: cada turno pasa por ingest → classify → router.
    builder.add_edge(START, "ingest")
    builder.add_edge("ingest", "classify")
    builder.add_edge("classify", "router")
    # Ver `_ROUTE_MAP`: `fallback` y `out_of_scope` convergen en el mismo nodo.
    builder.add_conditional_edges("router", _route_from_router, _ROUTE_MAP)
    # Toda rama de respuesta converge en memory antes de terminar.
    for branch in ("data", "rag", "fallback"):
        builder.add_edge(branch, "memory")
    builder.add_edge("memory", END)

    checkpointer = getattr(_MEMORY, "saver", None)
    return builder.compile(checkpointer=checkpointer)


__all__ = [
    "AgentState",
    "build_graph",
    "_yield_openai_stream_chunks",
    "_emit_stream_chunk",
]
