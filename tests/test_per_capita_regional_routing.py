"""
Regresión: resolución de cuadro para consultas de PIB per cápita nacional y
regional.

Bug corregido:
    "¿Cuál es el PIB per cápita de Atacama?" resolvía indicator='pib' + region,
    enrutando al cuadro de PIB regional por ACTIVIDAD (CCNN2018_PIB_III_ACT_T) y
    devolviendo "actividad no disponible", porque el vocabulario de actividades
    regional (ACTIVITY_TERMS_PIB_REGIONAL) no incluía "per cápita", de modo que
    el indicador nunca se promovía a 'pib_per_capita'.

Comportamiento esperado (per cápita como modificador de primera clase, con
prioridad sobre la región para la selección de cuadro):
    - indicator=pib + per_capita + region=NULL  → cuadro NACIONAL per cápita
    - indicator=pib + per_capita + region=<X>   → cuadro REGIONAL per cápita,
      con el código de región X en el idSerie (Atacama → "03").

Estos tests cubren:
    1. CASE A (regresión): PIB per cápita nacional → pib_per_capita, cuadro nacional.
    2. CASE B (fix): PIB per cápita regional (Atacama) → pib_per_capita + region,
       cuadro regional per cápita, serie con código de región "03".
    3. Genericidad del mapeo región→código para ≥2 regiones adicionales.
    4. Control negativo: PIB por actividad regional (minería, SIN per cápita)
       sigue enrutando al cuadro de actividad regional.
    5. La consulta de per cápita regional produce match (NO "actividad no disponible").
"""
from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.normalizer.normalizer import normalize_entities
from orchestrator.rules.entity_rules import HeadContext, apply_entity_rules
from orchestrator.data.catalog_data_search import search_output_payloads
from tests._env import data_store_dir
from orchestrator.data._export import _build_filtered_source_url


def _resolve(entities, ctx=None):
    """Normaliza + aplica las reglas — los dos pasos que hace el nodo classify."""
    return apply_entity_rules(entities, normalize_entities(entities), ctx or HeadContext())


# Código de región embebido en el idSerie (F035.PPCP...<código>.0.A), declarativo
# en el catálogo/data_store. Se usa solo para aserciones del test.
_REGION_CODE = {
    "atacama": "03",
    "biobio": "08",
    "metropolitana": "13",
    "los_rios": "14",
}


def _first(values):
    if isinstance(values, list):
        return values[0] if values else None
    return values


def _resolve_indicator(entities, calc_mode="original"):
    """Devuelve (indicator, region) resueltos por el normalizador de /predict."""
    norm = _resolve(entities, HeadContext(calc_mode=calc_mode, req_form="latest"))
    return _first(norm.get("indicator")), _first(norm.get("region"))


def _route(entities, *, region_cls, activity_cls, calc_mode="original"):
    """Simula la resolución de cuadro/serie del nodo DATA.

    Reproduce _build_search_kwargs + search_output_payloads + filtro por región,
    sin depender del runtime completo de LangGraph.
    """
    from orchestrator.graph.nodes.data import (
        _build_search_kwargs,
        _filter_series_by_entities,
    )
    from orchestrator.rules import ResolvedEntities
    from orchestrator.rules.catalog_overrides import per_capita_cuadro

    norm = _resolve(entities, HeadContext(calc_mode=calc_mode, req_form="latest"))
    ent = ResolvedEntities(
        indicator_ent=_first(norm.get("indicator")),
        seasonality_ent=_first(norm.get("seasonality")),
        frequency_ent=_first(norm.get("frequency")),
        activity_ent=_first(norm.get("activity")),
        region_ent=_first(norm.get("region")),
        calc_mode_cls=calc_mode,
        activity_cls=activity_cls,
        region_cls=region_cls,
        req_form_cls="latest",
        question="",
    )
    # El override has_activity=0 para per cápita ya no vive inline en
    # _build_search_kwargs: lo fija CAT19 (rules/catalog_overrides.py) dentro
    # del pipeline. Este harness no corre apply_business_rules completo (con
    # question="" otras reglas agregarían price/hist a los kwargs y el test
    # dejaría de aislar el ruteo por cuadro), así que aplica solo la regla
    # migrada, que es la que participa de esta resolución.
    per_capita_cuadro(ent)
    kwargs = _build_search_kwargs(ent)
    matches = search_output_payloads(data_store_dir(), **kwargs)
    if not matches:
        return {"cuadro_name": None, "target_series_id": None, "n_series": 0, "ent": ent}

    obs = _filter_series_by_entities(matches[0]["payload"], ent)
    series = obs.get("series", [])
    return {
        "cuadro_name": matches[0]["cuadro_name"],
        "source_url": obs.get("source_url", ""),
        "target_series_id": series[0].get("series_id") if series else None,
        "n_series": len(series),
        "obs": obs,
        "ent": ent,
    }


