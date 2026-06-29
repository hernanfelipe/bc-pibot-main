"""Ingest and routing nodes for the PIBot LangGraph."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import uuid

from ..state import (
    AgentState,
    _clone_entities,
    _ensure_entity_slot,
    _ensure_list,
    _ensure_text,
    _merge_entity_fields,
)
from ..session import extract_latest_entity_from_history, load_previous_agent_state

# Reglas post-clasificador centralizadas (predicates + regex).
# Se importan desde orchestrator.rules para mantener un único punto de
# mantenimiento. Los nombres se reexportan a nivel módulo para preservar
# el contrato público de ingest.py.
from orchestrator.rules import (
    _CALENDAR_INTENT_RE,
    _GREETING_RE,
    _OUT_OF_SCOPE_ALLOWLIST_RE,
    _VALUE_DESEST_RE,
    _is_calendar_intent,
    _is_greeting,
    _is_out_of_scope,
    _is_value_desestacionalizado,
)

# Lógica de ruteo (fuente única de verdad). El nodo delega en estos helpers
# en lugar de duplicar las decisiones inline.
from orchestrator.normalizer.followup_rules import resolve_followup_route
from orchestrator.normalizer.standalone_rules import resolve_standalone_route

logger = logging.getLogger(__name__)


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _label(value: Any) -> Any:
    if isinstance(value, dict):
        return value.get("label")
    return value


def _is_empty_value(value: Any) -> bool:
    if value in (None, "", "none", "None", "null", "NULL"):
        return True
    if isinstance(value, (list, tuple, set, dict)) and len(value) == 0:
        return True
    return False


def _first_non_empty(value: Any) -> Any:
    if isinstance(value, list):
        for item in value:
            if not _is_empty_value(item):
                return item
        return None
    return None if _is_empty_value(value) else value


def _normalize_intent_label(intent_label: Any) -> str:
    raw = str(intent_label or "").strip().lower()
    if raw == "methodology":
        return "method"
    return raw


def _predict_payload_root(predict_raw: Any) -> Dict[str, Any]:
    payload = _as_dict(predict_raw)
    interpretation = payload.get("interpretation")
    if isinstance(interpretation, dict):
        return interpretation
    return payload


def _extract_previous_turn_payload(
    intent_store: Any,
    session_id: str,
    current_turn_id: Optional[int],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    if not intent_store or not hasattr(intent_store, "history") or not session_id:
        return {}, {}
    try:
        records = intent_store.history(session_id, k=10) or []
    except Exception:
        logger.debug("[INTENT_NODE] Unable to read intent history", exc_info=True)
        return {}, {}
    if not isinstance(records, list) or not records:
        return {}, {}

    for rec in reversed(records):
        turn_id = getattr(rec, "turn_id", None)
        if current_turn_id is not None and isinstance(turn_id, int) and turn_id >= current_turn_id:
            continue
        prev_intent_raw = _as_dict(getattr(rec, "intent_raw", None))
        prev_predict_raw = _as_dict(getattr(rec, "predict_raw", None))
        if prev_intent_raw or prev_predict_raw:
            return prev_intent_raw, prev_predict_raw
    return {}, {}


def _build_intent_info_from_state(
    state: AgentState,
    classification: Any,
    intent_raw: Dict[str, Any],
    predict_raw: Dict[str, Any],
    normalized_intent: str,
    context_label: str,
    macro_label: Any,
) -> Dict[str, Any]:
    base = state.get("intent_info") if isinstance(state.get("intent_info"), dict) else {}
    intent_info = dict(base)
    if "intent" not in intent_info:
        intent_info["intent"] = normalized_intent or getattr(classification, "intent", None) or "unknown"
    if "score" not in intent_info:
        intent_info["score"] = getattr(classification, "confidence", 0.0) or 0.0
    intent_info["intent_raw"] = intent_raw
    intent_info["predict_raw"] = predict_raw
    intent_info["macro"] = macro_label
    intent_info["context"] = context_label
    return intent_info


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


def make_intent_node(memory_adapter: Any, intent_store: Any = None, predict_with_router=None):
    if predict_with_router is None and callable(intent_store) and not hasattr(intent_store, "history"):
        predict_with_router = intent_store
        intent_store = None

    def intent_node(state: AgentState) -> AgentState:
        question = state.get("question", "")
        session_id = state.get("session_id", "")
        current_turn_id = state.get("user_turn_id")

        classification = state.get("classification")
        intent_label: Any = ""
        context_label: Any = ""
        macro_label = None
        intent_raw: Dict[str, Any] = {}
        predict_raw: Dict[str, Any] = {}
        if classification is not None:
            intent_label = (getattr(classification, "intent", None) or "")
            context_label = (getattr(classification, "context", None) or "")
            macro_label = getattr(classification, "macro", None)
            intent_raw = _as_dict(getattr(classification, "intent_raw", None))
            predict_raw = _as_dict(getattr(classification, "predict_raw", None))
        elif callable(predict_with_router):
            results = predict_with_router(question)
            intent_label = (
                getattr(getattr(results, "intent_cls", None), "label", "")
                or getattr(getattr(results, "intent", None), "label", "")
                or ""
            )
            context_label = (
                getattr(getattr(results, "context_cls", None), "label", "")
                or getattr(getattr(results, "context_mode", None), "label", "")
                or ""
            )
            macro_label = getattr(getattr(results, "macro_cls", None), "label", None)

        if not intent_raw:
            current_intent_info = state.get("intent_info") if isinstance(state.get("intent_info"), dict) else {}
            intent_raw = _as_dict(current_intent_info.get("intent_raw"))
        if not predict_raw:
            current_intent_info = state.get("intent_info") if isinstance(state.get("intent_info"), dict) else {}
            predict_raw = _as_dict(current_intent_info.get("predict_raw"))

        intent_raw_context_label = _label(_as_dict(intent_raw.get("context")).get("label") if isinstance(intent_raw.get("context"), dict) else intent_raw.get("context"))
        intent_raw_intent_label = _label(_as_dict(intent_raw.get("intent")).get("label") if isinstance(intent_raw.get("intent"), dict) else intent_raw.get("intent"))
        intent_raw_macro_label = _label(_as_dict(intent_raw.get("macro")).get("label") if isinstance(intent_raw.get("macro"), dict) else intent_raw.get("macro"))

        if _is_empty_value(context_label):
            context_label = intent_raw_context_label
        if _is_empty_value(intent_label):
            intent_label = intent_raw_intent_label
        if macro_label is None:
            macro_label = intent_raw_macro_label

        context_label = str(context_label or "").strip().lower()
        normalized_intent = _normalize_intent_label(intent_label)

        # Deterministic override for calendar/publication-date questions.
        # The ML classifier is inconsistent across indicators for the same
        # semantic intent, so we force methodology routing here.
        if _is_calendar_intent(question):
            if normalized_intent != "method":
                logger.info(
                    "[INTENT_NODE] Calendar override: forcing intent 'method' (was=%s) for question=%r",
                    normalized_intent,
                    question[:120],
                )
            normalized_intent = "method"
            # Calendar questions are always self-contained; don't let the
            # follow-up branch swallow them.
            if context_label != "standalone":
                context_label = "standalone"

        # Override determinístico para "valor desestacionalizado": el
        # clasificador oscila entre method/value con baja confianza, pero el
        # usuario pide el valor de la serie. Forzamos intent='value' para
        # enrutar a data y dejar que las reglas de negocio resuelvan
        # calc_mode='prev_period' (variación t-1).
        if (
            normalized_intent == "method"
            and _is_value_desestacionalizado(question)
            and not _is_calendar_intent(question)
        ):
            logger.info(
                "[INTENT_NODE] Value-desestacionalizado override: intent 'method'->'value' for question=%r",
                question[:120],
            )
            normalized_intent = "value"

        payload_root = _predict_payload_root(predict_raw)
        current_intents = _as_dict(payload_root.get("intents"))
        current_norm = _as_dict(payload_root.get("entities_normalized"))

        # Snapshot de entidades NER ANTES de cualquier mutación followup.
        # El gate out-of-scope debe juzgar la pregunta original (lo que el
        # clasificador extrajo del texto), no las entidades enriquecidas
        # con el indicador del turno previo. Sin este snapshot, una pregunta
        # fuera de alcance dentro de una sesión multi-turno hereda
        # indicator=pib/imacec del backfill y nunca dispararía el gate.
        _scope_snapshot_norm: Dict[str, Any] = {
            "indicator": current_norm.get("indicator"),
            "activity": current_norm.get("activity"),
            "region": current_norm.get("region"),
            "investment": current_norm.get("investment"),
        }

        if context_label == "followup":
            prev_intent_raw, prev_predict_raw = _extract_previous_turn_payload(intent_store, session_id, current_turn_id)
            prev_root = _predict_payload_root(prev_predict_raw)
            prev_norm = _as_dict(prev_root.get("entities_normalized"))

            followup_result = resolve_followup_route(
                normalized_intent=normalized_intent,
                context_label=context_label,
                macro_label=macro_label,
                current_turn_id=current_turn_id,
                payload_root=payload_root,
                current_intents=current_intents,
                current_norm=current_norm,
                prev_intent_raw=prev_intent_raw,
                prev_predict_raw=prev_predict_raw,
            )
            decision = followup_result["decision"]
            normalized_intent = followup_result["normalized_intent"]
            context_label = followup_result["context_label"]
            macro_label = followup_result["macro_label"]
            current_norm = followup_result["current_norm"]

        else:
            decision = resolve_standalone_route(
                normalized_intent=normalized_intent,
                context_label=context_label,
                macro_label=macro_label,
            )

        # Greeting gate: si la pregunta es solo un saludo, redirigimos al
        # nodo greeting (responde con saludo + invitación a consultar PIB/IMACEC).
        if _is_greeting(question):
            logger.info(
                "[INTENT_NODE] Greeting detected; overriding decision=%s -> 'greeting' for question=%r",
                decision,
                question[:120],
            )
            decision = "greeting"

        # Out-of-scope gate (capa A). Override final: si la pregunta no es
        # sobre PIB ni IMACEC, redirigimos al nodo scope_block. Usamos el
        # snapshot pre-followup para no contaminar el juicio con el
        # indicador heredado del turno previo.
        try:
            prev_indicator_for_scope = _first_non_empty(prev_norm.get("indicator")) if "prev_norm" in locals() else None
        except Exception:
            prev_indicator_for_scope = None
        if decision != "greeting" and _is_out_of_scope(
            question=question,
            current_norm=_scope_snapshot_norm,
            prev_indicator=prev_indicator_for_scope,
            context_label=context_label,
        ):
            logger.info(
                "[INTENT_NODE] Out-of-scope detected; overriding decision=%s -> 'out_of_scope' for question=%r",
                decision,
                question[:120],
            )
            decision = "out_of_scope"

        if isinstance(payload_root, dict):
            payload_root["entities_normalized"] = current_norm

        if classification is not None:
            try:
                classification.intent = normalized_intent
                classification.context = context_label
                classification.macro = macro_label
                classification.intent_raw = intent_raw
                classification.predict_raw = predict_raw
            except Exception:
                logger.debug("[INTENT_NODE] Unable to mutate classification payload", exc_info=True)

        logger.info(
            "[INTENT_NODE] PIBOT_INTENT_ROUTE | intent_cls=%s | context_cls=%s | decision=%s",
            normalized_intent,
            context_label,
            decision,
        )

        intent_envelope = dict(state.get("intent") or {})
        intent_envelope["macro_cls"] = macro_label
        intent_envelope["intent_cls"] = normalized_intent
        intent_envelope["context_cls"] = context_label
        intent_envelope["intent"] = normalized_intent
        intent_envelope["context_mode"] = decision

        entities = _clone_entities(state.get("entities"))
        primary_entity = _ensure_entity_slot(entities, 0)

        prior_entity = extract_latest_entity_from_history(state.get("history"))
        if prior_entity:
            _merge_entity_fields(
                primary_entity,
                {
                    "indicator": prior_entity.get("indicator") or prior_entity.get("indicador"),
                    "activity": prior_entity.get("activity"),
                    "seasonality": prior_entity.get("seasonality"),
                    "region": prior_entity.get("region"),
                    "period": prior_entity.get("period"),
                },
            )

        for key in ("indicator", "activity", "seasonality", "region", "period"):
            primary_entity.setdefault(key, None)

        indicator_value = current_norm.get("indicator")
        if not _is_empty_value(indicator_value):
            primary_entity["indicator"] = indicator_value
            primary_entity["indicador"] = indicator_value
        for key in ("activity", "seasonality", "region", "period", "frequency"):
            value = current_norm.get(key)
            if not _is_empty_value(value):
                primary_entity[key] = value

        intent_info = _build_intent_info_from_state(
            state,
            classification,
            intent_raw,
            predict_raw,
            normalized_intent,
            context_label,
            macro_label,
        )

        return {
            "route_decision": decision,
            "intent": intent_envelope,
            "entities": entities,
            "intent_info": intent_info,
            "classification": classification,
        }

    return intent_node


def make_router_node():
    def router_node(state: AgentState) -> AgentState:
        decision = state.get("route_decision", "fallback")
        entities = _clone_entities(state.get("entities"))
        primary_entity = _ensure_entity_slot(entities, 0)
        history_entity = extract_latest_entity_from_history(state.get("history"))
        history_payload = {}
        if history_entity:
            history_payload = {
                "indicator": history_entity.get("indicator") or history_entity.get("indicador"),
                "activity": history_entity.get("activity"),
                "seasonality": history_entity.get("seasonality"),
                "region": history_entity.get("region"),
                "investment": history_entity.get("investment"),
                "price": history_entity.get("price"),
                "frequency": history_entity.get("frequency"),
                "period": history_entity.get("period"),
            }
        _merge_entity_fields(primary_entity, history_payload)

        logger.info("[ROUTER_NODE] routing=%s", decision)
        return {"route_decision": decision, "entities": entities}

    return router_node


__all__ = [
    "make_ingest_node",
    "make_intent_node",
    "make_router_node",
]
