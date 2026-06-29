"""Reglas de negocio del post-clasificador (PIBot).

Paquete modular que reemplaza al antiguo monolito ``rules/post_classifier.py``.
Cada familia de reglas vive en su propio módulo; ``pipeline`` orquesta el
orden de ejecución y expone ``apply_business_rules`` + los aliases de
compatibilidad consumidos por ``orchestrator.graph.nodes.ingest``.

Estructura
----------
    _shared.py        → ResolvedEntities, helpers, _trace, hints, _LEVEL_HINTS_RE
    contribution.py   → Rule01, Rule07, Rule10
    seasonality.py    → Rule02
    imacec.py         → Rule03
    pib_growth.py     → Rule04, Rule15, Rule16
    prices.py         → Rule09
    historical.py     → Rule13
    pib_regional.py   → Rule12, Rule14, Rule17
    pib_activity.py   → Rule18
    routing.py        → Rule05, Rule06, RuleGreeting (reglas de ruteo)
    pipeline.py       → _RULES_PIPELINE + apply_business_rules + aliases
"""
from __future__ import annotations

from ._shared import (
    ResolvedEntities,
    _IMACEC_ACTIVITY_HINTS,
    _PIB_ACTIVITY_HINTS,
    _PREVIOUS_ACTIVITY_HINTS,
    _is_empty_cls,
)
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
from .pipeline import (
    _CALENDAR_INTENT_RE,
    _GREETING_RE,
    _OUT_OF_SCOPE_ALLOWLIST_RE,
    _RULES_PIPELINE,
    _SHARE_INTENT_RE,
    _VALUE_DESEST_RE,
    _VAR_MENSUAL_RE,
    _VAR_TRIMESTRAL_RE,
    _YOY_KEYWORDS_RE,
    _is_calendar_intent,
    _is_greeting,
    _is_out_of_scope,
    _is_value_desestacionalizado,
    _rule_assign_price,
    _rule_contribution_demanda_interna,
    _rule_contribution_investment_force_general,
    _rule_detect_share_intent,
    _rule_imacec_default_activity,
    _rule_imacec_force_monthly,
    _rule_natural_freq_variation_is_prev_period,
    _rule_pib_hist_flag,
    _rule_redirect_pib_monthly_to_quarterly,
    _rule_seasonality_sa_implies_prev_period,
    apply_business_rules,
)
from .prices import Rule09_NivelesNominales
from .routing import Rule05_FueraDeAlcance, Rule06_Calendario, RuleGreeting
from .seasonality import Rule02_VariacionesDesest

__all__ = [
    # API pública
    "ResolvedEntities",
    "apply_business_rules",
    # Clases por tipo de consulta
    "Rule01_ContribucionGrupal",
    "Rule02_VariacionesDesest",
    "Rule03_ValidacionPeriodoIMACEC",
    "Rule04_CrecimientoPIB",
    "Rule05_FueraDeAlcance",
    "Rule06_Calendario",
    "Rule07_ContribucionIndividual",
    "Rule09_NivelesNominales",
    "Rule10_Participaciones",
    "Rule13_Historicos",
    "Rule12_PibRegional",
    "Rule14_PibRegionalDefaultYoY",
    "Rule15_CrecimientoChileToPIB",
    "Rule16_PibLargoPlazoAnual",
    "Rule17_PibRegionalRanking",
    "Rule18_PibActivityDefaultYoY",
    "RuleGreeting",
    # Predicates de ruteo
    "_is_calendar_intent",
    "_is_value_desestacionalizado",
    "_is_greeting",
    "_is_out_of_scope",
    "_is_empty_cls",
    # Regex compilados
    "_CALENDAR_INTENT_RE",
    "_VALUE_DESEST_RE",
    "_GREETING_RE",
    "_OUT_OF_SCOPE_ALLOWLIST_RE",
    "_SHARE_INTENT_RE",
    "_YOY_KEYWORDS_RE",
    "_VAR_MENSUAL_RE",
    "_VAR_TRIMESTRAL_RE",
    # Hints
    "_PIB_ACTIVITY_HINTS",
    "_IMACEC_ACTIVITY_HINTS",
    "_PREVIOUS_ACTIVITY_HINTS",
    # Reglas (aliases planos)
    "_rule_detect_share_intent",
    "_rule_natural_freq_variation_is_prev_period",
    "_rule_seasonality_sa_implies_prev_period",
    "_rule_contribution_investment_force_general",
    "_rule_contribution_demanda_interna",
    "_rule_imacec_force_monthly",
    "_rule_imacec_default_activity",
    "_rule_assign_price",
    "_rule_pib_hist_flag",
    "_rule_redirect_pib_monthly_to_quarterly",
]
