"""Classification node for the PIBot LangGraph."""

from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Callable, Dict, List, Optional, Tuple

from orchestrator.classifier.classifier_agent import ClassificationResult

from ..state import AgentState

logger = logging.getLogger(__name__)

# Clasificador híbrido: el LLM corre en este pool mientras BERT corre en el hilo del nodo.
_HYBRID_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hybrid-cls")


def _hybrid_enabled() -> bool:
    try:
        from orchestrator.runtime import hybrid_classifier_enabled

        return hybrid_classifier_enabled()
    except Exception:
        return False


def _build_history_text_from_turns(history: Optional[List[Dict[str, str]]]) -> str:
    if not history:
        return ""
    try:
        return "\n".join(f"{turn.get('role', '')}: {turn.get('content', '')}" for turn in history)
    except Exception:
        logger.debug("[GRAPH] Unable to build history_text", exc_info=True)
        return ""


def _record_intent_event(
    intent_store: Any,
    state: AgentState,
    classification: Optional[ClassificationResult],
    intent_info: Optional[Dict[str, Any]],
) -> None:
    if not intent_store or not hasattr(intent_store, "record"):
        return
    session_id = state.get("session_id")
    turn_id = state.get("user_turn_id")
    if not session_id or turn_id is None:
        return
    payload = intent_info if isinstance(intent_info, dict) else {}
    raw_intent = payload.get("intent")
    if not raw_intent and classification:
        raw_intent = getattr(classification, "intent", None)
    intent = str(raw_intent).strip() if raw_intent else ""
    if not intent:
        return
    score_raw = payload.get("score")
    if score_raw is None and classification and getattr(classification, "confidence", None) is not None:
        score_raw = classification.confidence
    try:
        score = float(score_raw) if score_raw is not None else 1.0
    except (TypeError, ValueError):
        score = 1.0
    spans = payload.get("spans") or []
    base_entities = payload.get("entities") or {}
    entities = dict(base_entities) if isinstance(base_entities, dict) else {}
    intent_raw = payload.get("intent_raw") or {}
    predict_raw = payload.get("predict_raw") or {}
    extra_jointbert: Dict[str, Any] = {}
    if classification:
        if getattr(classification, "intent", None):
            extra_jointbert["raw_intent"] = classification.intent
        if getattr(classification, "confidence", None) is not None:
            extra_jointbert["confidence"] = classification.confidence
        if getattr(classification, "entities", None):
            extra_jointbert["entities"] = classification.entities
        if getattr(classification, "normalized", None):
            extra_jointbert["normalized"] = classification.normalized
        if not intent_raw and getattr(classification, "intent_raw", None):
            intent_raw = getattr(classification, "intent_raw")
        if not predict_raw and getattr(classification, "predict_raw", None):
            predict_raw = getattr(classification, "predict_raw")
    if extra_jointbert:
        entities = dict(entities)
        entities["jointbert"] = extra_jointbert
    try:
        intent_store.record(
            session_id,
            intent,
            score,
            spans=spans,
            entities=entities,
            turn_id=int(turn_id),
            intent_raw=intent_raw,
            predict_raw=predict_raw,
        )
    except Exception:
        logger.debug("[GRAPH] Unable to persist intent event", exc_info=True)


def make_classify_node(
    intent_store: Any,
    classify_fn: Callable[[str, Optional[List[Dict[str, str]]]], Tuple[ClassificationResult, str]],
    intent_info_builder: Callable[[Optional[ClassificationResult]], Optional[Dict[str, Any]]],
):
    def classify_node(state: AgentState) -> AgentState:
        question = state.get("question", "")
        history = state.get("conversation_history")
        # Clasificador híbrido (interruptor en /sync): estados por LLM EN PARALELO con BERT.
        hybrid_future = None
        t_start = time.perf_counter()
        if _hybrid_enabled():
            from orchestrator.classifier.hybrid import classify_hybrid_with_status
            from orchestrator.runtime import classifier_timeout

            wait_limit = classifier_timeout()   # None = sin límite (default; se activa en /sync)
            hybrid_future = _HYBRID_POOL.submit(classify_hybrid_with_status, question, history,
                                                state.get("workspace"), timeout_s=wait_limit)
        try:
            classification, history_text = classify_fn(question, history)
        except Exception:
            logger.exception("[GRAPH] classify_question_with_history failed")
            classification = None
            history_text = ""
        bert_ms = (time.perf_counter() - t_start) * 1000.0
        hybrid_payload: Optional[Dict[str, Any]] = None
        if hybrid_future is not None:
            try:
                # Sin límite (default) se espera al clasificador; con límite, N + 2 s de margen.
                wait_s = (wait_limit + 2.0) if wait_limit is not None else None
                hybrid_result, hybrid_status = hybrid_future.result(timeout=wait_s)
            except FutureTimeout:
                logger.warning("[GRAPH] clasificador híbrido superó %.0f s; se usa BERT + reglas", wait_s or 0)
                hybrid_result, hybrid_status = None, "timeout"
            except Exception:
                logger.warning("[GRAPH] clasificador híbrido sin respuesta; se usa BERT + reglas", exc_info=True)
                hybrid_result, hybrid_status = None, "error"
            total_ms = (time.perf_counter() - t_start) * 1000.0
            llm_ms = hybrid_result.latency_ms if hybrid_result is not None else None
            hybrid_payload = {
                "result": hybrid_result.to_dict() if hybrid_result is not None else None,
                "status": hybrid_status,
                "timeout_s": wait_limit,
                "latency": {"bert_ms": round(bert_ms, 1), "llm_ms": llm_ms, "classify_ms": round(total_ms, 1)},
            }
            try:
                from orchestrator import runtime as debug_timing

                debug_timing.record("classify.bert", bert_ms)
                if llm_ms is not None:
                    debug_timing.record("classify.hybrid_llm", llm_ms)
                debug_timing.note("hybrid.result", hybrid_payload["result"])
            except Exception:
                pass
        if not isinstance(history_text, str):
            history_text = ""
        if not history_text:
            history_text = _build_history_text_from_turns(history)
        try:
            intent_info = intent_info_builder(classification)
        except Exception:
            logger.exception("[GRAPH] build_intent_info failed")
            intent_info = None
        _record_intent_event(intent_store, state, classification, intent_info)
        return {
            "classification": classification,
            "history_text": history_text,
            "intent_info": intent_info,
            # Siempre se escribe (None sin modo híbrido): el checkpointer no debe arrastrar
            # el resultado de un turno anterior.
            "hybrid": hybrid_payload,
        }

    return classify_node


__all__ = ["make_classify_node"]
