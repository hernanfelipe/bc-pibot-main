"""Classification node for the PIBot LangGraph.

Responsabilidad única: traer la predicción desde la API (``PREDICT_URL`` vía
``classify_question``) y guardar el payload crudo en ``ClassificationResult``
(estado ``classification``).

Este nodo NO normaliza entidades ni coerciona ``req_form``: eso corre recién
en el nodo data (``normalize_classification``), que es el único consumidor
que necesita valores canónicos. Las rutas rag/fallback trabajan con las
señales crudas.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from orchestrator.classifier.classifier_agent import classify_question
from ..state import AgentState

logger = logging.getLogger(__name__)


def make_classify_node():
    """Fábrica del nodo CLASSIFY.

    Clasifica la consulta contra ``PREDICT_URL`` (vía ``classify_question``)
    y guarda el resultado crudo en el estado. ``classification`` es la única
    fuente de verdad de las señales del modelo: los scores de ruteo los lee
    el router y los heads finos + NER los lee el nodo data. Sin normalización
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
        return {"classification": classification}

    return classify_node


__all__ = ["make_classify_node"]