# ---------------------------------------------------------------------------
# Nivel normalizador: promoción a pib_per_capita
# ---------------------------------------------------------------------------

def test_national_per_capita_promotes_indicator():
    """CASE A (regresión): per cápita nacional → indicator=pib_per_capita, sin región."""
    indicator, region = _resolve_indicator({"indicator": ["pib"], "activity": ["per capita"]})
    assert indicator == "pib_per_capita"
    assert not region


@pytest.mark.parametrize(
    "region_term, region_key",
    [
        ("atacama", "atacama"),
        ("biobio", "biobio"),
        ("region metropolitana", "metropolitana"),
    ],
)
def test_regional_per_capita_promotes_indicator_and_keeps_region(region_term, region_key):
    """CASE B (fix): per cápita + región → pib_per_capita conservando la región.

    La región NO debe degradar el indicador a 'pib' ni ocultar el modificador
    per cápita (prioridad del modificador sobre la región).
    """
    indicator, region = _resolve_indicator(
        {"indicator": ["pib"], "activity": ["per capita"], "region": [region_term]}
    )
    assert indicator == "pib_per_capita", (
        f"per cápita + región={region_term!r} debe promover a pib_per_capita, no {indicator!r}"
    )
    assert region == region_key


@pytest.mark.parametrize("variant", ["per capita", "per cápita", "por habitante", "por persona"])
def test_per_capita_orthographic_variants_regional(variant):
    """Variantes de 'per cápita' se detectan declarativamente incluso con región."""
    indicator, region = _resolve_indicator(
        {"indicator": ["pib"], "activity": [variant], "region": ["atacama"]}
    )
    assert indicator == "pib_per_capita"
    assert region == "atacama"


def test_regional_pib_by_activity_not_promoted():
    """Control negativo (normalizador): PIB minería regional NO se promueve a per cápita."""
    indicator, region = _resolve_indicator(
        {"indicator": ["pib"], "activity": ["mineria"], "region": ["atacama"]},
        calc_mode="yoy",
    )
    assert indicator == "pib"
    assert region == "atacama"


# ---------------------------------------------------------------------------
# Nivel resolución de cuadro/serie (routing contra el data_store real)
# ---------------------------------------------------------------------------

def test_route_national_per_capita_selects_national_cuadro():
    """CASE A (regresión): enruta al cuadro NACIONAL per cápita."""
    res = _route(
        {"indicator": ["pib"], "activity": ["per capita"]},
        region_cls="none", activity_cls="specific",
    )
    assert res["cuadro_name"] == "PIB per capita, referencia 2018 (USD)"
    assert res["target_series_id"] == "F032.PIB.PP.Z.USD.2018.Z.Z.0.A"


def test_route_regional_per_capita_atacama_selects_regional_cuadro_and_code_03():
    """CASE B (fix): Atacama → cuadro REGIONAL per cápita, serie con código '03'."""
    res = _route(
        {"indicator": ["pib"], "activity": ["per capita"], "region": ["atacama"]},
        region_cls="specific", activity_cls="specific",
    )
    assert res["cuadro_name"] == "PIB per cápita por región, referencia 2018 (USD)"
    assert res["n_series"] == 1, "el filtro por región debe dejar solo la serie de Atacama"
    assert res["target_series_id"] == "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.03.0.A"


