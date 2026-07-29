"""(De)serialización del ``AgentState`` a JSON — sin pérdida y recargable.

Existe porque las trazas de QA (``qa/qa.py``, ``qa/run_detail.py``) serializan con
``json.dumps(..., default=str)``: la ``ClassificationResult`` sale como ``repr`` y
no se puede volver a cargar. Este módulo hace el viaje de ida **y de vuelta**.

Es posible porque el estado es datos puros: ``AgentState``
(``orchestrator/graph/state.py``) son 6 claves y la única no trivial,
``classification``, es un árbol de dataclasses de ``orchestrator/classifier/models.py``
con solo ``str/int/float/None/dict/list`` adentro. Las dependencias vivas (Postgres,
Redis, LLM) viven en los singletons de ``agent_graph``, nunca en el estado.

Contrato del archivo: envelope ``{schema_version, meta, state}``. La procedencia
(cuándo se capturó, con qué commit, contra qué intent-api) va en ``meta`` para no
contaminar el contrato del grafo, que vive entero bajo ``state``.

La rehidratación es **explícita campo por campo** (no ``Clase(**d)``) a propósito:
si alguien agrega un campo a ``models.py``, el codec no explota y el round-trip de
``tests/test_state_snapshots.py`` lo delata.
"""

from __future__ import annotations

import copy
import json
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from orchestrator.classifier.models import (
    ROUTER_HEADS,
    BinaryHeadPrediction,
    ClassificationResult,
    EntitySignals,
    HeadPrediction,
    RoutingSignals,
    SeriesSignals,
)
from orchestrator.graph.state import AgentState

SCHEMA_VERSION = 1

# Las 5 claves vivas del AgentState antes del nodo data (`output` todavía no
# existe: lo produce ese nodo).
STATE_KEYS = (
    "question",
    "session_id",
    "conversation_history",
    "classification",
    "route_decision",
)

# Heads de `SeriesSignals` (mismo orden que la dataclass).
_SERIES_HEADS = ("calc_mode", "activity", "region", "investment", "req_form")


# ---------------------------------------------------------------------------
# ClassificationResult <-> dict
# ---------------------------------------------------------------------------

def classification_to_dict(classification: Any) -> Optional[Dict[str, Any]]:
    """``ClassificationResult`` → dict JSON-safe.

    ``None`` es un valor legítimo (intent-api caída) y viaja como ``null``.
    Tolera que ya venga como dict (estado recién cargado de un snapshot).
    """
    if classification is None:
        return None
    if isinstance(classification, dict):
        return copy.deepcopy(classification)
    if not is_dataclass(classification):
        raise TypeError(
            f"classification no es ClassificationResult ni dict: {type(classification)!r}"
        )
    # `RoutingSignals.scores` es @property derivada: no la incluye `asdict` — y
    # está bien, se recalcula sola al rehidratar.
    return asdict(classification)


def _head(payload: Any) -> HeadPrediction:
    data = payload if isinstance(payload, dict) else {}
    return HeadPrediction(label=data.get("label"), confidence=data.get("confidence"))


def _binary_head(payload: Any) -> BinaryHeadPrediction:
    data = payload if isinstance(payload, dict) else {}
    return BinaryHeadPrediction(
        p_true=data.get("p_true"),
        label=data.get("label"),
        confidence=data.get("confidence"),
    )


def _routing(payload: Any) -> RoutingSignals:
    data = payload if isinstance(payload, dict) else {}
    heads = {head: _binary_head(data.get(head)) for head in ROUTER_HEADS}
    return RoutingSignals(raw=data.get("raw"), **heads)


def _entities(payload: Any) -> EntitySignals:
    data = payload if isinstance(payload, dict) else {}
    return EntitySignals(
        raw=copy.deepcopy(data.get("raw") or {}),
        normalized=copy.deepcopy(data.get("normalized") or {}),
    )


def _series(payload: Any) -> SeriesSignals:
    data = payload if isinstance(payload, dict) else {}
    heads = {head: _head(data.get(head)) for head in _SERIES_HEADS}
    return SeriesSignals(entities=_entities(data.get("entities")), **heads)


