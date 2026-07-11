"""Tests del router de árbol (orchestrator/graph/nodes/router.py).

Cubre la función pura ``resolve_tree_route`` (cada rama del árbol, umbrales,
desempates y scores inválidos/ausentes) y el nodo ``make_router_node``
(envelope, entidades, flags en el state).

Las garantías por-pregunta ("cuál es el IPC" debe bloquearse, etc.) ya no se
testean aquí con regex: dependen del modelo setfit y viven en la suite de
evaluación de ese repo. El orquestador garantiza la POLÍTICA: dado un score,
la decisión correcta.
"""

from typing import Any, Dict, Optional

import pytest

from orchestrator.classifier.models import (
    ClassificationResult,
    EntitySignals,
    RoutingSignals,
    SeriesSignals,
)
from orchestrator.graph.nodes.router import (
    TAU_MACRO_DEFAULT,
    TAU_SCOPE_DEFAULT,
    TAU_TYPE_DEFAULT,
    get_router_thresholds,
    make_router_node,
    resolve_tree_route,
)

TAUS = {"macro": 0.5, "scope": 0.7, "type": 0.5}


@pytest.fixture(autouse=True)
def _clean_router_env(monkeypatch):
    for var in ("ROUTER_TAU_MACRO", "ROUTER_TAU_SCOPE", "ROUTER_TAU_TYPE"):
        monkeypatch.delenv(var, raising=False)


def _scores(
    macro: Any = 0.9,
    scope: Any = 0.9,
    data: Any = 0.1,
    metodologia: Any = 0.1,
    calendario: Any = 0.1,
) -> Dict[str, Any]:
    return {
        "macro": macro,
        "scope": scope,
        "data": data,
        "metodologia": metodologia,
        "calendario": calendario,
    }


# ---------------------------------------------------------------------------
# resolve_tree_route: ramas del árbol
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scores,decision,calendar,label,case",
    [
        # Nivel 1: macro bajo → fallback caso chitchat (saludo / off-topic)
        (_scores(macro=0.2), "fallback", False, "other", "chitchat"),
        (_scores(macro=0.49), "fallback", False, "other", "chitchat"),
        # Nivel 2: scope bajo → out_of_scope caso econ_out_of_scope
        (_scores(scope=0.3, data=0.9), "out_of_scope", False, "out_of_scope", "econ_out_of_scope"),
        (_scores(scope=0.69, data=0.9), "out_of_scope", False, "out_of_scope", "econ_out_of_scope"),
        # Nivel 3: gana data → data (sin caso fallback)
        (_scores(data=0.9), "data", False, "value", None),
        # Nivel 3: gana metodologia → rag
        (_scores(metodologia=0.8), "rag", False, "method", None),
        # Nivel 3: gana calendario → rag + calendar_intent
        (_scores(calendario=0.9, data=0.6), "rag", True, "calendar", None),
        # Nivel 3: ninguna cabeza de tipo supera el piso → caso ambiguous
        (_scores(data=0.4, metodologia=0.3, calendario=0.2), "fallback", False, "other", "ambiguous"),
        # Umbrales inclusivos: score == τ pasa
        (_scores(macro=0.5, scope=0.7, data=0.5), "data", False, "value", None),
    ],
)
def test_tree_branches(scores, decision, calendar, label, case):
    got_decision, reason, got_calendar, got_label, got_case = resolve_tree_route(scores, TAUS)
    assert got_decision == decision, f"scores={scores} reason={reason}"
    assert got_calendar is calendar
    assert got_label == label
    assert got_case == case
    assert reason  # siempre auditable


def test_tie_break_prefers_calendario_over_data():
    scores = _scores(calendario=0.8, data=0.8, metodologia=0.8)
    decision, reason, calendar, label, case = resolve_tree_route(scores, TAUS)
    assert decision == "rag"
    assert calendar is True
    assert label == "calendar"
    assert case is None
    assert reason.startswith("calendario=")


def test_higher_score_beats_priority():
    scores = _scores(calendario=0.55, data=0.95)
    decision, _, calendar, label, _ = resolve_tree_route(scores, TAUS)
    assert decision == "data"
    assert calendar is False
    assert label == "value"


# ---------------------------------------------------------------------------
# resolve_tree_route: scores ausentes / inválidos → fallback seguro
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scores", [None, {}, "no-dict", 0.9])
def test_missing_scores_fallback(scores):
    decision, reason, calendar, label, case = resolve_tree_route(scores, TAUS)  # type: ignore[arg-type]
    assert decision == "fallback"
    assert "ausentes" in reason
    assert calendar is False
    assert label == "other"
    assert case == "ambiguous"  # degradación → clarificación


def test_missing_macro_key_fallback():
    decision, reason, _, _, case = resolve_tree_route({"scope": 0.9, "data": 0.9}, TAUS)
    assert decision == "fallback"
    assert "macro" in reason
    assert case == "ambiguous"


def test_missing_scope_key_fallback():
    decision, reason, _, _, case = resolve_tree_route({"macro": 0.9, "data": 0.9}, TAUS)
    assert decision == "fallback"
    assert "scope" in reason
    assert case == "ambiguous"


