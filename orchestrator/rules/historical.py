"""Datos históricos: pisos por indicador (CAT13).

    apply_historical_floor → pisos históricos (PIB 1960, IMACEC 1996), flag
    ``hist`` y defaults de "primer dato disponible" (earliest).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ._shared import ResolvedEntities, _extract_year, _trace, norm

PIB_FLOOR_YEAR = 1960
IMACEC_FLOOR_YEAR = 1996
HIST_FLAG_YEAR = 1996

# Tabla declarativa: freq_ent → (hist, price_default) para PIB earliest.
# Fuente de verdad: tabla de negocio ANALISIS_MODELO_SOLUCION.txt
_EARLIEST_PIB_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "a": {"hist": 1, "price": "co"},   # anual  · CCNN_HIST18_CORR · 1960 · corrientes
    "q": {"hist": 0, "price": "enc"},  # trimestral · CCNN2018_P0_V2 · 1996 · encadenado
    "m": {"hist": 0, "price": "enc"},  # mensual    · encadenado
}

# Frecuencia por defecto de PIB earliest cuando el usuario NO especifica una,
# según estacionalidad. No existe serie PIB anual desestacionalizada histórica:
# el PIB desestacionalizado solo se publica trimestral (referencia 2018).
_EARLIEST_PIB_DEFAULT_FREQ: Dict[bool, str] = {
    False: "a",   # NSA → serie histórica anual (CCNN_HIST18_CORR, 1960)
    True:  "q",   # SA  → trimestral referencia 2018 (CCNN2018_P0_V2)
}


def apply_historical_floor(ent: ResolvedEntities) -> None:
    """CAT13 — pisos históricos + defaults earliest.

    - IMACEC: piso 1996 (datos empalmados).
    - PIB:    piso 1960; flag hist=1 si año < 1996.
    Si la consulta pide un año previo al piso, se reescribe el período y se
    genera ``historical_floor_instruction`` para que el LLM lo informe.
    """
    # Detección declarativa del "primer dato disponible" vía la cabeza
    # ``req_form`` del clasificador (sin regex sobre el texto crudo).
    if norm(ent.req_form_cls) == "earliest":
        ent.date_direction = "earliest"
        _trace(ent, "CAT13", "earliest_intent",
               "date_direction=earliest (req_form_cls=earliest)")
        _apply_earliest_defaults(ent)
        return

    indicator = norm(ent.indicator_ent)
    period = list(ent.period_ent or [])
    ref_year = _extract_year(period[0]) if period else None

    if indicator == "imacec":
        _apply_imacec_floor(ent, period, ref_year)
    else:
        _apply_pib_floor(ent, indicator, period, ref_year)


def _apply_earliest_defaults(ent: ResolvedEntities) -> None:
    """Setea frecuencia, hist y price para consultas 'primer dato disponible'.

    Respeta la frecuencia que el usuario especificó explícitamente. Si no
    especificó, aplica el default del indicador según estacionalidad:
      - PIB NSA → anual (serie histórica 1960)
      - PIB SA  → trimestral (no existe histórico anual desestacionalizado)
      - IMACEC  → mensual

    Tabla de mapeo (indicator + seasonality + freq_ent → cuadro):
      pib NSA + freq=None/"a" → hist=1, price=co  → CCNN_HIST18_CORR (anual 1960)
      pib     + freq="q"      → hist=0, price=enc → CCNN2018_P0_V2   (trimestral 1996)
      pib SA  + freq=None     → hist=0, price=enc → CCNN2018_P0_V2   (trimestral, desest.)
      imacec                  → sin hist           → cuadro IMACEC según seasonality_ent
    """
    indicator = norm(ent.indicator_ent)

    if indicator == "pib":
        is_sa = norm(ent.seasonality_ent) == "sa"
        freq = norm(ent.frequency_ent)

        # Sin frecuencia válida del usuario → default por estacionalidad.
        if freq not in _EARLIEST_PIB_DEFAULTS:
            freq = _EARLIEST_PIB_DEFAULT_FREQ[is_sa]

        # No existe PIB anual desestacionalizado histórico: si quedó "a" + SA,
        # subir a trimestral (única frecuencia con serie desestacionalizada).
        if is_sa and freq == "a":
            freq = "q"

        row = _EARLIEST_PIB_DEFAULTS[freq]
        ent.frequency_ent = freq
        ent.hist = row["hist"]
        if not ent.price_ent:
            ent.price = row["price"]
        _trace(ent, "CAT13", "earliest_pib_defaults",
               f"freq={ent.frequency_ent} sa={is_sa} hist={ent.hist} price={ent.price}")

    elif indicator == "imacec":
        if not ent.frequency_ent:
            ent.frequency_ent = "m"
        # IMACEC no tiene familia hist separada → hist no aplica.
        _trace(ent, "CAT13", "earliest_imacec_defaults",
               f"freq={ent.frequency_ent}")


def _apply_imacec_floor(
    ent: ResolvedEntities, period: List[Any], ref_year: Optional[int]
) -> None:
    ent.hist = 0
    if ref_year is None or ref_year >= IMACEC_FLOOR_YEAR:
        return
    ent.period_ent = _rewrite_period_to_floor(period, IMACEC_FLOOR_YEAR)
    ent.historical_floor_instruction = (
        "REGLA DE DISPONIBILIDAD HISTÓRICA (IMACEC): solo hay datos "
        "empalmados de IMACEC desde 1996. Debes indicarlo explícitamente "
        "y reportar 1996 (o rango desde 1996, según corresponda)."
    )
    _trace(ent, "CAT13", "pib_hist_flag", "IMACEC piso 1996")


def _apply_pib_floor(
    ent: ResolvedEntities,
    indicator: str,
    period: List[Any],
    ref_year: Optional[int],
) -> None:
    # BUG-B1: PIB Regional no tiene cuadro histórico separado con hist=1;
    # forzar hist=0 para que el buscador use el cuadro regional estándar.
    if norm(ent.region_cls) == "specific":
        ent.hist = 0
        _trace(ent, "CAT13", "pib_regional_no_hist_flag",
               "region_cls=specific → hist=0 (no cuadro hist PIB regional)")
        return

    ent.hist = 1 if (ref_year is not None and ref_year < HIST_FLAG_YEAR) else 0
    if indicator != "pib" or ref_year is None or ref_year >= PIB_FLOOR_YEAR:
        return
    ent.period_ent = _rewrite_period_to_floor(period, PIB_FLOOR_YEAR)
    ent.historical_floor_instruction = (
        "REGLA DE DISPONIBILIDAD HISTÓRICA (PIB): hay datos empalmados "
        "desde 1960. Debes indicarlo explícitamente y reportar 1960 "
        "(o rango desde 1960, según corresponda)."
    )
    adjusted_year = _extract_year(ent.period_ent[0]) if ent.period_ent else None
    ent.hist = 1 if (
        adjusted_year is not None and adjusted_year < HIST_FLAG_YEAR
    ) else 0
    _trace(ent, "CAT13", "pib_hist_flag", "PIB piso 1960")


def _rewrite_period_to_floor(period_ent: List[Any], floor_year: int) -> List[Any]:
    if not period_ent:
        return []
    if len(period_ent) == 1:
        return [_replace_year_token(period_ent[0], floor_year)]
    start = _replace_year_token(period_ent[0], floor_year)
    end_year = _extract_year(period_ent[-1])
    end = (
        _replace_year_token(period_ent[-1], floor_year)
        if (end_year is not None and end_year < floor_year)
        else period_ent[-1]
    )
    return [start, end]


def _replace_year_token(value: Any, year: int) -> str:
    text = str(value or "").strip()
    if not text:
        return str(year)
    if re.fullmatch(r"(19|20)\d{2}", text):
        return str(year)
    return re.sub(r"(19|20)\d{2}", str(year), text, count=1)
