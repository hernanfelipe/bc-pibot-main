"""Valida orchestrator/catalog/analyses.json contra el data_store.

Para cada análisis verifica que ``cuadro_id`` exista en algún JSON del data_store,
que cada ``series_id`` exista en ese cuadro, que ``default_spec`` sea un PlotSpec
válido (sin series) y que haya ``notes_source``. Sale con código 1 si algo falla.

Uso:
    python tools/validate_analyses.py [--data-store orchestrator/memory/data_store]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Set

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _index_data_store(data_store: Path) -> Dict[str, Set[str]]:
    """cuadro_id -> series_id presentes (unión de todas las frecuencias)."""
    index: Dict[str, Set[str]] = {}
    for path in sorted(data_store.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cid = payload.get("cuadro_id")
        if not cid:
            continue
        ids = index.setdefault(cid, set())
        for series in payload.get("series") or []:
            if isinstance(series, dict) and series.get("series_id"):
                ids.add(series["series_id"])
    return index


def validate(data_store: Path) -> List[str]:
    from orchestrator.catalog.sync import load_analyses
    from orchestrator.data.view import ChartMeta

    errors: List[str] = []
    index = _index_data_store(data_store)
    if not index:
        return [f"data_store vacío o inexistente: {data_store}"]
    seen: Set[str] = set()
    for analysis in load_analyses():
        aid = analysis.get("id") or "<sin id>"
        if aid in seen:
            errors.append(f"{aid}: id duplicado")
        seen.add(aid)
        cid = analysis.get("cuadro_id")
        if cid not in index:
            errors.append(f"{aid}: cuadro_id no existe en el data_store: {cid}")
            continue
        for sid in (analysis.get("series") or {}):
            if sid not in index[cid]:
                errors.append(f"{aid}: series_id {sid} no está en el cuadro {cid}")
        if not analysis.get("notes_source"):
            errors.append(f"{aid}: falta notes_source")
        spec = analysis.get("default_spec") or {}
        try:
            ChartMeta.model_validate(spec.get("chart") or {})
            if spec.get("frequency") not in ("M", "T", "A"):
                raise ValueError("frequency debe ser M, T o A")
            if spec.get("metric", "value") not in ("value", "yoy_pct", "pct"):
                raise ValueError("metric inválida")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{aid}: default_spec inválida: {exc}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-store", default=str(ROOT / "orchestrator" / "memory" / "data_store"))
    args = parser.parse_args()
    errors = validate(Path(args.data_store))
    if errors:
        print("analyses.json: ERRORES")
        for err in errors:
            print(f"  - {err}")
        return 1
    from orchestrator.catalog.sync import load_analyses

    print(f"analyses.json OK: {len(load_analyses())} análisis validados contra {args.data_store}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
