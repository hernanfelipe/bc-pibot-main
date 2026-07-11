"""Dataclasses del resultado de clasificación (contrato tipado del grafo).

El clasificador (``classifier_agent.py``) las construye con las señales
CRUDAS de /predict; el router consume ``RoutingSignals`` y el nodo data
consume ``SeriesSignals`` (y llena ``EntitySignals.normalized`` al invocar
``normalize_classification``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class HeadPrediction:
    """Predicción de un head de clasificación: label + su propia confianza."""

    label: Optional[str] = None
    confidence: Optional[float] = None

    @classmethod
    def from_payload(cls, payload: Any) -> "HeadPrediction":
        """Acepta dict ``{label, confidence}``, label suelto (str) o None."""
        if payload is None:
            return cls()
        if not isinstance(payload, dict):
            return cls(label=str(payload))
        label = payload.get("label")
        confidence = payload.get("confidence")
        # bool es subclase de int: confidence=true pasaría como 1.0
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            confidence = None
        return cls(
            label=str(label) if label is not None else None,
            confidence=float(confidence) if confidence is not None else None,
        )


@dataclass
class RoutingSignals:
    """Señales para el árbol de ruteo (nodo router).

    ``scores``: P(clase 1) por cabeza binaria del setfit
    ({"macro": p, "scope": p, "data": p, "metodologia": p, "calendario": p}).
    ``raw``: bloque ``routing`` crudo de la API (trazabilidad).
    """

    scores: Optional[Dict[str, float]] = None
    raw: Optional[dict] = None


@dataclass
class EntitySignals:
    """Entidades NER de la consulta.

    ``raw``: slots tal cual los entrega la API (única fuente al clasificar).
    ``normalized``: vacío al clasificar; lo llena el nodo DATA al invocar
    ``normalize_classification`` (``orchestrator/graph/nodes/data.py``).
    """

    raw: Dict[str, List[str]] = field(default_factory=dict)
    normalized: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SeriesSignals:
    """Señales para detectar/parametrizar la serie (nodo data).

    Heads de clasificación (label + confidence c/u) + entidades NER: ambos
    parametrizan la búsqueda de la serie.

    No hay head ``intent``: la intención de la consulta la decide el árbol de
    ruteo sobre ``RoutingSignals.scores`` (la API 1.1.0 no expone un head fino
    value/variation/...; el ``routing.intent`` legacy quedó solo en
    ``RoutingSignals.raw`` para trazabilidad).
    """

    calc_mode: HeadPrediction = field(default_factory=HeadPrediction)
    activity: HeadPrediction = field(default_factory=HeadPrediction)
    region: HeadPrediction = field(default_factory=HeadPrediction)
    investment: HeadPrediction = field(default_factory=HeadPrediction)
    req_form: HeadPrediction = field(default_factory=HeadPrediction)
    entities: EntitySignals = field(default_factory=EntitySignals)


@dataclass
class ClassificationResult:
    """Resultado de la clasificación de una consulta económica.

    Contenedor de las señales CRUDAS de /predict: el clasificador solo trae
    los datos de la API y los guarda aquí; la normalización de entidades y la
    coerción de req_form corren después, en el nodo DATA
    (``orchestrator/graph/nodes/data.py::normalize_classification``).

    - ``routing``: lo que consume el nodo router (scores del árbol).
    - ``series``: lo que consume el nodo data (heads + entidades NER crudas).
    - ``predict_raw``: payload completo de /predict (trazabilidad,
      instrucciones prevalidadas, telemetría).
    """

    routing: RoutingSignals = field(default_factory=RoutingSignals)
    series: SeriesSignals = field(default_factory=SeriesSignals)
    predict_raw: Optional[dict] = None


__all__ = [
    "HeadPrediction",
    "RoutingSignals",
    "EntitySignals",
    "SeriesSignals",
    "ClassificationResult",
]
