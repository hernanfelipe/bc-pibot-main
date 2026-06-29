"""Reglas de crecimiento y frecuencia del PIB (CAT04, CAT15, CAT16).

    Rule04_CrecimientoPIB        → PIB mensual → trimestral
    Rule15_CrecimientoChileToPIB → "crecimiento de Chile en N años" → PIB
    Rule16_PibLargoPlazoAnual    → horizonte plurianual → frecuencia anual
"""
from __future__ import annotations

import re

from ._shared import ResolvedEntities, _ensure_text, _extract_year, _trace


# ============================================================================
# TIPO DE CONSULTA: 04 — CRECIMIENTO PIB (no mensual)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   El PIB no se publica mensualmente. Si la consulta llega con PIB y
#   frecuencia mensual, se redirige a trimestral, se descarta el período
#   solicitado (mes específico) y se marca req_form='latest'.
#
# Input   : ent.indicator_ent='pib', ent.frequency_ent='m'
# Output  : ent.frequency_ent='q', ent.period_ent=[], ent.req_form_cls='latest'
# ============================================================================


class Rule04_CrecimientoPIB:
    """REGLA_04_CRECIMIENTO_PIB."""

    CAT = "CAT04"

    @classmethod
    def redirect_pib_monthly_to_quarterly(cls, ent: ResolvedEntities) -> None:
        if not cls._is_pib_monthly(ent):
            return
        ent.frequency_ent = "q"
        ent.req_form_cls = "latest"
        ent.period_ent = []
        _trace(ent, cls.CAT, "redirect_pib_monthly_to_quarterly",
               "PIB mensual → trimestral")

    @staticmethod
    def _is_pib_monthly(ent: ResolvedEntities) -> bool:
        return (
            ent.indicator_ent == "pib"
            and str(ent.frequency_ent or "").strip().lower() == "m"
        )

    # Functions / Exceptions / Regex: (none)


# ============================================================================
# TIPO DE CONSULTA: 15 — CRECIMIENTO + AÑOS DE CHILE → PIB (no IMACEC)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Cuando el usuario pregunta por el "crecimiento" de Chile en un horizonte
#   de años ("últimos 10 años", "últimos años", "de los años"), el indicador
#   correcto es el PIB (no el IMACEC). El normalizer defaultea a IMACEC
#   cuando no se menciona un indicador explícito; esta regla corrige ese
#   default a PIB y deja que Rule16 setee la frecuencia anual.
#
# Input   : ent.question, ent.indicator_ent='imacec' (default), sin actividad
# Output  : ent.indicator_ent='pib', ent.frequency_ent='a' (si no se setea por Rule16)
# ============================================================================


class Rule15_CrecimientoChileToPIB:
    """REGLA_15_CRECIMIENTO_CHILE_PIB."""

    CAT = "CAT15"

    # "crecimiento" o "crecio"/"crece" como rasgo del verbo principal
    CRECIMIENTO_RE = re.compile(
        r"\bcrecimiento\b|\bcreci[oó]\b|\bcrece\b|\bcrecen\b",
        re.IGNORECASE,
    )
    # Horizonte plurianual: "años", "últimos N años", "de los últimos años"
    ANIOS_RE = re.compile(r"\baños?\b", re.IGNORECASE)
    # Guard: si menciona "mes", "trimestre" o un mes concreto, no aplica.
    GUARD_RE = re.compile(
        r"\bmes(?:es|ual)?\b|\btrimestr\w*\b|"
        r"\b(enero|febrero|marzo|abril|mayo|junio|julio|agosto|"
        r"septiembre|setiembre|octubre|noviembre|diciembre)\b",
        re.IGNORECASE,
    )

    @classmethod
    def force_pib_for_crecimiento_anual(cls, ent: ResolvedEntities) -> None:
        q = _ensure_text(ent.question)
        if not q:
            return
        if not cls.CRECIMIENTO_RE.search(q):
            return
        if not cls.ANIOS_RE.search(q):
            return
        if cls.GUARD_RE.search(q):
            return
        # Solo overridear cuando el indicador es imacec (default del normalizer)
        # y no hay actividad específica (las actividades del IMACEC — ej. minería —
        # deben mantenerse en IMACEC).
        if str(ent.indicator_ent or "").strip().lower() != "imacec":
            return
        if str(ent.activity_ent or "").strip():
            return
        ent.indicator_ent = "pib"
        # Rule16 seteará freq='a' si corresponde; aquí solo aseguramos que la
        # frecuencia mensual heredada del default IMACEC no quede colgada.
        if str(ent.frequency_ent or "").strip().lower() == "m":
            ent.frequency_ent = "a"
        _trace(
            ent,
            cls.CAT,
            "crecimiento_anios_to_pib",
            "indicator_ent=imacec→pib por 'crecimiento'+'años'",
        )


