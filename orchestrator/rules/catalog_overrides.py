"""Overrides del filtro de catálogo (CAT19, CAT20).

    per_capita_cuadro      → per cápita fuerza has_activity=0 (CAT19)
    ahorro_externo_cuadro  → ahorro externo fuerza has_investment=0 y retira
                             el filtro de price (CAT20)

Reglas de compatibilidad entre lo que etiqueta el clasificador y cómo están
clasificados los cuadros en el data_store. Vivían inline en
``graph/nodes/data.py::_build_search_kwargs`` (sin traza); acá se expresan
como reglas del pipeline que fijan los campos ``has_activity_override`` /
``has_investment_override`` / ``drop_price_filter`` de ``ResolvedEntities``
— ``_build_search_kwargs`` solo los aplica sobre los kwargs ya construidos.

Van al FINAL del pipeline: leen el ``indicator_ent`` FINAL (las reglas
anteriores pueden cambiarlo) y solo fijan campos ``*_override``.
"""
from __future__ import annotations

from ._shared import ResolvedEntities, _trace, norm


# ─── CAT19 — per cápita: cuadro sin desglose por actividad ────────────────────
#
# per cápita es un modificador del indicador, NO una actividad: los cuadros de
# PIB per cápita (nacional y regional) no están desglosados por actividad
# (has_activity=0). El clasificador puede etiquetar "per cápita" como span de
# actividad (activity_cls=specific → has_activity=1), lo que impediría el match
# con el cuadro per cápita. Se fuerza 0.

def per_capita_cuadro(ent: ResolvedEntities) -> None:
    if norm(ent.indicator_ent) != "pib_per_capita":
        return
    ent.has_activity_override = 0
    _trace(ent, "CAT19", "per_capita_cuadro",
           "has_activity=0 (los cuadros per cápita no se desglosan por actividad)")


# ─── CAT20 — ahorro externo: cuadro propio (CCNN2018_M3) ──────────────────────
#
# Ahorro externo es un indicador propio, NO un componente del Gasto del PIB. El
# clasificador lo tagea como investment (investment_cls=specific →
# has_investment=1), lo que impediría el match con su cuadro (has_investment=0).
# Se fuerza 0, análogo al caso per cápita. Además el indicador identifica
# unívocamente el cuadro y la serie solo existe a precios corrientes; NO se
# restringe por price, porque CAT09 fija price=enc por defecto en consultas
# bare ("ahorro externo del 1T2026") y dejaría la búsqueda sin match contra el
# cuadro (price=co). Con price=co explícito también matchea al no estar la
# clave en los kwargs.

def ahorro_externo_cuadro(ent: ResolvedEntities) -> None:
    if norm(ent.indicator_ent) not in ("ahorro_externo", "ahorro_externo_pib"):
        return
    ent.has_investment_override = 0
    ent.drop_price_filter = True
    _trace(ent, "CAT20", "ahorro_externo_cuadro",
           "has_investment=0 + sin filtro price (cuadro propio CCNN2018_M3, "
           "solo existe a precios corrientes)")
