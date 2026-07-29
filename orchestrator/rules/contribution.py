"""Reglas de contribución y participación (CAT01, CAT07, CAT10).

    Rule01_ContribucionGrupal      → contribución grupal (force general)
    Rule07_ContribucionIndividual  → default activity=imacec
    Rule10_Participaciones         → share / participaciones
"""
from __future__ import annotations

import re

from ._shared import ResolvedEntities, _trace


# ============================================================================
# TIPO DE CONSULTA: 01 — CONTRIBUCIÓN GRUPAL
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Cuando la consulta pide la contribución de grupos (ej. "qué actividades
#   contribuyeron al PIB"), pero el clasificador detectó una inversión
#   *específica* sin región ni inversión normalizada, se fuerza el desglose
#   completo (activity_cls_resolved='general'). Adicionalmente, si la
#   inversión es 'demanda_interna', se reclasifica a 'general' para abrir el
#   ranking por componentes.
#
# Input   : ent.calc_mode_cls=='contribution', ent.investment_cls=='specific',
#           ent.investment_ent vacío, ent.region_cls vacío
# Output  : ent.activity_cls_resolved='general'  /  ent.investment_cls='general'
# ============================================================================


class Rule01_ContribucionGrupal:
    """REGLA_01_CONTRIBUCION_GRUPAL."""

    CAT = "CAT01"

    # ------------------------------------------------------------------
    # LOGICA GENERAL
    # ------------------------------------------------------------------
    @classmethod
    def force_general(cls, ent: ResolvedEntities) -> None:
        if not cls._matches_force_general(ent):
            return
        ent.activity_cls_resolved = "general"
        _trace(ent, cls.CAT, "contribution_force_general",
               "activity_cls_resolved=general")

    @classmethod
    def demanda_interna(cls, ent: ResolvedEntities) -> None:
        if not cls._matches_demanda_interna(ent):
            return
        ent.investment_cls = "general"
        _trace(ent, cls.CAT, "contribution_demanda_interna",
               "investment_cls=general")

    # ------------------------------------------------------------------
    # Methods (predicates)
    # ------------------------------------------------------------------
    @staticmethod
    def _matches_force_general(ent: ResolvedEntities) -> bool:
        # El clasificador marcó la inversión como 'specific' pero NO extrajo una
        # inversión normalizada (investment_ent vacío) y no hay región: la
        # pregunta es realmente de contribución de grupos → abrir el desglose.
        return (
            ent.calc_mode_cls == "contribution"
            and ent.investment_cls == "specific"
            and ent.investment_ent in (None, "none")
            and ent.region_cls in (None, "none")
        )

    @staticmethod
    def _matches_demanda_interna(ent: ResolvedEntities) -> bool:
        return (
            ent.calc_mode_cls == "contribution"
            and ent.investment_cls == "specific"
            and ent.investment_ent == "demanda_interna"
        )

    # Functions    : (none)
    # Exceptions   : (none)
    # Regex        : (none)


# ============================================================================
# TIPO DE CONSULTA: 07 — CONTRIBUCIÓN INDIVIDUAL (default activity IMACEC)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Si el indicador es IMACEC y no se especificó actividad, se asigna
#   activity_ent='imacec' como default para que el lookup del catálogo
#   resuelva la serie agregada.
#
# Input   : ent.indicator_ent='imacec', ent.activity_ent is None
# Output  : ent.activity_ent='imacec'
# ============================================================================


class Rule07_ContribucionIndividual:
    """REGLA_07_CONTRIBUCION_INDIVIDUAL."""

    CAT = "CAT07"

    @classmethod
    def default_activity(cls, ent: ResolvedEntities) -> None:
        if not cls._needs_default(ent):
            return
        ent.activity_ent = "imacec"
        _trace(ent, cls.CAT, "imacec_default_activity", "activity=imacec")

    @staticmethod
    def _needs_default(ent: ResolvedEntities) -> bool:
        return ent.indicator_ent == "imacec" and ent.activity_ent is None

    # Functions / Exceptions / Regex: (none)


# ============================================================================
# TIPO DE CONSULTA: 10 — PARTICIPACIONES (share)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Detecta intención de participación a partir del texto ("cuánto pesa",
#   "qué porcentaje", "participación", "peso del/en") cuando hay contexto
#   de inversión PIB. Redirige a calc_mode='share', frequency='a',
#   price='co'.
#
# Input   : ent.question, ent.indicator_ent, ent.investment_cls/ent
# Output  : ent.calc_mode_cls='share', ent.frequency_ent='a', ent.price_ent='co'
#           ent.investment_cls='general' si era 'none'.
# ============================================================================


class Rule10_Participaciones:
    """REGLA_10_PARTICIPACIONES."""

    CAT = "CAT10"

    # ---- Regex --------------------------------------------------------
    INTENT_RE = re.compile(
        r"(?:cu[aá]nto\s+pesa|qu[eé]\s+porcentaje|participaci[oó]n|"
        r"peso\s+(?:del?|en))",
        re.IGNORECASE,
    )

    # ---- LOGICA GENERAL ----------------------------------------------
    @classmethod
    def detect_share_intent(cls, ent: ResolvedEntities) -> None:
        if not cls._matches(ent):
            return
        ent.calc_mode_cls = "share"
        ent.frequency_ent = "a"
        ent.price_ent = "co"
        if ent.investment_cls == "none":
            ent.investment_cls = "general"
        _trace(ent, cls.CAT, "detect_share_intent",
               "share + freq=a + price=co")

    # ---- Methods ------------------------------------------------------
    @classmethod
    def _matches(cls, ent: ResolvedEntities) -> bool:
        # Guard de indicador (común a ambos paths): IMACEC no tiene series de
        # participación, así que nunca aplicamos share sobre IMACEC.
        if str(ent.indicator_ent or "").strip().lower() not in ("pib", ""):
            return False

        # Path 1 — el clasificador ya entregó calc_mode='share' (alta confianza).
        # Aplica directamente, sin exigir la regex léxica ni contexto de inversión
        # (el clasificador cubre paráfrasis como "proporción", "qué fracción", …).
        if str(ent.calc_mode_cls or "").strip().lower() == "share":
            return True

        # Path 2 — fallback léxico: regex INTENT_RE + contexto de inversión.
        q = str(ent.question or "").strip()
        if not q or not cls.INTENT_RE.search(q):
            return False
        has_inv = (
            ent.investment_cls in ("specific", "general")
            or ent.investment_ent is not None
        )
        return has_inv

    # Functions / Exceptions: (none)
