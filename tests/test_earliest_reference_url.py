"""Tests del enlace de referencia (BDE) para consultas del PRIMER dato histórico.

Verifica que ``build_target_series_url`` construya la URL con los parámetros
exactos de la tabla de mapeo para las 5 consultas 'primer dato' de PIB e IMACEC,
de modo que el valor mostrado en el cuadro coincida con la respuesta:

| Pregunta                          | Frecuencia | Inicio | cbCalculo | Cuadro                    |
|-----------------------------------|------------|--------|-----------|---------------------------|
| primer PIB de Chile               | ANNUAL     | 1960   | YTYPCT    | CCNN_HIST18_CORR          |
| primer PIB trimestral             | QUARTERLY  | 1996   | YTYPCT    | CCNN2018_P0_V2            |
| primer PIB desestacionalizado     | QUARTERLY  | 1996   | PCT       | CCNN2018_P0_V2            |
| primer IMACEC desestacionalizado  | MONTHLY    | 1996   | PCT       | CCNN2018_IMACEC_03_A      |
| primer IMACEC                     | MONTHLY    | 1996   | YTYPCT    | CCNN2018_IMACEC_01_A      |

Regla adicional: cbFechaTermino = año actual del sistema.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse

import pytest

from orchestrator.data._helpers import build_target_series_url

CURRENT_YEAR = str(datetime.now().year)


def _annual_records(start: int, end: int) -> List[Dict[str, Any]]:
    """Serie anual: el primer año no tiene yoy; los siguientes sí."""
    rows: List[Dict[str, Any]] = []
    for i, year in enumerate(range(start, end + 1)):
        rows.append(
            {
                "period": str(year),
                "value": 100.0 + i,
                "yoy_pct": None if i == 0 else round(1.0 + i * 0.1, 1),
            }
        )
    return rows


def _quarterly_records(start_year: int, end_year: int, *, sa: bool) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    idx = 0
    for year in range(start_year, end_year + 1):
        for q in range(1, 5):
            key = "pct" if sa else "yoy_pct"
            rows.append(
                {
                    "period": f"{year}-Q{q}",
                    "value": 100.0 + idx,
                    key: None if idx == 0 else round(0.5 + idx * 0.1, 1),
                }
            )
            idx += 1
    return rows


def _monthly_records(start_year: int, end_year: int, *, sa: bool) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    idx = 0
    for year in range(start_year, end_year + 1):
        for month in range(1, 13):
            key = "pct" if sa else "yoy_pct"
            rows.append(
                {
                    "period": f"{year}-{month:02d}",
                    "value": 40.0 + idx,
                    key: None if idx == 0 else round(0.3 + idx * 0.05, 1),
                }
            )
            idx += 1
    return rows


def _params(url: str) -> Dict[str, str]:
    parsed = urlparse(url)
    flat = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
    flat["__path__"] = parsed.path
    return flat


# ---------------------------------------------------------------------------
# 1) ¿Cuál es el primer PIB de Chile? — Anual · 1960 · YTYPCT · CCNN_HIST18_CORR
# ---------------------------------------------------------------------------
def test_primer_pib_anual():
    url = build_target_series_url(
        source_url=(
            "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/"
            "CCNN_HIST18_CORR/637854521469707003"
        ),
        series_id="F032.PIB.FLU.N.CLP.HIST.Z.Z.0.A",
        period=None,
        observations=_annual_records(1960, 2025),
        frequency="a",
        calc_mode="yoy",
        date_direction="earliest",
    )
    p = _params(url)
    assert "CCNN_HIST18_CORR/637854521469707003" in p["__path__"]
    # Cálculo derivado (YTYPCT) → sin id5/idSerie, con cbFechaBase= al final.
    assert "idSerie" not in p
    assert "id5" not in p
    assert p["cbFechaInicio"] == "1960"
    assert p["cbFechaTermino"] == CURRENT_YEAR
    assert p["cbFrecuencia"] == "ANNUAL"
    assert p["cbCalculo"] == "YTYPCT"
    assert p["cbFechaBase"] == ""
    assert url.endswith("cbFechaBase=")


# ---------------------------------------------------------------------------
# 2) ¿Cuál fue el primer PIB trimestral? — Trimestral · 1996 · YTYPCT · P0_V2
# ---------------------------------------------------------------------------
def test_primer_pib_trimestral():
    url = build_target_series_url(
        source_url=(
            "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/"
            "CCNN2018_P0_V2/637801082315858005"
        ),
        series_id="F032.PIB.FLU.R.CLP.EP18.Z.Z.0.T",
        period=None,
        observations=_quarterly_records(1996, 2025, sa=False),
        frequency="q",
        calc_mode="yoy",
        date_direction="earliest",
    )
    p = _params(url)
    assert "CCNN2018_P0_V2/637801082315858005" in p["__path__"]
    assert "idSerie" not in p
    assert "id5" not in p
    assert p["cbFechaInicio"] == "1996"
    assert p["cbFechaTermino"] == CURRENT_YEAR
    assert p["cbFrecuencia"] == "QUARTERLY"
    assert p["cbCalculo"] == "YTYPCT"
    assert p["cbFechaBase"] == ""


# ---------------------------------------------------------------------------
# 3) ¿Cuál es el primer PIB desestacionalizado? — Trimestral · 1996 · PCT · P0_V2
# ---------------------------------------------------------------------------
def test_primer_pib_desestacionalizado():
    url = build_target_series_url(
        source_url=(
            "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/"
            "CCNN2018_P0_V2/637801082315858005"
        ),
        series_id="F032.PIB.FLU.R.CLP.EP18.Z.Z.1.T",  # .1. → desestacionalizada
        period=None,
        observations=_quarterly_records(1996, 2025, sa=True),
        frequency="q",
        # Aunque aguas arriba llegue 'yoy'/'original', el enlace debe usar PCT (SA).
        calc_mode="yoy",
        date_direction="earliest",
    )
    p = _params(url)
    assert "CCNN2018_P0_V2/637801082315858005" in p["__path__"]
    assert "idSerie" not in p
    assert "id5" not in p
    assert p["cbFechaInicio"] == "1996"
    assert p["cbFechaTermino"] == CURRENT_YEAR
    assert p["cbFrecuencia"] == "QUARTERLY"
    assert p["cbCalculo"] == "PCT"
    assert p["cbFechaBase"] == ""


# ---------------------------------------------------------------------------
# 4) ¿Cuál es el primer IMACEC desestacionalizado? — Mensual · 1996 · PCT · IMACEC_03_A
# ---------------------------------------------------------------------------
def test_primer_imacec_desestacionalizado():
    url = build_target_series_url(
        source_url=(
            "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/"
            "CCNN2018_IMACEC_03_A/638131831615238879"
        ),
        series_id="F032.IMC.IND.Z.Z.EP18.Z.Z.1.M",  # .1. → desestacionalizada
        period=None,
        observations=_monthly_records(1996, 2025, sa=True),
        frequency="m",
        calc_mode="prev_period",
        date_direction="earliest",
    )
    p = _params(url)
    assert "CCNN2018_IMACEC_03_A/638131831615238879" in p["__path__"]
    assert "idSerie" not in p
    assert "id5" not in p
    assert p["cbFechaInicio"] == "1996"
    assert p["cbFechaTermino"] == CURRENT_YEAR
    assert p["cbFrecuencia"] == "MONTHLY"
    assert p["cbCalculo"] == "PCT"
    assert p["cbFechaBase"] == ""


# ---------------------------------------------------------------------------
# 5) ¿Cuál es el primer IMACEC? — Mensual · 1996 · YTYPCT · IMACEC_01_A
# ---------------------------------------------------------------------------
def test_primer_imacec():
    url = build_target_series_url(
        source_url=(
            "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/"
            "CCNN2018_IMACEC_01_A/638131830306828693"
        ),
        series_id="F032.IMC.IND.Z.Z.EP18.Z.Z.0.M",  # .0. → NSA
        period=None,
        observations=_monthly_records(1996, 2025, sa=False),
        frequency="m",
        calc_mode="yoy",
        date_direction="earliest",
    )
    p = _params(url)
    assert "CCNN2018_IMACEC_01_A/638131830306828693" in p["__path__"]
    assert "idSerie" not in p
    assert "id5" not in p
    assert p["cbFechaInicio"] == "1996"
    assert p["cbFechaTermino"] == CURRENT_YEAR
    assert p["cbFrecuencia"] == "MONTHLY"
    assert p["cbCalculo"] == "YTYPCT"
    assert p["cbFechaBase"] == ""


# ---------------------------------------------------------------------------
# Regresión: consultas NO-earliest conservan su comportamiento (sin forzar año actual)
# ---------------------------------------------------------------------------
def test_non_earliest_preserves_requested_range():
    url = build_target_series_url(
        source_url=(
            "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/"
            "CCNN2018_IMACEC_01_A/638131830306828693"
        ),
        series_id="F032.IMC.IND.Z.Z.EP18.Z.Z.0.M",
        period=["2020-01-01", "2022-12-31"],
        observations=_monthly_records(2019, 2023, sa=False),
        frequency="m",
        calc_mode="yoy",
        date_direction=None,
    )
    p = _params(url)
    assert p["cbFechaInicio"] == "2020"
    assert p["cbFechaTermino"] == "2022"
    assert p["cbCalculo"] == "YTYPCT"


# ---------------------------------------------------------------------------
# Guarda: consulta de NIVEL (cbCalculo=NONE) SÍ conserva id5/idSerie y NO añade
# cbFechaBase= (el enlace apunta al valor base de la serie puntual).
# ---------------------------------------------------------------------------
def test_level_query_keeps_series_identity_and_omits_fecha_base():
    url = build_target_series_url(
        source_url="https://example.test/series",
        series_id="F032.PIB.FLU.N.CLP.HIST.Z.Z.0.A",
        period=["1960-01-01", "1960-12-31"],
        observations=[{"period": "1960", "value": 4.381696, "yoy_pct": None}],
        frequency="a",
        calc_mode="none",
    )
    p = _params(url)
    assert p["cbCalculo"] == "NONE"
    assert p["id5"] == "SI"
    assert p["idSerie"] == "F032.PIB.FLU.N.CLP.HIST.Z.Z.0.A"
    assert "cbFechaBase" not in p
