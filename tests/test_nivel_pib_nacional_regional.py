"""
Regresión: respuestas de NIVEL/nominal de PIB (nacional y regional).

Bugs corregidos:
  - Caso 2 ("cual fue el nivel del pib el 2025"): antes anteponía la variación
    YoY y mostraba el valor sin redondear (339.977,710113). Causa: en el cuadro
    "PIB, referencia 2018" (filtrado a la serie nominal), `_pick_level_target_series`
    no reconocía "PIB a precios corrientes", el prefetch de nivel no se disparaba y
    el LLM redactaba con las tools reales (valor crudo + yoy por defecto).
  - Caso 4 ("cual es el nivel del pib de atacama"): antes caía a "no encontré la
    serie". Causa: Rule09 forzaba price='co' para "nivel", pero el PIB regional solo
    existe encadenado (price='enc') → búsqueda sin match.

Diseño de la corrección (declarativo, respeta el default global yoy):
  - Rule09 (assign_price): en consultas de nivel fija calc_mode='original'
    (serie original → cbCalculo=NONE) y, con contexto regional, usa price='enc'
    (no hay cuadro regional nominal).
  - `_pick_level_target_series`: reconoce el PIB agregado (incl. "PIB a precios
    corrientes") y, en cuadros no desglosados por actividad con una única serie tras
    el filtrado, la toma como objetivo (cubre el regional por región).
  - `_build_filtered_source_url`: 'original' → NONE también para PIB regional.

Casos 1 (imacec, variación) y 3 (nivel del pib sin año) deben permanecer intactos.
"""
from __future__ import annotations

import re

from dataclasses import asdict
from pathlib import Path

import pytest

from rules.post_classifier import ResolvedEntities, apply_business_rules
from orchestrator.graph.nodes.data import _build_search_kwargs, _filter_series_by_entities
from orchestrator.data.catalog_data_search import search_output_payloads
from orchestrator.data._instructions import _is_level_only_query
from orchestrator.data._prefetch import _build_level_prefetch_messages, _format_level_value
from orchestrator.data._export import _build_filtered_source_url


_DATA_STORE_DIR = (
    Path(__file__).resolve().parent.parent
    / "orchestrator" / "memory" / "data_store"
)


def _resolve(ent: ResolvedEntities) -> dict:
    """Corre reglas + ruteo + prefetch de nivel; devuelve un resumen."""
    apply_business_rules(ent)
    ctx = asdict(ent)
    kwargs = _build_search_kwargs(ent)
    matches = search_output_payloads(str(_DATA_STORE_DIR), **kwargs)
    out = {
        "price": ent.price,
        "calc_mode_cls": ent.calc_mode_cls,
        "search_kwargs": kwargs,
        "level_only": _is_level_only_query(ent.question, ctx),
        "cuadro": matches[0]["cuadro_name"] if matches else None,
        "prefetch": None,
        "url": None,
    }
    if not matches:
        return out
    obs = _filter_series_by_entities(matches[0]["payload"], ent)
    pf = _build_level_prefetch_messages(ent.question, ctx, obs)
    if pf:
        rec = pf["fetched"]["latest_record"]
        sid = pf["fetched"]["series_id"]
        out["prefetch"] = {
            "series_id": sid,
            "period": rec.get("period"),
            "value_fmt": _format_level_value(rec.get("value")),
            "raw": rec.get("value"),
        }
        out["url"] = _build_filtered_source_url(
            obs, ctx, {"series_id": sid, "frequency": pf["fetched"]["frequency"]}
        )
    return out


# ---------------------------------------------------------------------------
# Formato numérico
# ---------------------------------------------------------------------------

def test_format_level_value_rounds_and_uses_dot_thousands():
    """Los montos se reportan con UN decimal aproximado y '.' de miles.

    Antes se redondeaba a entero; ahora todo monto lleva un (1) decimal, porque
    truncar decimales anulaba los montos pequeños (el PIB de 1960 quedaba en "0").
    """
    assert _format_level_value(339977.710113) == "339.977,7"  # no 339.977,710113
    assert _format_level_value(88651.0) == "88.651,0"
    assert _format_level_value(1255.430371) == "1.255,4"
    assert _format_level_value(999.4) == "999,4"


def test_format_level_value_montos_diminutos_no_quedan_en_cero():
    """Un monto < 1 muestra decimales suficientes, SIN cambiar de unidad.

    El PIB de 1960 vale 0,00463221 miles de millones de pesos: debe leerse
    "0,005 miles de millones de pesos" (nunca "0,0", y nunca reescalado a
    "millones de pesos" — la unidad es siempre la del cuadro).
    """
    unit = "miles de millones de pesos"
    assert _format_level_value(0.00463221, unit) == "0,005"
    assert _format_level_value(0.104446, unit) == "0,1"
    # Montos normales: un decimal, misma unidad.
    assert _format_level_value(158622.902852, unit) == "158.622,9"


# ---------------------------------------------------------------------------
# Caso 1 (regresión): IMACEC "valor" sigue siendo variación, no nivel
# ---------------------------------------------------------------------------

def test_case1_ultimo_imacec_is_not_level():
    ent = ResolvedEntities(
        indicator_ent="imacec", frequency_ent="m", intent_cls="value",
        req_form_cls="latest", calc_mode_cls="", activity_cls="none",
        region_cls="none", investment_cls="none", period_ent=[],
        question="cual es el valor del ultimo imacec",
    )
    res = _resolve(ent)
    assert res["level_only"] is False, "IMACEC 'valor' es índice → variación por defecto, no nivel"
    assert ent.calc_mode_cls != "original"


# ---------------------------------------------------------------------------
# Caso 2 (fix): nivel del pib el 2025 → NONE, valor redondeado, sin variación
# ---------------------------------------------------------------------------

