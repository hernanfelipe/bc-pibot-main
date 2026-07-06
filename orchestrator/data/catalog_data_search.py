"""
catalog_data_search.py
======================
Busca payloads de cuadros BDE por clasificacion, retornando los payloads
completos que hacen match. Los payloads viven en la tabla Postgres
``timeseries_data`` (poblada por bc-pibot-db-main/load_timeseries.py); se
mantiene un cache en memoria con TTL para evitar una query por request.

Uso (debug local sobre un directorio de JSON legacy):
    python catalog_data_search.py --output orchestrator/memory/data_store --indicator pib --region nuble
    python catalog_data_search.py --output orchestrator/memory/data_store --indicator imacec --seasonality sa --frequency m
    python catalog_data_search.py --output orchestrator/memory/data_store --indicator pib --price enc --first
"""

import argparse
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = float(os.getenv("TIMESERIES_CACHE_TTL_SECONDS", "300"))

_pg_cache_lock = threading.Lock()
_pg_cache_payloads: List[Dict[str, Any]] = []
_pg_cache_loaded_at: float = 0.0


def _normalize_frequency(freq: str) -> str:
    """Normaliza frecuencia (m/q/a o M/T/A) a M/T/A."""
    if not freq:
        return ""
    f = str(freq).strip().upper()
    if f == "Q":
        return "T"
    return f


def _match_value(payload_value: Any, search_value: Any) -> bool:
    """Evalua si search_value hace match con payload_value.

    - payload_value es lista -> match si search_value esta contenido.
    - payload_value es escalar -> match si son iguales.
    """
    if isinstance(payload_value, list):
        return search_value in payload_value
    return payload_value == search_value


def _payload_matches(payload: Dict[str, Any], wanted_freq: str, wanted_region: Optional[str], filters: Dict[str, Any]) -> bool:
    """Evalua si un payload de cuadro hace match con los filtros de clasificacion."""
    if wanted_freq:
        payload_freq = str(payload.get("frequency", "")).upper()
        if payload_freq != wanted_freq:
            return False

    cls = payload.get("classification", {})
    for key, search_value in filters.items():
        cls_value = cls.get(key)
        if key == "hist" and cls_value is None and search_value == 0:
            # En cuadros no históricos el campo puede no existir;
            # para filtrado, tratar ausencia como hist=0.
            cls_value = 0
        if cls_value is None:
            return False
        if not _match_value(cls_value, search_value):
            return False

    if wanted_region:
        if cls.get("region") and _match_value(cls["region"], wanted_region):
            return True
        series_match = any(
            s.get("classification_series", {}).get("region") == wanted_region
            for s in payload.get("series", [])
        )
        if not series_match:
            return False

    return True


def _split_search_kwargs(kwargs: Dict[str, Any]) -> tuple[str, Optional[str], Dict[str, Any]]:
    """Separa frequency/region (campos especiales) del resto de filtros de classification."""
    kwargs = dict(kwargs)
    # Caso especial: region implica has_region=1
    if "region" in kwargs and "has_region" not in kwargs:
        kwargs["has_region"] = 1
    wanted_region = kwargs.pop("region", None)
    wanted_freq = _normalize_frequency(kwargs.pop("frequency", "") or "")
    return wanted_freq, wanted_region, kwargs


