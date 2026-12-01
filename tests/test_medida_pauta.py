"""PLAN_MEDIDA_PAUTA: tipo de cálculo / unidad según la pauta QA V3, sin regex.

Regla: nivel sólo si se pide ("nivel", "cuánto fue/es"), precios corrientes, per cápita o el cuadro no tiene
variación; "cuánto contribuyó" → contribución; "cuánto creció" → variación anual; "valor" → variación anual.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.classifier.hybrid import TOOL, parse_tool_arguments
from orchestrator.data._instructions import _is_level_only_query
from orchestrator.data.view import TIPO_A_CALCULO, apply_hybrid_calc, resolve_measure
from orchestrator.data.view import build_turn_view
from rules.post_classifier import ResolvedEntities, apply_business_rules

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "pauta_qa_v3_expected.json").read_text(encoding="utf-8"))
UNIDAD_DE_TIPO = {"variacion_anual": "%", "variacion_periodo": "%", "contribucion": "pp",
                  "participacion": "% del PIB", "nivel": ("miles de millones", "USD")}


def _args(tipo, evid, medida=None):
    return {"datos": 1, "series": [{"indicador": "pib", "componente": "demanda interna", "medida": medida,
                                    "tipo_calculo": tipo, "tipo_calculo_evidencia": evid}]}


# ---------------------------------------------------------------- 3.1 clasificador: evidencia verificada
def test_schema_has_tipo_calculo_and_evidence():
    item = TOOL["function"]["parameters"]["properties"]["series"]["items"]
    assert "tipo_calculo" in item["required"] and "tipo_calculo_evidencia" in item["required"]


def test_contribution_with_evidence_is_kept_and_value_dropped():
    r = parse_tool_arguments(_args("contribucion", "contribuyo", medida="value"),
                             question="cuanto contribuyo la demanda interna al pib")
    s = r.series[0]
    assert s["tipo_calculo"] == "contribucion" and s["medida"] is None       # fila 11: NO es nivel


def test_level_requires_evidence_present_in_question():
    ok = parse_tool_arguments(_args("nivel", "cuánto fueron"),
                              question="Cuanto fueron las exportaciones nominales en el último trimestre")
    assert ok.series[0]["tipo_calculo"] == "nivel" and ok.series[0]["medida"] == "value"
    invented = parse_tool_arguments(_args("nivel", "en pesos", medida="value"),
                                    question="cuanto contribuyo la demanda interna al pib")
    assert invented.series[0]["tipo_calculo"] is None and invented.series[0]["medida"] is None
    missing = parse_tool_arguments(_args("nivel", None, medida="value"), question="cual es el valor del pib")
    assert missing.series[0]["tipo_calculo"] is None and missing.series[0]["medida"] is None


def test_reparse_without_question_keeps_verified_result():
    first = parse_tool_arguments(_args("nivel", "nivel"), question="cual es el nivel del pib")
    again = parse_tool_arguments(first.to_dict())
    assert again.series[0]["tipo_calculo"] == "nivel" and again.series[0]["medida"] == "value"


# ---------------------------------------------------------------- 3.2 resolución única
def _ent(**kw):
    base = dict(indicator_ent="pib", calc_mode_cls="original", price_ent=None, activity_ent=None)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.parametrize("row", [r for r in FIXTURE if r["ruta"] == "datos" and r["tipo_calculo"]],
                         ids=lambda r: f"fila{r['n']}")
def test_fixture_tipo_maps_to_calc_metric_and_unit(row):
    m = resolve_measure(_ent(), [{"tipo_calculo": row["tipo_calculo"]}])
    assert (m.calc_mode, m.metric) == TIPO_A_CALCULO[row["tipo_calculo"]]
    unit = UNIDAD_DE_TIPO[row["tipo_calculo"]]
    assert row["unidad"] in (unit if isinstance(unit, tuple) else (unit,))


def test_resolution_priority():
    assert resolve_measure(_ent(), []).tipo == "variacion_anual"                          # "valor" → yoy
    assert resolve_measure(_ent(price_ent="co"), []).tipo == "nivel"                      # nominal
    assert resolve_measure(_ent(indicator_ent="pib_per_capita"), []).tipo == "nivel"      # per cápita
    assert resolve_measure(_ent(calc_mode_cls="contribution"), []).tipo == "contribucion"  # BERT
    assert resolve_measure(_ent(), [], lambda m: False).tipo == "nivel"                    # cuadro sin variación
    # El clasificador manda sobre BERT: "cuánto contribuyó" aunque BERT diga original
    assert resolve_measure(_ent(), [{"tipo_calculo": "contribucion"}]).tipo == "contribucion"


@pytest.mark.parametrize("kw,question", [
    (dict(indicator_ent="pib", req_form_cls="latest", activity_cls="none", region_cls="none",
          investment_cls="none"), "Cual es el nivel del PIB del ultimo trimestre"),                  # CAT21
    (dict(indicator_ent="pib", activity_cls="specific", activity_ent="mineria", req_form_cls="latest",
          region_cls="none"), "cual es el nivel del pib minero"),                                   # CAT18
    (dict(indicator_ent="pib", region_cls="specific", region_ent="biobio", req_form_cls="latest"),
     "cuanto fue el pib del biobio el ultimo año"),                                                  # CAT14
])
def test_default_yoy_rules_respect_requested_level(kw, question):
    ent = ResolvedEntities(calc_mode_cls="original", frequency_ent="q", question=question, **kw)
    apply_hybrid_calc(ent, [{"indicador": "pib", "tipo_calculo": "nivel"}])
    apply_business_rules(ent)
    assert ent.calc_mode_cls == "original"


def test_without_tipo_default_rules_unchanged():
    ent = ResolvedEntities(indicator_ent="pib", calc_mode_cls="original", frequency_ent="q", req_form_cls="latest",
                           activity_cls="none", activity_cls_resolved="none", region_cls="none",
                           investment_cls="none", question="cual es el valor del ultimo pib")
    assert apply_hybrid_calc(ent, [{"indicador": "pib", "tipo_calculo": None}]) is None
    apply_business_rules(ent)
    assert ent.calc_mode_cls == "yoy"


def test_period_variation_sets_seasonally_adjusted():
    ent = ResolvedEntities(indicator_ent="imacec", calc_mode_cls="original", seasonality_ent="nsa")
    apply_hybrid_calc(ent, [{"indicador": "imacec", "tipo_calculo": "variacion_periodo"}])
    assert ent.calc_mode_cls == "prev_period" and ent.seasonality_ent == "sa"


def test_session_series_tipo_does_not_override_inherited_calc():
    ent = ResolvedEntities(indicator_ent="pib", calc_mode_cls="contribution", calc_mode_origin="workspace")
    assert apply_hybrid_calc(ent, [{"indicador": "pib", "referencia_sesion": True, "tipo_calculo": "nivel"}]) is None
    assert ent.calc_mode_cls == "contribution"


# ---------------------------------------------------------------- prefetch de nivel y vista del turno
@pytest.mark.parametrize("ctx,expected", [
    ({"tipo_calculo": "nivel", "calc_mode_cls": "original"}, True),
    ({"tipo_calculo": "contribucion", "calc_mode_cls": "contribution"}, False),
    ({"tipo_calculo": None, "calc_mode_cls": "original", "intent_cls": "value"}, False),   # "valor" ≠ nivel
    ({"tipo_calculo": None, "calc_mode_cls": "original", "price_ent": "co"}, True),
])
def test_level_prefetch_uses_resolution_in_hybrid_mode(ctx, expected):
    assert _is_level_only_query("x", {"hybrid_active": True, "indicator_ent": "pib", **ctx}) is expected


def test_level_prefetch_unchanged_without_hybrid():
    # Comportamiento previo: intent=value + original (no IMACEC) → nivel
    assert _is_level_only_query("cual es el pib de la region de los rios",
                                {"intent_cls": "value", "calc_mode_cls": "original", "indicator_ent": "pib"})


def test_turn_view_level_locks_value():
    assert build_turn_view(calc_mode="original", level=True).metric == "value"
    assert build_turn_view(calc_mode="original").metric == "yoy_pct"
    assert build_turn_view(calc_mode="contribution", hybrid_series=[{"medida": None}]).metric is None


def test_fixture_integrity():
    assert len(FIXTURE) == 128 and [r["n"] for r in FIXTURE] == list(range(1, 129))
    for r in FIXTURE:
        if r["ruta"] == "datos" and r["tipo_calculo"]:
            assert r["frecuencia"] in ("M", "T", "A") and r["unidad"], r["n"]


def test_regional_velocity_falls_back_to_original_series():
    ent = ResolvedEntities(indicator_ent="pib", region_cls="specific", region_ent="atacama", calc_mode_cls="original",
                           seasonality_ent="nsa", frequency_ent="q", question="La velocidad del PIB de Atacama?")
    apply_hybrid_calc(ent, [{"indicador": "pib", "tipo_calculo": "variacion_periodo"}])
    apply_business_rules(ent)
    assert ent.calc_mode_cls == "yoy" and ent.seasonality_ent == "nsa"


def test_per_capita_is_a_different_indicator_than_pib():
    from orchestrator.graph.nodes.ingest import _bert_indicator_differs

    bert = SimpleNamespace(normalized={"indicator": ["pib"]})
    assert _bert_indicator_differs(bert, {"indicador": "pib per cápita"})
    assert not _bert_indicator_differs(bert, {"indicador": "PIB"})
    assert not _bert_indicator_differs(SimpleNamespace(normalized={"indicator": ["pib_per_capita"]}),
                                       {"indicador": "pib per cápita"})


def test_ahorro_externo_pct_pib_only_when_requested():
    asked = ResolvedEntities(indicator_ent="ahorro_externo_pib", calc_mode_cls="original", frequency_ent="q",
                             question="cual fue el ahorro externo en terminos del pib primer trimestre 2026")
    apply_hybrid_calc(asked, [{"indicador": "ahorro externo", "tipo_calculo": "participacion"}])
    apply_business_rules(asked)
    assert asked.indicator_ent == "ahorro_externo_pib" and asked.calc_mode_cls == "original"
    plain = ResolvedEntities(indicator_ent="ahorro_externo_pib", calc_mode_cls="original", frequency_ent="q",
                             question="cual fue el ahorro externo del primer trimestre 2026")
    apply_business_rules(plain)
    assert plain.indicator_ent == "ahorro_externo" and plain.price_ent == "co"     # fila 119: pesos


def test_measure_note_and_workspace_metric():
    from orchestrator.graph.nodes import data as data_mod

    ent = ResolvedEntities(indicator_ent="pib", calc_mode_cls="original", hybrid_active=True, tipo_calculo="nivel")
    assert data_mod._workspace_measure_metric(ent, None) == "value"          # "grafícalo" tras un nivel → nivel
    assert data_mod._measure_note(ent, [{"tipo_calculo": "nivel"}], None) is None
    ent2 = ResolvedEntities(indicator_ent="pib", calc_mode_cls="yoy", hybrid_active=True)
    assert "VARIACIÓN" in data_mod._measure_note(ent2, [], None)
    assert data_mod._measure_note(ent2, [], None, chart_turn=True) is None    # el gráfico no se reemplaza por texto


def test_single_point_line_chart_expands_to_evolution():
    from orchestrator.data.view import TurnView

    spec = {"metric": "value", "frequency": "T", "period_start": "2026-Q3", "period_end": "2026-Q3",
            "chart": {"type": "line", "title": "x"}, "series": [{"series_id": "A"}]}
    TurnView(metric="value", frequency="T").align_plot(spec, last_period=lambda f: "2026-Q3", n_series=1)
    assert spec["period_start"] < "2026-Q3" and spec["period_end"] == "2026-Q3"
    col = {"metric": "value", "frequency": "T", "period_start": "2026-Q3", "period_end": "2026-Q3",
           "chart": {"type": "column", "title": "x"}, "series": [{"series_id": "A"}, {"series_id": "B"}]}
    TurnView(metric="value", frequency="T").align_plot(col, last_period=lambda f: "2026-Q3", n_series=2)
    assert col["period_start"] == "2026-Q3"                 # columnas de un período: se respeta


def test_text_turn_with_requested_value_keeps_only_value():
    view = build_turn_view(calc_mode="original", level=True)
    out = json.loads(view.filter_series_result(json.dumps(
        {"records": [{"period": "2026-Q1", "value": -1.9, "yoy_pct": -1320.3, "pct": 5.0}]})))
    assert out["records"] == [{"period": "2026-Q1", "value": -1.9}]
    plain = build_turn_view(calc_mode="yoy")                 # texto sin nivel: no se filtra (como antes)
    raw = json.dumps({"records": [{"period": "2026-Q1", "value": 1, "yoy_pct": 2}]})
    assert plain.filter_series_result(raw) == raw