@pytest.mark.parametrize(
    "region_term, region_key",
    [
        ("biobio", "biobio"),
        ("region metropolitana", "metropolitana"),
        ("los rios", "los_rios"),
    ],
)
def test_route_regional_per_capita_generic_region_code_mapping(region_term, region_key):
    """El mapeo región→código funciona genéricamente (no solo para Atacama)."""
    res = _route(
        {"indicator": ["pib"], "activity": ["per cápita"], "region": [region_term]},
        region_cls="specific", activity_cls="specific",
    )
    assert res["cuadro_name"] == "PIB per cápita por región, referencia 2018 (USD)"
    assert res["n_series"] == 1
    code = _REGION_CODE[region_key]
    assert res["target_series_id"] == f"F035.PPCP.FLU.R.USD.2018.Z.Z.Z.{code}.0.A"


def test_route_regional_per_capita_produces_match_not_activity_unavailable():
    """La consulta de per cápita regional SÍ produce match (no 'actividad no disponible')."""
    res = _route(
        {"indicator": ["pib"], "activity": ["per capita"], "region": ["atacama"]},
        region_cls="specific", activity_cls="specific",
    )
    assert res["cuadro_name"] is not None
    assert res["target_series_id"] is not None
    # No debe caer en el cuadro de actividad regional.
    assert "actividad económica" not in res["cuadro_name"].lower()


def test_route_negative_control_regional_activity_unchanged():
    """Control negativo: PIB minería en Atacama (SIN per cápita) sigue en el cuadro de actividad."""
    res = _route(
        {"indicator": ["pib"], "activity": ["mineria"], "region": ["atacama"]},
        region_cls="specific", activity_cls="specific", calc_mode="yoy",
    )
    assert res["cuadro_name"] is not None
    assert "per cápita" not in res["cuadro_name"].lower()
    assert "actividad económica" in res["cuadro_name"].lower()
    # El idSerie NO debe ser el de la familia per cápita (F035.PPCP...).
    assert not str(res["target_series_id"]).startswith("F035.PPCP")


# ---------------------------------------------------------------------------
# Regresión: spans crudos "mezclados" del NER (bug real reportado en producción)
# ---------------------------------------------------------------------------
#
# El NER upstream no siempre aísla "per cápita" en su propio slot: a menudo el
# span incluye texto adyacente (la región, u otras palabras de la pregunta)
# dentro de la MISMA entidad. Ej.: activity="per capita de atacama" en vez de
# activity="per capita" + region="atacama" por separado. Antes de este fix,
# _has_per_capita_signal comparaba el string COMPLETO contra PER_CAPITA_TERMS
# con un ratio de similitud (SequenceMatcher), que cae por debajo del umbral
# 0.75 en cuanto el span trae palabras extra — perdiendo la promoción a
# pib_per_capita y cayendo al cuadro de PIB regional por ACTIVIDAD con el
# mensaje "esta actividad no se encuentra disponible".

@pytest.mark.parametrize(
    "activity_raw",
    [
        "per capita de atacama",
        "atacama per capita",
        "per capita atacama",
        "el per capita de atacama",
    ],
)
def test_messy_activity_span_with_region_text_still_promotes(activity_raw):
    """Span de actividad con texto de región pegado igual promueve a pib_per_capita."""
    indicator, region = _resolve_indicator(
        {"indicator": ["pib"], "activity": [activity_raw], "region": ["atacama"]}
    )
    assert indicator == "pib_per_capita", (
        f"activity={activity_raw!r} (span mezclado con región) debe promover a "
        f"pib_per_capita igual que un span limpio; obtuvo {indicator!r}"
    )
    assert region == "atacama"


@pytest.mark.parametrize(
    "indicator_raw",
    [
        "pib per capita de atacama",
        "cual es el pib per capita de atacama",
    ],
)
def test_messy_indicator_span_with_full_question_text_still_promotes(indicator_raw):
    """Si el NER vuelca la frase completa en el slot 'indicator', igual se detecta."""
    indicator, region = _resolve_indicator(
        {"indicator": [indicator_raw], "activity": [], "region": ["atacama"]}
    )
    assert indicator == "pib_per_capita"
    assert region == "atacama"


def test_messy_span_routes_to_regional_percapita_cuadro_not_activity_cuadro():
    """Reproduce el reporte exacto: span mezclado debe enrutar al cuadro per cápita
    regional (código 03) y NO al cuadro de PIB por actividad regional."""
    res = _route(
        {"indicator": ["pib"], "activity": ["per capita de atacama"], "region": ["atacama"]},
        region_cls="specific", activity_cls="specific",
    )
    assert res["cuadro_name"] == "PIB per cápita por región, referencia 2018 (USD)"
    assert res["target_series_id"] == "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.03.0.A"
    assert "actividad económica" not in res["cuadro_name"].lower()


