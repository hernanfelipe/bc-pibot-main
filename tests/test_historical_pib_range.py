"""Tests para consultas históricas de PIB en rango anual.

Consultas de referencia (Tipo 13 — resumen.html):
  - "cual es el pib de chile desde 1900 en adelante"
  - "cual es el valor del pib de 1961 a 1970"
  - "cual es el valor del pib de 1960 en adelante"

Comportamiento esperado:
  - _is_historical_pib_range -> True para los casos anteriores
  - _build_level_prefetch_messages -> None (no inyecta prefetch de un punto)
  - _build_historical_pib_yoy_instruction -> str con regla yoy_pct obligatoria
"""
from __future__ import annotations

from typing import Any, Dict

import pytest

from orchestrator.data._instructions import (
    _build_historical_pib_yoy_instruction,
    _is_historical_pib_range,
)
from orchestrator.data._prefetch import _build_level_prefetch_messages

# ---------------------------------------------------------------------------
# Observaciones mínimas para tests de prefetch
# ---------------------------------------------------------------------------
_OBS_HIST: Dict[str, Any] = {
    "cuadro_name": (
        "Gasto del PIB volumen a precios del año anterior encadenado, "
        "referencia 2018, información histórica (miles de millones de pesos encadenados)"
    ),
    "frequency": "A",
    "latest_available": {"A": "2025"},
    "classification": {
        "indicator": "pib",
        "calc_mode": ["original", "prev_period", "yoy"],
        "hist": 1,
        "price": "enc",
    },
    "series": [
        {
            "series_id": "F032.PIB.FLU.R.CLP.HIST18.Z.Z.0.A",
            "short_title": "PIB",
            "classification_series": {"indicator": "pib"},
            "data": {
                "A": {
                    "records": [
                        {"period": "1960", "value": 19142.3},
                        {"period": "1961", "value": 20198.9, "yoy_pct": 5.5},
                        {"period": "1970", "value": 30000.0, "yoy_pct": 3.1},
                    ]
                }
            },
        }
    ],
}

# ---------------------------------------------------------------------------
# Casos positivos — deben activar la lógica histórica
# ---------------------------------------------------------------------------

HISTORICAL_PIB_CASES = [
    # Desde año anterior al piso con hist=1
    (
        "cual es el pib de chile desde 1900 en adelante",
        {
            "indicator_ent": "pib",
            "frequency_ent": "a",
            "req_form_cls": "range",
            "period_ent": ["1960-01-01", "2025-12-31"],
            "hist": 1,
            "intent_cls": "value",
            "calc_mode_cls": "original",
            "historical_floor_instruction": "REGLA DE DISPONIBILIDAD HISTÓRICA (PIB): datos desde 1960.",
        },
    ),
    # Rango explícito 1961-1970 con hist=1 (1961 < 1996)
    (
        "cual es el valor del pib de 1961 a 1970",
        {
            "indicator_ent": "pib",
            "frequency_ent": "a",
            "req_form_cls": "range",
            "period_ent": ["1961-01-01", "1970-12-31"],
            "hist": 1,
            "intent_cls": "value",
            "calc_mode_cls": "original",
        },
    ),
    # Desde 1960 en adelante con historical_floor_instruction
    (
        "cual es el valor del pib de 1960 en adelante",
        {
            "indicator_ent": "pib",
            "frequency_ent": "a",
            "req_form_cls": "range",
            "period_ent": ["1960-01-01", "1960-12-31"],
            "hist": 1,
            "intent_cls": "value",
            "calc_mode_cls": "original",
            "historical_floor_instruction": "REGLA DE DISPONIBILIDAD HISTÓRICA (PIB): datos desde 1960.",
        },
    ),
    # Rango amplio post-1996 (>= 2 años) con keyword "evolución"
    (
        "cual es la evolución del pib entre 2000 y 2024",
        {
            "indicator_ent": "pib",
            "frequency_ent": "a",
            "req_form_cls": "range",
            "period_ent": ["2000-01-01", "2024-12-31"],
            "hist": 0,
            "intent_cls": "value",
            "calc_mode_cls": "original",
        },
    ),
    # Rango amplio post-1996 (>= 2 años) con keyword "desde"
    (
        "cual es el pib desde 2010 en adelante",
        {
            "indicator_ent": "pib",
            "frequency_ent": "a",
            "req_form_cls": "range",
            "period_ent": ["2010-01-01", "2025-12-31"],
            "hist": 0,
            "intent_cls": "value",
            "calc_mode_cls": "original",
        },
    ),
    # Rango amplio post-1996 (>= 2 años) solo por años (sin keywords)
    (
        "cual es el valor del pib de 2005 a 2015",
        {
            "indicator_ent": "pib",
            "frequency_ent": "a",
            "req_form_cls": "range",
            "period_ent": ["2005-01-01", "2015-12-31"],
            "hist": 0,
            "intent_cls": "value",
            "calc_mode_cls": "original",
        },
    ),
]