def test_invalid_score_types_are_ignored():
    scores = _scores(data="alto", metodologia=None, calendario=0.6)
    decision, _, calendar, _, _ = resolve_tree_route(scores, TAUS)
    assert decision == "rag"
    assert calendar is True


# ---------------------------------------------------------------------------
# Umbrales por entorno
# ---------------------------------------------------------------------------


def test_default_thresholds():
    taus = get_router_thresholds()
    assert taus == {
        "macro": TAU_MACRO_DEFAULT,
        "scope": TAU_SCOPE_DEFAULT,
        "type": TAU_TYPE_DEFAULT,
    }


def test_env_threshold_override(monkeypatch):
    monkeypatch.setenv("ROUTER_TAU_SCOPE", "0.9")
    taus = get_router_thresholds()
    assert taus["scope"] == 0.9
    decision, _, _, _, _ = resolve_tree_route(_scores(scope=0.8, data=0.9), taus)
    assert decision == "out_of_scope"


def test_env_threshold_invalid_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("ROUTER_TAU_MACRO", "no-numérico")
    taus = get_router_thresholds()
    assert taus["macro"] == TAU_MACRO_DEFAULT


# ---------------------------------------------------------------------------
# make_router_node: state → decisión + envelope + entidades
# ---------------------------------------------------------------------------


def _state(
    scores: Optional[Dict[str, Any]],
    question: str = "cuánto fue el pib",
    entities: Optional[Dict[str, Any]] = None,
    history: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    # La clasificación llega al router SIN normalizar (la normalización corre
    # en el nodo data): el router trabaja sobre entities.raw.
    classification = ClassificationResult(
        routing=RoutingSignals(scores=scores),
        series=SeriesSignals(
            entities=EntitySignals(raw=entities if entities is not None else {}),
        ),
    )
    return {
        "question": question,
        "classification": classification,
        "intent_info": {"intent": "unknown", "score": 0.0},
        "entities": [],
        "history": history,
    }


def test_router_node_routes_data_and_builds_envelope():
    node = make_router_node()
    out = node(_state(_scores(data=0.9), entities={"indicator": ["pib"], "period": ["2024"]}))
    assert out["route_decision"] == "data"
    assert out["routing_reason"].startswith("data=")
    assert out["calendar_intent"] is False
    assert out["fallback_case"] == ""  # se refresca en cada turno (pisa stale)
    envelope = out["intent"]
    assert envelope["intent_cls"] == "value"
    assert envelope["macro_cls"] == 1
    assert envelope["context_cls"] == "standalone"
    assert envelope["context_mode"] == "data"
    primary = out["entities"][0]
    # Spans NER crudos (listas): los valores canónicos escalares existen
    # recién tras normalizar en el nodo data.
    assert primary["indicator"] == ["pib"]
    assert primary["period"] == ["2024"]
    info = out["intent_info"]
    assert info["router_scores"]["data"] == 0.9
    assert info["routing_reason"] == out["routing_reason"]


def test_router_node_calendar_sets_flag():
    node = make_router_node()
    out = node(_state(_scores(calendario=0.95, data=0.6)))
    assert out["route_decision"] == "rag"
    assert out["calendar_intent"] is True
    assert out["intent_info"]["calendar_intent"] is True
    assert out["intent"]["intent_cls"] == "calendar"


def test_router_node_out_of_scope_envelope():
    node = make_router_node()
    out = node(_state(_scores(scope=0.2, data=0.9), question="cuál es el ipc"))
    assert out["route_decision"] == "out_of_scope"
    assert out["intent"]["intent_cls"] == "out_of_scope"
    assert out["fallback_case"] == "econ_out_of_scope"


def test_router_node_macro_low_marks_other():
    node = make_router_node()
    out = node(_state(_scores(macro=0.1), question="hola"))
    assert out["route_decision"] == "fallback"
    assert out["intent"]["macro_cls"] == 0
    assert out["intent"]["intent_cls"] == "other"
    assert out["fallback_case"] == "chitchat"


def test_router_node_missing_scores_safe_fallback():
    node = make_router_node()
    out = node(_state(None, question="hola"))
    assert out["route_decision"] == "fallback"
    assert "ausentes" in out["routing_reason"]
    assert out["router_scores"] == {}
    assert out["fallback_case"] == "ambiguous"


def test_router_node_reads_scores_from_intent_info():
    node = make_router_node()
    state = _state(None)
    state["intent_info"] = {"router_scores": _scores(scope=0.2, data=0.9)}
    out = node(state)
    assert out["route_decision"] == "out_of_scope"


def test_router_node_backfills_entities_from_history():
    node = make_router_node()
    history = {"entities": [{"indicator": "imacec", "period": "2023-05", "seasonality": "sa"}]}
    out = node(_state(_scores(data=0.9), question="y el último valor", history=history))
    primary = out["entities"][0]
    assert primary["indicator"] == "imacec"
    assert primary["seasonality"] == "sa"


def test_router_node_current_ner_overrides_history():
    node = make_router_node()
    history = {"entities": [{"indicator": "imacec"}]}
    out = node(
        _state(
            _scores(data=0.9),
            question="pib 2024",
            entities={"indicator": ["pib"]},
            history=history,
        )
    )
    assert out["entities"][0]["indicator"] == ["pib"]
    assert out["entities"][0]["indicador"] == ["pib"]
