"""Re-fetch the aggregate IMACEC series and inject it into the three
``imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas``
cuadro JSONs that are missing it.

Root cause: durante la ingesta del 2026-04-27 la API BDE no devolvió
observaciones para ``F032.IMC.IND.Z.Z.EP18.Z.Z.0.M`` y la serie agregada
quedó fuera de los cuadros M/T/A correspondientes. Con el agregado ausente,
``_pick_level_target_series`` no encuentra ``short_title == 'imacec'`` y la
respuesta del LLM termina seleccionando ``A costo de factores`` (ICF), lo
que produce el bug visible en producción.

Este script:
  1. Llama a ``BDEClient.fetch_series`` para la serie agregada mensual.
  2. Construye el bloque ``data`` (M/T/A) con tasas derivadas.
  3. Inserta la serie como primer elemento (``Imacec``) en los 3 cuadros.
  4. Recalcula ``latest_available`` y ``cuadro_summaries`` para mantener
     consistencia con el resto del cuadro.

Uso:
    uv run python scripts/fix_imacec_aggregate.py

Contains AI-generated edits.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from datetime import datetime, timezone

from orchestrator.api.bde_client import BDEClient  # noqa: E402
from orchestrator.catalog.ingest_series import (  # noqa: E402
    _convert_block_to_records,
    build_cuadro_summaries,
    build_series_output,
)

AGGREGATE_SERIES = {
    "id": "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M",
    "short_title": "Imacec",
    "long_title": "IMACEC",
    "classification": {"indicator": "imacec"},
}

CUADROS = [
    "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_M.json",
    "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_T.json",
    "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_A.json",
]
DATA_STORE = ROOT / "orchestrator" / "memory" / "data_store"


def main() -> int:
    client = BDEClient()
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    print(f"Fetching aggregate IMACEC series {AGGREGATE_SERIES['id']}...")
    series_out = build_series_output(AGGREGATE_SERIES, client, fetched_at)
    if not series_out:
        print("ERROR: BDE returned no observations for the aggregate IMACEC series.")
        return 1

    # Convert parallel-array blocks to records (same shape as cuadro JSON).
    for _freq, block in series_out["data"].items():
        _convert_block_to_records(block)
    series_out.pop("ingestion", None)

    available_freqs = set(series_out["data"].keys())
    print(f"  data ready for frequencies: {sorted(available_freqs)}")

    for fname in CUADROS:
        path = DATA_STORE / fname
        if not path.exists():
            print(f"  SKIP (missing file): {fname}")
            continue

        cuadro = json.loads(path.read_text(encoding="utf-8"))
        existing_ids = {s.get("series_id") for s in (cuadro.get("series") or [])}
        if AGGREGATE_SERIES["id"] in existing_ids:
            print(f"  OK already present: {fname}")
            continue

        cuadro_freq = str(cuadro.get("frequency") or "").upper()
        if cuadro_freq not in available_freqs:
            print(f"  SKIP {fname}: cuadro freq {cuadro_freq!r} not in series data {sorted(available_freqs)}")
            continue

        # Build a per-frequency view of the aggregate series mirroring the
        # split_by_frequency layout already used for other entries.
        agg_for_cuadro = {
            "series_id": series_out["series_id"],
            "short_title": series_out["short_title"],
            "long_title": series_out["long_title"],
            "classification_series": series_out.get("classification_series", {}),
            "series_freq": series_out["series_freq"],
            "aggregation_rule": series_out.get("aggregation_rule"),
            "is_contribution": series_out.get("is_contribution", False),
            "derived_rates_enabled": series_out.get("derived_rates_enabled", True),
            "data": {cuadro_freq: series_out["data"][cuadro_freq]},
            "latest_snapshot": {
                cuadro_freq: series_out.get("latest_snapshot", {}).get(cuadro_freq, {})
            },
            "extrema": {
                cuadro_freq: series_out.get("extrema", {}).get(cuadro_freq, {})
            },
        }

        # Insert as first series so deterministic pickers find it before sectors.
        new_series = [agg_for_cuadro] + list(cuadro.get("series") or [])
        cuadro["series"] = new_series

        # Refresh latest_available for this cuadro frequency.
        latest = cuadro.get("latest_available") or {}
        agg_records = agg_for_cuadro["data"][cuadro_freq].get("records") or []
        if agg_records:
            agg_latest = agg_records[-1].get("period")
            current = latest.get(cuadro_freq)
            if agg_latest and (not current or agg_latest > current):
                latest[cuadro_freq] = agg_latest
        cuadro["latest_available"] = latest

        # Rebuild cuadro_summaries with the aggregate included so rankings
        # contain the IMACEC total. We re-create the parallel-arrays view
        # expected by build_cuadro_summaries from the records.
        rebuilt_inputs = []
        for s in cuadro["series"]:
            block = (s.get("data") or {}).get(cuadro_freq) or {}
            records = block.get("records") or []
            rebuilt_inputs.append({
                "series_id": s.get("series_id"),
                "data": {
                    cuadro_freq: {
                        "periods": [r.get("period") for r in records],
                        "value": [r.get("value") for r in records],
                        "pct": [r.get("pct") for r in records],
                        "yoy_pct": [r.get("yoy_pct") for r in records],
                    }
                },
            })
        cuadro["cuadro_summaries"] = build_cuadro_summaries(rebuilt_inputs)

        path.write_text(json.dumps(cuadro, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  PATCHED: {fname} (now {len(new_series)} series)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
