"""
ingest_series.py
================
Lee catalog.json, obtiene observaciones de la API BDE vía BDEClient,
computa métricas derivadas (pct, yoy, delta, acceleration, direction, extrema, rankings),
agrega por suma (M→T→A, T→A) y guarda un JSON legible por cuadro en output/.

Uso:
    python ingest_series.py [--catalog catalog.json] [--output output]
                            [--group imacec,pib,pib_regional,otros] [--freq M,T,A] [--workers 8]

Sin --group/--freq hace la carga full. La descarga es paralela (SYNC_WORKERS)
y cada serie se baja una sola vez aunque aparezca en varios cuadros.

Requiere variables de entorno BDE_USER y BDE_PASS (o archivo .env).
"""

import json
import logging
import os
import re
import math
import time
import unicodedata
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from dotenv import load_dotenv

try:
    from orchestrator.api.bde_client import BDEClient
except ImportError:
    from bde_client import BDEClient

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

ROUND_DIGITS = 6
PIPELINE_VERSION = "v1.0.0"

# Keys whose arrays should be rendered inline (one line)
INLINE_ARRAY_KEYS: set[str] = set()

# Keys whose list items (dicts) should each be rendered on a single line
FLAT_RECORD_KEYS = {"records"}

# Fields to include in period-by-period records
_RECORD_FIELDS = ["value", "pct", "yoy_pct", "delta_abs", "yoy_delta_abs",
                  "acceleration_pct", "acceleration_yoy"]

# Fields dropped from output (not useful for LLM and consume tokens)
_DROP_FIELDS = {"comparable_prev_period", "comparable_yoy_period",
                "direction_pct", "direction_yoy"}


