"""Reglas que corrigen ``indicator`` / ``frequency`` (CAT03, CAT04, CAT15, CAT16).

    imacec_force_monthly         → IMACEC solo se publica mensual (CAT03)
    pib_monthly_to_quarterly     → el PIB no se publica mensual (CAT04)
    disambiguate_growth_to_pib   → "crecimiento (de Chile/la economía) en años"
                                   y "PIB real" mal defaulteados a IMACEC → PIB
                                   (CAT15; fusión de la antigua Rule15 con las
                                   dos desambiguaciones que vivían en Rule09)
    pib_annual_horizon           → PIB con horizonte plurianual → frecuencia
                                   anual (CAT16)
"""
from __future__ import annotations

from ._lexicon import (
    ANIOS_RE,
    CRECIMIENTO_RE,
    ECONOMIA_RE,
    HORIZONTE_PLURIANUAL_RE,
    MES_O_TRIMESTRE_RE,
    N_ANIOS_RE,
    PIB_REAL_RE,
)
from ._shared import ResolvedEntities, _ensure_text, _extract_year, _trace, norm


# ─── CAT03 — IMACEC solo mensual ──────────────────────────────────────────────

def imacec_force_monthly(ent: ResolvedEntities) -> None:
    if norm(ent.indicator_ent) == "imacec" and norm(ent.frequency_ent) != "m":
        ent.frequency_ent = "m"
        _trace(ent, "CAT03", "imacec_force_monthly", "frequency=m")


# ─── CAT04 — el PIB no se publica mensual ─────────────────────────────────────
#
# Si la consulta llega con PIB y frecuencia mensual, se redirige a trimestral,
# se descarta el período solicitado (mes específico) y se marca req_form=latest.

def pib_monthly_to_quarterly(ent: ResolvedEntities) -> None:
    if ent.indicator_ent == "pib" and norm(ent.frequency_ent) == "m":
        ent.frequency_ent = "q"
        ent.req_form_cls = "latest"
        ent.period_ent = []
        _trace(ent, "CAT04", "pib_monthly_to_quarterly", "PIB mensual → trimestral")


# ─── CAT15 — crecimiento anual / PIB real → PIB (no IMACEC) ───────────────────
#
# El normalizer defaultea a IMACEC cuando no se menciona un indicador explícito.
# Tres formulaciones donde el indicador correcto es el PIB:
#
#   a) "crecimiento/variación de la ECONOMÍA" + años → PIB anual (aunque el
#      indicador ya sea pib, se asegura frequency=a). Limpia el default
#      activity=imacec si quedó colgado.
#   b) "PIB real" clasificado como IMACEC → PIB (anual si menciona años,
#      trimestral si no). El precio/instrucción de salida de "pib real" sigue
#      siendo política de CAT09 (assign_price).
#   c) "crecimiento de Chile en N años" genérico → solo corrige el default
#      IMACEC sin actividad específica (las actividades del IMACEC — ej.
#      minería — deben mantenerse en IMACEC).
#
# Guard común: si la pregunta ancla en mes/trimestre no se fuerza horizonte
# anual. CAT16 completará frequency=a cuando el horizonte sea plurianual.

def disambiguate_growth_to_pib(ent: ResolvedEntities) -> None:
    q = _ensure_text(ent.question)
    if not q:
        return
    has_growth_years = (
        CRECIMIENTO_RE.search(q)
        and ANIOS_RE.search(q)
        and not MES_O_TRIMESTRE_RE.search(q)
    )

    # a) "la economía" explícita: manda sin importar el indicador actual.
    if has_growth_years and ECONOMIA_RE.search(q):
        ent.indicator_ent = "pib"
        ent.frequency_ent = "a"
        if norm(ent.activity_ent) == "imacec":
            ent.activity_ent = None
        _trace(ent, "CAT15", "economy_growth_years_disambiguation",
               "indicator=pib, frequency=a")
        return

    # b) "PIB real" que quedó como IMACEC.
    if PIB_REAL_RE.search(q) and norm(ent.indicator_ent) == "imacec":
        ent.indicator_ent = "pib"
        if norm(ent.frequency_ent) == "m":
            ent.frequency_ent = "a" if ANIOS_RE.search(q) else "q"
        _trace(ent, "CAT15", "pib_real_disambiguation",
               f"indicator={ent.indicator_ent}, frequency={ent.frequency_ent}")
        return

    # c) Genérico: solo overridear el default IMACEC sin actividad específica.
    if not has_growth_years:
        return
    if norm(ent.indicator_ent) != "imacec" or norm(ent.activity_ent):
        return
    ent.indicator_ent = "pib"
    # CAT16 seteará freq='a' si corresponde; acá solo se evita que la frecuencia
    # mensual heredada del default IMACEC quede colgada.
    if norm(ent.frequency_ent) == "m":
        ent.frequency_ent = "a"
    _trace(ent, "CAT15", "crecimiento_anios_to_pib",
           "indicator_ent=imacec→pib por 'crecimiento'+'años'")


# ─── CAT16 — PIB con horizonte de años → frecuencia anual ─────────────────────
#
# "PIB de los últimos N años" / "PIB en los años ...". Con horizonte explícito
# en años y sin mención de trimestre/mes, la frecuencia natural es anual.
# También limpia el período si el normalizer lo resolvió incorrectamente a un
# solo trimestre ("últimos 10" → [2026-Q1] es bug).

def pib_annual_horizon(ent: ResolvedEntities) -> None:
    if norm(ent.indicator_ent) != "pib":
        return
    q = _ensure_text(ent.question)
    if not q or not HORIZONTE_PLURIANUAL_RE.search(q):
        return
    if MES_O_TRIMESTRE_RE.search(q):
        return
    ent.frequency_ent = "a"
    # Limpia período bugueado: si el horizonte pide ≥2 años pero period_ent
    # cubre menos, se descarta para que el data_node elija el rango por default
    # (toda la serie anual).
    m = N_ANIOS_RE.search(q)
    n_years = int(m.group(1)) if m else 0
    period = list(ent.period_ent or [])
    if period:
        years = {y for y in (_extract_year(p) for p in period) if y is not None}
        span = (max(years) - min(years) + 1) if years else 0
        if n_years >= 2 and span < n_years:
            ent.period_ent = []
    _trace(ent, "CAT16", "pib_annual_horizon",
           f"frequency_ent=a (horizonte plurianual, n_anios~{n_years})")
