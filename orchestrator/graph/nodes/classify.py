"""Classification node for the PIBot LangGraph.

Responsabilidades (y nada más):
    1. Traer la predicción desde la API (``PREDICT_URL`` vía
       ``classify_question``).
    2. Guardar el payload crudo en ``ClassificationResult`` (estado
       ``classification``) y derivar el ``intent_info`` base.

Este nodo NO normaliza entidades ni coerciona ``req_form``: eso corre recién
en el nodo data (``normalize_classification``), que es el único consumidor
que necesita valores canónicos. Las rutas rag/fallback trabajan con las
señales crudas.
"""

from __future__ import annotations

import logging
from typing import Dict

from orchestrator.classifier.classifier_agent import (
    build_intent_info,
    classify_question,
)
from ..state import AgentState

logger = logging.getLogger(__name__)


def make_classify_node():
    """Fábrica del nodo CLASSIFY.

    Clasifica la consulta contra ``PREDICT_URL`` (vía ``classify_question``),
    guarda el resultado crudo en el estado y arma el ``intent_info`` que
    consumen los nodos LLM (vía ``build_intent_info``). Sin normalización
    aquí: las entidades quedan crudas hasta el nodo data. Toda falla degrada
    a ``None`` para no tumbar el grafo. El historial conversacional no
    participa en la clasificación.
    """

    # Retorna un update parcial del estado (patrón LangGraph), no el AgentState completo.
    def classify_node(state: AgentState) -> Dict[str, Any]:
        question = state.get("question", "")
        try:
            classification = classify_question(question)
        except Exception:
            logger.exception("[GRAPH] classify_question failed")
            classification = None
        try:
            intent_info = build_intent_info(classification)
        except Exception:
            logger.exception("[GRAPH] build_intent_info failed")
            intent_info = None
        return {
            "classification": classification,
            "intent_info": intent_info,
        }

    return classify_node


__all__ = ["make_classify_node"]
