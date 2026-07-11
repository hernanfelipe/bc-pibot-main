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
    ROUTER_HEADS,
    BinaryHeadPrediction,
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


def _extract_routing_signals(routing_payload: dict) -> RoutingSignals:
    """Construye las cabezas de ruteo tipadas desde el bloque ``routing`` de /predict.

    Cada cabeza se coacciona con ``BinaryHeadPrediction.from_payload``
    (label-aware: P(clase 1) = confidence si label==1, si no 1-confidence).
    Claves que no son cabezas (``intent``/``context`` legacy) se ignoran al
    iterar ``ROUTER_HEADS``.
    """
    normalized = {str(head).strip().lower(): value for head, value in routing_payload.items()}
    heads: Dict[str, BinaryHeadPrediction] = {}
    for head in ROUTER_HEADS:
        prediction = BinaryHeadPrediction.from_payload(normalized.get(head))
        if prediction.p_true is not None:
            heads[head] = prediction
    return RoutingSignals(raw=routing_payload, **heads)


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
    interpretation = interpretation if isinstance(interpretation, dict) else {}

    entities_api = _coerce_entities_payload(interpretation.get("entities"))

    routing_payload = predict_result_dict.get("routing")
    routing_payload = routing_payload if isinstance(routing_payload, dict) else {}

    # HeadPrediction.from_payload ya tolera dict {label, confidence}, label
    # suelto (str) o None: los heads se construyen directo del bloque intents.
    intents_payload = interpretation.get("intents")
    intents_payload = intents_payload if isinstance(intents_payload, dict) else {}

    routing_signals = _extract_routing_signals(routing_payload)

    logger.info("[CLASSIFIER_API] router_scores=%s", routing_signals.scores)
    logger.debug("[CLASSIFIER_API] Raw entities: %s", entities_api)

    return ClassificationResult(
        routing=routing_signals,
        series=SeriesSignals(
            calc_mode=HeadPrediction.from_payload(intents_payload.get("calc_mode")),
            activity=HeadPrediction.from_payload(intents_payload.get("activity")),
            region=HeadPrediction.from_payload(intents_payload.get("region")),
            investment=HeadPrediction.from_payload(intents_payload.get("investment")),
            req_form=HeadPrediction.from_payload(intents_payload.get("req_form")),
            entities=EntitySignals(raw=entities_api),
        ),
        predict_raw=predict_result_dict,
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
