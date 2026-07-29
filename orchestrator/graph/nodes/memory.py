"""Memory node helpers for PIBot graph."""

from __future__ import annotations

import datetime
import json
import logging
from typing import Any, Dict, List

from ..state import AgentState
from ..suggestions import extract_chart_metadata_from_output, generate_suggested_questions
from .router import ROUTE_AMBIGUOUS, ROUTE_CHITCHAT, intent_label_for_route

logger = logging.getLogger(__name__)


def make_memory_node(memory_adapter: Any) -> Any:
    def memory_node(state: AgentState) -> AgentState:
        session_id = state.get("session_id")
        output = state.get("output", "")
        metadata = extract_chart_metadata_from_output(output) or {}
        if memory_adapter and session_id:
            try:
                if output:
                    if metadata:
                        memory_adapter.on_assistant_turn(session_id, output, metadata=metadata)
                    else:
                        memory_adapter.on_assistant_turn(session_id, output)

                _persist_fallback_payload(memory_adapter, session_id, state)
                _persist_classification_facts(memory_adapter, session_id, state)
            except Exception:
                logger.debug("[GRAPH] Unable to persist assistant turn", exc_info=True)

        output = _append_followups(output, state)

        return {"output": output}

    return memory_node


def _append_followups(output: str, state: AgentState) -> str:
    if not output:
        return output or ""
    if "##FOLLOWUP_START" in output:
        return output
    suggested_questions = generate_suggested_questions(state)
    if not suggested_questions:
        suggested_questions = [
            "¿Quieres que busque los datos más recientes?",
            "¿Te muestro un gráfico con la última variación?",
            "¿Prefieres consultar IMACEC o PIB?",
        ]
    followup_block = "\n\n##FOLLOWUP_START\n"
    for i, question in enumerate(suggested_questions[:3], start=1):
        followup_block += f"suggestion_{i}={question}\n"
    followup_block += "##FOLLOWUP_END"
    return output + followup_block


def _normalized_entities(state: AgentState) -> Dict[str, Any]:
    """Entidades normalizadas del turno (``classification.series.entities.normalized``)."""
    classification = state.get("classification")
    series = getattr(classification, "series", None) if classification is not None else None
    signals = getattr(series, "entities", None)
    normalized = getattr(signals, "normalized", None)
    return normalized if isinstance(normalized, dict) else {}


def _first_value(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return next((v for v in value if v not in (None, "")), None)
    return value


def _persist_classification_facts(memory_adapter: Any, session_id: str, state: AgentState) -> None:
    try:
        normalized = _normalized_entities(state)
        facts = {
            "intent_cls": intent_label_for_route(state.get("route_decision")),
            "indicator": _first_value(normalized.get("indicator")),
            "seasonality": _first_value(normalized.get("seasonality")),
            "activity": _first_value(normalized.get("activity")),
            "region": _first_value(normalized.get("region")),
            "period": _first_value(normalized.get("period")),
        }
        facts = {k: v for k, v in facts.items() if v not in (None, "")}
        if facts:
            memory_adapter.set_facts(session_id, facts)
            logger.info(
                "[MEMORY_NODE] Clasificación guardada en memoria | session=%s | keys=%s",
                session_id,
                list(facts.keys()),
            )
    except Exception:
        logger.debug("[MEMORY_NODE] Unable to persist classification facts", exc_info=True)


def _persist_fallback_payload(memory_adapter: Any, session_id: str, state: AgentState) -> None:
    # Small talk: rutas chitchat/ambiguous. econ_out_of_scope no aplica.
    route = str(state.get("route_decision") or "").strip().lower()
    if route not in (ROUTE_CHITCHAT, ROUTE_AMBIGUOUS):
        return
    question = (state.get("question") or "").strip()
    if not question:
        return
    items = _extract_session_payload(question)
    if not items:
        return
    _append_session_payload(memory_adapter, session_id, items)


def _extract_session_payload(question: str) -> List[Dict[str, Any]]:
    lowered = question.lower().strip()
    items: List[Dict[str, Any]] = []

    name = _extract_name_from_text(question)
    if name:
        items.append({"type": "profile", "key": "name", "value": name})

    methodology_only_tokens = (
        "only want methodological",
        "only methodological",
        "solo quiero respuestas metodologicas",
        "solo quiero respuestas metodológicas",
        "solo quiero metodologicas",
        "solo quiero metodológicas",
        "solo quiero metodologia",
        "solo quiero metodología",
    )
    if any(token in lowered for token in methodology_only_tokens):
        items.append({"type": "preference", "key": "methodology_only", "value": True})

    if not items:
        items.append({"type": "fallback_note", "value": question})
    return items


def _extract_name_from_text(text: str) -> str:
    lowered = text.lower()
    markers = (
        "my name is ",
        "mi nombre es ",
        "me llamo ",
    )
    for marker in markers:
        if marker in lowered:
            start = lowered.index(marker) + len(marker)
            return _extract_value_tail(text, start)
    if lowered.startswith("soy "):
        return _extract_value_tail(text, len("soy "))
    return ""


def _extract_value_tail(text: str, start_index: int) -> str:
    tail = text[start_index:]
    for sep in (".", ",", "!", "?", ";", ":"):
        if sep in tail:
            tail = tail.split(sep, 1)[0]
    return tail.strip().strip("\"' ")


def _append_session_payload(memory_adapter: Any, session_id: str, items: List[Dict[str, Any]]) -> None:
    if not items:
        return
    payload_entry = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "items": items,
    }
    existing = {}
    if hasattr(memory_adapter, "get_facts"):
        try:
            existing = memory_adapter.get_facts(session_id) or {}
        except Exception:
            existing = {}
    current_payload = existing.get("session_payload") if isinstance(existing, dict) else None
    payload_list: List[Dict[str, Any]] = []
    if isinstance(current_payload, list):
        payload_list = list(current_payload)
    elif isinstance(current_payload, str):
        try:
            parsed = json.loads(current_payload)
            if isinstance(parsed, list):
                payload_list = parsed
        except Exception:
            payload_list = []
    payload_list.append(payload_entry)
    memory_adapter.set_facts(session_id, {"session_payload": payload_list})


__all__ = ["make_memory_node"]
