"""Clasificador modular basado en el flujo legacy de original orchestrator"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from orchestrator.normalizer.normalizer import (
    coerce_specific_class_labels,
    coerce_req_form_from_period_and_frequency,
    normalize_entities,
)
from orchestrator.utils.http_client import post_json
from config import PREDICT_URL

logger = logging.getLogger(__name__)

# Timeouts
PREDICT_TIMEOUT_SECONDS = float(os.getenv("PREDICT_TIMEOUT_SECONDS", "10"))


# ============================================================
# DATA CLASSES
# ============================================================

@dataclass
class ClassificationResult:
    """Resultado de la clasificación de una consulta económica."""
    intent: Optional[str] = None  # Intención ('value', 'methodology', 'ambiguous', etc.)
    confidence: Optional[float] = None  # Confianza del modelo
    entities: Optional[dict] = None  # Entidades raw extraídas
    normalized: Optional[dict] = None  # Entidades normalizadas
    text: Optional[str] = None
    words: Optional[List[str]] = None
    slot_tags: Optional[List[str]] = None
    calc_mode: Optional[dict] = None
    activity: Optional[dict] = None
    region: Optional[dict] = None
    investment: Optional[dict] = None
    req_form: Optional[dict] = None
    macro: Optional[int] = None
    context: Optional[str] = None
    intent_raw: Optional[dict] = None
    predict_raw: Optional[dict] = None
    # Scores del router de árbol (setfit 5 cabezas binarias):
    # {"macro": p, "scope": p, "data": p, "metodologia": p, "calendario": p}
    router_scores: Optional[Dict[str, float]] = None


# ============================================================
# HELPER FUNCTIONS
# ============================================================

def _build_history_text(history: Optional[List[Dict[str, str]]]) -> str:
    """Concatena el historial en formato 'role: content' por línea."""
    if not history:
        return ""
    try:
        return "\n".join(f"{m.get('role', '')}: {m.get('content', '')}" for m in history)
    except Exception:
        logger.exception("Failed to build history_text")
        return ""


def _extract_normalized_scalar(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
        return None
    if isinstance(value, dict):
        for key in ("standard_name", "normalized", "label", "value", "text_normalized"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
            if isinstance(candidate, list):
                for item in candidate:
                    if isinstance(item, str) and item.strip():
                        return item.strip()
    return None


def _extract_label(value: Any) -> Any:
    if isinstance(value, dict):
        return value.get("label")
    return value


def _extract_confidence(value: Any) -> Optional[float]:
    if isinstance(value, dict):
        confidence = value.get("confidence")
        return confidence if isinstance(confidence, (int, float)) else None
    return value if isinstance(value, (int, float)) else None


def _coalesce_defined(primary: Any, fallback: Any) -> Any:
    if primary is None:
        return fallback
    if isinstance(primary, str) and not primary.strip():
        return fallback
    return primary


def _intent_label_from_interpretation(predict_source: Dict[str, Any], key: str) -> Any:
    intents = predict_source.get("intents") if isinstance(predict_source, dict) else {}
    intents = intents if isinstance(intents, dict) else {}
    payload = intents.get(key)
    return _extract_label(payload)


def _intent_payload_from_interpretation(predict_source: Dict[str, Any], key: str) -> Any:
    intents = predict_source.get("intents") if isinstance(predict_source, dict) else {}
    intents = intents if isinstance(intents, dict) else {}
    payload = intents.get(key)
    if isinstance(payload, dict):
        return payload
    label = _extract_label(payload)
    return {"label": label} if label is not None else None


def _coerce_entities_payload(entities_payload: Any) -> Dict[str, List[str]]:
    if not isinstance(entities_payload, dict):
        return {}

    coerced: Dict[str, List[str]] = {}
    for key, value in entities_payload.items():
        key_text = str(key).strip()
        if not key_text:
            continue

        values: List[str] = []
        if isinstance(value, list):
            for item in value:
                if item is None:
                    continue
                item_text = str(item).strip()
                if item_text:
                    values.append(item_text)
        elif value is not None:
            value_text = str(value).strip()
            if value_text:
                values.append(value_text)

        coerced[key_text] = values

    return coerced


# Cabezas binarias del router de árbol. Al extraer scores se filtra a estas
# claves: el bloque legacy `routing` también trae `intent`/`context` con labels
# string que no son cabezas de ruteo.
_ROUTER_HEADS = ("macro", "scope", "data", "metodologia", "calendario")


def _coerce_router_score(value: Any) -> Optional[float]:
    """Convierte el payload de una cabeza a P(clase 1).

    Acepta:
      - float directo (ya es P(clase 1));
      - {'label': 0|1, 'confidence': c} — formato de la API 1.1.0. La
        confianza es del label PREDICHO, no de la clase 1, así que
        P(clase 1) = c si label==1, si no 1-c. Coercer `c` directo rompería
        el gate de scope (un rechazo confiado pasaría como aceptación).
      - {'score'|'prob'|'probability': x} sin label (x ya es P(clase 1)).
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, dict):
        return None
    label = value.get("label")
    has_binary_label = isinstance(label, int) and not isinstance(label, bool) and label in (0, 1)
    for key in ("score", "prob", "probability", "confidence"):
        candidate = value.get(key)
        if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
            confidence = float(candidate)
            if key == "confidence" and has_binary_label:
                return confidence if label == 1 else 1.0 - confidence
            return confidence
    if has_binary_label:
        return float(label)
    return None


