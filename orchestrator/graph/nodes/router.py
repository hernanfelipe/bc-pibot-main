"""Router de árbol de decisión para el grafo PIBot.

Lee los scores de las 5 cabezas binarias del clasificador setfit
(``{macro, scope, data, metodologia, calendario}``) y decide la ruta del
grafo con una lectura jerárquica con umbrales:

    1. macro  < TAU_MACRO  -> chitchat          (saludo / off-topic)
    2. scope  < TAU_SCOPE  -> econ_out_of_scope (económica fuera de alcance)
    3. mejor cabeza de tipo >= TAU_TYPE:
         calendario -> calendar (mapea al nodo rag)
         data       -> data
         metodologia-> rag
       ninguna     -> ambiguous (pide clarificación)

El árbol vive en la LECTURA: las cabezas se calculan en paralelo en el nodo
classify; aquí solo se interpretan. La decisión se materializa COMPLETA en
``route_decision`` — la única clave que el nodo publica; no hay flags ni casos
derivados en el estado, y la auditoría (scores + razón) va al logger:

    ROUTES              nodo destino   quién más la usa
    data                data
    rag | calendar      rag            calendar ⇒ inyección del calendario
    chitchat            fallback       elige el prompt del caso
    econ_out_of_scope   fallback       guardrail institucional + prompt
    ambiguous           fallback       prompt de clarificación

El label de intención se deriva 1:1 con ``intent_label_for_route``.

Propiedad de seguridad: score bajo o ausente en cualquier decisión termina
en una ruta de fallback — nunca continúa árbol abajo. Llegar a data/rag/
calendar exige ganar las tres decisiones con confianza.

Override declarativo "primer dato" (req_form=earliest): las consultas por el
PRIMER valor de PIB/IMACEC deben resolverse en DATA, no en RAG. El head
``req_form`` del clasificador es muy confiable, pero la cabeza ``metodologia``
puede ganar el desempate y mandar "primer PIB/IMACEC" a RAG. Cuando eso pasa
(decisión rag/calendar) reenrutamos a data leyendo la ENTIDAD ``req_form`` +
``indicator`` (declarativo, sin regex sobre el texto). El nodo classify ya
normalizó las entidades antes de que el router corra, así que el indicador se
lee directo de ``series.entities.normalized`` — el router no recanonicaliza
nada por su cuenta. El override SOLO actúa dentro de scope (rag implica macro
y scope superados): nunca rescata un chitchat ni un econ_out_of_scope.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional, Tuple

from ..state import AgentState

logger = logging.getLogger(__name__)

# Umbrales por defecto (override por env). TAU_SCOPE es el gate crítico:
# un falso scope=1 manda una pregunta fuera de alcance al nodo de datos,
# por eso exige más confianza que el resto.
TAU_MACRO_DEFAULT = 0.5
TAU_SCOPE_DEFAULT = 0.7
TAU_TYPE_DEFAULT = 0.5

# Rutas que atiende el nodo fallback unificado. Determinan su prompt.
#   chitchat           → saludo / off-topic (macro < τ)
#   econ_out_of_scope  → económica fuera de alcance (scope < τ); línea guardrail
#   ambiguous          → ninguna cabeza de tipo sobre el piso, o scores
#                        ausentes/inválidos (degradación); pide clarificación
ROUTE_CHITCHAT = "chitchat"
ROUTE_ECON_OOS = "econ_out_of_scope"
ROUTE_AMBIGUOUS = "ambiguous"
FALLBACK_ROUTES = (ROUTE_CHITCHAT, ROUTE_ECON_OOS, ROUTE_AMBIGUOUS)

# Orden = prioridad de desempate (empate exacto lo gana la más específica).
_TYPE_HEADS = ("calendario", "data", "metodologia")
_TYPE_DECISION = {"calendario": "calendar", "data": "data", "metodologia": "rag"}

# Label de intent derivado 1:1 de la decisión de ruta (para memoria/prompts).
_ROUTE_INTENT_LABEL = {
    "data": "value",
    "rag": "method",
    "calendar": "calendar",
    ROUTE_CHITCHAT: "other",
    ROUTE_AMBIGUOUS: "other",
    ROUTE_ECON_OOS: "out_of_scope",
}


def intent_label_for_route(decision: Optional[str]) -> str:
    """Label de intención derivado de ``route_decision`` (única fuente)."""
    return _ROUTE_INTENT_LABEL.get(str(decision or "").strip().lower(), "other")


def _env_tau(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def get_router_thresholds() -> Dict[str, float]:
    return {
        "macro": _env_tau("ROUTER_TAU_MACRO", TAU_MACRO_DEFAULT),
        "scope": _env_tau("ROUTER_TAU_SCOPE", TAU_SCOPE_DEFAULT),
        "type": _env_tau("ROUTER_TAU_TYPE", TAU_TYPE_DEFAULT),
    }


def _score(scores: Dict[str, Any], head: str) -> Optional[float]:
    value = scores.get(head)
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def resolve_tree_route(
    scores: Optional[Dict[str, Any]],
    thresholds: Optional[Dict[str, float]] = None,
) -> Tuple[str, str]:
    """Lectura pura del árbol de decisión.

    Returns:
        (decision, reason) — decision ∈ {"data", "rag", "calendar",
        "chitchat", "econ_out_of_scope", "ambiguous"}; reason siempre
        auditable (el nodo la escribe en el log, no en el estado).
    """
    taus = thresholds or get_router_thresholds()

    if not isinstance(scores, dict) or not scores:
        return ROUTE_AMBIGUOUS, "router_scores ausentes"

    macro = _score(scores, "macro")
    if macro is None:
        return ROUTE_AMBIGUOUS, "score de macro ausente"
    if macro < taus["macro"]:
        return ROUTE_CHITCHAT, f"macro={macro:.2f}<{taus['macro']:.2f}"

    scope = _score(scores, "scope")
    if scope is None:
        return ROUTE_AMBIGUOUS, "score de scope ausente"
    if scope < taus["scope"]:
        return ROUTE_ECON_OOS, f"scope={scope:.2f}<{taus['scope']:.2f}"

    best_head: Optional[str] = None
    best_score: float = 0.0
    for head in _TYPE_HEADS:
        head_score = _score(scores, head)
        if head_score is None or head_score < taus["type"]:
            continue
        if best_head is None or head_score > best_score:
            best_head, best_score = head, head_score

    if best_head is None:
        return ROUTE_AMBIGUOUS, f"ninguna cabeza de tipo >= {taus['type']:.2f}"

    return _TYPE_DECISION[best_head], f"{best_head}={best_score:.2f}"


def _extract_scores_from_state(state: AgentState) -> Dict[str, Any]:
    classification = state.get("classification")
    if classification is not None:
        routing = getattr(classification, "routing", None)
        raw = getattr(routing, "scores", None)
        if isinstance(raw, dict) and raw:
            return raw
    return {}


def _extract_req_form_label(classification: Any) -> str:
    """Label del head ``req_form`` (series.req_form.label), en minúsculas."""
    series = getattr(classification, "series", None)
    raw = getattr(getattr(series, "req_form", None), "label", None)
    return str(raw or "").strip().lower()


def _first_entity_value(entities: Dict[str, Any], key: str) -> Optional[str]:
    """Primer valor no vacío de un slot de entidad (lista o escalar)."""
    value = entities.get(key)
    if isinstance(value, (list, tuple)):
        value = next((v for v in value if v), None)
    text = str(value or "").strip()
    return text or None


def _canonical_indicator(classification: Any) -> str:
    """Indicador canónico (pib/imacec) ya resuelto por ``rules.resolve_entities``.

    El nodo classify normaliza las entidades antes de que el router corra
    (``series.entities.normalized``), así que el override earliest solo lee
    el valor — no recanonicaliza nada por su cuenta.
    """
    series = getattr(classification, "series", None)
    entity_signals = getattr(series, "entities", None)
    normalized = getattr(entity_signals, "normalized", None)
    if not isinstance(normalized, dict):
        return ""
    return (_first_entity_value(normalized, "indicator") or "").lower()


def make_router_node():
    def router_node(state: AgentState) -> AgentState:
        question = state.get("question", "")
        scores = _extract_scores_from_state(state)
        thresholds = get_router_thresholds()
        decision, reason = resolve_tree_route(scores, thresholds)

        if not scores:
            logger.error(
                "[ROUTER_NODE] router_scores ausentes en la clasificación; "
                "ruteo seguro a fallback | question=%r",
                question[:120],
            )

        classification = state.get("classification")

        # --- Override determinístico "primer dato" (req_form=earliest) ---------
        # Reenruta a DATA las consultas por el primer PIB/IMACEC que las cabezas
        # metodología/calendario mandarían a RAG. Declarativo sobre las entidades
        # req_form + indicator; seguro por construcción (solo dispara con macro y
        # scope superados). Ver docstring del módulo.
        if decision in ("rag", "calendar"):
            req_form_label = _extract_req_form_label(classification)
            indicator_label = _canonical_indicator(classification) if req_form_label == "earliest" else ""
            if req_form_label == "earliest" and indicator_label in ("pib", "imacec"):
                logger.info(
                    "[ROUTER_NODE] Earliest override: %s->data "
                    "(req_form=earliest, indicator=%s) | question=%r",
                    decision, indicator_label, question[:120],
                )
                reason = f"{reason} + earliest_override(indicator={indicator_label})"
                decision = "data"

        # Traza auditable completa en una línea (scores + decisión + razón):
        # es la única salida de observabilidad del ruteo.
        logger.info(
            "[ROUTER_NODE] PIBOT_TREE_ROUTE | decision=%s | reason=%s | scores=%s | question=%r",
            decision,
            reason,
            {
                head: round(score, 4)
                for head, score in ((h, _score(scores, h)) for h in scores)
                if score is not None
            },
            question[:120],
        )

        return {"route_decision": decision}

    return router_node


__all__ = [
    "make_router_node",
    "resolve_tree_route",
    "get_router_thresholds",
    "intent_label_for_route",
    "TAU_MACRO_DEFAULT",
    "TAU_SCOPE_DEFAULT",
    "TAU_TYPE_DEFAULT",
    "ROUTE_CHITCHAT",
    "ROUTE_ECON_OOS",
    "ROUTE_AMBIGUOUS",
    "FALLBACK_ROUTES",
]
