"""Classification node for the PIBot LangGraph.

Nodo de orquestación pura: no define lógica propia, solo invoca dos pasos y publica
el resultado en ``state["classification"]``.

    1. ``classifier.classify_question``   → trae la predicción de la intent-api y
       la guarda **cruda** en el ``ClassificationResult``.
    2. ``rules.resolve_entities``         → deja las entidades **listas**: traduce
       lo que el usuario dijo (vía ``orchestrator/normalizer``) y decide lo que no
       dijo (reglas N1–N14). Es **atómico**: adentro corre los dos pasos, pero el
       intermedio a medio cocinar nunca se publica.

Degradaciones, observables sin campo de estado extra:

    - intent-api caída  → ``classification=None``; el router no encuentra scores
      y rutea a ``ambiguous`` (default seguro).
    - fallo en las reglas → ``classification`` válida pero
      ``series.entities.normalized`` **vacío** (nunca a medio cocinar), que es
      justo lo que data/rag saben manejar.

El detalle (``ok`` | ``api_error`` | ``normalize_error``) va a los logs — no al
``AgentState``, porque ningún nodo decide con él.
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
            logger.exception(
                "[CLASSIFY_NODE] status=api_error (classify_question falló; "
                "classification=None -> el router ruteará a ambiguous)"
            )
            return {"classification": None}

        try:
            resolve_entities(classification)  # 2. traduce + aplica reglas (atómico)
            logger.info("[CLASSIFY_NODE] status=ok")
        except Exception:
            # `entities.normalized` queda vacío
            logger.exception(
                "[CLASSIFY_NODE] status=normalize_error (resolve_entities falló; "
                "entities.normalized queda vacío, el ruteo sigue funcionando)"
            )

        return {"classification": classification}

    return classify_node


__all__ = ["make_classify_node"]