class CompactJSONEncoder(json.JSONEncoder):
    """Encoder que pone arrays de datos y dicts simples en una sola línea."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._indent_str = " " * self.indent if self.indent else ""

    def encode(self, o):
        return self._encode(o, level=0)

    # ------------------------------------------------------------------
    def _encode(self, o, level):
        indent = self._indent_str * level
        indent1 = self._indent_str * (level + 1)

        if isinstance(o, dict):
            if not o:
                return "{}"
            # Simple flat dict? (all values are scalars)
            if all(isinstance(v, (str, int, float, bool, type(None))) for v in o.values()):
                inner = ", ".join(
                    f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}"
                    for k, v in o.items()
                )
                one_line = "{" + inner + "}"
                if len(one_line) <= 120:
                    return one_line
            # Normal indented dict
            items = []
            for k, v in o.items():
                encoded_v = self._encode_value(k, v, level + 1)
                items.append(f"{indent1}{json.dumps(k, ensure_ascii=False)}: {encoded_v}")
            return "{\n" + ",\n".join(items) + f"\n{indent}}}"

        if isinstance(o, list):
            return self._encode_list(o, level)

        return json.dumps(o, ensure_ascii=False)

    # ------------------------------------------------------------------
    def _encode_value(self, key, v, level):
        """Encode a dict value; inline arrays for known data keys."""
        if isinstance(v, list) and key in INLINE_ARRAY_KEYS:
            return self._flat_list(v)
        if isinstance(v, list) and key in FLAT_RECORD_KEYS:
            return self._encode_flat_record_list(v, level)
        return self._encode(v, level)

    # ------------------------------------------------------------------
    def _encode_flat_record_list(self, lst, level):
        """Render a list of flat dicts, each on a single line."""
        if not lst:
            return "[]"
        indent1 = self._indent_str * (level + 1)
        indent = self._indent_str * level
        items = []
        for item in lst:
            if isinstance(item, dict):
                inner = ", ".join(
                    f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}"
                    for k, v in item.items()
                )
                items.append(f"{indent1}{{{inner}}}")
            else:
                items.append(f"{indent1}{json.dumps(item, ensure_ascii=False)}")
        return "[\n" + ",\n".join(items) + f"\n{indent}]"

    # ------------------------------------------------------------------
    @staticmethod
    def _flat_list(lst):
        """Render any list on a single line."""
        parts = [json.dumps(x, ensure_ascii=False) for x in lst]
        return "[" + ", ".join(parts) + "]"

    # ------------------------------------------------------------------
    def _encode_list(self, lst, level):
        if not lst:
            return "[]"
        # List of scalars → one line if short enough
        if all(isinstance(x, (str, int, float, bool, type(None))) for x in lst):
            one_line = self._flat_list(lst)
            if len(one_line) <= 120:
                return one_line
        # List of objects → one per line
        indent1 = self._indent_str * (level + 1)
        indent = self._indent_str * level
        items = [f"{indent1}{self._encode(x, level + 1)}" for x in lst]
        return "[\n" + ",\n".join(items) + f"\n{indent}]"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def slugify(text: str) -> str:
    """Convierte texto a slug ASCII: minúsculas, sin acentos, underscores."""
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    text = text.strip("_")
    return text


def rnd(v: Optional[float]) -> Optional[float]:
    """Redondea a ROUND_DIGITS, None-safe, preservando cifras significativas.

    Para |v| >= 1 redondea a ROUND_DIGITS DECIMALES (comportamiento histórico).

    Para |v| < 1 redondea a ROUND_DIGITS CIFRAS SIGNIFICATIVAS. Los niveles de
    las series históricas de 1960 son diminutos (p.ej. FBCF 1960 =
    0.000697655101201681 miles de millones de pesos): redondearlos a 6 decimales
    los dejaba en 0.000698, y como las variaciones se derivan del valor ya
    almacenado (ver ``parse_observations`` → ``compute_derived``), esa pérdida
    de precisión desplazaba el yoy en ±0,1 pp respecto de la BDE
    (FBCF 1961: 16,0 en vez de 16,1). Con cifras significativas el yoy coincide
    exactamente con el cuadro publicado.

    Valores >= 1 (la inmensa mayoría del catálogo) no cambian.
    """
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return None
    if v == 0:
        return 0.0
    if abs(v) < 1:
        exponent = math.floor(math.log10(abs(v)))
        return round(v, ROUND_DIGITS - exponent - 1)
    return round(v, ROUND_DIGITS)


def safe_pct(cur: float, prev: float) -> Optional[float]:
    """Calcula (cur/prev - 1) * 100 de forma segura."""
    if prev == 0 or prev is None:
        return None
    return (cur / prev - 1.0) * 100.0


def direction(val: Optional[float]) -> Optional[str]:
    if val is None:
        return None
    if val > 0:
        return "up"
    if val < 0:
        return "down"
    return "flat"


# ---------------------------------------------------------------------------
# Catalog loading
# ---------------------------------------------------------------------------

def load_catalog(catalog_path: str) -> Dict[str, Any]:
    with open(catalog_path, "r", encoding="utf-8") as f:
        return json.load(f)


def is_contribution(classification: Dict) -> bool:
    cm = classification.get("calc_mode")
    if isinstance(cm, str):
        return cm == "contribution"
    if isinstance(cm, list):
        return "contribution" in cm
    return False


def is_share(classification: Dict) -> bool:
    cm = classification.get("calc_mode")
    if isinstance(cm, str):
        return cm == "share"
    if isinstance(cm, list):
        return "share" in cm
    return False


def should_skip_cuadro(cuadro_name: str, cuadro_data: Dict) -> Tuple[bool, str]:
    """Retorna (skip, reason)."""
    cls = cuadro_data.get("classification", {})
    series = cuadro_data.get("series", [])
    if not series:
        return True, "empty_series"
    return False, ""


# ---------------------------------------------------------------------------
# Frequency / period helpers
# ---------------------------------------------------------------------------

FREQ_MAP = {"M": "M", "T": "T", "A": "A"}
MONTH_TO_QUARTER = {1: 1, 2: 1, 3: 1, 4: 2, 5: 2, 6: 2,
                    7: 3, 8: 3, 9: 3, 10: 4, 11: 4, 12: 4}


def detect_frequency(series_id: str) -> str:
    """Extrae frecuencia del último carácter del series_id."""
    last = series_id.rsplit(".", 1)[-1]
    return FREQ_MAP.get(last, "T")  # default T si no se reconoce


def parse_date_string(date_str: str) -> Tuple[int, int, int]:
    """Parsea 'DD-MM-YYYY' -> (day, month, year)."""
    parts = date_str.split("-")
    return int(parts[0]), int(parts[1]), int(parts[2])


def make_period_id(date_str: str, freq: str) -> str:
    """Convierte date_str BDE a period_id normalizado."""
    _, month, year = parse_date_string(date_str)
    if freq == "M":
        return f"{year}-{month:02d}"
    elif freq == "T":
        q = MONTH_TO_QUARTER[month]
        return f"{year}-Q{q}"
    else:  # A
        return str(year)


def period_year(period_id: str) -> int:
    return int(period_id[:4])


def period_quarter(period_id: str) -> int:
    """Extrae el trimestre de un period_id tipo '1996-Q1'."""
    return int(period_id[-1])


def period_month(period_id: str) -> int:
    """Extrae el mes de un period_id tipo '1996-01'."""
    return int(period_id.split("-")[1])


# ---------------------------------------------------------------------------
# Data computation
# ---------------------------------------------------------------------------

def compute_derived(periods: List[str], values: List[float], freq: str) -> Dict[str, List]:
    """Calcula todas las métricas derivadas para un bloque de datos."""
    n = len(values)
    k_yoy = {"M": 12, "T": 4, "A": 1}[freq]

    pct = []
    yoy_pct = []
    delta_abs = []
    yoy_delta_abs = []
    direction_pct = []
    direction_yoy = []
    acceleration_pct_list = []
    acceleration_yoy_list = []
    comparable_prev = []
    comparable_yoy = []

    for i in range(n):
        # pct vs previous
        if i >= 1 and values[i - 1] is not None and values[i] is not None:
            p = safe_pct(values[i], values[i - 1])
            d = values[i] - values[i - 1]
        else:
            p = None
            d = None
        pct.append(rnd(p))
        delta_abs.append(rnd(d))
        direction_pct.append(direction(p))
        comparable_prev.append(periods[i - 1] if i >= 1 else None)

        # yoy
        if i >= k_yoy and values[i - k_yoy] is not None and values[i] is not None:
            yp = safe_pct(values[i], values[i - k_yoy])
            yd = values[i] - values[i - k_yoy]
        else:
            yp = None
            yd = None
        yoy_pct.append(rnd(yp))
        yoy_delta_abs.append(rnd(yd))
        direction_yoy.append(direction(yp))
        comparable_yoy.append(periods[i - k_yoy] if i >= k_yoy else None)

    # accelerations (differences of rates)
    for i in range(n):
        if i >= 1 and pct[i] is not None and pct[i - 1] is not None:
            acceleration_pct_list.append(rnd(pct[i] - pct[i - 1]))
        else:
            acceleration_pct_list.append(None)

        if i >= 1 and yoy_pct[i] is not None and yoy_pct[i - 1] is not None:
            acceleration_yoy_list.append(rnd(yoy_pct[i] - yoy_pct[i - 1]))
        else:
            acceleration_yoy_list.append(None)

    return {
        "pct": pct,
        "yoy_pct": yoy_pct,
        "delta_abs": delta_abs,
        "yoy_delta_abs": yoy_delta_abs,
        "direction_pct": direction_pct,
        "direction_yoy": direction_yoy,
        "acceleration_pct": acceleration_pct_list,
        "acceleration_yoy": acceleration_yoy_list,
        "comparable_prev_period": comparable_prev,
        "comparable_yoy_period": comparable_yoy,
    }


# ---------------------------------------------------------------------------
# Aggregation (always SUM, only complete periods)
# ---------------------------------------------------------------------------

def aggregate_monthly_to_quarterly(periods: List[str], values: List[float]) -> Tuple[List[str], List[float]]:
    """Agrupa meses en trimestres por suma (sólo trimestres con 3 meses)."""
    buckets: Dict[str, List[float]] = defaultdict(list)
    for pid, val in zip(periods, values):
        if val is None:
            continue
        y = period_year(pid)
        m = period_month(pid)
        q = MONTH_TO_QUARTER[m]
        q_key = f"{y}-Q{q}"
        buckets[q_key].append(val)

    result_periods = []
    result_values = []
    for q_key in sorted(buckets.keys()):
        vals = buckets[q_key]
        if len(vals) == 3:
            result_periods.append(q_key)
            result_values.append(rnd(sum(vals)))
    return result_periods, result_values


def aggregate_monthly_to_annual(periods: List[str], values: List[float]) -> Tuple[List[str], List[float]]:
    """Agrupa meses en años por suma (sólo años con 12 meses)."""
    buckets: Dict[str, List[float]] = defaultdict(list)
    for pid, val in zip(periods, values):
        if val is None:
            continue
        y = str(period_year(pid))
        buckets[y].append(val)

    result_periods = []
    result_values = []
    for y_key in sorted(buckets.keys()):
        vals = buckets[y_key]
        if len(vals) == 12:
            result_periods.append(y_key)
            result_values.append(rnd(sum(vals)))
    return result_periods, result_values


def aggregate_quarterly_to_annual(periods: List[str], values: List[float]) -> Tuple[List[str], List[float]]:
    """Agrupa trimestres en años por suma (sólo años con 4 trimestres)."""
    buckets: Dict[str, List[float]] = defaultdict(list)
    for pid, val in zip(periods, values):
        if val is None:
            continue
        y = str(period_year(pid))
        buckets[y].append(val)

    result_periods = []
    result_values = []
    for y_key in sorted(buckets.keys()):
        vals = buckets[y_key]
        if len(vals) == 4:
            result_periods.append(y_key)
            result_values.append(rnd(sum(vals)))
    return result_periods, result_values


# ---------------------------------------------------------------------------
# Build data block
# ---------------------------------------------------------------------------

def build_data_block(periods: List[str], values: List[float], freq: str, origin: str, *, skip_derived: bool = False) -> Dict:
    """Construye un bloque de datos con métricas derivadas.

    Args:
        skip_derived: Si True, omite el cálculo de tasas derivadas (pct, yoy_pct,
            delta_abs, etc.). Útil para cuadros de contribución/participación
            donde los valores ya son porcentajes y las tasas no tienen sentido.
    """
    block: Dict[str, Any] = {
        "frequency": freq,
        "origin": origin,
        "aggregation": "sum",
        "latest_period": periods[-1] if periods else None,
        "periods": periods,
        "value": values,
    }
    if not skip_derived:
        block.update(compute_derived(periods, values, freq))
    return block


# ---------------------------------------------------------------------------
# Extrema
# ---------------------------------------------------------------------------

def compute_extrema_for_block(block: Dict) -> Dict:
    """Computa max/min de value, pct, yoy_pct para un bloque de datos."""
    periods = block["periods"]
    result = {}

    for field in ["value", "pct", "yoy_pct"]:
        arr = block.get(field, [])
        valid = [(i, v) for i, v in enumerate(arr) if v is not None]
        if not valid:
            result[f"{field}_max"] = {"period": None, "value": None}
            result[f"{field}_min"] = {"period": None, "value": None}
        else:
            i_max = max(valid, key=lambda x: x[1])
            i_min = min(valid, key=lambda x: x[1])
            result[f"{field}_max"] = {"period": periods[i_max[0]], "value": i_max[1]}
            result[f"{field}_min"] = {"period": periods[i_min[0]], "value": i_min[1]}
    return result


# ---------------------------------------------------------------------------
# Latest snapshot
# ---------------------------------------------------------------------------

def build_snapshot_for_block(block: Dict) -> Optional[Dict]:
    """Extrae datos del último periodo de un bloque."""
    if not block["periods"]:
        return None
    i = len(block["periods"]) - 1
    snapshot = {"period": block["periods"][i]}
    for field in ["value", "pct", "yoy_pct", "delta_abs", "yoy_delta_abs",
                   "direction_pct", "direction_yoy", "acceleration_pct", "acceleration_yoy"]:
        arr = block.get(field, [])
        snapshot[field] = arr[i] if i < len(arr) else None
    return snapshot


# ---------------------------------------------------------------------------
# Convert block to period-by-period records
# ---------------------------------------------------------------------------

def _convert_block_to_records(block: Dict) -> None:
    """Convierte arrays paralelos a lista de dicts {period, value, pct, ...}.

    Elimina campos redundantes y reemplaza los arrays por una clave 'records'.
    Esto evita alucinaciones del LLM por desalineación de índices.
    """
    periods = block.get("periods")
    if not periods:
        return

    n = len(periods)
    records = []
    for i, p in enumerate(periods):
        rec = {"period": p}
        for field in _RECORD_FIELDS:
            arr = block.get(field)
            if arr and i < len(arr) and arr[i] is not None:
                rec[field] = arr[i]
        records.append(rec)

    # Remove parallel arrays and droppable fields
    block.pop("periods", None)
    for field in _RECORD_FIELDS:
        block.pop(field, None)
    for field in _DROP_FIELDS:
        block.pop(field, None)
    block["records"] = records


# ---------------------------------------------------------------------------
# Build one series
# ---------------------------------------------------------------------------

def build_series_output(series_info: Dict, client: BDEClient, fetched_at: str, *, skip_derived: bool = False) -> Optional[Dict]:
    """Construye el output enriquecido de una serie individual."""
    series_id = series_info["id"]
    freq = detect_frequency(series_id)

    # Fetch observations
    try:
        obs = client.fetch_series(series_id)
    except Exception as e:
        logger.error(f"  Error fetching {series_id}: {e}")
        return None

    if not obs:
        logger.warning(f"  No observations for {series_id}")
        return None

    # Parse and sort observations
    parsed = []
    for o in obs:
        date_str = o.get("date") or o.get("indexDateString")
        val = o.get("value")
        if date_str is None or val is None:
            continue
        try:
            val_f = float(val)
        except (ValueError, TypeError):
            continue
        pid = make_period_id(date_str, freq)
        parsed.append((pid, rnd(val_f)))

    parsed.sort(key=lambda x: x[0])
    if not parsed:
        logger.warning(f"  No valid observations after parsing for {series_id}")
        return None

    base_periods = [p[0] for p in parsed]
    base_values = [p[1] for p in parsed]

    # Build data blocks per frequency
    data = {}
    latest_snapshot = {}
    extrema = {}

    # Native frequency block
    native_block = build_data_block(base_periods, base_values, freq, "official", skip_derived=skip_derived)
    data[freq] = native_block
    latest_snapshot[freq] = build_snapshot_for_block(native_block)
    extrema[freq] = compute_extrema_for_block(native_block)

    # Derived aggregations
    if freq == "M":
        # M -> T
        q_periods, q_values = aggregate_monthly_to_quarterly(base_periods, base_values)
        if q_periods:
            q_block = build_data_block(q_periods, q_values, "T", "derived_from_M", skip_derived=skip_derived)
            data["T"] = q_block
            latest_snapshot["T"] = build_snapshot_for_block(q_block)
            extrema["T"] = compute_extrema_for_block(q_block)
        # M -> A
        a_periods, a_values = aggregate_monthly_to_annual(base_periods, base_values)
        if a_periods:
            a_block = build_data_block(a_periods, a_values, "A", "derived_from_M", skip_derived=skip_derived)
            data["A"] = a_block
            latest_snapshot["A"] = build_snapshot_for_block(a_block)
            extrema["A"] = compute_extrema_for_block(a_block)

    elif freq == "T":
        # T -> A
        a_periods, a_values = aggregate_quarterly_to_annual(base_periods, base_values)
        if a_periods:
            a_block = build_data_block(a_periods, a_values, "A", "derived_from_T", skip_derived=skip_derived)
            data["A"] = a_block
            latest_snapshot["A"] = build_snapshot_for_block(a_block)
            extrema["A"] = compute_extrema_for_block(a_block)

    # freq == "A" -> no further aggregation

    return {
        "series_id": series_id,
        "short_title": series_info.get("short_title", ""),
        "long_title": series_info.get("long_title", ""),
        "classification_series": series_info.get("classification", {}),
        "series_freq": freq,
        "aggregation_rule": "sum",
        "is_contribution": skip_derived,
        "derived_rates_enabled": not skip_derived,
        "ingestion": {
            "fetched_at_utc": fetched_at,
            "source": "BDE",
            "source_series_id": series_id,
        },
        "data": data,
        "latest_snapshot": latest_snapshot,
        "extrema": extrema,
    }


# ---------------------------------------------------------------------------
# Cuadro summaries (rankings + cuadro extrema)
# ---------------------------------------------------------------------------

def build_cuadro_summaries(series_outputs: List[Dict]) -> Dict:
    """Construye rankings (todos los períodos) y extrema a nivel cuadro."""
    all_freqs: set[str] = set()
    for s in series_outputs:
        all_freqs.update(s["data"].keys())

    rankings: Dict[str, Dict[str, list]] = {}
    cuadro_extrema: Dict[str, Dict] = {}

    for freq in sorted(all_freqs):
        # Build period -> [entry, …] mapping across all series
        period_entries: Dict[str, list] = {}
        for s in series_outputs:
            block = s["data"].get(freq)
            if not block or not block["periods"]:
                continue
            periods = block["periods"]
            values = block["value"]
            pcts = block.get("pct") or [None] * len(periods)
            yoys = block.get("yoy_pct") or [None] * len(periods)
            for i, period in enumerate(periods):
                period_entries.setdefault(period, []).append({
                    "series_id": s["series_id"],
                    "value": values[i],
                    "pct": pcts[i],
                    "yoy_pct": yoys[i],
                })

        rankings[freq] = {p: entries for p, entries in sorted(period_entries.items())}

        # Cuadro-level extrema across all series for this freq
        fex = {}
        for field in ["value", "pct", "yoy_pct"]:
            all_entries = []
            for s in series_outputs:
                block = s["data"].get(freq)
                if not block:
                    continue
                arr = block.get(field, [])
                pids = block["periods"]
                for i, v in enumerate(arr):
                    if v is not None:
                        all_entries.append((v, pids[i], s["series_id"]))
            if all_entries:
                mx = max(all_entries, key=lambda x: x[0])
                mn = min(all_entries, key=lambda x: x[0])
                fex[f"{field}_max"] = {"series_id": mx[2], "period": mx[1], "value": mx[0]}
                fex[f"{field}_min"] = {"series_id": mn[2], "period": mn[1], "value": mn[0]}
            else:
                fex[f"{field}_max"] = {"series_id": None, "period": None, "value": None}
                fex[f"{field}_min"] = {"series_id": None, "period": None, "value": None}
        cuadro_extrema[freq] = fex

    return {
        "rankings": rankings,
        "cuadro_extrema": cuadro_extrema,
    }


# ---------------------------------------------------------------------------
# Build one cuadro
# ---------------------------------------------------------------------------

def build_cuadro_output(cuadro_name: str, cuadro_data: Dict, client: BDEClient) -> Dict:
    """Construye el JSON completo de un cuadro."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    classification = cuadro_data.get("classification", {})
    series_list = cuadro_data.get("series", [])

    skip_derived = is_contribution(classification)

    series_outputs = []
    for i, s_info in enumerate(series_list):
        sid = s_info.get("id", "")
        logger.info(f"  [{i+1}/{len(series_list)}] Processing {sid}")
        result = build_series_output(s_info, client, now_utc, skip_derived=skip_derived)
        if result:
            series_outputs.append(result)

    # Determine latest_available per freq
    latest_available = {}
    for s in series_outputs:
        for freq, block in s["data"].items():
            lp = block.get("latest_period")
            if lp:
                if freq not in latest_available or lp > latest_available[freq]:
                    latest_available[freq] = lp

    cuadro_summaries = build_cuadro_summaries(series_outputs) if series_outputs else {}

    # Convert parallel arrays to period-by-period records for LLM consumption
    for s in series_outputs:
        for _freq_key, block in s["data"].items():
            _convert_block_to_records(block)
        s.pop("ingestion", None)

    return {
        "dataset_meta": {
            "generated_at_utc": now_utc,
            "pipeline_version": PIPELINE_VERSION,
            "source": "BDE",
            "source_type": "catalog_cuadro_payload",
            "build_scope": "full_cuadro",
            "null_policy": "insufficient_history_or_division_by_zero",
            "rounding": {
                "value": ROUND_DIGITS,
                "pct": ROUND_DIGITS,
                "yoy_pct": ROUND_DIGITS,
                "delta_abs": ROUND_DIGITS,
                "yoy_delta_abs": ROUND_DIGITS,
                "acceleration_pct": ROUND_DIGITS,
                "acceleration_yoy": ROUND_DIGITS,
            },
        },
        "cuadro_id": slugify(cuadro_name),
        "cuadro_name": cuadro_name,
        "source_url": cuadro_data.get("source_url", ""),
        "classification": classification,
        "notes": {
            "period_format": {"M": "YYYY-MM", "T": "YYYY-QN", "A": "YYYY"},
            "period_examples": {"M": "1996-01", "T": "1996-Q1", "A": "1996"},
            "aggregation_rule_default": "sum",
            "rates_definition": {
                "pct": "(value_t / value_t-1 - 1) * 100",
                "yoy_pct": "(value_t / value_t-k - 1) * 100, con k=12 para M, k=4 para T, k=1 para A",
                "delta_abs": "value_t - value_t-1",
                "yoy_delta_abs": "value_t - value_t-k",
                "acceleration_pct": "pct_t - pct_t-1",
                "acceleration_yoy": "yoy_pct_t - yoy_pct_t-1",
            },
            "contribution_policy": "no_derived_rates",
        },
        "latest_available": latest_available,
        "series": series_outputs,
        "cuadro_summaries": cuadro_summaries,
    }


