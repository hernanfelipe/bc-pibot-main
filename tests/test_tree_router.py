"""Tests del router de árbol (orchestrator/graph/nodes/router.py).

Cubre la función pura ``resolve_tree_route`` (cada rama del árbol, umbrales,
desempates y scores inválidos/ausentes) y el nodo ``make_router_node``.

La decisión del árbol se materializa COMPLETA en ``route_decision``: seis
valores (data, rag, calendar, chitchat, econ_out_of_scope, ambiguous) sobre
tres nodos. No hay campos derivados en el estado.

Las garantías por-pregunta ("cuál es el IPC" debe bloquearse, etc.) ya no se
testean aquí con regex: dependen del modelo setfit y viven en la suite de
evaluación de ese repo. El orquestador garantiza la POLÍTICA: dado un score,
la decisión correcta.
"""

from typing import Any, Dict, Optional

import pytest

from orchestrator.classifier.models import (
    BinaryHeadPrediction,
    ClassificationResult,
    EntitySignals,
    RoutingSignals,
    SeriesSignals,
)
from orchestrator.graph.agent_graph import _ROUTE_MAP
from orchestrator.graph.nodes.router import (
    FALLBACK_ROUTES,
    ROUTE_AMBIGUOUS,
    ROUTE_CHITCHAT,
    ROUTE_ECON_OOS,
    TAU_MACRO_DEFAULT,
    TAU_SCOPE_DEFAULT,
    TAU_TYPE_DEFAULT,
    get_router_thresholds,
    intent_label_for_route,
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
    "scores,decision",
    [
        # Nivel 1: macro bajo → chitchat (saludo / off-topic)
        (_scores(macro=0.2), ROUTE_CHITCHAT),
        (_scores(macro=0.49), ROUTE_CHITCHAT),
        # Nivel 2: scope bajo → econ_out_of_scope
        (_scores(scope=0.3, data=0.9), ROUTE_ECON_OOS),
        (_scores(scope=0.69, data=0.9), ROUTE_ECON_OOS),
        # Nivel 3: gana data → data
        (_scores(data=0.9), "data"),
        # Nivel 3: gana metodologia → rag
        (_scores(metodologia=0.8), "rag"),
        # Nivel 3: gana calendario → ruta calendar (mapea al nodo rag)
        (_scores(calendario=0.9, data=0.6), "calendar"),
        # Nivel 3: ninguna cabeza de tipo supera el piso → ambiguous
        (_scores(data=0.4, metodologia=0.3, calendario=0.2), ROUTE_AMBIGUOUS),
        # Umbrales inclusivos: score == τ pasa
        (_scores(macro=0.5, scope=0.7, data=0.5), "data"),
    ],
)
def test_tree_branches(scores, decision):
    got_decision, reason = resolve_tree_route(scores, TAUS)
    assert got_decision == decision, f"scores={scores} reason={reason}"
    assert reason  # siempre auditable


def test_every_decision_maps_to_a_node():
    """Contrato con el grafo: toda decisión posible tiene nodo destino."""
    decisions = {"data", "rag", "calendar", *FALLBACK_ROUTES}
    assert decisions == set(_ROUTE_MAP)
    assert {_ROUTE_MAP[r] for r in FALLBACK_ROUTES} == {"fallback"}
    assert _ROUTE_MAP["calendar"] == "rag"


def test_tie_break_prefers_calendario_over_data():
    scores = _scores(calendario=0.8, data=0.8, metodologia=0.8)
    decision, reason = resolve_tree_route(scores, TAUS)
    assert decision == "calendar"
    assert reason.startswith("calendario=")


def test_higher_score_beats_priority():
    scores = _scores(calendario=0.55, data=0.95)
    decision, _ = resolve_tree_route(scores, TAUS)
    assert decision == "data"


# ---------------------------------------------------------------------------
# intent_label_for_route: label 1:1 desde la decisión
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "decision,label",
    [
        ("data", "value"),
        ("rag", "method"),
        ("calendar", "calendar"),
        (ROUTE_CHITCHAT, "other"),
        (ROUTE_AMBIGUOUS, "other"),
        (ROUTE_ECON_OOS, "out_of_scope"),
        (None, "other"),
        ("desconocida", "other"),
    ],
)
def test_intent_label_for_route(decision, label):
    assert intent_label_for_route(decision) == label


# ---------------------------------------------------------------------------
# resolve_tree_route: scores ausentes / inválidos → fallback seguro
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scores", [None, {}, "no-dict", 0.9])
def test_missing_scores_fallback(scores):
    decision, reason = resolve_tree_route(scores, TAUS)  # type: ignore[arg-type]
    assert decision == ROUTE_AMBIGUOUS  # degradación → clarificación
    assert "ausentes" in reason


def test_missing_macro_key_fallback():
    decision, reason = resolve_tree_route({"scope": 0.9, "data": 0.9}, TAUS)
    assert decision == ROUTE_AMBIGUOUS
    assert "macro" in reason


def test_missing_scope_key_fallback():
    decision, reason = resolve_tree_route({"macro": 0.9, "data": 0.9}, TAUS)
    assert decision == ROUTE_AMBIGUOUS
    assert "scope" in reason


def test_invalid_score_types_are_ignored():
    scores = _scores(data="alto", metodologia=None, calendario=0.6)
    decision, _ = resolve_tree_route(scores, TAUS)
    assert decision == "calendar"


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
    decision, _ = resolve_tree_route(_scores(scope=0.8, data=0.9), taus)
    assert decision == ROUTE_ECON_OOS


def test_env_threshold_invalid_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("ROUTER_TAU_MACRO", "no-numérico")
    taus = get_router_thresholds()
    assert taus["macro"] == TAU_MACRO_DEFAULT


# ---------------------------------------------------------------------------
# make_router_node: state → route_decision (única clave publicada)
# ---------------------------------------------------------------------------


def _state(
    scores: Optional[Dict[str, Any]],
    question: str = "cuánto fue el pib",
    entities: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    routing = RoutingSignals(
        **{head: BinaryHeadPrediction(p_true=value) for head, value in (scores or {}).items()}
    )
    classification = ClassificationResult(
        routing=routing,
        series=SeriesSignals(
            entities=EntitySignals(raw=entities if entities is not None else {}),
        ),
    )
    return {
        "question": question,
        "classification": classification,
    }


def test_router_node_publishes_only_route_decision():
    node = make_router_node()
    out = node(_state(_scores(data=0.9)))
    assert out == {"route_decision": "data"}


def test_router_node_calendar_is_own_route():
    node = make_router_node()
    out = node(_state(_scores(calendario=0.95, data=0.6)))
    assert out["route_decision"] == "calendar"


def test_router_node_out_of_scope():
    node = make_router_node()
    out = node(_state(_scores(scope=0.2, data=0.9), question="cuál es el ipc"))
    assert out["route_decision"] == ROUTE_ECON_OOS


def test_router_node_macro_low_marks_chitchat():
    node = make_router_node()
    out = node(_state(_scores(macro=0.1), question="hola"))
    assert out["route_decision"] == ROUTE_CHITCHAT


def test_router_node_missing_scores_safe_fallback():
    node = make_router_node()
    out = node(_state(None, question="hola"))
    assert out["route_decision"] == ROUTE_AMBIGUOUS