def _extract_router_scores(predict_result: Dict[str, Any], predict_source: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """Extrae los scores de las 5 cabezas de ruteo del payload de /predict.

    Acepta ``routing_tree`` ({head: float}, contrato original) y ``routing``
    ({head: {label, confidence}}, formato de la API 1.1.0), en ese orden de
    preferencia. Solo considera las cabezas de ``_ROUTER_HEADS``.
    """
    for block in ("routing_tree", "routing"):
        payload = predict_result.get(block)
        if not isinstance(payload, dict):
            payload = predict_source.get(block) if isinstance(predict_source, dict) else None
        if not isinstance(payload, dict):
            continue
        scores: Dict[str, float] = {}
        for head, raw in payload.items():
            head_name = str(head).strip().lower()
            if head_name not in _ROUTER_HEADS:
                continue
            score = _coerce_router_score(raw)
            if score is not None:
                scores[head_name] = score
        if scores:
            return scores
    return None


def _classify_via_predict_api(question: str) -> ClassificationResult:
    """Clasificación usando la API remota ``PREDICT_URL`` (microservicio intent-api)."""
    predict_payload = {"text": question}
    predict_result = post_json(PREDICT_URL, predict_payload, timeout=PREDICT_TIMEOUT_SECONDS)
    logger.debug("[PREDICT_API] response=%s", predict_result)
    predict_result_dict: Dict[str, Any] = predict_result if isinstance(predict_result, dict) else {}
    interpretation = predict_result_dict.get("interpretation")
    predict_raw_for_state: Dict[str, Any] = dict(predict_result_dict) if isinstance(predict_result_dict, dict) else {}
    if isinstance(interpretation, dict):
        predict_source = interpretation
        if not isinstance(predict_raw_for_state.get("interpretation"), dict):
            predict_raw_for_state["interpretation"] = interpretation
    else:
        predict_source = predict_result_dict
        fallback_interpretation = predict_source if isinstance(predict_source, dict) else {}
        predict_raw_for_state = {
            **predict_raw_for_state,
            "interpretation": fallback_interpretation,
        }
    predict_result = predict_result_dict

    entities_api_raw = predict_source.get("entities")
    if entities_api_raw is None and isinstance(predict_result_dict.get("entities"), dict):
        entities_api_raw = predict_result_dict.get("entities")
    entities_api = _coerce_entities_payload(entities_api_raw)

    routing_payload = predict_result_dict.get("routing")
    if not isinstance(routing_payload, dict):
        routing_payload = predict_source.get("routing")
    routing_payload = routing_payload if isinstance(routing_payload, dict) else {}
    routing_intent = routing_payload.get("intent") if isinstance(routing_payload.get("intent"), dict) else {}
    routing_macro = routing_payload.get("macro") if isinstance(routing_payload.get("macro"), dict) else {}
    routing_context = routing_payload.get("context") if isinstance(routing_payload.get("context"), dict) else {}
    routing_intent_label = _extract_label(routing_intent)
    routing_context_label = _extract_label(routing_context)

    calc_mode_label = _intent_label_from_interpretation(predict_source, "calc_mode")
    req_form_label = _intent_label_from_interpretation(predict_source, "req_form")
    activity_payload = _intent_payload_from_interpretation(predict_source, "activity")
    region_payload = _intent_payload_from_interpretation(predict_source, "region")
    investment_payload = _intent_payload_from_interpretation(predict_source, "investment")
    activity_label = _extract_label(activity_payload)
    region_label = _extract_label(region_payload)
    investment_label = _extract_label(investment_payload)
    try:
        normalized = normalize_entities(
            entities=entities_api,
            calc_mode=calc_mode_label,
            req_form=req_form_label,
            intents={
                "intent": routing_intent_label,
                "context": routing_context_label,
                "activity": activity_payload,
                "region": region_payload,
                "investment": investment_payload,
            },
        )
    except Exception as exc:
        logger.exception("[CLASSIFIER_API] Failed to recompute entities_normalized")
        raise RuntimeError("Failed to recompute entities_normalized from /predict response") from exc

    req_form_label = coerce_req_form_from_period_and_frequency(req_form_label, normalized)
    activity_label, region_label, investment_label = coerce_specific_class_labels(
        activity_label=activity_label,
        region_label=region_label,
        investment_label=investment_label,
        normalized_entities=normalized,
    )

    interpretation_state = predict_raw_for_state.get("interpretation")
    if isinstance(interpretation_state, dict):
        interpretation_state = dict(interpretation_state)
    else:
        interpretation_state = {}
    interpretation_state["entities"] = entities_api
    interpretation_state["entities_normalized"] = normalized
    predict_raw_for_state["interpretation"] = interpretation_state

    # Extraer intención y entidades desde el payload unificado de PREDICT_URL
    intent = routing_intent_label
    entities = entities_api
    macro = _extract_label(routing_macro)
    context = routing_context_label
    confidence = _extract_confidence(routing_intent)
    router_scores = _extract_router_scores(predict_result_dict, predict_source)

    # Mostrar predicción completa
    logger.info(
        "[CLASSIFIER_API] intent=%s confidence=%s macro=%s context=%s router_scores=%s",
        intent,
        confidence,
        macro,
        context,
        router_scores,
    )
    logger.debug("[CLASSIFIER_API] Raw entities: %s", entities)
    logger.debug("[CLASSIFIER_API] Normalized entities: %s", normalized)
    
    text = (
        interpretation.get("text")
        if isinstance(interpretation, dict)
        else None
    ) or predict_result_dict.get("text") or question

    return ClassificationResult(
        intent=intent,
        confidence=confidence,
        entities=entities,
        normalized=normalized,
        text=text,
        words=predict_source.get("words") or [],
        slot_tags=predict_source.get("slot_tags") or predict_source.get("slots") or [],
        calc_mode=calc_mode_label,
        activity=activity_payload,
        region=region_payload,
        investment=investment_payload,
        req_form=req_form_label,
        macro=macro,
        context=context,
        intent_raw={"routing": routing_payload},
        predict_raw=predict_raw_for_state,
        router_scores=router_scores,
    )

def _append_classifier_file_log(
    classification: ClassificationResult, indicator: Optional[str]
) -> None:
    """Append-only del resultado de clasificación al log de ``RUN_MAIN_LOG``.

    Registra ``predict_raw`` y la tabla de parámetros mapeados (PRESENT/MISSING)
    para trazabilidad. Best-effort: cualquier error se ignora (no debe afectar la
    clasificación).
    """
    try:
        logs_dir = os.path.join(os.path.abspath(os.path.dirname(__file__)), "..", "logs")
        os.makedirs(logs_dir, exist_ok=True)
        fixed = os.getenv("RUN_MAIN_LOG", "").strip() or "run_main.log"
        path = os.path.join(logs_dir, fixed)
        predict_raw = classification.predict_raw or {}
        interpretation = predict_raw.get("interpretation") if isinstance(predict_raw.get("interpretation"), dict) else predict_raw
        interpretation = interpretation if isinstance(interpretation, dict) else {}
        interpretation_intents = interpretation.get("intents") or {}
        entities_normalized = interpretation.get("entities_normalized") or {}
        routing = predict_raw.get("routing") or {}

        def _first_or_none(value: Any) -> Any:
            if isinstance(value, list):
                return next((item for item in value if item not in (None, "")), None)
            return value

        def _intent_label(key: str) -> Any:
            intent_payload = interpretation_intents.get(key)
            if isinstance(intent_payload, dict):
                return intent_payload.get("label")
            return intent_payload

        mapped = {
            "indicator": _first_or_none(entities_normalized.get("indicator"))
            or _first_or_none((classification.normalized or {}).get("indicator")),
            "seasonality": _first_or_none(entities_normalized.get("seasonality"))
            or _first_or_none((classification.normalized or {}).get("seasonality")),
            "frequency": _first_or_none(entities_normalized.get("frequency"))
            or _first_or_none((classification.normalized or {}).get("frequency")),
            "period": entities_normalized.get("period")
            or (classification.normalized or {}).get("period"),
            "calc_mode_cls": _intent_label("calc_mode"),
            "activity_cls": _intent_label("activity"),
            "region_cls": _intent_label("region"),
            "investment_cls": _intent_label("investment"),
            "req_form_cls": _intent_label("req_form"),
            "macro_cls": (routing.get("macro") or {}).get("label"),
            "intent_cls": (routing.get("intent") or {}).get("label"),
            "context_cls": (routing.get("context") or {}).get("label"),
        }
        statuses = {
            key: "PRESENT" if value not in (None, "", [], {}) else "MISSING"
            for key, value in mapped.items()
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(
                "[CLASSIFIER_FILE] intent=%s confidence=%.3f indicator=%s\n"
                % (classification.intent, classification.confidence or 0.0, indicator)
            )
            f.write("[CLASSIFIER_FILE] PREDICT_RAW=%s\n" % (predict_raw,))
            f.write("[CLASSIFIER_FILE] MAPPED_PARAMS=\n")
            f.write("Key                                  | Status     | Value\n")
            f.write("-------------------------------------+------------+--------------------------\n")
            for key in sorted(mapped.keys()):
                status = statuses.get(key, "MISSING")
                raw_value = mapped.get(key)
                value = "(empty)" if raw_value in (None, "", [], {}) else str(raw_value)
                f.write(f"{key:<37} | {status:<10} | {value}\n")
    except Exception:
        pass


def classify_question_with_history(
    question: str, history: Optional[List[Dict[str, str]]]
) -> Tuple[ClassificationResult, str]:
    """Clasificación y construcción de history_text."""
    
    t_start = time.perf_counter()
    logger.info("[CLASSIFICATION] Iniciando clasificación de la consulta | question='%s'", question)
    try:
        classification = _classify_via_predict_api(question)
    except Exception as exc:
        t_end = time.perf_counter()
        logger.error("[CLASSIFICATION] ERROR al clasificar | time='%s' | error=%s", t_end - t_start, exc)
        raise
    
    # Extraer indicador normalizado
    indicator: Optional[str] = None
    if classification.normalized and isinstance(classification.normalized, dict):
        indicator = _extract_normalized_scalar(classification.normalized.get('indicator'))
    
    t_end = time.perf_counter()
    logger.info(
        "[CLASSIFICATION] Clasificación finalizada (%.3fs) | intent=%s | confidence=%.3f | indicator=%s",
        t_end - t_start,
        classification.intent,
        classification.confidence or 0.0,
        indicator,
    )
    _append_classifier_file_log(classification, indicator)
    history_text = _build_history_text(history)
    return classification, history_text


def build_intent_info(cls: Optional[ClassificationResult]) -> Optional[Dict[str, Any]]:
    """Normaliza el resultado del clasificador al intent_info que consume el LLM."""
    if cls is None:
        return None
    try:
        # Extraer indicador desde normalized
        indicator: Optional[str] = None
        if cls.normalized and isinstance(cls.normalized, dict):
            indicator = _extract_normalized_scalar(cls.normalized.get('indicator'))
        
        return {
            "intent": cls.intent or "unknown",
            "score": cls.confidence or 0.0,
            "entities": cls.entities or {},
            "normalized": cls.normalized or {},
            "intent_raw": cls.intent_raw or {},
            "predict_raw": cls.predict_raw or {},
            "indicator": indicator,
            "spans": [],
            "macro": cls.macro,
            "context": cls.context,
            "router_scores": cls.router_scores or {},
            "calc_mode": cls.calc_mode,
            "activity": cls.activity,
            "region": cls.region,
            "investment": cls.investment,
            "req_form": cls.req_form,
            "words": cls.words or [],
            "slot_tags": cls.slot_tags or [],
            "text": cls.text,
        }
    except Exception:
        logger.exception("build_intent_info failed")
        return None