# ============================================================================
# TIPO DE CONSULTA: 16 — PIB CON HORIZONTE DE AÑOS → FRECUENCIA ANUAL
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   "PIB de los últimos N años" / "PIB en los años ..." / "PIB anual".
#   Cuando el usuario menciona un horizonte explícito en años y NO menciona
#   trimestre/mes, la frecuencia natural es anual (no trimestral por default
#   del normalizer). También limpia el período si el normalizer lo resolvió
#   incorrectamente a un solo trimestre ("últimos 10" → [2026-Q1] es bug).
#
# Input   : ent.indicator_ent='pib', question con "\d+ años" o "últimos años"
# Output  : ent.frequency_ent='a'; ent.period_ent=[] cuando el rango
#           tiene >1 año y el período es de un solo trimestre.
# ============================================================================


class Rule16_PibLargoPlazoAnual:
    """REGLA_16_PIB_LARGO_PLAZO_ANUAL."""

    CAT = "CAT16"

    # Detecta horizonte plurianual: "10 años", "últimos 10 años", "últimos años",
    # "varios años", "última década". También captura "de los últimos años".
    HORIZON_RE = re.compile(
        r"\b(?:\d+|varios|\u00faltim[oa]s?|ultim[oa]s?|pasad[oa]s?|recientes?)\s+años?\b"
        r"|\b\u00faltim[oa]\s+d[eé]cada\b"
        r"|\bultima\s+decada\b",
        re.IGNORECASE,
    )
    # Guard: si menciona "trimestre" o "mes" explícitamente, no forzar anual.
    GUARD_RE = re.compile(
        r"\btrimestr\w*\b|\bmes(?:es|ual)?\b",
        re.IGNORECASE,
    )
    # Detecta número de años en el horizonte (para limpiar período bugueado)
    N_ANIOS_RE = re.compile(r"\b(\d+)\s+años?\b", re.IGNORECASE)

    @classmethod
    def force_annual_frequency(cls, ent: ResolvedEntities) -> None:
        if str(ent.indicator_ent or "").strip().lower() != "pib":
            return
        q = _ensure_text(ent.question)
        if not q:
            return
        if not cls.HORIZON_RE.search(q):
            return
        if cls.GUARD_RE.search(q):
            return
        ent.frequency_ent = "a"
        # Limpia período bugueado: el normalizer suele resolver "últimos 10"
        # como el trimestre actual (un solo trimestre). Si el rango es
        # plurianual pero period_ent cubre <2 años, lo descartamos para que
        # el data_node elija el rango por default (toda la serie anual).
        m = cls.N_ANIOS_RE.search(q)
        n_years = int(m.group(1)) if m else 0
        period = list(ent.period_ent or [])
        if period:
            years = {y for y in (_extract_year(p) for p in period) if y is not None}
            span = (max(years) - min(years) + 1) if years else 0
            if n_years >= 2 and span < n_years:
                ent.period_ent = []
        _trace(
            ent,
            cls.CAT,
            "pib_anual_largo_plazo",
            f"frequency_ent=a (horizonte plurianual, n_anios~{n_years})",
        )
