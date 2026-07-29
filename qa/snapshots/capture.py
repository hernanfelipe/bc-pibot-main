"""Captura la batería de ``AgentState`` justo antes del nodo DATA.

Corre el grafo real y **corta el stream apenas responde el nodo ``router``**: el
generador se cierra y ``data`` nunca llega a ejecutarse. Por eso la captura no
gasta tokens de OpenAI ni necesita el ``data_store`` poblado — solo la intent-api
arriba (``PREDICT_URL``).

Uso:
    uv run python -m qa.snapshots.capture
    uv run python -m qa.snapshots.capture --questions qa/questions.txt --all
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import unicodedata
import uuid
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qa.automator._model import _load_dotenv_once  # noqa: E402
from qa.snapshots.codec import state_to_snapshot, states_dir, write_snapshot  # noqa: E402

# Nodo tras el cual el estado ya es la entrada exacta del nodo data.
_CUT_NODE = "router"
_DATA_ROUTE = "data"


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _slug(text: str, max_len: int = 100) -> str:
    """Nombre de archivo legible. El corte es generoso a propósito: las preguntas
    del corpus se distinguen recién en la cola ("…de la region de arica")."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    plain = re.sub(r"[^A-Za-z0-9]+", "-", plain).strip("-").lower()
    return plain[:max_len].rstrip("-") or "pregunta"


def _git_sha() -> Optional[str]:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return None
    return completed.stdout.strip() or None


def _build_meta() -> Dict[str, Any]:
    """Procedencia del snapshot: sin esto no se sabe contra qué modelo se capturó."""
    return {
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_sha": _git_sha(),
        "predict_url": os.getenv("PREDICT_URL"),
    }


def read_questions(path: Path) -> List[str]:
    """Preguntas del corpus, sin vacías ni duplicados exactos (normalizando espacios)."""
    seen: set[str] = set()
    questions: List[str] = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        question = " ".join(raw.split())
        if not question:
            continue
        key = question.lower()
        if key in seen:
            continue
        seen.add(key)
        questions.append(question)
    return questions


# ---------------------------------------------------------------------------
# Captura
# ---------------------------------------------------------------------------

def capture_state(graph: Any, question: str, session_id: str) -> Dict[str, Any]:
    """Corre ingest → classify → router y devuelve el estado acumulado.

    Mismo patrón de acumulación que ``qa/automator/graph_runner.py`` y ``qa/qa.py``:
    ``stream_mode="updates"`` entrega el delta de cada nodo y se aplica sobre el
    estado corriente. La diferencia está en el ``break``: al ver el update de
    ``router`` se cierra el generador, así que la rama terminal nunca corre.
    """
    state: Dict[str, Any] = {"question": question, "session_id": session_id}
    current: Dict[str, Any] = dict(state)
    config = {
        "configurable": {
            "thread_id": session_id,
            "checkpoint_ns": os.getenv("LANGGRAPH_CHECKPOINT_NS", "memory"),
        },
    }

    stream = graph.stream(state, config=config, stream_mode="updates")
    try:
        for event in stream:
            if not isinstance(event, dict):
                continue
            reached_cut = False
            for node_name, delta in event.items():
                if isinstance(delta, dict):
                    current.update(delta)
                if node_name == _CUT_NODE:
                    reached_cut = True
            if reached_cut:
                break
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()

    return current


def _normalize_identity(state: Dict[str, Any], index: int) -> Dict[str, Any]:
    """Fija la identidad del fixture para que sea determinístico y sin PII.

    La corrida usa un ``session_id`` único por proceso para que la memoria de
    Postgres no arrastre turnos entre preguntas; el archivo se escribe con un id
    estable y sin historia. Es seguro: el nodo data solo lee ``question`` y
    ``classification`` — pero ambos campos se conservan en el JSON porque el
    entregable es un ``AgentState`` completo, y un feature futuro (followups) sí
    podría leerlos.
    """
    normalized = dict(state)
    normalized["session_id"] = f"snapshot-{index:04d}"
    normalized["conversation_history"] = []
    return normalized


