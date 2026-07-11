"""Router de árbol de decisión para el grafo PIBot.

Lee los scores de las 5 cabezas binarias del clasificador setfit
(``router_scores`` = {macro, scope, data, metodologia, calendario}) y decide
la ruta del grafo con una lectura jerárquica con umbrales:

    1. macro  < TAU_MACRO  -> fallback      (saludo / off-topic)
    2. scope  < TAU_SCOPE  -> out_of_scope  (económica fuera de alcance)
    3. mejor cabeza de tipo >= TAU_TYPE:
         calendario -> rag (+ calendar_intent=True)
         data       -> data
         metodologia-> rag
       ninguna     -> fallback ("other" implícito)

Reemplaza a los nodos legacy ``intent``/``router`` y a los gates regex
(RuleGreeting, Rule05_FueraDeAlcance, Rule06_Calendario, override
valor-desestacionalizado). El árbol vive en la LECTURA: las cabezas se
calculan en paralelo en el nodo classify; aquí solo se interpretan.

Propiedad de seguridad: score bajo o ausente en cualquier decisión termina
en fallback/out_of_scope — nunca continúa árbol abajo. Llegar a data/rag
exige ganar las tres decisiones con confianza.

Override declarativo "primer dato" (req_form=earliest): las consultas por el
PRIMER valor de PIB/IMACEC deben resolverse en DATA, no en RAG. El head
``req_form`` del clasificador es muy confiable, pero la cabeza ``metodologia``
puede ganar el desempate y mandar "primer PIB/IMACEC" a RAG. Cuando eso pasa
(``decision=="rag"``) reenrutamos a data leyendo la ENTIDAD ``req_form`` +
``indicator`` (declarativo, sin regex sobre el texto). Como la clasificación
llega sin normalizar (eso corre en el nodo data), el indicador se canonicaliza
aquí con los normalizadores puros por-valor. El override SOLO actúa dentro de
scope (rag implica macro y scope superados): nunca rescata un chitchat ni un
out_of_scope.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional, Tuple

from orchestrator.normalizer.normalizer import normalize_frequency, normalize_indicator

from ..session import extract_latest_entity_from_history
from ..state import (
    AgentState,
    _clone_entities,
    _ensure_entity_slot,
    _merge_entity_fields,
)

logger = logging.getLogger(__name__)

# Umbrales por defecto (override por env). TAU_SCOPE es el gate crítico:
# un falso scope=1 manda una pregunta fuera de alcance al nodo de datos,
# por eso exige más confianza que el resto.
TAU_MACRO_DEFAULT = 0.5
TAU_SCOPE_DEFAULT = 0.7
TAU_TYPE_DEFAULT = 0.5

# Orden = prioridad de desempate (empate exacto lo gana la más específica).
_TYPE_HEADS = ("calendario", "data", "metodologia")
_TYPE_DECISION = {"calendario": "rag", "data": "data", "metodologia": "rag"}
# Etiquetas derivadas para IntentEnvelope / memoria.
_TYPE_INTENT_LABEL = {"calendario": "calendar", "data": "value", "metodologia": "method"}

# Casos del nodo fallback unificado: determinan comportamiento y prompt.
#   chitchat           → saludo / off-topic (macro < τ)
#   econ_out_of_scope  → económica fuera de alcance (scope < τ); línea guardrail
#   ambiguous          → ninguna cabeza de tipo sobre el piso, o scores
#                        ausentes/inválidos (degradación); pide clarificación
FALLBACK_CASE_CHITCHAT = "chitchat"
FALLBACK_CASE_ECON_OOS = "econ_out_of_scope"
FALLBACK_CASE_AMBIGUOUS = "ambiguous"
FALLBACK_CASES = (
    FALLBACK_CASE_CHITCHAT,
    FALLBACK_CASE_ECON_OOS,
    FALLBACK_CASE_AMBIGUOUS,
)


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
) -> Tuple[str, str, bool, str, Optional[str]]:
    """Lectura pura del árbol de decisión.

    Returns:
        (decision, reason, calendar_intent, intent_label, fallback_case)
        decision ∈ {"data", "rag", "fallback", "out_of_scope"}
        fallback_case ∈ FALLBACK_CASES para decisiones fallback/out_of_scope;
        None para data/rag.
    """
    taus = thresholds or get_router_thresholds()

    if not isinstance(scores, dict) or not scores:
        return "fallback", "router_scores ausentes", False, "other", FALLBACK_CASE_AMBIGUOUS

    macro = _score(scores, "macro")
    if macro is None:
        return "fallback", "score de macro ausente", False, "other", FALLBACK_CASE_AMBIGUOUS
    if macro < taus["macro"]:
        return (
            "fallback",
            f"macro={macro:.2f}<{taus['macro']:.2f}",
            False,
            "other",
            FALLBACK_CASE_CHITCHAT,
        )

    scope = _score(scores, "scope")
    if scope is None:
        return "fallback", "score de scope ausente", False, "other", FALLBACK_CASE_AMBIGUOUS
    if scope < taus["scope"]:
        return (
            "out_of_scope",
            f"scope={scope:.2f}<{taus['scope']:.2f}",
            False,
            "out_of_scope",
            FALLBACK_CASE_ECON_OOS,
        )

    best_head: Optional[str] = None
    best_score: float = 0.0
    for head in _TYPE_HEADS:
        head_score = _score(scores, head)
        if head_score is None or head_score < taus["type"]:
            continue
        if best_head is None or head_score > best_score:
            best_head, best_score = head, head_score

    if best_head is None:
        return (
            "fallback",
            f"ninguna cabeza de tipo >= {taus['type']:.2f}",
            False,
            "other",
            FALLBACK_CASE_AMBIGUOUS,
        )

    return (
        _TYPE_DECISION[best_head],
        f"{best_head}={best_score:.2f}",
        best_head == "calendario",
        _TYPE_INTENT_LABEL[best_head],
        None,
    )


def _extract_scores_from_state(state: AgentState) -> Dict[str, Any]:
    classification = state.get("classification")
    if classification is not None:
        routing = getattr(classification, "routing", None)
        raw = getattr(routing, "scores", None)
        if isinstance(raw, dict) and raw:
            return raw
    intent_info = state.get("intent_info")
    if isinstance(intent_info, dict):
        raw = intent_info.get("router_scores")
        if isinstance(raw, dict) and raw:
            return raw
    return {}


def _is_empty_value(value: Any) -> bool:
    if value in (None, "", "none", "None", "null", "NULL"):
        return True
    if isinstance(value, (list, tuple, set, dict)) and len(value) == 0:
        return True
    return False


def _extract_req_form_label(classification: Any) -> str:
    """Label del head ``req_form`` (series.req_form.label), en minúsculas."""
    series = getattr(classification, "series", None)
    raw = getattr(getattr(series, "req_form", None), "label", None)
    return str(raw or "").strip().lower()


def _first_entity_value(entities: Dict[str, Any], key: str) -> Optional[str]:
    """Primer valor no vacío de un slot NER crudo (lista o escalar)."""
    value = entities.get(key)
    if isinstance(value, (list, tuple)):
        value = next((v for v in value if v), None)
    text = str(value or "").strip()
    return text or None


def _canonical_indicator(raw_entities: Dict[str, Any]) -> str:
    """Indicador canónico (pib/imacec) desde los spans NER crudos.

    La clasificación llega sin normalizar (eso corre en el nodo data), así
    que para el override earliest canonicalizamos solo el indicador con los
    normalizadores puros por-valor. Sin span explícito, ``normalize_indicator``
    infiere desde la frecuencia (misma inferencia que hace el normalizador
    completo downstream).
    """
    raw_indicator = _first_entity_value(raw_entities, "indicator")
    raw_frequency = _first_entity_value(raw_entities, "frequency")
    try:
        frequency = normalize_frequency(raw_frequency)
        return str(normalize_indicator(raw_indicator, frequency) or "").strip().lower()
    except Exception:  # pragma: no cover - defensivo, no debe tumbar el ruteo
        logger.debug("[ROUTER_NODE] canonical indicator failed", exc_info=True)
        return ""


def make_router_node():
    def router_node(state: AgentState) -> AgentState:
        question = state.get("question", "")
        scores = _extract_scores_from_state(state)
        thresholds = get_router_thresholds()
        decision, reason, calendar_intent, intent_label, fallback_case = resolve_tree_route(
            scores, thresholds
        )

        if not scores:
            logger.error(
                "[ROUTER_NODE] router_scores ausentes en la clasificación; "
                "ruteo seguro a fallback | question=%r",
                question[:120],
            )

        # --- Entidades: NER crudo del turno actual + backfill desde el historial ---
        # La clasificación trae solo señales crudas (la normalización corre en
        # el nodo data), por lo que aquí se trabaja sobre entities.raw.
        classification = state.get("classification")
        raw_entities: Dict[str, Any] = {}
        series = getattr(classification, "series", None) if classification is not None else None
        entity_signals = getattr(series, "entities", None)
        if isinstance(getattr(entity_signals, "raw", None), dict):
            raw_entities = entity_signals.raw

        # --- Override determinístico "primer dato" (req_form=earliest) ---------
        # Reenruta a DATA las consultas por el primer PIB/IMACEC que la cabeza
        # metodología mandaría a RAG. Declarativo sobre las entidades req_form +
        # indicator; seguro por construcción (solo dispara si decision=="rag",
        # que implica macro y scope superados). Ver docstring del módulo.
        if decision == "rag":
            req_form_label = _extract_req_form_label(classification)
            indicator_label = _canonical_indicator(raw_entities) if req_form_label == "earliest" else ""
            if req_form_label == "earliest" and indicator_label in ("pib", "imacec"):
                logger.info(
                    "[ROUTER_NODE] Earliest override: rag->data "
                    "(req_form=earliest, indicator=%s) | question=%r",
                    indicator_label, question[:120],
                )
                decision = "data"
                intent_label = "value"
                calendar_intent = False
                reason = f"{reason} + earliest_override(indicator={indicator_label})"

        entities = _clone_entities(state.get("entities"))
        primary_entity = _ensure_entity_slot(entities, 0)

        history_entity = extract_latest_entity_from_history(state.get("history"))
        if history_entity:
            _merge_entity_fields(
                primary_entity,
                {
                    "indicator": history_entity.get("indicator") or history_entity.get("indicador"),
                    "activity": history_entity.get("activity"),
                    "seasonality": history_entity.get("seasonality"),
                    "region": history_entity.get("region"),
                    "investment": history_entity.get("investment"),
                    "price": history_entity.get("price"),
                    "frequency": history_entity.get("frequency"),
                    "period": history_entity.get("period"),
                },
            )

        for key in ("indicator", "activity", "seasonality", "region", "period"):
            primary_entity.setdefault(key, None)

        # El NER del turno actual pisa el backfill (overwrite=True): la
        # pregunta vigente manda sobre lo heredado de la memoria. Se mergean
        # los spans crudos: los valores canónicos existen recién en el nodo
        # data, después de normalizar.
        current_fields: Dict[str, Any] = {}
        for key in ("indicator", "activity", "seasonality", "region", "period", "frequency"):
            value = raw_entities.get(key)
            if not _is_empty_value(value):
                current_fields[key] = value
        if current_fields:
            _merge_entity_fields(primary_entity, current_fields, overwrite=True)

        # --- Envelope + intent_info derivados del árbol ---
        macro_score = _score(scores, "macro")
        macro_cls = None
        if macro_score is not None:
            macro_cls = 1 if macro_score >= thresholds["macro"] else 0

        intent_envelope = dict(state.get("intent") or {})
        intent_envelope["macro_cls"] = macro_cls
        intent_envelope["intent_cls"] = intent_label
        # Followup pospuesto (fase 2): todo turno se trata como standalone.
        intent_envelope["context_cls"] = "standalone"
        intent_envelope["intent"] = intent_label
        intent_envelope["context_mode"] = decision

        base_intent_info = state.get("intent_info")
        intent_info = dict(base_intent_info) if isinstance(base_intent_info, dict) else {}
        intent_info["intent"] = intent_label
        intent_info["macro"] = macro_cls
        intent_info["context"] = "standalone"
        intent_info["router_scores"] = {
            head: score
            for head, score in ((h, _score(scores, h)) for h in scores)
            if score is not None
        }
        intent_info["routing_reason"] = reason
        intent_info["calendar_intent"] = calendar_intent
        intent_info["fallback_case"] = fallback_case or ""

        logger.info(
            "[ROUTER_NODE] PIBOT_TREE_ROUTE | decision=%s | reason=%s | calendar=%s | case=%s | question=%r",
            decision,
            reason,
            calendar_intent,
            fallback_case,
            question[:120],
        )

        return {
            "route_decision": decision,
            "routing_reason": reason,
            "calendar_intent": calendar_intent,
            # Siempre presente (vacío en data/rag) para pisar valores stale del
            # checkpoint del turno anterior.
            "fallback_case": fallback_case or "",
            "router_scores": intent_info["router_scores"],
            "intent": intent_envelope,
            "entities": entities,
            "intent_info": intent_info,
            "classification": classification,
        }

    return router_node


__all__ = [
    "make_router_node",
    "resolve_tree_route",
    "get_router_thresholds",
    "TAU_MACRO_DEFAULT",
    "TAU_SCOPE_DEFAULT",
    "TAU_TYPE_DEFAULT",
    "FALLBACK_CASE_CHITCHAT",
    "FALLBACK_CASE_ECON_OOS",
    "FALLBACK_CASE_AMBIGUOUS",
    "FALLBACK_CASES",
]
