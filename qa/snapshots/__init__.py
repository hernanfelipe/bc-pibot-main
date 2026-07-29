"""Batería de ``AgentState`` congelados justo antes del nodo DATA.

Permite desarrollar sobre el nodo ``data`` sin levantar la cadena previa
(``ingest → classify → router``), que exige la intent-api, Postgres y Redis.

    from qa.snapshots import load_states, snapshot_to_state

CLIs: ``python -m qa.snapshots.capture`` (regenera) y
``python -m qa.snapshots.replay`` (reproduce). Ver ``qa/snapshots/README.md``.
"""

from .codec import (  # noqa: F401
    SCHEMA_VERSION,
    STATE_KEYS,
    AgentState,
    classification_from_dict,
    classification_to_dict,
    iter_snapshots,
    load_agent_state,
    load_states,
    read_snapshot,
    snapshot_to_state,
    state_to_snapshot,
    states_dir,
    write_snapshot,
)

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
