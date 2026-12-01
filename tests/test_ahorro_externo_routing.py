"""
Regresión: resolución del indicador "Ahorro externo" (cuadro CCNN2018_M3).

Bug corregido:
    "ahorro externo a precios corrientes primer trimestre 2026" devolvía el PIB
    nominal (88.651, serie F032.PIB.FLU.N.CLP, cuadro CCNN2018_G1). Causa: el
    clasificador tagea "ahorro externo" como investment (no como indicador) y la
    regla "hay investment → indicator=pib" lo colapsaba al PIB, enrutándolo al
    cuadro de Gasto del PIB.

Comportamiento esperado (verificado contra el modelo en vivo + BDE):
    - "ahorro externo …"            → indicator=ahorro_externo → CCNN2018_M3,
      serie F033.AEX.FLU.N.CLP.EP18.0.T (nivel, miles de millones de pesos),
      Q1-2026 = -1699.75, cbCalculo=NONE.
    - "ahorro externo en términos del PIB …" → el NER co-emite indicator=pib y
      el normalizador propone la serie de % del PIB, pero desde fix/FIXED_2.xlsx
      Rule20 la reconduce al NIVEL en pesos (misma serie que las otras variantes).
      El ahorro externo NUNCA se reporta como porcentaje ni como variación.

Decisión de cálculo (Opción A confirmada): calc_mode=original → NONE (serie
original) para ambos indicadores; el clasificador da calc_mode=original en las 3
variantes y no distingue YTYPCT vs NONE, por lo que se fija NONE como default.

Control: los demás componentes de inversión (consumo, exportaciones, demanda
interna) siguen resolviendo a indicator=pib / cuadros de Gasto del PIB.
"""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pytest

from orchestrator.normalizer.normalizer import normalize_entities
from orchestrator.graph.nodes.data import _build_search_kwargs, _filter_series_by_entities
from orchestrator.data.catalog_data_search import search_output_payloads
from orchestrator.data._instructions import _is_level_only_query
from orchestrator.data._prefetch import _build_level_prefetch_messages
from orchestrator.data._export import _build_filtered_source_url

# rules.post_classifier importado perezosamente dentro de _resolve para evitar
# el coste de import cuando solo se ejercita el normalizador.

_DATA_STORE_DIR = (
    Path(__file__).resolve().parent.parent
    / "orchestrator" / "memory" / "data_store"
)


def _first(values):
    if isinstance(values, list):
        return values[0] if values else None
    return values


def _resolve_indicator(entities, calc_mode="original", req_form="point"):
    norm = normalize_entities(entities, calc_mode=calc_mode, req_form=req_form)
    return _first(norm.get("indicator")), _first(norm.get("investment"))


def _route(entities, *, question="", investment_cls="specific", calc_mode="original", req_form="point"):
    """Reproduce la resolución REAL del nodo DATA: normalize → apply_business_rules
    → search_kwargs → search → filtro de serie → prefetch de nivel → URL.

    IMPORTANTE: corre apply_business_rules (Rule09 asigna price=enc por defecto en
    consultas bare), que es exactamente donde estaba el fallo de "No encontré la
    serie" en producción. Sin este paso el test daba un falso verde.
    """
    from rules.post_classifier import ResolvedEntities, apply_business_rules

    norm = normalize_entities(entities, calc_mode=calc_mode, req_form=req_form)
    ent = ResolvedEntities(
        indicator_ent=_first(norm.get("indicator")),
        seasonality_ent=_first(norm.get("seasonality")),
        frequency_ent=_first(norm.get("frequency")),
        investment_ent=_first(norm.get("investment")),
        price_ent=_first(norm.get("price")),
        calc_mode_cls=calc_mode,
        investment_cls=investment_cls,
        req_form_cls=req_form,
        intent_cls="value",
        period_ent=norm.get("period") or [],
        question=question or " ".join(v for vals in entities.values() for v in (vals or [])),
    )
    apply_business_rules(ent)
    kwargs = _build_search_kwargs(ent)
    matches = search_output_payloads(str(_DATA_STORE_DIR), **kwargs)
    out = {
        "indicator_ent": ent.indicator_ent,
        "search_kwargs": kwargs,
        "cuadro_name": matches[0]["cuadro_name"] if matches else None,
        "target_series_id": None,
        "value": None,
        "url": None,
    }
    if not matches:
        return out
    obs = _filter_series_by_entities(matches[0]["payload"], ent)
    ctx = asdict(ent)
    pf = _build_level_prefetch_messages(ent.question, ctx, obs)
    out["level_only"] = _is_level_only_query(ent.question, ctx)
    if pf:
        rec = pf["fetched"]["latest_record"]
        sid = pf["fetched"]["series_id"]
        out["target_series_id"] = sid
        out["value"] = rec.get("value")
        out["url"] = _build_filtered_source_url(
            obs, ctx, {"series_id": sid, "frequency": pf["fetched"]["frequency"]}
        )
    return out