def capture_all(
    questions: List[str],
    out_dir: Path,
    *,
    keep_all_routes: bool = False,
) -> Tuple[List[Path], List[Tuple[str, str]]]:
    """Captura el corpus completo. Devuelve ``(escritos, descartados)``."""
    from orchestrator.graph.agent_graph import build_graph

    try:
        graph = build_graph()
    except RuntimeError as exc:
        if "REQUIRE_PG_MEMORY" in str(exc):
            raise RuntimeError(
                f"{exc}\n\nLa captura no necesita Postgres: vuelve a correr con "
                "--no-memory (la historia se normaliza a [] igual)."
            ) from exc
        raise
    meta = _build_meta()
    run_id = uuid.uuid4().hex[:8]

    written: List[Path] = []
    skipped: List[Tuple[str, str]] = []

    for index, question in enumerate(questions, start=1):
        session_id = f"capture-{run_id}-{index:04d}"
        try:
            state = capture_state(graph, question, session_id)
        except Exception as exc:  # pragma: no cover - depende de servicios vivos
            skipped.append((question, f"ERROR {type(exc).__name__}: {exc}"))
            print(f"  [{index:04d}] ERROR  {question!r} -> {type(exc).__name__}: {exc}")
            continue

        route = str(state.get("route_decision") or "")
        if route != _DATA_ROUTE and not keep_all_routes:
            skipped.append((question, route or "sin route_decision"))
            print(f"  [{index:04d}] skip   {route or '?':<18} {question!r}")
            continue

        snapshot = state_to_snapshot(_normalize_identity(state, index), meta=meta)
        path = write_snapshot(out_dir / f"{index:04d}-{_slug(question)}.json", snapshot)
        written.append(path)
        print(f"  [{index:04d}] ok     {route:<18} {path.name}")

    return written, skipped


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--questions",
        default=str(ROOT / "qa" / "questions.txt"),
        help="corpus de preguntas, una por línea (default: qa/questions.txt)",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="carpeta destino (default: qa/snapshots/states)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="conserva también las preguntas que NO rutean a data (las 6 rutas)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="captura solo las primeras N preguntas (0 = todas)",
    )
    parser.add_argument(
        "--no-clean",
        action="store_true",
        help="no borra los .json previos de la carpeta destino antes de capturar",
    )
    parser.add_argument(
        "--no-memory",
        action="store_true",
        help=(
            "fuerza REQUIRE_PG_MEMORY=0 para capturar sin Postgres. El fixture no "
            "cambia: la historia se normaliza a [] de todos modos."
        ),
    )
    args = parser.parse_args(argv)

    _load_dotenv_once()
    if args.no_memory:
        os.environ["REQUIRE_PG_MEMORY"] = "0"
        print("--no-memory: el grafo usará el adaptador de memoria en proceso.")
    if not os.getenv("PREDICT_URL"):
        parser.error(
            "PREDICT_URL no está definido: la captura necesita la intent-api arriba "
            "(la clasificación no se puede stubbear sin falsear el fixture)."
        )

    questions_path = Path(args.questions)
    if not questions_path.is_file():
        parser.error(f"no existe el corpus: {questions_path}")

    questions = read_questions(questions_path)
    if args.limit > 0:
        questions = questions[: args.limit]
    if not questions:
        parser.error(f"corpus vacío: {questions_path}")

    out_dir = Path(args.out) if args.out else states_dir()
    out_dir.mkdir(parents=True, exist_ok=True)

    if not args.no_clean:
        stale = sorted(out_dir.glob("*.json"))
        for path in stale:
            path.unlink()
        if stale:
            print(f"Batería previa borrada: {len(stale)} archivo(s) en {out_dir}")

    print(f"Corpus:  {questions_path}  ({len(questions)} preguntas)")
    print(f"Destino: {out_dir}")
    print(f"Intent-api: {os.getenv('PREDICT_URL')}\n")

    written, skipped = capture_all(questions, out_dir, keep_all_routes=args.all)

    print(f"\nEscritos: {len(written)}   Descartados: {len(skipped)}")
    if skipped:
        print("Preguntas sin snapshot (no rutean a data):")
        for question, reason in skipped:
            print(f"  - [{reason}] {question}")
    if not written:
        print("\nNingún snapshot escrito.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    warnings.filterwarnings("ignore")
    raise SystemExit(main())