# ---------------------------------------------------------------------------
# Split by frequency
# ---------------------------------------------------------------------------

def split_by_frequency(cuadro_json: dict) -> dict[str, dict]:
    """Split a cuadro JSON into one dict per frequency, keeping freq-keyed structure."""
    all_freqs: set[str] = set()
    for s in cuadro_json.get("series", []):
        all_freqs.update(s.get("data", {}).keys())
    if not all_freqs:
        return {}

    result: dict[str, dict] = {}
    for freq in sorted(all_freqs):
        fj = {k: v for k, v in cuadro_json.items()
              if k not in ("latest_available", "series", "cuadro_summaries")}
        fj["frequency"] = freq

        la = cuadro_json.get("latest_available", {}).get(freq)
        fj["latest_available"] = {freq: la} if la else {}

        fj["series"] = []
        for s in cuadro_json.get("series", []):
            if freq not in s.get("data", {}):
                continue
            fs = {k: v for k, v in s.items()
                  if k not in ("data", "latest_snapshot", "extrema")}
            fs["data"] = {freq: s["data"][freq]}
            snap = s.get("latest_snapshot", {})
            fs["latest_snapshot"] = {freq: snap[freq]} if freq in snap else {}
            ext = s.get("extrema", {})
            fs["extrema"] = {freq: ext[freq]} if freq in ext else {}
            fj["series"].append(fs)

        fsum = cuadro_json.get("cuadro_summaries", {})
        fj["cuadro_summaries"] = {}
        rankings = fsum.get("rankings", {})
        if freq in rankings:
            fj["cuadro_summaries"]["rankings"] = {freq: rankings[freq]}
        fextrema = fsum.get("cuadro_extrema", {})
        if freq in fextrema:
            fj["cuadro_summaries"]["cuadro_extrema"] = {freq: fextrema[freq]}

        result[freq] = fj
    return result