# ---------------------------------------------------------------------------
# Normalizador: promoción del indicador
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "entities, expected_indicator",
    [
        ({"investment": ["ahorro externo"], "price": ["a precios corrientes"], "period": ["primer trimestre 2026"]}, "ahorro_externo"),
        ({"investment": ["ahorro externo"], "period": ["del primer trimestre 2026"]}, "ahorro_externo"),
        ({"investment": ["ahorro externo"], "indicator": ["pib"], "period": ["primer trimestre 2026"]}, "ahorro_externo_pib"),
    ],
)
def test_ahorro_externo_promotes_indicator(entities, expected_indicator):
    """'ahorro externo' NO debe colapsar a indicator=pib; 'en términos del PIB'
    (co-ocurrencia indicator=pib) selecciona el indicador de % del PIB."""
    indicator, investment = _resolve_indicator(entities)
    assert indicator == expected_indicator, f"esperado {expected_indicator}, obtuvo {indicator}"
    assert investment == "ahorro_externo"
    assert indicator != "pib", "el bug reintroduciría el colapso a PIB"


# ---------------------------------------------------------------------------
# Routing de cuadro/serie contra el data_store real
# ---------------------------------------------------------------------------

def test_bug_query_resolves_to_ahorro_externo_not_pib():
    """La consulta reportada ya NO devuelve el PIB nominal (88.651)."""
    res = _route(
        {"investment": ["ahorro externo"], "price": ["a precios corrientes"], "period": ["primer trimestre 2026"]},
        question="ahorro externo a precios corrientes primer trimestre 2026",
    )
    assert res["indicator_ent"] == "ahorro_externo"
    assert "Ahorro externo" in (res["cuadro_name"] or "")
    assert res["target_series_id"] == "F033.AEX.FLU.N.CLP.EP18.0.T"
    assert res["value"] == pytest.approx(-1699.751322, rel=1e-6)
    assert "F032.PIB" not in str(res["target_series_id"])  # no es la serie de PIB


@pytest.mark.parametrize("req_form", ["point", "range", "latest"])
def test_v1_v3_bare_ahorro_externo_level_none(req_form):
    """Variantes bare (SIN 'precios corrientes') → serie de nivel FLU, cbCalculo=NONE.

    Regresión del fallo 'No encontré la serie': Rule09 fija price=enc por defecto
    en estas consultas; el ruteo debe ignorar price para ahorro externo.
    """
    res = _route(
        {"investment": ["ahorro externo"], "period": ["del primer trimestre 2026"]},
        question="cual fue el ahorro externo del primer trimestre 2026",
        req_form=req_form,
    )
    assert res["cuadro_name"] is not None, "regresión: NO debe caer en 'No encontré la serie'"
    assert res["indicator_ent"] == "ahorro_externo"
    assert res["target_series_id"] == "F033.AEX.FLU.N.CLP.EP18.0.T"
    assert res["value"] == pytest.approx(-1699.751322, rel=1e-6)
    assert "CCNN2018_M3" in res["url"]
    assert "idSerie=F033.AEX.FLU.N.CLP.EP18.0.T" in res["url"]
    assert "cbCalculo=NONE" in res["url"]


