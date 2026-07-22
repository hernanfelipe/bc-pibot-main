"""Classification node for the PIBot LangGraph.

Nodo de orquestación pura: no define lógica propia, solo invoca dos pasos y mapea
el resultado a ``state["classification"]`` + ``state["classification_status"]``.

    1. ``classifier.classify_question``   → trae la predicción de la intent-api y
       la guarda **cruda** en el ``ClassificationResult``.
    2. ``rules.resolve_entities``         → deja las entidades **listas**: traduce
       lo que el usuario dijo (vía ``orchestrator/normalizer``) y decide lo que no
       dijo (reglas N1–N14). Es **atómico**: adentro corre los dos pasos, pero el
       intermedio a medio cocinar nunca se publica.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from orchestrator.classifier import classify_question
from orchestrator.rules import resolve_entities
from ..state import AgentState

logger = logging.getLogger(__name__)


def make_classify_node():
    """Fábrica del nodo CLASSIFY. Ver docstring del módulo."""

    # Retorna un update parcial del estado (patrón LangGraph), no el AgentState completo.
    def classify_node(state: AgentState) -> Dict[str, Any]:
        question = state.get("question", "")
        try:
            classification = classify_question(question)  # 1. predicción cruda
        except Exception:
            logger.exception("[GRAPH] classify_question failed")
            return {"classification": None, "classification_status": "api_error"}

        try:
            resolve_entities(classification)  # 2. traduce + aplica reglas (atómico)
            status = "ok"
        except Exception:
            # `entities.normalized` queda vacío
            logger.exception(
                "[GRAPH] resolve_entities failed; continuing with the raw classification"
            )
            status = "normalize_error"

        return {"classification": classification, "classification_status": status}

    return classify_node


__all__ = ["make_classify_node"]
