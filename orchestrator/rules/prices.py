"""Niveles / nominales y desambiguación de precio (CAT09).

    Rule09_NivelesNominales → determina ``price`` (co/enc) y desambigua
    consultas de PIB real / crecimiento de la economía.
"""
from __future__ import annotations

import re

from ._shared import ResolvedEntities, _ensure_text, _trace


# ============================================================================
# TIPO DE CONSULTA: 09 — NIVELES / NOMINALES (precio)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Determina el parámetro de precio para la búsqueda de series con
#   precedencia explícita:
#   1) Si el clasificador detectó precio explícito ('enc' o 'co'), se respeta.
#   2) Si la consulta es nominal/precios corrientes, forzar 'co'.
#   3) Si la consulta pide PIB real, tratarla bajo política de precios
#      corrientes y priorizar nivel original.
#   4) Si la consulta pide nivel explícito, por defecto responder en 'co'.
#   5) Fallback general: 'enc'.
#
# Input   : ent.price_ent, ent.question
# Output  : ent.price, ent.calc_mode_cls (en consultas PIB real)
# ============================================================================


class Rule09_NivelesNominales:
    """REGLA_09_NIVELES_NOMINALES."""

    CAT = "CAT09"

    LEVEL_RE = re.compile(
        r"\bnivel(?:es)?\s+de(?:l|la)?\s+(?!variaci|crecimient|ca[ií]da|aceleraci|alza|subid|bajad)\w+",
        re.IGNORECASE,
    )
    NOMINAL_RE = re.compile(
        r"\bnominal(?:es)?\b|\bprecios?\s+corrientes?\b",
        re.IGNORECASE,
    )
    PIB_REAL_RE = re.compile(
        r"\bpib\b.*\breal(?:es)?\b|\breal(?:es)?\b.*\bpib\b",
        re.IGNORECASE,
    )
    ECONOMY_GROWTH_RE = re.compile(
        r"\b(crec\w*|variaci[oó]n|cay[oó]|ca[ií]da|aument[oó]|expand[ií]\w*|expansi[oó]n)\b"
        r".*\b(econom[ií]a|actividad\s+econ[oó]mica)\b"
        r"|\b(econom[ií]a|actividad\s+econ[oó]mica)\b"
        r".*\b(crec\w*|variaci[oó]n|cay[oó]|ca[ií]da|aument[oó]|expand[ií]\w*|expansi[oó]n)\b",
        re.IGNORECASE,
    )
    YEAR_WORD_RE = re.compile(r"\ba[nñ]os?\b", re.IGNORECASE)

    @classmethod
    def assign_price(cls, ent: ResolvedEntities) -> None:
        q = _ensure_text(ent.question).strip().lower()

        # Contexto regional según los heads del clasificador (declarativo, sin
        # regex sobre el texto). El PIB regional NO tiene cuadro nominal (solo
        # encadenado), por lo que forzar price='co' dejaría la búsqueda sin match.
        regional_ctx = (
            str(ent.region_cls or "").strip().lower() in ("specific", "general")
            or bool(str(ent.region_ent or "").strip())
        )

        # Desambiguación anual: "crecimiento de la economía" con mención de
        # años (explícita o relativa) siempre debe resolver a PIB, no IMACEC.
        if cls.ECONOMY_GROWTH_RE.search(q) and cls.YEAR_WORD_RE.search(q):
            ent.indicator_ent = "pib"
            ent.frequency_ent = "a"
            if str(ent.activity_ent or "").strip().lower() == "imacec":
                ent.activity_ent = None
            _trace(
                ent,
                cls.CAT,
                "economy_growth_years_disambiguation",
                "indicator=pib, frequency=a",
            )

        # Desambiguación: si "pib real" quedó como IMACEC, corregir a PIB.
        if cls.PIB_REAL_RE.search(q) and str(ent.indicator_ent or "").strip().lower() == "imacec":
            ent.indicator_ent = "pib"
            if str(ent.frequency_ent or "").strip().lower() == "m":
                ent.frequency_ent = "a" if cls.YEAR_WORD_RE.search(q) else "q"
            _trace(
                ent,
                cls.CAT,
                "pib_real_disambiguation",
                f"indicator={ent.indicator_ent}, frequency={ent.frequency_ent}",
            )

        # 1) Respetar precio explícito detectado por normalizador/clasificador.
        if ent.price_ent in ("co", "enc"):
            ent.price = ent.price_ent
            _trace(ent, cls.CAT, "assign_price", f"price={ent.price} (from price_ent)")
            return

        # 2) Nominal / precios corrientes y consultas "PIB real".
        if cls.NOMINAL_RE.search(q) or cls.PIB_REAL_RE.search(q):
            # PIB regional nominal no existe como cuadro → nivel de la serie
            # regional (encadenada) con serie original (cbCalculo=NONE).
            if regional_ctx and not cls.PIB_REAL_RE.search(q):
                ent.price = "enc"
                # 'original' gana sobre el default yoy, pero NO sobre señales de
                # cálculo específicas ya resueltas (prev_period por desestacionali-
                # zación, contribution, share).
                if str(ent.calc_mode_cls or "").strip().lower() not in (
                    "prev_period", "contribution", "share",
                ):
                    ent.calc_mode_cls = "original"
                _trace(ent, cls.CAT, "assign_price",
                       "price=enc + calc_mode=original (nominal regional sin cuadro nominal)")
                return
            ent.price = "co"
            ent.price_ent = "co"
            if cls.PIB_REAL_RE.search(q):
                ent.calc_mode_cls = "original"
                if "nivel" not in q:
                    ent.question = f"{_ensure_text(ent.question)} (nivel en pesos corrientes)"
                ent.historical_floor_instruction = (
                    "REGLA DE SALIDA (PIB REAL): para esta consulta debes reportar "
                    "el nivel original (campo value) del PIB a precios corrientes. "
                    "NO uses pct ni yoy_pct como cifra principal y NO redactes la "
                    "respuesta como variación porcentual."
                )
                _trace(ent, cls.CAT, "assign_price", "price=co + calc_mode=original (pib real query)")
            else:
                _trace(ent, cls.CAT, "assign_price", "price=co (nominal query)")
            return

        # 3) Consulta de nivel explícita.
        if cls.LEVEL_RE.search(q):
            # Regional: usar encadenado (no hay cuadro regional nominal).
            ent.price = "enc" if regional_ctx else "co"
            # NIVEL explícito → serie original (cbCalculo=NONE); gana sobre el
            # default global yoy PERO respeta señales de cálculo específicas ya
            # resueltas (prev_period por desestacionalización, contribution, share).
            # Rule14 respeta 'original' cuando hay hint de nivel.
            if str(ent.calc_mode_cls or "").strip().lower() not in (
                "prev_period", "contribution", "share",
            ):
                ent.calc_mode_cls = "original"
            _trace(ent, cls.CAT, "assign_price",
                   f"price={ent.price} + calc_mode={ent.calc_mode_cls} (level query, regional={regional_ctx})")
            return

        # 4) Fallback general.
        ent.price = "enc"
        _trace(ent, cls.CAT, "assign_price", f"price={ent.price} (default)")

    # Methods / Functions / Exceptions / Regex: (none)
