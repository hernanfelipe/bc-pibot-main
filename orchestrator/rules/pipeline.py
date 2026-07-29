"""Pipeline de reglas de negocio del nodo DATA.

Orquesta la ejecución de las reglas en el ORDEN HISTÓRICO observado en
producción (``_RULES_PIPELINE``). El orden es contrato: hay dependencias
entre reglas (anotadas abajo) y ``tests/test_rules_pipeline_order.py`` lo
pinnea — NO reordenar sin tests de regresión.
"""
from __future__ import annotations

from ._shared import ResolvedEntities, _trace, logger
from .catalog_overrides import Rule19_PerCapitaCuadro, Rule20_AhorroExternoCuadro
from .contribution import (
    Rule01_ContribucionGrupal,
    Rule07_ContribucionIndividual,
    Rule10_Participaciones,
)
from .historical import Rule13_Historicos
from .imacec import Rule03_ValidacionPeriodoIMACEC
from .pib_activity import Rule18_PibActivityDefaultYoY
from .pib_growth import (
    Rule04_CrecimientoPIB,
    Rule15_CrecimientoChileToPIB,
    Rule16_PibLargoPlazoAnual,
)
from .pib_regional import (
    Rule12_PibRegional,
    Rule14_PibRegionalDefaultYoY,
    Rule17_PibRegionalRanking,
)
from .prices import Rule09_NivelesNominales
from .seasonality import Rule02_VariacionesDesest


# ============================================================================
# PIPELINE — apply_business_rules
# ============================================================================
#
# Mantiene el ORDEN HISTÓRICO de invocación para preservar el comportamiento
# observado en producción. NO reordenar sin tests de regresión.
# ============================================================================


_RULES_PIPELINE = [
    Rule10_Participaciones.detect_share_intent,
    Rule02_VariacionesDesest.natural_freq_is_prev_period,
    Rule02_VariacionesDesest.sa_implies_prev_period,
    Rule01_ContribucionGrupal.force_general,
    Rule03_ValidacionPeriodoIMACEC.force_monthly,
    Rule15_CrecimientoChileToPIB.force_pib_for_crecimiento_anual,  # antes de Rule07/09
    Rule07_ContribucionIndividual.default_activity,
    Rule09_NivelesNominales.assign_price,
    Rule13_Historicos.apply_floor,
    Rule01_ContribucionGrupal.demanda_interna,
    Rule04_CrecimientoPIB.redirect_pib_monthly_to_quarterly,
    Rule16_PibLargoPlazoAnual.force_annual_frequency,              # después de Rule04
    Rule17_PibRegionalRanking.force_regional_ranking,     # antes de Rule14
    Rule14_PibRegionalDefaultYoY.force_yoy,
    Rule18_PibActivityDefaultYoY.force_yoy,         # PIB por actividad (no regional)
    Rule12_PibRegional.flag_antartica_standalone,   # BUG-B2: alias geográfico
    # Overrides del filtro de catálogo — al final: leen el indicator_ent FINAL
    # (las reglas de arriba pueden cambiarlo) y solo fijan campos *_override.
    Rule19_PerCapitaCuadro.force_no_activity,
    Rule20_AhorroExternoCuadro.force_own_cuadro,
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