def test_messy_span_final_url_matches_expected_percapita_regional_url():
    """La URL final construida coincide con la reportada como correcta por el usuario."""
    res = _route(
        {"indicator": ["pib"], "activity": ["per capita de atacama"], "region": ["atacama"]},
        region_cls="specific", activity_cls="specific",
    )
    ent = res["ent"]
    ctx = {
        "indicator_ent": ent.indicator_ent,
        "activity_ent": ent.activity_ent,
        "region_ent": ent.region_ent,
        "calc_mode_cls": ent.calc_mode_cls,
        "req_form_cls": "latest",
        "period_ent": None,
        "question": "cual es el pib per capita de atacama",
    }
    url = _build_filtered_source_url(
        res["obs"], ctx, {"series_id": res["target_series_id"], "frequency": "A"}
    )
    assert url is not None
    assert "CCNN2018_PIB_REGIONAL_PERCAPITA" in url
    assert "idSerie=F035.PPCP.FLU.R.USD.2018.Z.Z.Z.03.0.A" in url
    assert "cbCalculo=NONE" in url


def test_messy_span_negative_control_mineria_with_region_text_not_promoted():
    """Control negativo: un span de minería con texto de región pegado NO debe
    promover a per cápita (la contención es específica de PER_CAPITA_TERMS)."""
    indicator, region = _resolve_indicator(
        {"indicator": ["pib"], "activity": ["mineria de atacama"], "region": ["atacama"]},
        calc_mode="yoy",
    )
    assert indicator == "pib"
    assert region == "atacama"


def test_messy_span_in_indicator_slot_resets_frequency_to_annual():
    """Caso extremo: el NER vuelca la pregunta completa en 'indicator' (sin
    activity separado). La regla de default regional (PIB genérico + región)
    fija frequency='q' ANTES de que se detecte la señal per cápita; una vez
    promovido a pib_per_capita, la frecuencia debe resetearse a 'a' (los
    cuadros per cápita son solo anuales), o el ruteo no encuentra el cuadro."""
    norm = _resolve(
        {"indicator": ["cual es el pib per capita de atacama"], "activity": [], "region": ["atacama"]},
        HeadContext(calc_mode="original", req_form="latest"),
    )
    assert _first(norm.get("indicator")) == "pib_per_capita"
    assert _first(norm.get("frequency")) == "a", (
        "sin frecuencia explícita, pib_per_capita debe resolver a anual, no "
        "heredar el 'q' del default de PIB regional genérico"
    )

    res = _route(
        {"indicator": ["cual es el pib per capita de atacama"], "activity": [], "region": ["atacama"]},
        region_cls="specific", activity_cls="none",
    )
    assert res["cuadro_name"] == "PIB per cápita por región, referencia 2018 (USD)"
    assert res["target_series_id"] == "F035.PPCP.FLU.R.USD.2018.Z.Z.Z.03.0.A"


# ---------------------------------------------------------------------------
# URL/idSerie final (footer BDE)
# ---------------------------------------------------------------------------

def test_regional_per_capita_footer_url_has_correct_idserie_and_none_calc():
    """La URL final apunta al cuadro regional per cápita, con idSerie código '03' y cbCalculo=NONE."""
    res = _route(
        {"indicator": ["pib"], "activity": ["per capita"], "region": ["atacama"]},
        region_cls="specific", activity_cls="specific",
    )
    entities_ctx = {
        "indicator_ent": "pib_per_capita",
        "activity_ent": "per_capita",
        "region_ent": "atacama",
        "calc_mode_cls": "original",
        "req_form_cls": "latest",
        "period_ent": None,
        "question": "cual es el pib per capita de atacama",
    }
    selected = {"series_id": res["target_series_id"], "frequency": "A"}
    url = _build_filtered_source_url(res["obs"], entities_ctx, selected)

    assert url is not None
    assert "CCNN2018_PIB_REGIONAL_PERCAPITA" in url
    assert "idSerie=F035.PPCP.FLU.R.USD.2018.Z.Z.Z.03.0.A" in url
    assert "cbCalculo=NONE" in url
    assert "cbFrecuencia=ANNUAL" in url