# ---------------------------------------------------------------------------
# Sync (full o segmentado) — usado por el CLI, el Dockerfile y el panel /sync
# ---------------------------------------------------------------------------

class _PrefetchedClient:
    """Adaptador con la interfaz de BDEClient que sirve observaciones ya descargadas.

    Permite reutilizar ``build_cuadro_output`` sin cambios: cada serie se baja
    una sola vez (en paralelo) aunque aparezca en varios cuadros.
    """

    def __init__(self, obs_map: Dict[str, List[Dict]], errors: Dict[str, str]):
        self._obs_map = obs_map
        self._errors = errors

    def fetch_series(self, series_id: str) -> List[Dict]:
        if series_id in self._errors:
            raise RuntimeError(self._errors[series_id])
        return self._obs_map.get(series_id, [])


def _write_atomic(out_path: Path, content: str) -> None:
    """Escribe a un temporal oculto y lo reemplaza de forma atómica.

    El data node lee ``*.json`` en cada consulta; el temporal (``.<name>.tmp``)
    no calza con ese glob y ``os.replace`` evita lecturas de JSON a medio escribir.
    """
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_path, out_path)


def _emit(on_progress: Optional[Callable[[Dict[str, Any]], None]], **event: Any) -> None:
    if on_progress is None:
        return
    try:
        on_progress(event)
    except Exception:  # el callback nunca debe abortar la carga
        logger.debug("on_progress callback failed", exc_info=True)


