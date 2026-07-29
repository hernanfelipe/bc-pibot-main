"""Reglas que deciden el ``calc_mode`` (CAT10, CAT02, CAT14).

    detect_share_intent          → participaciones/share (CAT10)
    natural_freq_is_prev_period  → "variación mensual/trimestral" = t-1 (CAT02)
    sa_implies_prev_period       → desestacionalizado ambiguo = t-1 (CAT02)
    default_yoy                  → PIB regional o por actividad sin señal
                                   variacional → YoY (CAT14; fusión de las
                                   antiguas Rule14 regional y Rule18 actividad)
"""
from __future__ import annotations

from typing import Optional

from ._lexicon import (
    LEVEL_HINTS_RE,
    SHARE_INTENT_RE,
    VAR_MENSUAL_RE,
    VAR_TRIMESTRAL_RE,
    YOY_KEYWORDS_RE,
)
from ._shared import ResolvedEntities, _ensure_text, _trace, norm


# ─── CAT10 — PARTICIPACIONES (share) ──────────────────────────────────────────
#
# Detecta intención de participación cuando hay contexto de inversión PIB, y
# redirige a calc_mode='share', frequency='a', price='co'. IMACEC no tiene
# series de participación, así que nunca aplica sobre IMACEC.

def detect_share_intent(ent: ResolvedEntities) -> None:
    if norm(ent.indicator_ent) not in ("pib", ""):
        return

    # Path 1 — el clasificador ya entregó calc_mode='share' (alta confianza):
    # aplica directo, sin exigir la regex léxica ni contexto de inversión (el
    # clasificador cubre paráfrasis como "proporción", "qué fracción", …).
    # Path 2 — fallback léxico: SHARE_INTENT_RE + contexto de inversión.
    if norm(ent.calc_mode_cls) != "share":
        q = _ensure_text(ent.question).strip()
        if not q or not SHARE_INTENT_RE.search(q):
            return
        has_inv = (
            ent.investment_cls in ("specific", "general")
            or ent.investment_ent is not None
        )
        if not has_inv:
            return

    ent.calc_mode_cls = "share"
    ent.frequency_ent = "a"
    ent.price_ent = "co"
    if ent.investment_cls == "none":
        ent.investment_cls = "general"
    _trace(ent, "CAT10", "detect_share_intent", "share + freq=a + price=co")


# ─── CAT02 — VARIACIONES / DESESTACIONALIZADO ─────────────────────────────────
#
# Variaciones en frecuencia natural ("variación mensual" para IMACEC,
# "variación trimestral" para PIB) refieren al período anterior (t-1), no a la
# interanual. Cuando la pregunta pide eso explícitamente, o cuando la serie es
# desestacionalizada y el calc_mode es ambiguo, se fuerza prev_period.

def _indicator_from_variation_verb(
    question: str, current_indicator: Optional[str]
) -> Optional[str]:
    indicator = norm(current_indicator)
    if indicator == "imacec" and VAR_MENSUAL_RE.search(question):
        return "imacec"
    if indicator == "pib" and VAR_TRIMESTRAL_RE.search(question):
        return "pib"
    if not indicator:
        if VAR_MENSUAL_RE.search(question):
            return "imacec"
        if VAR_TRIMESTRAL_RE.search(question):
            return "pib"
    return None


def natural_freq_is_prev_period(ent: ResolvedEntities) -> None:
    q = ent.question or ""
    if not q or YOY_KEYWORDS_RE.search(q):
        return
    if norm(ent.calc_mode_cls) in ("contribution", "share", "prev_period"):
        return
    matched_indicator = _indicator_from_variation_verb(q, ent.indicator_ent)
    if matched_indicator is None:
        return
    ent.indicator_ent = matched_indicator
    ent.calc_mode_cls = "prev_period"
    ent.seasonality_ent = "sa"
    _trace(ent, "CAT02", "natural_freq_is_prev_period",
           f"variación natural {matched_indicator} → prev_period+sa")


def sa_implies_prev_period(ent: ResolvedEntities) -> None:
    if norm(ent.seasonality_ent) != "sa":
        return
    if norm(ent.calc_mode_cls) not in ("", "original"):
        return
    if YOY_KEYWORDS_RE.search(ent.question or ""):
        return
    ent.calc_mode_cls = "prev_period"
    _trace(ent, "CAT02", "sa_implies_prev_period",
           "seasonality=sa + ambiguo → prev_period")


# ─── CAT14 — PIB REGIONAL / POR ACTIVIDAD · default YoY ───────────────────────
#
# La convención canónica del BCCh para PIB regional y PIB por actividad es la
# variación interanual (YoY): es la vista por defecto de sus cuadros BDE, y en
# la familia de niveles la organización de series difiere (buscar "pib minero"
# por nivel puede devolver "pib no minero"). Si el clasificador no detectó
# intención variacional (calc_mode=original) y el usuario no pidió el NIVEL
# explícitamente (LEVEL_HINTS_RE), se fuerza calc_mode='yoy' para que:
#   1. `_instructions.py::_is_level_only_query` NO tome la ruta de NIVEL.
#   2. El URL builder use cbCalculo=YTYPCT (consistente con el cuadro BDE).
#   3. El LLM reporte yoy_pct y no el monto en miles de millones.
#
# Fusión de las antiguas Rule14 (regional) y Rule18 (actividad): misma cadena
# de guardas, ramas excluyentes. req_form acepta point/latest/range para ambas
# (antes regional no aceptaba range).

_YOY_REQ_FORMS = ("point", "latest", "range")


def default_yoy(ent: ResolvedEntities) -> None:
    if norm(ent.indicator_ent) != "pib":
        return
    if norm(ent.calc_mode_cls) != "original":
        return
    if norm(ent.req_form_cls) not in _YOY_REQ_FORMS:
        return
    if LEVEL_HINTS_RE.search(_ensure_text(ent.question)):
        return

    regional = norm(ent.region_cls) == "specific" and bool(norm(ent.region_ent))
    activity = (
        not regional
        and norm(ent.region_cls) != "specific"
        and norm(ent.activity_cls) == "specific"
        and bool(norm(ent.activity_ent))
    )
    if regional:
        ent.calc_mode_cls = "yoy"
        _trace(ent, "CAT14", "pib_regional_default_yoy",
               f"region_ent={ent.region_ent} → calc_mode=yoy")
    elif activity:
        ent.calc_mode_cls = "yoy"
        _trace(ent, "CAT14", "pib_activity_default_yoy",
               f"activity_ent={ent.activity_ent} → calc_mode=yoy")
