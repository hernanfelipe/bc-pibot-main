"""Clasificador de consultas económicas contra la intent-api (``PREDICT_URL``).

Responsabilidad única: traer la predicción de la API y guardarla CRUDA en
``ClassificationResult``. Aquí no se normaliza nada — la normalización de
entidades y la coerción de ``req_form`` viven en el nodo DATA
(``orchestrator/graph/nodes/data.py::normalize_classification``), el único
consumidor que necesita valores canónicos.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional

from orchestrator.utils.http_client import post_json
from config import PREDICT_URL

from .models import (
    ClassificationResult,
    EntitySignals,
    HeadPrediction,
    RoutingSignals,
    SeriesSignals,
)

logger = logging.getLogger(__name__)

# Timeouts
PREDICT_TIMEOUT_SECONDS = float(os.getenv("PREDICT_TIMEOUT_SECONDS", "10"))


# ============================================================
# HELPER FUNCTIONS
# ============================================================

def _first_raw_span(entities: Any, key: str) -> Optional[str]:
    """Primer span no vacío de un slot NER crudo (lista de strings o escalar)."""
    if not isinstance(entities, dict):
        return None
    value = entities.get(key)
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return None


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
    """Trae la predicción de ``PREDICT_URL`` (intent-api) y la guarda tal cual.

    Solo hace fetch + parseo estructural del payload a los dataclasses: heads,
    scores de ruteo y entidades NER crudas. NO normaliza — la normalización
    corre recién en el nodo DATA vía ``normalize_classification`` (las rutas
    rag/fallback nunca la necesitan).
    """
    predict_payload = {"text": question}
    predict_result = post_json(PREDICT_URL, predict_payload, timeout=PREDICT_TIMEOUT_SECONDS)
    logger.debug("[PREDICT_API] response=%s", predict_result)
    predict_result_dict: Dict[str, Any] = predict_result if isinstance(predict_result, dict) else {}
    interpretation = predict_result_dict.get("interpretation")
    predict_raw_for_state: Dict[str, Any] = dict(predict_result_dict)
    if isinstance(interpretation, dict):
        predict_source = interpretation
    else:
        predict_source = predict_result_dict
        predict_raw_for_state["interpretation"] = predict_result_dict

    entities_api_raw = predict_source.get("entities")
    if entities_api_raw is None and isinstance(predict_result_dict.get("entities"), dict):
        entities_api_raw = predict_result_dict.get("entities")
    entities_api = _coerce_entities_payload(entities_api_raw)

    routing_payload = predict_result_dict.get("routing")
    if not isinstance(routing_payload, dict):
        routing_payload = predict_source.get("routing")
    routing_payload = routing_payload if isinstance(routing_payload, dict) else {}

    # HeadPrediction.from_payload ya tolera dict {label, confidence}, label
    # suelto (str) o None: los heads se construyen directo del bloque intents.
    intents_payload = predict_source.get("intents")
    intents_payload = intents_payload if isinstance(intents_payload, dict) else {}

    router_scores = _extract_router_scores(predict_result_dict, predict_source)

    logger.info("[CLASSIFIER_API] router_scores=%s", router_scores)
    logger.debug("[CLASSIFIER_API] Raw entities: %s", entities_api)

    return ClassificationResult(
        routing=RoutingSignals(scores=router_scores, raw=routing_payload),
        series=SeriesSignals(
            calc_mode=HeadPrediction.from_payload(intents_payload.get("calc_mode")),
            activity=HeadPrediction.from_payload(intents_payload.get("activity")),
            region=HeadPrediction.from_payload(intents_payload.get("region")),
            investment=HeadPrediction.from_payload(intents_payload.get("investment")),
            req_form=HeadPrediction.from_payload(intents_payload.get("req_form")),
            entities=EntitySignals(raw=entities_api),
        ),
        predict_raw=predict_raw_for_state,
    )


def classify_question(question: str) -> ClassificationResult:
    """Clasifica la pregunta vía ``PREDICT_URL`` (sin contexto conversacional).

    Las fallas propagan al llamador (``classify_node`` las loguea y degrada
    a ``None`` sin tumbar el grafo).
    """
    t_start = time.perf_counter()
    logger.info("[CLASSIFICATION] Iniciando clasificación de la consulta | question='%s'", question)
    classification = _classify_via_predict_api(question)
    logger.info(
        "[CLASSIFICATION] Clasificación finalizada (%.3fs) | indicator=%s | router_scores=%s",
        time.perf_counter() - t_start,
        # Indicador crudo del NER (el canónico existe recién tras normalizar en DATA)
        _first_raw_span(classification.series.entities.raw, "indicator"),
        classification.routing.scores,
    )
    return classification


def build_intent_info(cls: Optional[ClassificationResult]) -> Optional[Dict[str, Any]]:
    """Proyecta el resultado del clasificador al intent_info que consume el LLM.

    Solo claves con consumidor real: intent/score/normalized/spans las lee el
    LLM adapter, entities/intent_raw/predict_raw la telemetría y QA,
    router_scores el router (lectura de respaldo). Los heads finos viven en
    ``classification.series`` tipado — los nodos los leen de ahí, no de aquí.
    """
    if cls is None:
        return None
    try:
        entity_signals = cls.series.entities
        routing = cls.routing
        # intent/score/macro/context definitivos los deriva el nodo router del
        # árbol y los pisa en intent_info (router.py); aquí van placeholders —
        # la API 1.1.0 no expone un head fino de intención.
        return {
            "intent": "unknown",
            "score": 0.0,
            "entities": entity_signals.raw or {},
            "normalized": entity_signals.normalized or {},
            "intent_raw": {"routing": routing.raw or {}},
            "predict_raw": cls.predict_raw or {},
            "spans": [],
            "router_scores": routing.scores or {},
        }
    except Exception:
        logger.exception("build_intent_info failed")
        return None
