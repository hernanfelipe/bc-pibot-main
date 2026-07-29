"""Contrato del pipeline de reglas de datos (`_RULES_PIPELINE`).

El ORDEN de ejecución es contrato: hay dependencias anotadas entre reglas
(Rule15 antes de Rule07/09, Rule16 después de Rule04, Rule17 antes de
Rule14, los overrides de catálogo al final). Este test lo pinnea para que
un reordenamiento —accidental o a conciencia— exija tocar la lista esperada
y disparar la pregunta "¿corrí los tests de regresión?".

También cubre el contrato de fallo: una regla que lanza NO aborta el
pipeline (fail-open histórico) pero debe dejar rastro en ``applied_rules``.
"""
from __future__ import annotations

import pytest

from orchestrator.rules import ResolvedEntities, apply_business_rules
from orchestrator.rules import pipeline as rules_pipeline


EXPECTED_ORDER = [
    "Rule10_Participaciones.detect_share_intent",
    "Rule02_VariacionesDesest.natural_freq_is_prev_period",
    "Rule02_VariacionesDesest.sa_implies_prev_period",
    "Rule01_ContribucionGrupal.force_general",
    "Rule03_ValidacionPeriodoIMACEC.force_monthly",
    "Rule15_CrecimientoChileToPIB.force_pib_for_crecimiento_anual",
    "Rule07_ContribucionIndividual.default_activity",
    "Rule09_NivelesNominales.assign_price",
    "Rule13_Historicos.apply_floor",
    "Rule01_ContribucionGrupal.demanda_interna",
    "Rule04_CrecimientoPIB.redirect_pib_monthly_to_quarterly",
    "Rule16_PibLargoPlazoAnual.force_annual_frequency",
    "Rule17_PibRegionalRanking.force_regional_ranking",
    "Rule14_PibRegionalDefaultYoY.force_yoy",
    "Rule18_PibActivityDefaultYoY.force_yoy",
    "Rule12_PibRegional.flag_antartica_standalone",
    "Rule19_PerCapitaCuadro.force_no_activity",
    "Rule20_AhorroExternoCuadro.force_own_cuadro",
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
