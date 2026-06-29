"""Validación de período del IMACEC (CAT03).

    Rule03_ValidacionPeriodoIMACEC → fuerza frecuencia mensual.
"""
from __future__ import annotations

from ._shared import ResolvedEntities, _trace


# ============================================================================
# TIPO DE CONSULTA: 03 — VALIDACIÓN DE PERÍODO (IMACEC)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   IMACEC sólo se publica con frecuencia mensual. Si el clasificador asignó
#   otra frecuencia (anual / trimestral) cuando indicator='imacec', se fuerza
#   frequency_ent='m'.
#
# Input   : ent.indicator_ent='imacec', ent.frequency_ent != 'm'
# Output  : ent.frequency_ent='m'
# ============================================================================


class Rule03_ValidacionPeriodoIMACEC:
    """REGLA_03_VALIDACION_PERIODO_IMACEC."""

    CAT = "CAT03"

    @classmethod
    def force_monthly(cls, ent: ResolvedEntities) -> None:
        if not cls._is_imacec_non_monthly(ent):
            return
        ent.frequency_ent = "m"
        _trace(ent, cls.CAT, "imacec_force_monthly", "frequency=m")

    @staticmethod
    def _is_imacec_non_monthly(ent: ResolvedEntities) -> bool:
        return (
            str(ent.indicator_ent or "").strip().lower() == "imacec"
            and str(ent.frequency_ent or "").strip().lower() != "m"
        )

    # Functions / Exceptions / Regex: (none)
