"""Overrides del filtro de catálogo (CAT19, CAT20).

    Rule19_PerCapitaCuadro     → per cápita fuerza has_activity=0
    Rule20_AhorroExternoCuadro → ahorro externo fuerza has_investment=0 y
                                 retira el filtro de price

Reglas de compatibilidad entre lo que etiqueta el clasificador y cómo están
clasificados los cuadros en el data_store. Vivían inline en
``graph/nodes/data.py::_build_search_kwargs`` (sin traza); acá se expresan
como reglas del pipeline que fijan los campos ``has_activity_override`` /
``has_investment_override`` / ``drop_price_filter`` de ``ResolvedEntities``
— ``_build_search_kwargs`` solo los aplica sobre los kwargs ya construidos.
"""
from __future__ import annotations

from ._shared import ResolvedEntities, _trace


# ============================================================================
# TIPO DE CONSULTA: 19 — PER CÁPITA · cuadro sin desglose por actividad
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   per cápita es un modificador del indicador, NO una actividad: los cuadros
#   de PIB per cápita (nacional y regional) no están desglosados por actividad
#   (has_activity=0). El clasificador puede etiquetar "per cápita" como span de
#   actividad (activity_cls=specific → has_activity=1), lo que impediría hacer
#   match con el cuadro regional per cápita (has_activity=0). Se fuerza 0.
#
# Input   : ent.indicator_ent == 'pib_per_capita'
# Output  : ent.has_activity_override = 0
# ============================================================================


class Rule19_PerCapitaCuadro:
    """REGLA_19_PER_CAPITA_CUADRO."""

    CAT = "CAT19"

    @classmethod
    def force_no_activity(cls, ent: ResolvedEntities) -> None:
        if str(ent.indicator_ent or "").strip().lower() != "pib_per_capita":
            return
        ent.has_activity_override = 0
        _trace(ent, cls.CAT, "per_capita_cuadro",
               "has_activity=0 (los cuadros per cápita no se desglosan por actividad)")

    # Methods / Functions / Exceptions / Regex: (none)


# ============================================================================
# TIPO DE CONSULTA: 20 — AHORRO EXTERNO · cuadro propio (CCNN2018_M3)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Ahorro externo es un indicador propio (cuadro CCNN2018_M3), NO un
#   componente del Gasto del PIB. El clasificador lo tagea como investment
#   (investment_cls=specific → has_investment=1), lo que impediría el match
#   con su cuadro (has_investment=0). Se fuerza 0, análogo al caso per cápita.
#   Además el indicador identifica unívocamente el cuadro y la serie solo
#   existe a precios corrientes; NO se restringe por price, porque Rule09 fija
#   price=enc por defecto en consultas bare ("ahorro externo del 1T2026") y
#   dejaría la búsqueda sin match contra el cuadro (price=co). Con price=co
#   explícito ("a precios corrientes") también matchea al no estar la clave
#   en los kwargs.
#
# Input   : ent.indicator_ent ∈ {'ahorro_externo', 'ahorro_externo_pib'}
# Output  : ent.has_investment_override = 0, ent.drop_price_filter = True
# ============================================================================


class Rule20_AhorroExternoCuadro:
    """REGLA_20_AHORRO_EXTERNO_CUADRO."""

    CAT = "CAT20"

    @classmethod
    def force_own_cuadro(cls, ent: ResolvedEntities) -> None:
        if str(ent.indicator_ent or "").strip().lower() not in (
            "ahorro_externo", "ahorro_externo_pib",
        ):
            return
        ent.has_investment_override = 0
        ent.drop_price_filter = True
        _trace(ent, cls.CAT, "ahorro_externo_cuadro",
               "has_investment=0 + sin filtro price (cuadro propio CCNN2018_M3, "
               "solo existe a precios corrientes)")

    # Methods / Functions / Exceptions / Regex: (none)