def run_sync(
    catalog_path: str,
    output_dir: str,
    *,
    groups: Optional[List[str]] = None,
    freqs: Optional[List[str]] = None,
    workers: Optional[int] = None,
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    client: Optional[Any] = None,
    dry_run: bool = False,
    rps: Optional[float] = None,
    force_full: bool = False,
    max_requests: Optional[int] = None,
) -> Dict[str, Any]:
    """Sincroniza el data_store desde la API BDE (carga full o segmentada).

    PLAN_SYNC_BDE: controla CUÁNTAS solicitudes se hacen y A QUÉ RITMO.
      0. sonda : una serie por cuadro ya cargado; si coincide con lo cargado, el cuadro queda "sin cambios"
         y no se piden sus demás series (``force_full`` desactiva la sonda).
      Ritmo global ``rps`` (``BDE_MAX_RPS``), reintento con espera ante 403/429, presupuesto por ejecución
      (``max_requests`` / ``BDE_MAX_REQUESTS_RUN``) y por día, y segunda pasada lenta para series bloqueadas.

    Fases cronometradas:
      1. fetch : descarga en paralelo cada serie única de los cuadros elegidos.
      2. build : arma cada cuadro con ``build_cuadro_output`` (sin red).
      3. write : escribe ``{slug}_{freq}.json`` de forma atómica.

    Si a un cuadro le falla la descarga de una serie que SÍ está en su archivo
    actual, el archivo se conserva (no se pisa con un cuadro con menos datos).
    En otro caso (sin archivo previo, o serie que tampoco estaba) se escribe y
    se marca "parcial".

    Cada archivo se compara con el actual antes de reemplazarlo
    (``sync_diff.diff_freq_payload``): el reporte trae ``diff`` por cuadro y
    ``diff_resumen`` por grupo/frecuencia. Con ``dry_run`` se descarga y compara
    pero no se escribe nada (validación desde el panel).

    Args:
        groups: claves de ``sync_groups.GROUPS``; vacío/None = todos (carga full).
        freqs: frecuencias nativas ``M``/``T``/``A``; vacío/None = todas.
        workers: threads de descarga (default env ``SYNC_WORKERS`` o 8).
        on_progress: callback opcional que recibe dicts de progreso.
        client: cliente con ``fetch_series`` (default ``BDEClient``); útil en tests.
        dry_run: si es True no escribe archivos; solo reporta las diferencias.

    Returns:
        Reporte con conteos, tiempos por fase (ms) y detalle por cuadro.
    """
    from orchestrator.catalog.sync import diff_freq_payload, summarize_diffs
    from orchestrator.catalog.sync import cuadro_group, select_cuadros

    t_total = time.perf_counter()
    workers = max(1, int(workers or os.getenv("SYNC_WORKERS", "8")))
    output_p = Path(output_dir)
    if not dry_run:
        output_p.mkdir(parents=True, exist_ok=True)
    timings: Dict[str, float] = {}

    # ── catálogo ─────────────────────────────────────────────────────────
    t0 = time.perf_counter()
    catalog = load_catalog(str(catalog_path))
    selected = select_cuadros(catalog, groups, freqs)
    to_process: List[Tuple[str, Dict]] = []
    skipped = 0
    for cuadro_name, cuadro_data in selected.items():
        skip, reason = should_skip_cuadro(cuadro_name, cuadro_data)
        if skip:
            logger.info(f"SKIP [{reason}]: {cuadro_name}")
            skipped += 1
            continue
        to_process.append((cuadro_name, cuadro_data))

    series_ids: List[str] = []
    seen: set[str] = set()
    n_series_refs = 0
    for _name, data in to_process:
        for s in data.get("series", []):
            sid = s.get("id")
            if not sid:
                continue
            n_series_refs += 1
            if sid not in seen:
                seen.add(sid)
                series_ids.append(sid)
    timings["catalog_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    logger.info(
        f"Sync: {len(to_process)} cuadros, {len(series_ids)} series únicas "
        f"({n_series_refs} referencias), workers={workers}"
    )

    from orchestrator.api import bde_client as bde_control

    run = bde_control.start_run(rps=rps, run_max=max_requests)
    fetch_client = client or BDEClient()
    obs_map: Dict[str, List[Dict]] = {}
    errors: Dict[str, str] = {}

    def _fetch(sid: str, kind: str) -> None:
        try:
            try:
                obs_map[sid] = fetch_client.fetch_series(sid, kind=kind) or []
            except TypeError:   # clientes simulados sin 'kind'
                obs_map[sid] = fetch_client.fetch_series(sid) or []
            errors.pop(sid, None)
        except Exception as e:  # noqa: BLE001
            errors[sid] = bde_control.mask(str(e))[:300]
            logger.error(f"  Error fetching {sid}: {errors[sid]}")

    # ── fase 0: sonda por cuadro (una serie) para no descargar lo que no cambió ──
    t0 = time.perf_counter()
    unchanged: set[str] = set()
    probes: Dict[str, str] = {}
    if not force_full:
        for name, data in to_process:
            ids = [s.get("id") for s in data.get("series", []) if s.get("id")]
            if ids and _load_existing(output_p, slugify(name)):
                probes[name] = ids[0]
    if probes:
        probe_ids = sorted(set(probes.values()))
        _emit(on_progress, phase="sonda", done=0, total=len(probe_ids))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_fetch, sid, "sonda"): sid for sid in probe_ids}
            for done, fut in enumerate(as_completed(futures), start=1):
                fut.result()
                _emit(on_progress, phase="sonda", done=done, total=len(probe_ids), current=futures[fut],
                      errors=len(errors))
        prefetched_probe = _PrefetchedClient(obs_map, errors)
        for name, data in to_process:
            sid = probes.get(name)
            if not sid or sid in errors:
                continue
            if _probe_unchanged(name, data, sid, prefetched_probe, _load_existing(output_p, slugify(name))):
                unchanged.add(name)
    timings["probe_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)

    # Series a descargar: las de los cuadros que cambiaron (o sin archivo), sin repetir las ya pedidas.
    needed: List[str] = []
    seen_needed: set[str] = set()
    for name, data in to_process:
        if name in unchanged:
            continue
        for s_ in data.get("series", []):
            sid = s_.get("id")
            if sid and sid not in seen_needed and sid not in obs_map:
                seen_needed.add(sid)
                needed.append(sid)
    avoided = max(0, len(series_ids) - len(needed) - len(set(probes.values())))

    # Presupuesto: si lo mínimo necesario no cabe, no se empieza a descargar.
    if needed and len(needed) > min(run.budget.remaining_run(), run.budget.remaining_day()):
        logger.warning("Presupuesto insuficiente: %d series necesarias, quedan %d en la ejecución / %d hoy",
                       len(needed), run.budget.remaining_run(), run.budget.remaining_day())

    # ── fase 1: fetch paralelo (sólo lo necesario) ──────────────────────
    t0 = time.perf_counter()
    _emit(on_progress, phase="fetch", done=0, total=len(needed))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_fetch, sid, "descarga"): sid for sid in needed}
        for done, fut in enumerate(as_completed(futures), start=1):
            fut.result()
            _emit(on_progress, phase="fetch", done=done, total=len(needed),
                  current=futures[fut], errors=len(errors))
    timings["fetch_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)

    # ── fase 1b: segunda pasada lenta para series bloqueadas o con timeout ──
    t0 = time.perf_counter()
    retry_ids = [sid for sid, msg in errors.items() if bde_control.classify_error(msg) in ("bloqueo", "timeout")]
    if retry_ids:
        cooldown = float(os.getenv("BDE_COOLDOWN_S", "30"))
        _emit(on_progress, phase="reintento", done=0, total=len(retry_ids))
        time.sleep(cooldown)
        run.limiter.rps = min(run.limiter.rps or 1.0, 1.0) if run.limiter.rps else 0.0
        for done, sid in enumerate(sorted(retry_ids), start=1):
            if bde_control.classify_error(errors.get(sid, "")) == "presupuesto":
                break
            _fetch(sid, "reintento")
            _emit(on_progress, phase="reintento", done=done, total=len(retry_ids), current=sid, errors=len(errors))
    timings["retry_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)

    # ── fases 2 y 3: build + write por cuadro ────────────────────────────
    prefetched = _PrefetchedClient(obs_map, errors)
    encoder = CompactJSONEncoder(indent=2, ensure_ascii=False)
    build_ms_total = 0.0
    write_ms_total = 0.0
    cuadros_report: List[Dict[str, Any]] = []
    files_written = 0
    _emit(on_progress, phase="build", done=0, total=len(to_process))
    for idx, (cuadro_name, cuadro_data) in enumerate(to_process, start=1):
        slug = slugify(cuadro_name)
        cuadro_ids = [s.get("id") for s in cuadro_data.get("series", []) if s.get("id")]
        failed = sorted({sid for sid in cuadro_ids if sid in errors})
        existing = _load_existing(output_p, slug)
        # Solo se conserva el archivo si la escritura PERDERÍA datos: alguna serie
        # fallida está en el archivo actual. Series que la API BDE nunca entrega
        # (error permanente) no deben congelar el cuadro para siempre.
        would_lose = sorted(set(failed) & _series_ids_in(existing.values())) if failed else []

        entry: Dict[str, Any] = {
            "cuadro": cuadro_name,
            "slug": slug,
            "group": cuadro_group(cuadro_data),
            "source_url": cuadro_data.get("source_url", ""),
            "series": len(cuadro_ids),
            "series_error": len(failed),
            "series_error_ids": failed,
            "files": [],
            "diff": {},
            "build_ms": 0.0,
            "write_ms": 0.0,
        }

        if cuadro_name in unchanged:
            entry["status"] = "sin_cambios"
            entry["series_error"] = 0
            entry["series_error_ids"] = []
            for freq in sorted(existing):
                entry["diff"][freq] = diff_freq_payload(existing[freq], existing[freq], freq)
        elif failed and all(bde_control.classify_error(errors.get(sid, "")) == "presupuesto" for sid in failed):
            entry["status"] = "pendiente_presupuesto"
            logger.warning(f"PENDIENTE {slug}: presupuesto de solicitudes agotado; no se toca el archivo")
        elif would_lose:
            entry["status"] = "conservaria" if dry_run else "conservado"
            logger.warning(
                f"KEEP {slug}: {len(would_lose)} serie(s) fallidas que sí están en el archivo actual; "
                "se conserva el archivo"
            )
        else:
            tb = time.perf_counter()
            logger.info(f"PROCESSING: {cuadro_name}")
            cuadro_json = build_cuadro_output(cuadro_name, cuadro_data, prefetched)
            freq_splits = split_by_frequency(cuadro_json)
            entry["build_ms"] = round((time.perf_counter() - tb) * 1000.0, 1)

            for freq in sorted(set(freq_splits) | set(existing)):
                entry["diff"][freq] = diff_freq_payload(existing.get(freq), freq_splits.get(freq), freq)

            tw = time.perf_counter()
            for freq, freq_json in freq_splits.items():
                out_path = output_p / f"{slug}_{freq}.json"
                if not dry_run:
                    _write_atomic(out_path, encoder.encode(freq_json) + "\n")
                entry["files"].append(out_path.name)
            entry["write_ms"] = round((time.perf_counter() - tw) * 1000.0, 1)
            freqs_txt = ", ".join(sorted(freq_splits.keys()))
            if dry_run:
                entry["status"] = "validado"
                logger.info(f"  -> Validado {slug}_[{freqs_txt}].json (sin escribir)")
            else:
                files_written += len(freq_splits)
                entry["status"] = "parcial" if failed else "escrito"
                logger.info(f"  -> Saved {slug}_[{freqs_txt}].json ({len(cuadro_json['series'])} series)")

        build_ms_total += entry["build_ms"]
        write_ms_total += entry["write_ms"]
        cuadros_report.append(entry)
        _emit(on_progress, phase="build", done=idx, total=len(to_process), current=cuadro_name)

    timings["build_ms"] = round(build_ms_total, 1)
    timings["write_ms"] = round(write_ms_total, 1)
    timings["total_ms"] = round((time.perf_counter() - t_total) * 1000.0, 1)

    status_count: Dict[str, int] = defaultdict(int)
    for c in cuadros_report:
        status_count[c["status"]] += 1

    control = bde_control.end_run() or {}
    resumen_err: Dict[str, int] = defaultdict(int)
    for msg in errors.values():
        resumen_err[bde_control.classify_error(msg)] += 1
    conservados_motivo: Dict[str, int] = defaultdict(int)
    for c in cuadros_report:
        if c["status"] in ("conservado", "conservaria"):
            kinds = {bde_control.classify_error(errors.get(sid, "")) for sid in c["series_error_ids"]}
            conservados_motivo["bloqueo" if "bloqueo" in kinds or "timeout" in kinds else
                               "serie_inexistente" if "serie_inexistente" in kinds else "otro"] += 1
    report = {
        "dry_run": dry_run,
        "force_full": force_full,
        "solicitudes": {**control, "sondas": len(set(probes.values())), "series_necesarias": len(needed),
                        "evitadas_por_sonda": avoided},
        "cuadros_sin_cambios": len(unchanged),
        "cuadros_pendientes_presupuesto": status_count["pendiente_presupuesto"],
        "conservados_por_motivo": dict(conservados_motivo),
        "errores_resumen": [
            {"tipo": k, "titulo": bde_control.ERROR_LABELS[k][0], "recomendacion": bde_control.ERROR_LABELS[k][1],
             "series": n} for k, n in sorted(resumen_err.items(), key=lambda kv: -kv[1])],
        "groups": sorted(groups) if groups else [],
        "freqs": sorted(freqs) if freqs else [],
        "workers": workers,
        "cuadros_total": len(to_process),
        "cuadros_escritos": status_count["escrito"],
        "cuadros_parciales": status_count["parcial"],
        "cuadros_conservados": status_count["conservado"] + status_count["conservaria"],
        "cuadros_validados": status_count["validado"],
        "cuadros_omitidos": skipped,
        "series_unicas": len(series_ids),
        "series_referencias": n_series_refs,
        "series_ok": len(series_ids) - len(errors),
        "series_descargadas": len(obs_map),
        "series_error": len(errors),
        "archivos_escritos": files_written,
        "diff_resumen": summarize_diffs(cuadros_report),
        "timings_ms": timings,
        "cuadros": cuadros_report,
        "errores": [{"series_id": k, "error": v} for k, v in sorted(errors.items())][:200],
    }
    logger.info(
        "Done. Escritos: %d, Parciales: %d, Conservados: %d, Omitidos: %d, "
        "Series error: %d, Tiempos(ms): %s",
        report["cuadros_escritos"], report["cuadros_parciales"], report["cuadros_conservados"],
        skipped, len(errors), timings,
    )
    return report


def _probe_unchanged(cuadro_name: str, cuadro_data: Dict, sid: str, client: Any,
                     existing: Dict[str, Dict[str, Any]]) -> bool:
    """¿La serie sonda del cuadro trae exactamente lo cargado (en todas sus frecuencias)?

    Arma el cuadro sólo con esa serie (mismo cálculo que la carga) y lo compara con el archivo actual
    restringido a esa serie. Cualquier período nuevo, revisado o perdido → el cuadro se descarga completo.
    """
    from orchestrator.catalog.sync import diff_freq_payload

    if not existing:
        return False
    # Series del catálogo que el archivo actual no tiene (nuevas, código corregido o que fallaban antes):
    # el cuadro se descarga completo. Sin esto la sonda las ocultaba como "sin cambios".
    stored = {str(x.get("series_id")) for payload in existing.values() for x in (payload.get("series") or [])}
    wanted = {str(x.get("id")) for x in cuadro_data.get("series", []) if x.get("id")}
    if wanted - stored:
        logger.info("[SYNC] %s: %d series del catálogo no están en el archivo; se descarga el cuadro",
                    cuadro_name[:60], len(wanted - stored))
        return False
    try:
        only = dict(cuadro_data)
        only["series"] = [s for s in cuadro_data.get("series", []) if s.get("id") == sid][:1]
        built = split_by_frequency(build_cuadro_output(cuadro_name, only, client))
    except Exception:  # noqa: BLE001
        return False
    if not built:
        return False
    for freq in set(built) | set(existing):
        old = existing.get(freq)
        if old is None or freq not in built:
            return False
        old_one = dict(old)
        old_one["series"] = [s for s in old.get("series", []) if s.get("series_id") == sid]
        if not old_one["series"]:
            return False
        if diff_freq_payload(old_one, built[freq], freq).get("estado") != "sin_cambios":
            return False
    return True


def _load_existing(output_p: Path, slug: str) -> Dict[str, Dict[str, Any]]:
    """Archivos actuales del cuadro, ``{freq: payload}``. Los ilegibles se omiten."""
    out: Dict[str, Dict[str, Any]] = {}
    if not output_p.is_dir():
        return out
    for fp in sorted(output_p.glob(f"{glob_escape(slug)}_[MTA].json")):
        try:
            with open(fp, "r", encoding="utf-8") as f:
                out[fp.stem.rsplit("_", 1)[-1]] = json.load(f)
        except Exception:
            continue
    return out


def _series_ids_in(payloads: Iterable[Dict[str, Any]]) -> set[str]:
    """IDs de series presentes en archivos de cuadro ya escritos."""
    ids: set[str] = set()
    for payload in payloads:
        ids.update(s.get("series_id") for s in payload.get("series", []) if s.get("series_id"))
    return ids


def glob_escape(text: str) -> str:
    """Escapa metacaracteres de glob (los slugs solo traen [a-z0-9_], por seguridad)."""
    return re.sub(r"([\[\]*?])", r"[\1]", text)


# ---------------------------------------------------------------------------
# Programmatic entry point (called from main.py)
# ---------------------------------------------------------------------------

def run_ingest(catalog_path: str, output_dir: str) -> int:
    """Ejecuta el ingest completo. Retorna cantidad de cuadros procesados."""
    report = run_sync(catalog_path, output_dir)
    return report["cuadros_escritos"] + report["cuadros_parciales"]


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _split_csv(values: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    for v in values or []:
        out.extend(x.strip() for x in v.split(",") if x.strip())
    return out


def main():
    parser = argparse.ArgumentParser(description="Ingest series from BDE catalog and build cuadro JSONs")
    parser.add_argument("--catalog", default="catalog.json", help="Path to catalog.json")
    parser.add_argument("--output", default="output", help="Output directory")
    parser.add_argument("--group", action="append",
                        help="Grupo(s) a cargar: imacec, pib, pib_regional, otros (repetible o separado por comas). "
                             "Sin este flag = carga full.")
    parser.add_argument("--freq", action="append",
                        help="Frecuencia(s) nativa(s): M, T, A (repetible o separado por comas).")
    parser.add_argument("--workers", type=int, default=None,
                        help="Descargas paralelas (default env SYNC_WORKERS o 8).")
    parser.add_argument("--dry-run", action="store_true",
                        help="Descarga y compara con el data_store actual sin escribir archivos.")
    args = parser.parse_args()

    report = run_sync(
        args.catalog,
        args.output,
        groups=_split_csv(args.group),
        freqs=_split_csv(args.freq),
        workers=args.workers,
        dry_run=args.dry_run,
    )
    print(json.dumps({k: v for k, v in report.items() if k not in ("cuadros", "errores")},
                     ensure_ascii=False, indent=2))
    if (report.get("solicitudes") or {}).get("credenciales_invalidas"):   # build en rojo, no imagen sin datos
        raise SystemExit("ERROR: credenciales BDE inválidas (Codigo -5): revisar los secrets BDE_USER/BDE_PASS "
                         "del repositorio")


if __name__ == "__main__":
    main()