def test_v2_en_terminos_del_pib_tambien_reporta_nivel_en_pesos():
    """'en términos del PIB' → NIVEL en pesos (no el % del PIB).

    CAMBIO DE DECISIÓN (fix/FIXED_2.xlsx, filas 1-3): antes esta consulta
    resolvía a ``ahorro_externo_pib`` y respondía -1,92% (aritméticamente
    correcto: -1.699,75 / PIB trimestral). El negocio pidió que el ahorro externo
    se reporte SIEMPRE como nivel a precios corrientes, sin entregar nunca un
    porcentaje ni una variación, se formule como se formule la pregunta.
    Lo aplica ``Rule20_CoberturaTerritorialYMetrica.force_ahorro_externo_nivel``.
    """
    res = _route(
        {"investment": ["ahorro externo"], "indicator": ["pib"], "period": ["primer trimestre 2026"]},
        question="cual fue el ahorro externo en terminos del pib primer trimestre 2026",
    )
    assert res["indicator_ent"] == "ahorro_externo"
    assert res["target_series_id"] == "F033.AEX.FLU.N.CLP.EP18.0.T"
    assert res["value"] == pytest.approx(-1699.751322, rel=1e-6)
    assert "idSerie=F033.AEX.FLU.N.CLP.EP18.0.T" in res["url"]
    assert "cbCalculo=NONE" in res["url"]


def test_ahorro_externo_is_level_only_query():
    """La consulta de ahorro externo se trata como nivel (dispara prefetch)."""
    res = _route(
        {"investment": ["ahorro externo"], "period": ["primer trimestre 2026"]},
        question="ahorro externo del primer trimestre 2026",
    )
    assert res["level_only"] is True


# ---------------------------------------------------------------------------
# Controles negativos: otros investment NO se ven afectados
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("investment_term", ["consumo", "exportaciones", "demanda interna"])
def test_negative_control_other_investment_stays_pib(investment_term):
    """consumo / exportaciones / demanda interna siguen resolviendo a indicator=pib."""
    indicator, _ = _resolve_indicator({"investment": [investment_term], "period": ["2025"]})
    assert indicator == "pib", f"{investment_term} no debe promover a ahorro_externo"


@pytest.mark.parametrize("investment_term", ["consumo", "exportaciones"])
def test_negative_control_other_investment_routes_gasto_pib(investment_term):
    """El ruteo de otros componentes de inversión no toca CCNN2018_M3."""
    res = _route({"investment": [investment_term], "period": ["2025"]})
    assert res["indicator_ent"] == "pib"
    assert "Ahorro externo" not in (res["cuadro_name"] or "")
    assert not str(res["target_series_id"] or "").startswith("F033.AEX")


# ---------------------------------------------------------------------------
# Consistencia de la respuesta: sin aviso contradictorio de "año no cerrado"
# ---------------------------------------------------------------------------

def test_no_incomplete_year_disclaimer_for_available_specific_quarter():
    """Si se pide un trimestre puntual que SÍ está disponible (1T2026), NO debe
    inyectarse el aviso 'el año no está cerrado' (párrafo contradictorio)."""
    from orchestrator.data._instructions import _build_incomplete_period_instruction

    txt = _build_incomplete_period_instruction(
        question="cual fue el ahorro externo en terminos del pib primer trimestre 2026",
        entities_ctx={"frequency_ent": "q", "period_ent": ["2026-01-01", "2026-03-31"]},
        observations={"frequency": "T", "latest_available": {"T": "2026-Q1"}},
    )
    assert txt is None, "no debe avisar 'año no cerrado' para un trimestre puntual disponible"


def test_incomplete_year_disclaimer_still_fires_for_full_year_request():
    """Regresión inversa: pedir el AÑO completo incompleto SÍ mantiene el aviso."""
    from orchestrator.data._instructions import _build_incomplete_period_instruction

    txt = _build_incomplete_period_instruction(
        question="cuanto crecio el pib en 2025",
        entities_ctx={"frequency_ent": "q", "period_ent": ["2025-01-01", "2025-12-31"]},
        observations={"frequency": "T", "latest_available": {"T": "2025-Q3"}},
    )
    assert txt is not None and "cerrado" in txt.lower()