def search_output_payloads(
    output_dir: str,
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    """Busca payloads en un directorio de JSON (legacy/debug) por classification + frequency."""
    if not kwargs:
        return []

    wanted_freq, wanted_region, filters = _split_search_kwargs(kwargs)

    out_path = Path(output_dir)
    if not out_path.exists():
        raise FileNotFoundError(f"No existe directorio de output: {output_dir}")

    matches: List[Dict[str, Any]] = []
    for fp in sorted(out_path.glob("*.json")):
        with fp.open("r", encoding="utf-8") as f:
            payload = json.load(f)

        if not _payload_matches(payload, wanted_freq, wanted_region, filters):
            continue

        matches.append(
            {
                "file_path": str(fp),
                "cuadro_name": payload.get("cuadro_name", ""),
                "frequency": payload.get("frequency", ""),
                "classification": payload.get("classification", {}),
                "payload": payload,
            }
        )

    return matches


def _fetch_payloads_from_pg(pg_dsn: str) -> List[Dict[str, Any]]:
    """Lee todas las filas de ``timeseries_data`` y retorna la lista de payloads JSON."""
    import psycopg

    payloads: List[Dict[str, Any]] = []
    with psycopg.connect(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT data FROM timeseries_data")
            for (data,) in cur.fetchall():
                if isinstance(data, dict):
                    payloads.append(data)
    return payloads


def _load_cached_payloads(pg_dsn: str) -> List[Dict[str, Any]]:
    """Retorna los payloads de ``timeseries_data``, refrescando el cache cada
    ``TIMESERIES_CACHE_TTL_SECONDS`` (default 300s) para reflejar nuevas corridas
    de bc-pibot-db-main/load_timeseries.py sin reiniciar el backend."""
    global _pg_cache_payloads, _pg_cache_loaded_at

    now = time.monotonic()
    with _pg_cache_lock:
        if _pg_cache_payloads and (now - _pg_cache_loaded_at) < _CACHE_TTL_SECONDS:
            return _pg_cache_payloads
        try:
            fresh = _fetch_payloads_from_pg(pg_dsn)
        except Exception:
            logger.exception("[CATALOG_SEARCH] Error cargando timeseries_data desde Postgres")
            if _pg_cache_payloads:
                return _pg_cache_payloads
            raise
        _pg_cache_payloads = fresh
        _pg_cache_loaded_at = now
        logger.info("[CATALOG_SEARCH] timeseries_data cache refrescado (%d cuadros)", len(fresh))
        return _pg_cache_payloads


def search_output_payloads_pg(
    pg_dsn: str,
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    """Busca payloads de cuadros en la tabla Postgres ``timeseries_data``."""
    if not kwargs:
        return []

    wanted_freq, wanted_region, filters = _split_search_kwargs(kwargs)
    payloads = _load_cached_payloads(pg_dsn)

    matches: List[Dict[str, Any]] = []
    for payload in payloads:
        if not _payload_matches(payload, wanted_freq, wanted_region, filters):
            continue
        matches.append(
            {
                "cuadro_id": payload.get("cuadro_id", ""),
                "cuadro_name": payload.get("cuadro_name", ""),
                "frequency": payload.get("frequency", ""),
                "classification": payload.get("classification", {}),
                "payload": payload,
            }
        )

    return matches


def _build_kwargs(args: argparse.Namespace) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    for field in [
        "indicator",
        "calc_mode",
        "seasonality",
        "frequency",
        "price",
        "has_activity",
        "has_region",
        "has_investment",
        "region",
        "hist",
    ]:
        val = getattr(args, field, None)
        if val is not None:
            kwargs[field] = val
    return kwargs


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Busca payloads JSON en output/ que hagan match con filtros "
            "de clasificacion del catalogo"
        )
    )
    parser.add_argument("--output", default="output", help="Directorio con JSON de salida (data_store)")

    parser.add_argument("--indicator", help="imacec | pib")
    parser.add_argument("--calc-mode", dest="calc_mode", help="original | prev_period | yoy | contribution | share")
    parser.add_argument("--seasonality", help="nsa | sa")
    parser.add_argument("--frequency", help="m | q | a")
    parser.add_argument("--price", help="enc | co")
    parser.add_argument("--has-activity", dest="has_activity", type=int, choices=[0, 1])
    parser.add_argument("--has-region", dest="has_region", type=int, choices=[0, 1])
    parser.add_argument("--has-investment", dest="has_investment", type=int, choices=[0, 1])
    parser.add_argument("--region", help="Ej: nuble, metropolitana, tarapaca")
    parser.add_argument("--hist", type=int, choices=[0, 1])

    parser.add_argument(
        "--first",
        action="store_true",
        help="Retorna solo el primer payload encontrado",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Muestra solo resumen (sin payload completo)",
    )

    args = parser.parse_args()

    kwargs = _build_kwargs(args)
    if not kwargs:
        parser.error("Debe proporcionar al menos un parametro de clasificacion.")

    matches = search_output_payloads(args.output, **kwargs)

    print(f"\n{'=' * 70}")
    print(f"Busqueda: {kwargs}")
    print(f"JSON output encontrados: {len(matches)}")
    print(f"{'=' * 70}\n")

    if not matches:
        return

    if args.summary:
        data = [
            {
                "file_path": m["file_path"],
                "cuadro_name": m["cuadro_name"],
                "frequency": m["frequency"],
                "classification": m["classification"],
            }
            for m in matches
        ]
    elif args.first:
        data = matches[0]["payload"]
    else:
        data = [m["payload"] for m in matches]

    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
