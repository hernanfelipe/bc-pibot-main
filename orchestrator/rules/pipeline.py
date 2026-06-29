"""Pipeline de reglas de negocio + aliases de compatibilidad.

Orquesta la ejecución de las reglas en el ORDEN HISTÓRICO observado en
producción (``_RULES_PIPELINE``) y expone los aliases planos a nivel
módulo (regex, predicados ``_is_*`` y funciones ``_rule_*``) usados por
``orchestrator.graph.nodes.ingest`` y por ``check_files_rules.py``.

NO reordenar ``_RULES_PIPELINE`` sin tests de regresión.
"""
from __future__ import annotations

from typing import Any, Dict

from ._shared import ResolvedEntities, logger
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
from .routing import Rule05_FueraDeAlcance, Rule06_Calendario, RuleGreeting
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
]


def apply_business_rules(ent: ResolvedEntities) -> ResolvedEntities:
    """Ejecuta el pipeline en orden. Errores por regla se loguean y no abortan."""
    for rule in _RULES_PIPELINE:
        try:
            rule(ent)
        except Exception:
            logger.exception("[RULE] error en %s", getattr(rule, "__qualname__", rule))
    return ent


# ============================================================================
# BACKWARD-COMPAT — aliases planos a nivel módulo
# ============================================================================
#
# Estos nombres se mantienen para no romper:
#   - orchestrator.graph.nodes.ingest   (usa los predicados _is_*)
#   - tools/check_files_rules.py        (valida el contrato de símbolos)
# Ante cualquier renombrado, sincronizar con check_files_rules.py.
# ============================================================================

# Regex (alias) ---------------------------------------------------------------
_CALENDAR_INTENT_RE = Rule06_Calendario.INTENT_RE
_VALUE_DESEST_RE = Rule02_VariacionesDesest.VALUE_DESEST_RE
_GREETING_RE = RuleGreeting.GREETING_RE
_OUT_OF_SCOPE_ALLOWLIST_RE = Rule05_FueraDeAlcance.ALLOWLIST_RE
_SHARE_INTENT_RE = Rule10_Participaciones.INTENT_RE
_YOY_KEYWORDS_RE = Rule02_VariacionesDesest.YOY_KEYWORDS_RE
_VAR_MENSUAL_RE = Rule02_VariacionesDesest.VAR_MENSUAL_RE
_VAR_TRIMESTRAL_RE = Rule02_VariacionesDesest.VAR_TRIMESTRAL_RE


# Predicates de ruteo (alias) -------------------------------------------------
def _is_calendar_intent(question: str) -> bool:
    return Rule06_Calendario.is_calendar_intent(question)


def _is_value_desestacionalizado(question: str) -> bool:
    return Rule02_VariacionesDesest.is_value_desestacionalizado(question)


def _is_greeting(question: str) -> bool:
    return RuleGreeting.is_greeting(question)


def _is_out_of_scope(
    question: str,
    current_norm: Dict[str, Any],
    prev_indicator: Any,
    context_label: str,
) -> bool:
    return Rule05_FueraDeAlcance.is_out_of_scope(
        question, current_norm, prev_indicator, context_label
    )


# Reglas de pipeline (alias) --------------------------------------------------
def _rule_detect_share_intent(ent: ResolvedEntities) -> None:
    Rule10_Participaciones.detect_share_intent(ent)


def _rule_natural_freq_variation_is_prev_period(ent: ResolvedEntities) -> None:
    Rule02_VariacionesDesest.natural_freq_is_prev_period(ent)


def _rule_seasonality_sa_implies_prev_period(ent: ResolvedEntities) -> None:
    Rule02_VariacionesDesest.sa_implies_prev_period(ent)


def _rule_contribution_investment_force_general(ent: ResolvedEntities) -> None:
    Rule01_ContribucionGrupal.force_general(ent)


def _rule_contribution_demanda_interna(ent: ResolvedEntities) -> None:
    Rule01_ContribucionGrupal.demanda_interna(ent)


def _rule_imacec_force_monthly(ent: ResolvedEntities) -> None:
    Rule03_ValidacionPeriodoIMACEC.force_monthly(ent)


def _rule_imacec_default_activity(ent: ResolvedEntities) -> None:
    Rule07_ContribucionIndividual.default_activity(ent)


def _rule_assign_price(ent: ResolvedEntities) -> None:
    Rule09_NivelesNominales.assign_price(ent)


def _rule_pib_hist_flag(ent: ResolvedEntities) -> None:
    Rule13_Historicos.apply_floor(ent)


def _rule_redirect_pib_monthly_to_quarterly(ent: ResolvedEntities) -> None:
    Rule04_CrecimientoPIB.redirect_pib_monthly_to_quarterly(ent)