@pytest.mark.parametrize("question,ctx", HISTORICAL_PIB_CASES)
def test_is_historical_pib_range_true(question: str, ctx: Dict[str, Any]) -> None:
    assert _is_historical_pib_range(question, ctx) is True, question


@pytest.mark.parametrize("question,ctx", HISTORICAL_PIB_CASES)
def test_level_prefetch_skipped_for_historical_pib(
    question: str, ctx: Dict[str, Any]
) -> None:
    """El prefetch de nivel NO debe inyectarse para consultas históricas de rango."""
    result = _build_level_prefetch_messages(question, ctx, _OBS_HIST)
    assert result is None, f"Prefetch debió omitirse para: {question!r}"


@pytest.mark.parametrize("question,ctx", HISTORICAL_PIB_CASES)
def test_yoy_instruction_emitted(question: str, ctx: Dict[str, Any]) -> None:
    """La instrucción histórica debe contener las directivas clave para el LLM."""
    instruction = _build_historical_pib_yoy_instruction(question, ctx)
    assert instruction is not None, f"Instrucción esperada para: {question!r}"
    low = instruction.lower()
    assert "yoy_pct" in low, "Debe mencionar yoy_pct"
    assert "get_series_data" in low, "Debe ordenar llamar get_series_data"
    assert "prohibido" in low or "no dispongo" in low.replace("está prohibido", "prohibido"), \
        "Debe prohibir respuesta sin datos"


# ---------------------------------------------------------------------------
# Casos negativos — NO debe activarse la lógica histórica
# ---------------------------------------------------------------------------

NEGATIVE_CASES = [
    # PIB punto único (no rango)
    (
        "cual es el pib del último trimestre",
        {
            "indicator_ent": "pib",
            "frequency_ent": "q",
            "req_form_cls": "point",
            "period_ent": ["2025-10-01", "2025-12-31"],
            "intent_cls": "value",
        },
    ),
    # IMACEC — _is_historical_pib_range siempre False para IMACEC
    (
        "entregame los valores del imacec de 1997",
        {
            "indicator_ent": "imacec",
            "frequency_ent": "m",
            "req_form_cls": "range",
            "period_ent": ["1997-01-01", "1997-12-31"],
            "hist": 0,
            "intent_cls": "value",
        },
    ),
    # PIB anual punto único, año >= 1996 sin keywords históricas
    (
        "cual es el pib en 2024",
        {
            "indicator_ent": "pib",
            "frequency_ent": "a",
            "req_form_cls": "point",
            "period_ent": ["2024-01-01", "2024-12-31"],
            "intent_cls": "value",
        },
    ),
    # PIB frecuencia trimestral (no anual)
    (
        "cual es el pib del primer trimestre de 2020",
        {
            "indicator_ent": "pib",
            "frequency_ent": "q",
            "req_form_cls": "point",
            "period_ent": ["2020-01-01", "2020-03-31"],
            "intent_cls": "value",
        },
    ),
    # PIB rango de solo 1 año (2023 a 2023) — diferencia < 2
    (
        "cual es el valor del pib de 2023",
        {
            "indicator_ent": "pib",
            "frequency_ent": "a",
            "req_form_cls": "range",
            "period_ent": ["2023-01-01", "2023-12-31"],
            "hist": 0,
            "intent_cls": "value",
        },
    ),
]


@pytest.mark.parametrize("question,ctx", NEGATIVE_CASES)
def test_is_historical_pib_range_false(question: str, ctx: Dict[str, Any]) -> None:
    assert _is_historical_pib_range(question, ctx) is False, question


@pytest.mark.parametrize("question,ctx", NEGATIVE_CASES)
def test_yoy_instruction_not_emitted(question: str, ctx: Dict[str, Any]) -> None:
    assert _build_historical_pib_yoy_instruction(question, ctx) is None, question

# Contains AI-generated edits.
