"""Contrato del pipeline de reglas de datos (`_RULES_PIPELINE`).

El ORDEN de ejecución es contrato: hay dependencias anotadas entre reglas
(CAT15 antes de CAT07/09, CAT16 después de CAT04, CAT17 antes de CAT14, los
overrides de catálogo al final). Este test lo pinnea para que un
reordenamiento —accidental o a conciencia— exija tocar la lista esperada
y disparar la pregunta "¿corrí los tests de regresión?".

También cubre el contrato de fallo: una regla que lanza NO aborta el
pipeline (fail-open histórico) pero debe dejar rastro en ``applied_rules``.
"""
from __future__ import annotations

import pytest

from orchestrator.rules import ResolvedEntities, apply_business_rules
from orchestrator.rules import pipeline as rules_pipeline


EXPECTED_ORDER = [
    "detect_share_intent",           # CAT10
    "natural_freq_is_prev_period",   # CAT02
    "sa_implies_prev_period",        # CAT02
    "contribution_force_general",    # CAT01
    "imacec_force_monthly",          # CAT03
    "disambiguate_growth_to_pib",    # CAT15
    "imacec_default_activity",       # CAT07
    "assign_price",                  # CAT09
    "apply_historical_floor",        # CAT13
    "contribution_demanda_interna",  # CAT01
    "pib_monthly_to_quarterly",      # CAT04
    "pib_annual_horizon",            # CAT16
    "pib_regional_ranking",          # CAT17
    "default_yoy",                   # CAT14 (regional + actividad)
    "antartica_standalone",          # CAT12
    "per_capita_cuadro",             # CAT19
    "ahorro_externo_cuadro",         # CAT20
]


def test_rules_pipeline_order_is_pinned():
    actual = [getattr(rule, "__qualname__", str(rule)) for rule in rules_pipeline._RULES_PIPELINE]
    assert actual == EXPECTED_ORDER, (
        "El orden de _RULES_PIPELINE cambió. Si es intencional, actualiza "
        "EXPECTED_ORDER *después* de correr los tests de regresión de reglas."
    )


def test_failing_rule_does_not_abort_and_leaves_error_trace(monkeypatch):
    """Fail-open + auditabilidad: la regla que lanza queda como ERROR en
    applied_rules y las reglas siguientes corren igual."""

    def _boom(ent: ResolvedEntities) -> None:
        raise ValueError("regla rota a propósito")

    def _marker(ent: ResolvedEntities) -> None:
        ent.price = "co"

    monkeypatch.setattr(rules_pipeline, "_RULES_PIPELINE", [_boom, _marker])

    ent = ResolvedEntities(indicator_ent="pib", question="pib 2024")
    apply_business_rules(ent)

    errors = [r for r in ent.applied_rules if r.get("category") == "ERROR"]
    assert len(errors) == 1
    assert "_boom" in errors[0]["name"]
    assert "ValueError" in errors[0]["trace"]
    assert ent.price == "co", "la regla posterior al fallo debe ejecutarse igual"