def test_case2_nivel_pib_2025_level_none_rounded():
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="a", intent_cls="value",
        req_form_cls="point", calc_mode_cls="", activity_cls="none",
        region_cls="none", investment_cls="none", period_ent=["2025"],
        question="cual fue el nivel del pib el 2025",
    )
    res = _resolve(ent)
    assert ent.calc_mode_cls == "original", "nivel explícito → serie original (gana sobre yoy)"
    assert res["level_only"] is True
    assert res["cuadro"] == "PIB, referencia 2018 (miles de millones de pesos)"
    pf = res["prefetch"]
    assert pf is not None, "el prefetch determinista de nivel debe dispararse"
    assert pf["series_id"] == "F032.PIB.FLU.N.CLP.EP18.Z.Z.0.T"
    assert pf["value_fmt"] == "339.977,7"  # un decimal, no 339.977,710113
    url = res["url"]
    assert "CCNN2018_P0_V2" in url
    assert "idSerie=F032.PIB.FLU.N.CLP.EP18.Z.Z.0.T" in url
    assert "cbCalculo=NONE" in url
    assert "cbFechaInicio=2025" in url and "cbFechaTermino=2025" in url


# ---------------------------------------------------------------------------
# Caso 3 (regresión): nivel del pib (sin año) → último período, nivel sin variación
# ---------------------------------------------------------------------------

def test_case3_nivel_pib_sin_ano_latest_level():
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", intent_cls="value",
        req_form_cls="latest", calc_mode_cls="", activity_cls="none",
        region_cls="none", investment_cls="none", period_ent=[],
        question="cual fue el nivel del pib",
    )
    res = _resolve(ent)
    assert res["level_only"] is True
    pf = res["prefetch"]
    assert pf is not None, "nivel sin año debe seguir resolviendo el último período"
    assert pf["series_id"] == "F032.PIB.FLU.N.CLP.EP18.Z.Z.0.T"
    # Último período disponible (trimestral), monto con UN decimal.
    assert re.fullmatch(r"[\d.]+,\d", pf["value_fmt"]), pf["value_fmt"]
    assert "cbCalculo=NONE" in res["url"]


# ---------------------------------------------------------------------------
# Caso 4 (fix): nivel del pib de atacama → cuadro regional, código 03, NONE
# ---------------------------------------------------------------------------

def test_case4_nivel_pib_atacama_resolves_regional_none():
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", intent_cls="value",
        req_form_cls="latest", calc_mode_cls="", activity_cls="none",
        region_cls="specific", region_ent="atacama", seasonality_ent="nsa",
        investment_cls="none", period_ent=[],
        question="cual es el nivel del pib de atacama",
    )
    res = _resolve(ent)
    assert ent.price == "enc", "regional no tiene cuadro nominal → encadenado"
    assert ent.calc_mode_cls == "original"
    assert res["cuadro"] is not None, "ya NO debe caer a 'no encontré la serie'"
    assert "regi" in res["cuadro"].lower()
    pf = res["prefetch"]
    assert pf is not None
    # Serie de Atacama con el código de región 03 embebido en el idSerie.
    assert pf["series_id"] == "F035.PIB.FLU.R.CLP.2018.Z.Z.Z.03.0.T"
    url = res["url"]
    assert "idSerie=F035.PIB.FLU.R.CLP.2018.Z.Z.Z.03.0.T" in url
    assert "cbCalculo=NONE" in url


@pytest.mark.parametrize(
    "region_ent, code",
    [("biobio", "08"), ("metropolitana", "13"), ("los_rios", "14")],
)
def test_case4_regional_level_generic_region_code(region_ent, code):
    """El mapeo región→código funciona genéricamente para el nivel regional."""
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", intent_cls="value",
        req_form_cls="latest", calc_mode_cls="", activity_cls="none",
        region_cls="specific", region_ent=region_ent, seasonality_ent="nsa",
        investment_cls="none", period_ent=[],
        question=f"cual es el nivel del pib de {region_ent}",
    )
    res = _resolve(ent)
    assert res["prefetch"] is not None
    assert res["prefetch"]["series_id"] == f"F035.PIB.FLU.R.CLP.2018.Z.Z.Z.{code}.0.T"
    assert "cbCalculo=NONE" in res["url"]


# ---------------------------------------------------------------------------
# Control negativo: el default global yoy NO cambia para consultas sin nivel
# ---------------------------------------------------------------------------

def test_negative_control_growth_query_stays_yoy():
    """"cuanto crecio el pib en 2025" (sin señal de nivel) sigue en variación."""
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="a", intent_cls="variation",
        req_form_cls="point", calc_mode_cls="", activity_cls="none",
        region_cls="none", investment_cls="none", period_ent=["2025"],
        question="cuanto crecio el pib en 2025",
    )
    res = _resolve(ent)
    assert res["level_only"] is False
    assert ent.calc_mode_cls != "original", "sin señal de nivel no se fuerza serie original"
    assert res["prefetch"] is None, "sin nivel no se dispara el prefetch de nivel"


def test_negative_control_growth_region_stays_yoy():
    """PIB regional variacional ("cuanto crecio el pib de atacama") → yoy (Rule14)."""
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", intent_cls="variation",
        req_form_cls="latest", calc_mode_cls="original", activity_cls="none",
        region_cls="specific", region_ent="atacama", seasonality_ent="nsa",
        investment_cls="none", period_ent=[],
        question="cuanto crecio el pib de atacama",
    )
    apply_business_rules(ent)
    assert ent.calc_mode_cls == "yoy", "sin hint de nivel, Rule14 fuerza yoy en PIB regional"
