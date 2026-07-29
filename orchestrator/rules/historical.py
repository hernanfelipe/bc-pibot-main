"""Datos históricos: pisos por indicador (CAT13).

    Rule13_Historicos → aplica pisos históricos (PIB 1960, IMACEC 1996),
    flag ``hist`` y detección de "primer dato disponible".
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ._shared import ResolvedEntities, _extract_year, _trace


# ============================================================================
# TIPO DE CONSULTA: 13 — DATOS HISTÓRICOS (pisos por indicador)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Aplica pisos históricos:
#     - IMACEC: piso 1996 (datos empalmados).
#     - PIB:    piso 1960; flag hist=1 si año < 1996.
#   Si la consulta solicita un año previo al piso, se reescribe el período
#   y se genera ``historical_floor_instruction`` para que el LLM lo informe.
#
# Input   : ent.indicator_ent, ent.period_ent
# Output  : ent.hist, ent.period_ent, ent.historical_floor_instruction
# ============================================================================


class Rule13_Historicos:
    """REGLA_13_HISTORICOS."""

    CAT = "CAT13"

    PIB_FLOOR_YEAR = 1960
    IMACEC_FLOOR_YEAR = 1996
    HIST_FLAG_YEAR = 1996

    # ---- LOGICA GENERAL ----------------------------------------------
    @classmethod
    def apply_floor(cls, ent: ResolvedEntities) -> None:
        # Detección declarativa del "primer dato disponible" vía la cabeza
        # ``req_form`` del clasificador (reemplaza el regex EARLIEST_RE sobre
        # el texto crudo, alineado con la filosofía de reglas declarativas).
        if str(ent.req_form_cls or "").strip().lower() == "earliest":
            ent.date_direction = "earliest"
            _trace(ent, cls.CAT, "earliest_intent",
                   "date_direction=earliest (req_form_cls=earliest)")
            cls._apply_earliest_defaults(ent)
            return

        indicator = str(ent.indicator_ent or "").strip().lower()
        period = list(ent.period_ent or [])
        ref_year = _extract_year(period[0]) if period else None

        if indicator == "imacec":
            cls._apply_imacec(ent, period, ref_year)
            return
        cls._apply_pib_or_other(ent, indicator, period, ref_year)

    # ---- Methods ------------------------------------------------------
    # Tabla de mapeo declarativa: freq_ent → (hist, price_default) para PIB earliest.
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

    @classmethod
    def _apply_earliest_defaults(cls, ent: ResolvedEntities) -> None:
        """Setea frecuencia, hist y price para consultas 'primer dato disponible'.

        Respeta la frecuencia que el usuario especificó explícitamente
        (trimestral → q, mensual → m). Si el usuario no especificó frecuencia,
        aplica el default del indicador según estacionalidad:
          - PIB NSA → anual (serie histórica 1960)
          - PIB SA  → trimestral (no existe histórico anual desestacionalizado)
          - IMACEC  → mensual

        Tabla de mapeo (indicator + seasonality + freq_ent → cuadro):
          pib NSA + freq=None/"a" → hist=1, price=co  → CCNN_HIST18_CORR (anual 1960)
          pib     + freq="q"      → hist=0, price=enc → CCNN2018_P0_V2   (trimestral 1996)
          pib SA  + freq=None     → hist=0, price=enc → CCNN2018_P0_V2   (trimestral, desest.)
          imacec                  → sin hist           → cuadro IMACEC según seasonality_ent
        """
        indicator = str(ent.indicator_ent or "").strip().lower()

        if indicator == "pib":
            is_sa = str(ent.seasonality_ent or "").strip().lower() == "sa"
            freq = str(ent.frequency_ent or "").strip().lower()

            # Si el usuario no pidió frecuencia válida, usar el default por estacionalidad.
            if freq not in cls._EARLIEST_PIB_DEFAULTS:
                freq = cls._EARLIEST_PIB_DEFAULT_FREQ[is_sa]

            # No existe PIB anual desestacionalizado histórico: si quedó "a" + SA,
            # subir a trimestral (única frecuencia con serie desestacionalizada).
            if is_sa and freq == "a":
                freq = "q"

            row = cls._EARLIEST_PIB_DEFAULTS[freq]
            ent.frequency_ent = freq
            ent.hist = row["hist"]
            if not ent.price_ent:
                ent.price = row["price"]
            _trace(ent, cls.CAT, "earliest_pib_defaults",
                   f"freq={ent.frequency_ent} sa={is_sa} hist={ent.hist} price={ent.price}")

        elif indicator == "imacec":
            if not ent.frequency_ent:
                ent.frequency_ent = "m"
            # IMACEC no tiene familia hist separada → hist no aplica
            _trace(ent, cls.CAT, "earliest_imacec_defaults",
                   f"freq={ent.frequency_ent}")

    @classmethod
    def _apply_imacec(
        cls, ent: ResolvedEntities, period: List[Any], ref_year: Optional[int]
    ) -> None:
        ent.hist = 0
        if ref_year is None or ref_year >= cls.IMACEC_FLOOR_YEAR:
            return
        ent.period_ent = cls._rewrite_period_to_floor(period, cls.IMACEC_FLOOR_YEAR)
        ent.historical_floor_instruction = (
            "REGLA DE DISPONIBILIDAD HISTÓRICA (IMACEC): solo hay datos "
            "empalmados de IMACEC desde 1996. Debes indicarlo explícitamente "
            "y reportar 1996 (o rango desde 1996, según corresponda)."
        )
        _trace(ent, cls.CAT, "pib_hist_flag", "IMACEC piso 1996")

    @classmethod
    def _apply_pib_or_other(
        cls,
        ent: ResolvedEntities,
        indicator: str,
        period: List[Any],
        ref_year: Optional[int],
    ) -> None:
        # BUG-B1: PIB Regional no tiene cuadro histórico separado con hist=1;
        # forzar hist=0 para que el buscador use el cuadro regional estándar.
        if str(ent.region_cls or "").strip().lower() == "specific":
            ent.hist = 0
            _trace(ent, cls.CAT, "pib_regional_no_hist_flag",
                   "region_cls=specific → hist=0 (no cuadro hist PIB regional)")
            return

        ent.hist = 1 if (ref_year is not None and ref_year < cls.HIST_FLAG_YEAR) else 0
        if indicator != "pib" or ref_year is None or ref_year >= cls.PIB_FLOOR_YEAR:
            return
        ent.period_ent = cls._rewrite_period_to_floor(period, cls.PIB_FLOOR_YEAR)
        ent.historical_floor_instruction = (
            "REGLA DE DISPONIBILIDAD HISTÓRICA (PIB): hay datos empalmados "
            "desde 1960. Debes indicarlo explícitamente y reportar 1960 "
            "(o rango desde 1960, según corresponda)."
        )
        adjusted_year = _extract_year(ent.period_ent[0]) if ent.period_ent else None
        ent.hist = 1 if (
            adjusted_year is not None and adjusted_year < cls.HIST_FLAG_YEAR
        ) else 0
        _trace(ent, cls.CAT, "pib_hist_flag", "PIB piso 1960")

    # ---- Functions ----------------------------------------------------
    @classmethod
    def _rewrite_period_to_floor(
        cls, period_ent: List[Any], floor_year: int
    ) -> List[Any]:
        if not period_ent:
            return []
        if len(period_ent) == 1:
            return [cls._replace_year_token(period_ent[0], floor_year)]
        start = cls._replace_year_token(period_ent[0], floor_year)
        end_year = _extract_year(period_ent[-1])
        end = (
            cls._replace_year_token(period_ent[-1], floor_year)
            if (end_year is not None and end_year < floor_year)
            else period_ent[-1]
        )
        return [start, end]

    @staticmethod
    def _replace_year_token(value: Any, year: int) -> str:
        text = str(value or "").strip()
        if not text:
            return str(year)
        if re.fullmatch(r"(19|20)\d{2}", text):
            return str(year)
        return re.sub(r"(19|20)\d{2}", str(year), text, count=1)

    # Exceptions / Regex: (none)
