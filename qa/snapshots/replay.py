"""Reproduce el nodo DATA a partir de un snapshot, sin correr la cadena previa.

    uv run python -m qa.snapshots.replay --all --dry-run
    uv run python -m qa.snapshots.replay qa/snapshots/states/0002-cual-es-el-valor-del-pib.json

``--dry-run`` reemplaza ``stream_data_response`` por un stub que imprime el payload.
Así se ejercita el nodo **real y completo** —``_extract_entities_from_state``,
``apply_business_rules`` (CAT01…CAT20), ``_build_search_kwargs``,
``search_output_payloads``, ``_filter_series_by_entities``— sin llamar a OpenAI y
sin tocar funciones privadas. Es el modo útil para desarrollar sobre el nodo.

Requisitos: ``orchestrator/memory/data_store/`` poblado (está gitignored; se genera
con ``python -m orchestrator.catalog.ingest_series``). Sin ``--dry-run``, además
``OPENAI_API_KEY``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qa.automator._model import _load_dotenv_once  # noqa: E402
from qa.snapshots.codec import (  # noqa: E402
    read_snapshot,
    snapshot_to_state,
    states_dir,
)

_DRY_RUN_MARKER = "[dry-run] stream_data_response no se invocó."
_SEPARATOR = "—" * 78


# ---------------------------------------------------------------------------
# Stub del LLM
# ---------------------------------------------------------------------------

class _LLMStub:
    """Intercepta ``stream_data_response`` y guarda el payload que le llegó.

    Mismo mecanismo que ``OpenAICapture`` en ``qa/run_detail.py``: se monkeypatchea
    el símbolo tal como lo importó el nodo data, de modo que el nodo corre entero.
    """

    def __init__(self) -> None:
        self.payload: Optional[Dict[str, Any]] = None
        self._module: Any = None
        self._original: Any = None

    def install(self) -> None:
        import orchestrator.graph.nodes.data as data_module

        self._module = data_module
        self._original = data_module.stream_data_response

        def _stub(payload: Dict[str, Any]) -> Iterable[str]:
            self.payload = payload
            yield _DRY_RUN_MARKER

        data_module.stream_data_response = _stub

    def restore(self) -> None:
        if self._module is not None and self._original is not None:
            self._module.stream_data_response = self._original


# ---------------------------------------------------------------------------
# Impresión
# ---------------------------------------------------------------------------

def _dump(value: Any) -> str:
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except Exception:
        return str(value)


def _print_payload(payload: Dict[str, Any]) -> None:
    observations = payload.get("observations") or {}
    series = observations.get("series") or []

    print("  entidades post-reglas (ResolvedEntities):")
    print("    " + _dump(payload.get("entities")).replace("\n", "\n    "))
    print("  cuadro elegido:")
    print(f"    cuadro_name : {observations.get('cuadro_name')}")
    print(f"    frequency   : {observations.get('frequency')}")
    print(f"    source_url  : {observations.get('source_url')}")
    print(f"    series      : {len(series)}")
    for item in series[:5]:
        if isinstance(item, dict):
            print(f"      - {item.get('series_id')}  {item.get('long_title') or ''}".rstrip())
    if len(series) > 5:
        print(f"      … y {len(series) - 5} más")


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------

def replay(path: Path, *, dry_run: bool) -> Dict[str, Any]:
    """Corre el nodo data con el snapshot de ``path`` y devuelve su update de estado."""
    from orchestrator.graph.nodes.data import make_data_node

    snapshot = read_snapshot(path)
    state = snapshot_to_state(snapshot)

    stub = _LLMStub() if dry_run else None
    if stub is not None:
        stub.install()
    try:
        # `memory_adapter` está reservado y sin uso dentro del nodo: None basta.
        data_node = make_data_node(None)
        result = data_node(state, writer=None)
    finally:
        if stub is not None:
            stub.restore()

    print(_SEPARATOR)
    print(f"{path.name}")
    print(f"  pregunta       : {state.get('question')}")
    print(f"  route_decision : {state.get('route_decision')}")
    meta = snapshot.get("meta") or {}
    print(f"  capturado      : {meta.get('captured_at')} @ {meta.get('git_sha')}")

    if stub is not None:
        if stub.payload is None:
            print("  sin serie en catálogo → el nodo respondió con handle_no_series")
            print(f"  output: {str(result.get('output') or '')[:300]}")
        else:
            _print_payload(stub.payload)
    else:
        print("  respuesta:")
        print("    " + str(result.get("output") or "").replace("\n", "\n    "))

    return result


def _collect_paths(raw_paths: List[str], use_all: bool) -> List[Path]:
    paths: List[Path] = []
    if use_all:
        paths.extend(sorted(states_dir().glob("*.json")))
    for raw in raw_paths:
        candidate = Path(raw)
        if candidate.is_dir():
            paths.extend(sorted(candidate.glob("*.json")))
        else:
            paths.append(candidate)
    # dedupe conservando orden
    seen: set[Path] = set()
    unique: List[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(path)
    return unique


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", help="snapshots .json (o carpetas)")
    parser.add_argument("--all", action="store_true", help="toda la batería de qa/snapshots/states")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="no llama a OpenAI: imprime el payload que el nodo le habría mandado",
    )
    args = parser.parse_args(argv)

    _load_dotenv_once()
    if args.dry_run:
        # El nodo importa el stack de respuesta al cargarse; con el stub puesto
        # ninguna de estas credenciales se usa, pero deben existir.
        os.environ.setdefault("OPENAI_API_KEY", "sk-dry-run")
        os.environ.setdefault("PREDICT_URL", "http://stub.invalid/predict")
    elif not (os.getenv("OPENAI_API_KEY") or os.getenv("AZURE_OPENAI_API_KEY")):
        # `config.py` deriva OPENAI_API_KEY de las vars de Azure cuando USE_AZURE.
        parser.error(
            "sin credenciales de OpenAI (OPENAI_API_KEY ni AZURE_OPENAI_API_KEY): "
            "usa --dry-run o configúralas."
        )

    paths = _collect_paths(args.paths, args.all)
    if not paths:
        parser.error(
            "sin snapshots: pasa rutas o usa --all "
            "(si la batería está vacía, corre `python -m qa.snapshots.capture`)."
        )

    missing = [path for path in paths if not path.is_file()]
    if missing:
        parser.error("no existen: " + ", ".join(str(path) for path in missing))

    data_store = ROOT / "orchestrator" / "memory" / "data_store"
    if not (data_store.is_dir() and any(data_store.glob("*.json"))):
        print(
            f"AVISO: {data_store} está vacío o no existe — el nodo no encontrará "
            "ninguna serie y todo caerá en handle_no_series.\n"
            "Genéralo con: python -m orchestrator.catalog.ingest_series "
            "--catalog orchestrator/catalog/catalog.json "
            "--output orchestrator/memory/data_store\n",
            file=sys.stderr,
        )

    for path in paths:
        replay(path, dry_run=args.dry_run)
    print(_SEPARATOR)
    print(f"{len(paths)} snapshot(s) reproducido(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