def classification_from_dict(payload: Any) -> Optional[ClassificationResult]:
    """dict → ``ClassificationResult`` (inverso exacto de ``classification_to_dict``)."""
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise TypeError(f"classification serializada no es un dict: {type(payload)!r}")
    predict_raw = payload.get("predict_raw")
    return ClassificationResult(
        routing=_routing(payload.get("routing")),
        series=_series(payload.get("series")),
        predict_raw=copy.deepcopy(predict_raw) if isinstance(predict_raw, dict) else None,
    )


# ---------------------------------------------------------------------------
# AgentState <-> snapshot (envelope completo)
# ---------------------------------------------------------------------------

def state_to_snapshot(
    state: AgentState, *, meta: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """``AgentState`` (pre-data) → envelope serializable.

    ``meta.router_scores`` se agrega solo para lectura humana: es la @property
    derivada de ``RoutingSignals`` y ``snapshot_to_state`` la ignora.
    """
    classification = state.get("classification")
    snapshot_meta: Dict[str, Any] = dict(meta or {})
    scores = getattr(getattr(classification, "routing", None), "scores", None)
    if scores is not None:
        snapshot_meta.setdefault("router_scores", scores)

    history = state.get("conversation_history") or []
    return {
        "schema_version": SCHEMA_VERSION,
        "meta": snapshot_meta,
        "state": {
            "question": state.get("question", ""),
            "session_id": state.get("session_id", ""),
            "conversation_history": [dict(turn) for turn in history],
            "classification": classification_to_dict(classification),
            "route_decision": state.get("route_decision", ""),
        },
    }


def snapshot_to_state(snapshot: Dict[str, Any]) -> AgentState:
    """Envelope → ``AgentState`` listo para entrar al nodo data.

    ``AgentState`` es un ``TypedDict``: en runtime **es** un ``dict``, así que no
    hay nada que instanciar. El valor que retorna esta función es exactamente lo
    que el nodo ``data`` recibe del router — se lee igual (``state["question"]``,
    ``state.get("classification")``) y el type checker lo valida como tal.
    """
    version = snapshot.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(
            f"schema_version {version!r} no soportada (esperada {SCHEMA_VERSION}). "
            "Regenera la batería con `python -m qa.snapshots.capture`."
        )
    data = snapshot.get("state") or {}
    history = data.get("conversation_history") or []
    state: AgentState = {
        "question": data.get("question", ""),
        "session_id": data.get("session_id", ""),
        "conversation_history": [dict(turn) for turn in history],
        "classification": classification_from_dict(data.get("classification")),
        "route_decision": data.get("route_decision", ""),
    }
    return state


# ---------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------

def write_snapshot(path: Path, snapshot: Dict[str, Any]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )
    return path


def read_snapshot(path: Path) -> Dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_agent_state(path: Path) -> AgentState:
    """Atajo: archivo → ``AgentState``, listo para pasárselo al nodo data.

        from qa.snapshots import load_agent_state
        from orchestrator.graph.nodes.data import make_data_node

        state = load_agent_state("qa/snapshots/states/0001-....json")
        state["question"]                     # str
        state["classification"].series        # SeriesSignals
        make_data_node(None)(state, writer=None)
    """
    return snapshot_to_state(read_snapshot(path))


def states_dir() -> Path:
    """Carpeta de la batería versionada en el repo."""
    return Path(__file__).resolve().parent / "states"


def iter_snapshots(directory: Optional[Path] = None) -> Iterator[Tuple[Path, Dict[str, Any]]]:
    """Recorre la batería en orden de nombre, cediendo ``(path, snapshot)``."""
    target = Path(directory) if directory is not None else states_dir()
    if not target.is_dir():
        return
    for path in sorted(target.glob("*.json")):
        yield path, read_snapshot(path)


def load_states(directory: Optional[Path] = None) -> List[AgentState]:
    """Atajo: la batería completa ya rehidratada como ``AgentState``."""
    return [snapshot_to_state(snap) for _, snap in iter_snapshots(directory)]


__all__ = [
    "SCHEMA_VERSION",
    "STATE_KEYS",
    "AgentState",
    "load_agent_state",
    "classification_to_dict",
    "classification_from_dict",
    "state_to_snapshot",
    "snapshot_to_state",
    "write_snapshot",
    "read_snapshot",
    "states_dir",
    "iter_snapshots",
    "load_states",
]
