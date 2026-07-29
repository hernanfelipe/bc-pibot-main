"""Dataclasses del resultado de clasificación (contrato tipado del grafo).

El clasificador (``classifier_agent.py``) las construye con las señales
CRUDAS de /predict; el nodo classify (``graph/nodes/classify.py``) llena
``EntitySignals.normalized`` de inmediato al invocar
``rules.resolve_entities``, antes de que corra el router. El router
consume ``RoutingSignals``; el nodo data consume ``SeriesSignals`` ya
normalizada.

Estas dataclasses **no deciden nada**: llevan lo que el modelo predijo, en su
forma canónica. Lo que se hace con esa predicción (defaults, gates, coerciones)
son reglas y viven en ``orchestrator/rules``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class HeadPrediction:
    """Predicción de un head de clasificación: label + su propia confianza.

    ``label`` llega ya canonizado (``strip().lower()``) porque el dominio compara
    contra strings en minúscula (``"specific"``, ``"none"``, ``"contribution"``…).
    ``confidence`` es **trazabilidad**: se guarda y se loguea, pero nadie la lee
    para decidir — el label predicho se respeta tal cual.
    """

    label: Optional[str] = None
    confidence: Optional[float] = None

    @classmethod
    def from_payload(cls, payload: Any) -> "HeadPrediction":
        """Acepta dict ``{label, confidence}``, label suelto (str) o None."""
        if payload is None:
            return cls()
        if not isinstance(payload, dict):
            return cls(label=cls._clean_label(payload))
        confidence = payload.get("confidence")
        # bool es subclase de int: confidence=true pasaría como 1.0
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            confidence = None
        return cls(
            label=cls._clean_label(payload.get("label")),
            confidence=float(confidence) if confidence is not None else None,
        )

    @staticmethod
    def _clean_label(label: Any) -> Optional[str]:
        if label is None:
            return None
        return str(label).strip().lower() or None


# Cabezas binarias del árbol de ruteo — única fuente de verdad de sus nombres
# (son también los atributos de ``RoutingSignals``).
ROUTER_HEADS = ("macro", "scope", "data", "metodologia", "calendario")


@dataclass(frozen=True)
class BinaryHeadPrediction:
    """Cabeza binaria del árbol de ruteo.

    ``p_true`` es la señal canónica **P(clase 1)** que consume el árbol del
    router; ``label``/``confidence`` conservan la procedencia cruda del bloque
    ``routing`` de la API (``{label: 0|1, confidence}``).
    """

    p_true: Optional[float] = None
    label: Optional[int] = None
    confidence: Optional[float] = None

    @classmethod
    def from_payload(cls, payload: Any) -> "BinaryHeadPrediction":
        """Convierte el payload de una cabeza a P(clase 1).

        Acepta:
          - float directo (ya es P(clase 1); payload defensivo/futuro-proof);
          - {'label': 0|1, 'confidence': c} — formato de la API 1.1.0. La
            confianza es del label PREDICHO, no de la clase 1, así que
            P(clase 1) = c si label==1, si no 1-c. Coercer ``c`` directo
            rompería el gate de scope (un rechazo confiado pasaría como
            aceptación).
          - {'score'|'prob'|'probability': x} sin label (x ya es P(clase 1));
          - {'label': 0|1} sin confianza → P(clase 1) = float(label);
          - cualquier otra cosa → cabeza vacía (todo ``None``).
        """
        # bool es subclase de int: True/False pasarían como 1.0/0.0
        if isinstance(payload, (int, float)) and not isinstance(payload, bool):
            return cls(p_true=float(payload))
        if not isinstance(payload, dict):
            return cls()
        label = payload.get("label")
        has_binary_label = (
            isinstance(label, int) and not isinstance(label, bool) and label in (0, 1)
        )
        binary_label = int(label) if has_binary_label else None
        for key in ("score", "prob", "probability", "confidence"):
            candidate = payload.get(key)
            if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                value = float(candidate)
                if key == "confidence" and has_binary_label:
                    p_true = value if binary_label == 1 else 1.0 - value
                    return cls(p_true=p_true, label=binary_label, confidence=value)
                return cls(p_true=value, label=binary_label)
        if has_binary_label:
            return cls(p_true=float(binary_label), label=binary_label)
        return cls()


@dataclass
class RoutingSignals:
    """Señales para el árbol de ruteo (nodo router).

    Cinco cabezas binarias tipadas del setfit (mismo patrón que
    ``SeriesSignals``), cada una con su P(clase 1) canónico + procedencia.
    ``scores`` se deriva de las cabezas y es lo que consume el router.
    ``raw``: bloque ``routing`` crudo de la API (trazabilidad).
    """

    macro: BinaryHeadPrediction = field(default_factory=BinaryHeadPrediction)
    scope: BinaryHeadPrediction = field(default_factory=BinaryHeadPrediction)
    data: BinaryHeadPrediction = field(default_factory=BinaryHeadPrediction)
    metodologia: BinaryHeadPrediction = field(default_factory=BinaryHeadPrediction)
    calendario: BinaryHeadPrediction = field(default_factory=BinaryHeadPrediction)
    raw: Optional[dict] = None

    @property
    def scores(self) -> Optional[Dict[str, float]]:
        """``{head: P(clase 1)}`` solo con cabezas pobladas; ``None`` si
        ninguna (el router degrada a fallback/ambiguous en ese caso)."""
        result: Dict[str, float] = {}
        for head in ROUTER_HEADS:
            p_true = getattr(self, head).p_true
            if p_true is not None:
                result[head] = p_true
        return result or None


@dataclass
class EntitySignals:
    """Entidades NER de la consulta.

    ``raw``: slots tal cual los entrega la API (única fuente al clasificar).
    ``normalized``: lo llena el nodo classify al invocar
    ``orchestrator.rules.resolve_entities`` (atómica), justo después de
    ``classify_question`` — vacío **entero** si esa fase falló; nunca a medio
    cocinar (ver docstring del nodo).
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

    El clasificador (``classifier_agent.py``) trae los datos crudos de la API
    y los guarda aquí; el nodo classify llama a ``rules.resolve_entities``, que
    de una sola vez traduce las entidades, aplica las reglas y corrige el head
    ``req_form`` — antes de que el router corra.

    - ``routing``: lo que consume el nodo router (scores del árbol).
    - ``series``: heads + entidades ya normalizadas — lo consumen el nodo
      data (búsqueda de la serie) y rag (prompt/filtro).
    - ``predict_raw``: payload completo de /predict (trazabilidad,
      instrucciones prevalidadas, telemetría).
    """

    routing: RoutingSignals = field(default_factory=RoutingSignals)
    series: SeriesSignals = field(default_factory=SeriesSignals)
    predict_raw: Optional[dict] = None


__all__ = [
    "ROUTER_HEADS",
    "BinaryHeadPrediction",
    "HeadPrediction",
    "RoutingSignals",
    "EntitySignals",
    "SeriesSignals",
    "ClassificationResult",
]
