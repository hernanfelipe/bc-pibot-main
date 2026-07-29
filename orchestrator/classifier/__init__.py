"""API pública de la capa de clasificación.

Responsabilidad única: traer la predicción de la intent-api y materializarla
**cruda** en un ``ClassificationResult``. Acá no se normaliza ni se aplican
reglas — esos son los dos pasos siguientes del nodo classify, y cada uno vive en
su paquete:

    1. ``classify_question``                          → este paquete
    2. ``orchestrator.rules.resolve_entities``   → traduce (vía el normalizer) y
       aplica las reglas, de forma **atómica**: el intermedio a medio cocinar
       nunca se publica.

Este paquete no decide nada: expone ``classify_question`` y las dataclasses del
contrato. Los heads salen con su ``label`` canónico y su ``confidence`` (esta
última, solo trazabilidad); qué hacer con ellos es asunto de las reglas.
"""

from orchestrator.classifier.classifier_agent import (
    classify_question,
)
from orchestrator.classifier.models import (
    ClassificationResult,
    EntitySignals,
    HeadPrediction,
    RoutingSignals,
    SeriesSignals,
)

__all__ = [
    "ClassificationResult",
    "EntitySignals",
    "HeadPrediction",
    "RoutingSignals",
    "SeriesSignals",
    "classify_question",
]
