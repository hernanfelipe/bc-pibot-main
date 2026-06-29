"""Variaciones y series desestacionalizadas (CAT02).

    Rule02_VariacionesDesest → variación natural (prev_period) y
    detección de intención "valor desestacionalizado".
"""
from __future__ import annotations

import re
from typing import Optional

from ._shared import ResolvedEntities, _trace


# ============================================================================
# TIPO DE CONSULTA: 02 — VARIACIONES / DESESTACIONALIZADO
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Variaciones en frecuencia natural ("variación mensual" para IMACEC,
#   "variación trimestral" para PIB) refieren al período anterior (t-1), no
#   a la interanual. Cuando la pregunta pide eso explícitamente, o cuando
#   la serie es desestacionalizada y el calc_mode es ambiguo, forzamos
#   calc_mode='prev_period'.
#
#   También cubre el override de RUTEO usado por ingest.py: detección de
#   intención "valor desestacionalizado" → routing data (no methodology).
#
# Input   : ent.question, ent.indicator_ent, ent.seasonality_ent
# Output  : ent.calc_mode_cls='prev_period', ent.seasonality_ent='sa'
#           (y eventualmente ent.indicator_ent inferido del verbo)
# ============================================================================


class Rule02_VariacionesDesest:
    """REGLA_02_VARIACIONES_DESEST."""

    CAT = "CAT02"

    # ---- Regex --------------------------------------------------------
    YOY_KEYWORDS_RE = re.compile(
        r"\b("
        r"interanual(?:es)?|"
        r"a[nñ]o\s+anterior|"
        r"mismo\s+per[ií]odo\s+del\s+a[nñ]o|"
        r"mismo\s+mes\s+del\s+a[nñ]o|"
        r"mismo\s+trimestre\s+del\s+a[nñ]o|"
        r"12\s*meses|doce\s+meses|"
        r"respecto\s+al\s+a[nñ]o\s+anterior|"
        r"variaci[oó]n\s+anual"
        r")\b",
        re.IGNORECASE,
    )
    VAR_MENSUAL_RE = re.compile(r"variaci[oó]n\s+mensual", re.IGNORECASE)
    VAR_TRIMESTRAL_RE = re.compile(r"variaci[oó]n\s+trimestral", re.IGNORECASE)
    VALUE_DESEST_RE = re.compile(
        r"\b(valor|cu[aá]nto|cu[aá]nta|nivel|cifra|dato|cu[aá]l\s+es)\b.{0,40}"
        r"\b(desestacionaliz\w*|sin\s+estacionalidad|"
        r"ajustad[oa]\s+por\s+estacionalidad)\b"
        r"|"
        r"\b(desestacionaliz\w*|sin\s+estacionalidad)\b.{0,40}"
        r"\b(valor|cu[aá]nto|cu[aá]nta|nivel|cifra|dato)\b",
        re.IGNORECASE,
    )

    # ---- LOGICA GENERAL ----------------------------------------------
    @classmethod
    def natural_freq_is_prev_period(cls, ent: ResolvedEntities) -> None:
        q = ent.question or ""
        if not q or cls.YOY_KEYWORDS_RE.search(q):
            return
        if str(ent.calc_mode_cls or "").strip().lower() in (
            "contribution", "share", "prev_period"
        ):
            return

        matched_indicator = cls._infer_indicator_from_verb(q, ent.indicator_ent)
        if matched_indicator is None:
            return

        ent.indicator_ent = matched_indicator
        ent.calc_mode_cls = "prev_period"
        ent.seasonality_ent = "sa"
        _trace(ent, cls.CAT, "natural_freq_is_prev_period",
               f"variación natural {matched_indicator} → prev_period+sa")

    @classmethod
    def sa_implies_prev_period(cls, ent: ResolvedEntities) -> None:
        if str(ent.seasonality_ent or "").strip().lower() != "sa":
            return
        if str(ent.calc_mode_cls or "").strip().lower() not in ("", "original"):
            return
        if cls.YOY_KEYWORDS_RE.search(ent.question or ""):
            return
        ent.calc_mode_cls = "prev_period"
        _trace(ent, cls.CAT, "sa_implies_prev_period",
               "seasonality=sa + ambiguo → prev_period")

    # ---- Methods ------------------------------------------------------
    @classmethod
    def _infer_indicator_from_verb(
        cls, question: str, current_indicator: Optional[str]
    ) -> Optional[str]:
        indicator = str(current_indicator or "").strip().lower()
        if indicator == "imacec" and cls.VAR_MENSUAL_RE.search(question):
            return "imacec"
        if indicator == "pib" and cls.VAR_TRIMESTRAL_RE.search(question):
            return "pib"
        if not indicator:
            if cls.VAR_MENSUAL_RE.search(question):
                return "imacec"
            if cls.VAR_TRIMESTRAL_RE.search(question):
                return "pib"
        return None

    # ---- Functions (ruteo) -------------------------------------------
    @classmethod
    def is_value_desestacionalizado(cls, question: str) -> bool:
        """Override de ruteo (ingest.py): True si la intención es pedir el
        valor de la serie desestacionalizada."""
        return bool(question) and bool(cls.VALUE_DESEST_RE.search(question))

    # Exceptions: si la pregunta contiene yoy explícito, no se aplica.
