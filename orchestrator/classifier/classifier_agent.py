"""Clasificador de consultas económicas contra la intent-api (``PREDICT_URL``).

Responsabilidad única: traer la predicción de la API y guardarla CRUDA en
``ClassificationResult``. Aquí no se normaliza nada — es el nodo classify
(``orchestrator/graph/nodes/classify.py``) quien, justo después de llamar a
``classify_question``, corre ``orchestrator.rules.resolve_entities``: una sola
llamada **atómica** que traduce las entidades (vía el normalizer) y aplica las
reglas, publicando solo el resultado final. Mantener esta función pura (sin
normalizar) permite testear el parseo del payload de forma aislada.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List

from orchestrator.utils.http_client import post_json
from config import PREDICT_URL

from .models import (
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


def _classify_via_predict_api(question: str) -> ClassificationResult:
    """Trae la predicción de ``PREDICT_URL`` (intent-api) y la guarda tal cual.
    """
    predict_payload = {"text": question}
    predict_result = post_json(PREDICT_URL, predict_payload, timeout=PREDICT_TIMEOUT_SECONDS)
    logger.debug("[PREDICT_API] response=%s", predict_result)
    predict_result_dict: Dict[str, Any] = predict_result if isinstance(predict_result, dict) else {}

    interpretation = predict_result_dict.get("interpretation")
    interpretation = interpretation if isinstance(interpretation, dict) else {}
    
    intents_payload = interpretation.get("intents")
    intents_payload = intents_payload if isinstance(intents_payload, dict) else {}

    entities_api = _coerce_entities_payload(interpretation.get("entities"))
    
    series_signals = SeriesSignals(
        calc_mode=HeadPrediction.from_payload(intents_payload.get("calc_mode")),
        activity=HeadPrediction.from_payload(intents_payload.get("activity")),
        region=HeadPrediction.from_payload(intents_payload.get("region")),
        investment=HeadPrediction.from_payload(intents_payload.get("investment")),
        req_form=HeadPrediction.from_payload(intents_payload.get("req_form")),
        entities=EntitySignals(raw=entities_api),
    )

    routing_payload = predict_result_dict.get("routing")
    routing_payload = routing_payload if isinstance(routing_payload, dict) else {}

    routing_signals = RoutingSignals(
        raw=routing_payload,
        macro=BinaryHeadPrediction.from_payload(routing_payload.get("macro")),
        scope=BinaryHeadPrediction.from_payload(routing_payload.get("scope")),
        data=BinaryHeadPrediction.from_payload(routing_payload.get("data")),
        metodologia=BinaryHeadPrediction.from_payload(routing_payload.get("metodologia")),
        calendario=BinaryHeadPrediction.from_payload(routing_payload.get("calendario")),
    )

    logger.info("[CLASSIFIER_API] router_scores=%s", routing_signals.scores)
    logger.debug("[CLASSIFIER_API] Raw entities: %s", entities_api)

    return ClassificationResult(
        routing=routing_signals,
        series=series_signals,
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
        "[CLASSIFICATION] Clasificación finalizada (%.3fs) | router_scores=%s",
        time.perf_counter() - t_start,
        classification.routing.scores,
    )
    return classification
