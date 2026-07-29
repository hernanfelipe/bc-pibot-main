"""Tests para CAT01 — CONTRIBUCIÓN GRUPAL (rules/activity.py).

Cubre las dos transiciones de la regla:
  contribution_force_general    → activity_cls_resolved='general' cuando el
                     clasificador marcó investment_cls='specific' pero SIN
                     inversión normalizada (investment_ent vacío) ni región.
  contribution_demanda_interna  → investment_cls='general' cuando
                     investment_ent es 'demanda_interna' (reabre el ranking
                     por componentes).

Regresión: hasta este fix, el predicado de force_general comparaba
investment_cls contra (None, 'none') estando ya fijado a 'specific'
(condición imposible), por lo que force_general era código muerto.
"""

from orchestrator.rules import ResolvedEntities
from orchestrator.rules.activity import (
    contribution_demanda_interna,
    contribution_force_general,
)


# ---------------------------------------------------------------------------
# force_general
# ---------------------------------------------------------------------------


def test_force_general_specific_sin_inversion_normalizada_ni_region():
    """contribution + specific + investment_ent vacío + sin región
    → abre el desglose completo (activity_cls_resolved='general')."""
    ent = ResolvedEntities(
        calc_mode_cls="contribution",
        investment_cls="specific",
        investment_ent=None,
        region_cls=None,
    )
    contribution_force_general(ent)
    assert ent.activity_cls_resolved == "general"


def test_force_general_no_aplica_con_inversion_normalizada():
    """Si hay inversión normalizada concreta (investment_ent), NO se fuerza
    el desglose general (la pregunta sí apunta a un componente específico)."""
    ent = ResolvedEntities(
        calc_mode_cls="contribution",
        investment_cls="specific",
        investment_ent="formacion_capital",
        region_cls=None,
    )
    contribution_force_general(ent)
    assert ent.activity_cls_resolved is None


def test_force_general_no_aplica_con_region_especifica():
    """Con región específica la regla no aplica (lo maneja el flujo regional)."""
    ent = ResolvedEntities(
        calc_mode_cls="contribution",
        investment_cls="specific",
        investment_ent=None,
        region_cls="specific",
    )
    contribution_force_general(ent)
    assert ent.activity_cls_resolved is None


def test_force_general_no_aplica_sin_contribution():
    """Sin calc_mode='contribution' la regla no aplica."""
    ent = ResolvedEntities(
        calc_mode_cls="yoy",
        investment_cls="specific",
        investment_ent=None,
        region_cls=None,
    )
    contribution_force_general(ent)
    assert ent.activity_cls_resolved is None


# ---------------------------------------------------------------------------
# demanda_interna
# ---------------------------------------------------------------------------


def test_demanda_interna_reabre_ranking_por_componentes():
    """contribution + specific + investment_ent='demanda_interna'
    → investment_cls='general' (ranking por componentes)."""
    ent = ResolvedEntities(
        calc_mode_cls="contribution",
        investment_cls="specific",
        investment_ent="demanda_interna",
    )
    contribution_demanda_interna(ent)
    assert ent.investment_cls == "general"


def test_demanda_interna_no_aplica_para_otra_inversion():
    """Otra inversión normalizada no dispara demanda_interna."""
    ent = ResolvedEntities(
        calc_mode_cls="contribution",
        investment_cls="specific",
        investment_ent="formacion_capital",
    )
    contribution_demanda_interna(ent)
    assert ent.investment_cls == "specific"
