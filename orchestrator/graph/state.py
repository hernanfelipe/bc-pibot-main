"""Shared typed structures and helpers for PIBot agent graph."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, TypedDict

from langgraph.runtime import get_runtime
from langgraph.types import StreamWriter


class AgentState(TypedDict, total=False):
    """Contrato del grafo: SOLO lo que algún nodo lee para decidir o responder.

    La observabilidad **no vive aquí**: cada nodo la escribe en su logger
    (`[ROUTER_NODE]`, `[DATA_NODE]`, …). El único canal ``custom`` es el del
    streaming de texto (``_emit_stream_chunk``).
    """

    # --- Entrada / sesión ---
    question: str
    session_id: str
    conversation_history: List[Dict[str, str]]
    # --- Clasificación ---
    # Degradaciones observables sin campo extra: la intent-api caída deja
    # `classification=None` (→ el router rutea a `ambiguous`) y un fallo de
    # `resolve_entities` deja `series.entities.normalized` VACÍO, nunca a
    # medio cocinar. El detalle queda en los logs de classify.py.
    classification: Any  # ClassificationResult, but typed late to avoid cycle
    # --- Ruteo: decisión COMPLETA del árbol, sin campos derivados ---
    # data | rag | calendar | chitchat | econ_out_of_scope | ambiguous.
    # Seis decisiones sobre tres nodos (ver _ROUTE_MAP en agent_graph.py):
    # calendar→rag; chitchat/econ_out_of_scope/ambiguous→fallback (que las
    # usa para elegir su prompt). El label de intent se deriva 1:1 de aquí
    # (router.intent_label_for_route).
    route_decision: str
    # --- Salida ---
    output: str


def _emit_stream_chunk(chunk_text: str, writer: Optional[StreamWriter] = None) -> None:
    """Emite un fragmento de respuesta por el writer del turno (o el del runtime)."""
    if not chunk_text:
        return

    resolved_writer: Optional[StreamWriter] = writer
    if resolved_writer is None:
        try:
            runtime = get_runtime()
            resolved_writer = getattr(runtime, "stream_writer", None)
        except Exception:  # pragma: no cover - runtime may be unavailable
            resolved_writer = None

    if resolved_writer:
        try:
            resolved_writer({"stream_chunks": chunk_text})
        except Exception:  # pragma: no cover - defensive logging only
            pass



def _ensure_list(history: Optional[Iterable[Dict[str, str]]]) -> List[Dict[str, str]]:
    if not history:
        return []
    try:
        return [dict(item) for item in history]
    except Exception:
        return list(history)  # type: ignore[arg-type]


def _ensure_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _extract_choice_content(choice: Any) -> Iterable[str]:
    if choice is None:
        return []
    snippets: List[str] = []
    delta = getattr(choice, "delta", None)
    if delta is not None:
        content = getattr(delta, "content", None)
        if isinstance(content, list):
            for item in content:
                snippets.append(_ensure_text(getattr(item, "text", getattr(item, "content", item))))
        elif content:
            snippets.append(_ensure_text(content))
    message = getattr(choice, "message", None)
    if message is not None:
        content = getattr(message, "content", None)
        if content:
            snippets.append(_ensure_text(content))
    text = getattr(choice, "text", None)
    if text:
        snippets.append(_ensure_text(text))
    return [s for s in snippets if s]


def _yield_openai_stream_chunks(stream: Any) -> Iterable[str]:
    if stream is None:
        return []
    if isinstance(stream, (str, bytes)):
        return [str(stream)]

    try:
        iterator = iter(stream)
    except TypeError:
        iterator = None

    chunks: List[str] = []
    if iterator is not None and not isinstance(stream, dict):
        for chunk in iterator:
            choices = getattr(chunk, "choices", None)
            if choices:
                for choice in choices:
                    chunks.extend(_extract_choice_content(choice))
            else:
                chunks.append(_ensure_text(getattr(chunk, "content", getattr(chunk, "text", chunk))))
        return [c for c in chunks if c]

    choices = getattr(stream, "choices", None)
    if choices:
        for choice in choices:
            chunks.extend(_extract_choice_content(choice))
    else:
        content = getattr(stream, "content", getattr(stream, "text", None))
        if content:
            chunks.append(_ensure_text(content))
    return [c for c in chunks if c]


__all__ = [
    "AgentState",
    "_emit_stream_chunk",
    "_ensure_list",
    "_ensure_text",
    "_yield_openai_stream_chunks",
]
