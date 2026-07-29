"""Guardián de la batería de snapshots pre-nodo-DATA (``qa/snapshots/states``).

Sin esto la batería se pudre en silencio: basta que alguien agregue un campo a
``orchestrator/classifier/models.py`` para que los fixtures dejen de representar
el estado real y nadie se entere hasta que el desarrollador que los recibió se
tropiece.

Son tests puros de (de)serialización: no tocan red, ni Postgres, ni el
``data_store``. El replay real del nodo no se testea acá porque dependería del
``data_store``, que está gitignored y es opcional.
"""

from __future__ import annotations

from dataclasses import asdict

import pytest

from orchestrator.classifier.models import (
    ROUTER_HEADS,
    BinaryHeadPrediction,
    ClassificationResult,
    EntitySignals,
    HeadPrediction,
    RoutingSignals,
    SeriesSignals,
)
from qa.snapshots.codec import (
    SCHEMA_VERSION,
    STATE_KEYS,
    classification_from_dict,
    classification_to_dict,
    iter_snapshots,
    snapshot_to_state,
    state_to_snapshot,
    states_dir,
)

# ---------------------------------------------------------------------------
# Estado sintético: cubre los tres tipos de head + entidades + predict_raw
# ---------------------------------------------------------------------------

def _classification() -> ClassificationResult:
    return ClassificationResult(
        routing=RoutingSignals(
            macro=BinaryHeadPrediction(p_true=0.98, label=1, confidence=0.98),
            scope=BinaryHeadPrediction(p_true=0.96, label=1, confidence=0.96),
            data=BinaryHeadPrediction(p_true=0.05, label=0, confidence=0.95),
            metodologia=BinaryHeadPrediction(),
            calendario=BinaryHeadPrediction(p_true=0.01),
            raw={"macro": {"label": 1, "confidence": 0.98}},
        ),
        series=SeriesSignals(
            calc_mode=HeadPrediction(label="yoy_pct", confidence=0.91),
            activity=HeadPrediction(label="none"),
            region=HeadPrediction(),
            investment=HeadPrediction(label="none", confidence=0.7),
            req_form=HeadPrediction(label="point", confidence=0.8),
            entities=EntitySignals(
                raw={"indicator": ["pib"], "period": ["2024"]},
                normalized={"indicator": "pib", "frequency": "A", "period": ["2024"]},
            ),
        ),
        predict_raw={"interpretation": {"entities_normalized": {"indicator": "pib"}}},
    )


def _state() -> dict:
    return {
        "question": "cuánto creció el pib en 2024",
        "session_id": "snapshot-0001",
        "conversation_history": [{"role": "user", "content": "hola"}],
        "classification": _classification(),
        "route_decision": "data",
    }


# ---------------------------------------------------------------------------
# Codec
# ---------------------------------------------------------------------------

def test_classification_roundtrip_preserves_every_field():
    original = _classification()
    restored = classification_from_dict(classification_to_dict(original))
    assert asdict(restored) == asdict(original)


def test_classification_roundtrip_preserves_derived_router_scores():
    original = _classification()
    restored = classification_from_dict(classification_to_dict(original))
    # `scores` es @property: no viaja en el JSON, se recalcula sola.
    assert restored.routing.scores == original.routing.scores
    assert set(restored.routing.scores) <= set(ROUTER_HEADS)


def test_classification_none_roundtrips():
    """Estado legítimo: intent-api caída deja `classification=None`."""
    assert classification_to_dict(None) is None
    assert classification_from_dict(None) is None


def test_state_roundtrip_is_idempotent():
    snapshot = state_to_snapshot(_state())
    again = state_to_snapshot(snapshot_to_state(snapshot))
    assert again["state"] == snapshot["state"]


def test_snapshot_envelope_shape():
    snapshot = state_to_snapshot(_state(), meta={"git_sha": "abc1234"})
    assert snapshot["schema_version"] == SCHEMA_VERSION
    assert snapshot["meta"]["git_sha"] == "abc1234"
    # Lectura humana: los scores derivados se anotan en meta, no en el estado.
    assert snapshot["meta"]["router_scores"]["macro"] == pytest.approx(0.98)
    assert set(snapshot["state"]) == set(STATE_KEYS)
    assert "output" not in snapshot["state"]


def test_snapshot_is_json_serializable():
    import json

    json.dumps(state_to_snapshot(_state()), ensure_ascii=False)


def test_snapshot_to_state_rejects_unknown_schema_version():
    snapshot = state_to_snapshot(_state())
    snapshot["schema_version"] = SCHEMA_VERSION + 1
    with pytest.raises(ValueError, match="schema_version"):
        snapshot_to_state(snapshot)


def test_state_to_snapshot_accepts_already_serialized_classification():
    """Un estado recién cargado de disco debe poder re-serializarse sin ruido."""
    state = snapshot_to_state(state_to_snapshot(_state()))
    state["classification"] = classification_to_dict(state["classification"])
    assert state_to_snapshot(state)["state"]["classification"]["series"]["calc_mode"] == {
        "label": "yoy_pct",
        "confidence": 0.91,
    }


# ---------------------------------------------------------------------------
# La batería versionada
# ---------------------------------------------------------------------------

_SNAPSHOTS = list(iter_snapshots())
_NO_BATTERY = (
    f"Batería vacía en {states_dir()}. Regenerar con "
    "`python -m qa.snapshots.capture` (requiere la intent-api arriba)."
)


@pytest.mark.skipif(not _SNAPSHOTS, reason=_NO_BATTERY)
@pytest.mark.parametrize("path,snapshot", _SNAPSHOTS, ids=lambda v: getattr(v, "name", ""))
def test_battery_snapshot_contract(path, snapshot):
    assert snapshot["schema_version"] == SCHEMA_VERSION, path.name
    state = snapshot["state"]
    assert set(state) == set(STATE_KEYS), path.name
    assert "output" not in state, path.name
    assert state["route_decision"] == "data", path.name
    assert state["question"].strip(), path.name


@pytest.mark.skipif(not _SNAPSHOTS, reason=_NO_BATTERY)
@pytest.mark.parametrize("path,snapshot", _SNAPSHOTS, ids=lambda v: getattr(v, "name", ""))
def test_battery_snapshot_roundtrips(path, snapshot):
    """Detecta drift entre la batería en disco y el contrato de `models.py`."""
    again = state_to_snapshot(snapshot_to_state(snapshot))
    assert again["state"] == snapshot["state"], path.name
