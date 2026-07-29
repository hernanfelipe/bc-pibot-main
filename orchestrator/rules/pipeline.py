"""Pipeline de reglas de negocio del nodo DATA.

Orquesta la ejecución de las reglas en el ORDEN HISTÓRICO observado en
producción (``_RULES_PIPELINE``). El orden es contrato: hay dependencias
entre reglas (anotadas abajo) y ``tests/test_rules_pipeline_order.py`` lo
pinnea — NO reordenar sin tests de regresión.
"""
from __future__ import annotations

from . import activity, calc_mode, catalog_overrides, historical, indicator, prices, regional
from ._shared import ResolvedEntities, _trace, logger

_RULES_PIPELINE = [
    calc_mode.detect_share_intent,                # CAT10
    calc_mode.natural_freq_is_prev_period,        # CAT02
    calc_mode.sa_implies_prev_period,             # CAT02
    activity.contribution_force_general,          # CAT01
    indicator.imacec_force_monthly,               # CAT03
    indicator.disambiguate_growth_to_pib,         # CAT15 — antes de CAT07/09
    activity.imacec_default_activity,             # CAT07
    prices.assign_price,                          # CAT09
    historical.apply_historical_floor,            # CAT13
    activity.contribution_demanda_interna,        # CAT01
    indicator.pib_monthly_to_quarterly,           # CAT04
    indicator.pib_annual_horizon,                 # CAT16 — después de CAT04
    regional.pib_regional_ranking,                # CAT17 — antes de CAT14
    calc_mode.default_yoy,                        # CAT14 (regional + actividad)
    regional.antartica_standalone,                # CAT12 — BUG-B2
    # Overrides del filtro de catálogo — al final: leen el indicator_ent FINAL
    # (las reglas de arriba pueden cambiarlo) y solo fijan campos *_override.
    catalog_overrides.per_capita_cuadro,          # CAT19
    catalog_overrides.ahorro_externo_cuadro,      # CAT20
]


def apply_business_rules(ent: ResolvedEntities) -> ResolvedEntities:
    """Ejecuta el pipeline en orden. Errores por regla se registran y no abortan.

    Una regla que lanza no interrumpe a las siguientes (fail-open histórico),
    pero deja una entrada ``ERROR`` en ``ent.applied_rules`` además del log:
    sin eso, la traza de QA muestra un pipeline "sano" al que simplemente le
    falta una decisión.
    """
    for rule in _RULES_PIPELINE:
        try:
            rule(ent)
        except Exception as exc:
            name = getattr(rule, "__qualname__", str(rule))
            logger.exception("[RULE] error en %s", name)
            _trace(ent, "ERROR", name, f"{type(exc).__name__}: {exc}")
    return ent
