"""Reglas que ajustan ``activity`` / ``investment`` (CAT01, CAT07).

    contribution_force_general    → contribución grupal abre el desglose (CAT01)
    contribution_demanda_interna  → demanda_interna → ranking por componentes (CAT01)
    imacec_default_activity       → IMACEC sin actividad → serie agregada (CAT07)
"""
from __future__ import annotations

from ._shared import ResolvedEntities, _trace


# ─── CAT01 — CONTRIBUCIÓN GRUPAL ──────────────────────────────────────────────
#
# Cuando la consulta pide la contribución de grupos ("qué actividades
# contribuyeron al PIB") pero el clasificador detectó una inversión *specific*
# sin inversión normalizada ni región, la pregunta es realmente de contribución
# de grupos → se abre el desglose completo (activity_cls_resolved='general').
# Si la inversión es 'demanda_interna', se reclasifica a 'general' para abrir
# el ranking por componentes.

def contribution_force_general(ent: ResolvedEntities) -> None:
    applies = (
        ent.calc_mode_cls == "contribution"
        and ent.investment_cls == "specific"
        and ent.investment_ent in (None, "none")
        and ent.region_cls in (None, "none")
    )
    if applies:
        ent.activity_cls_resolved = "general"
        _trace(ent, "CAT01", "contribution_force_general",
               "activity_cls_resolved=general")


def contribution_demanda_interna(ent: ResolvedEntities) -> None:
    applies = (
        ent.calc_mode_cls == "contribution"
        and ent.investment_cls == "specific"
        and ent.investment_ent == "demanda_interna"
    )
    if applies:
        ent.investment_cls = "general"
        _trace(ent, "CAT01", "contribution_demanda_interna",
               "investment_cls=general")


# ─── CAT07 — IMACEC sin actividad → serie agregada ────────────────────────────
#
# Si el indicador es IMACEC y no se especificó actividad, se asigna
# activity_ent='imacec' para que el lookup del catálogo resuelva la serie
# agregada.

def imacec_default_activity(ent: ResolvedEntities) -> None:
    if ent.indicator_ent == "imacec" and ent.activity_ent is None:
        ent.activity_ent = "imacec"
        _trace(ent, "CAT07", "imacec_default_activity", "activity=imacec")
