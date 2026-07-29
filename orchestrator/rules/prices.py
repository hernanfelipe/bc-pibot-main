"""Precedencia del parámetro de precio (CAT09).

    assign_price → determina ``ent.price`` (co/enc) para la búsqueda de series.

Única responsabilidad: PRECIO (y el calc_mode/instrucción de salida que la
política de precio arrastra). Las desambiguaciones de INDICADOR que vivían acá
("crecimiento de la economía", "pib real" → PIB) se movieron a
``indicator.py::disambiguate_growth_to_pib`` (CAT15).

Precedencia:
    1) precio explícito del clasificador/normalizer → se respeta.
    2) nominal / precios corrientes / "pib real" → 'co' (regional: 'enc',
       porque el PIB regional no tiene cuadro nominal).
    3) consulta de nivel explícita → 'co' (regional: 'enc') + calc_mode=original.
    4) fallback general → 'enc'.
"""
from __future__ import annotations

from ._lexicon import LEVEL_RE, NOMINAL_RE, PIB_REAL_RE
from ._shared import ResolvedEntities, _ensure_text, _trace, norm

# calc_mode que una consulta de nivel/nominal NO debe pisar: señales de cálculo
# específicas ya resueltas (prev_period por desestacionalización, contribution,
# share). 'original' gana solo sobre el default yoy.
_PROTECTED_CALC_MODES = ("prev_period", "contribution", "share")


def _set_original_calc_mode(ent: ResolvedEntities) -> None:
    if norm(ent.calc_mode_cls) not in _PROTECTED_CALC_MODES:
        ent.calc_mode_cls = "original"


def assign_price(ent: ResolvedEntities) -> None:
    q = _ensure_text(ent.question).strip().lower()

    # Contexto regional según los heads del clasificador (declarativo, sin
    # regex sobre el texto). El PIB regional NO tiene cuadro nominal (solo
    # encadenado): forzar price='co' dejaría la búsqueda sin match.
    regional_ctx = (
        norm(ent.region_cls) in ("specific", "general")
        or bool(norm(ent.region_ent))
    )

    # 1) Respetar precio explícito detectado por normalizador/clasificador.
    if ent.price_ent in ("co", "enc"):
        ent.price = ent.price_ent
        _trace(ent, "CAT09", "assign_price", f"price={ent.price} (from price_ent)")
        return

    # 2) Nominal / precios corrientes y consultas "PIB real".
    pib_real = bool(PIB_REAL_RE.search(q))
    if NOMINAL_RE.search(q) or pib_real:
        if regional_ctx and not pib_real:
            # PIB regional nominal no existe como cuadro → nivel de la serie
            # regional (encadenada) con serie original (cbCalculo=NONE).
            ent.price = "enc"
            _set_original_calc_mode(ent)
            _trace(ent, "CAT09", "assign_price",
                   "price=enc + calc_mode=original (nominal regional sin cuadro nominal)")
            return
        ent.price = "co"
        ent.price_ent = "co"
        if pib_real:
            ent.calc_mode_cls = "original"
            if "nivel" not in q:
                ent.question = f"{_ensure_text(ent.question)} (nivel en pesos corrientes)"
            ent.historical_floor_instruction = (
                "REGLA DE SALIDA (PIB REAL): para esta consulta debes reportar "
                "el nivel original (campo value) del PIB a precios corrientes. "
                "NO uses pct ni yoy_pct como cifra principal y NO redactes la "
                "respuesta como variación porcentual."
            )
            _trace(ent, "CAT09", "assign_price",
                   "price=co + calc_mode=original (pib real query)")
        else:
            _trace(ent, "CAT09", "assign_price", "price=co (nominal query)")
        return

    # 3) Consulta de nivel explícita → serie original (cbCalculo=NONE).
    if LEVEL_RE.search(q):
        ent.price = "enc" if regional_ctx else "co"
        _set_original_calc_mode(ent)
        _trace(ent, "CAT09", "assign_price",
               f"price={ent.price} + calc_mode={ent.calc_mode_cls} "
               f"(level query, regional={regional_ctx})")
        return

    # 4) Fallback general.
    ent.price = "enc"
    _trace(ent, "CAT09", "assign_price", f"price={ent.price} (default)")
