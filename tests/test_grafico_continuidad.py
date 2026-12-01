"""PLAN_GRAFICO_CONTINUIDAD: "grafícame lo anterior" grafica lo mismo que se respondió.

Caso real: "qué actividad afectó el PIB el 1T 2020" (contribuciones por actividad) → "puedes graficarme lo
anterior" respondía con la variación anual del PIB en 2026-Q3 (métrica inexistente en el cuadro de contribuciones).
"""
import json

from orchestrator.data import view as tv
from orchestrator.data._tools import metric_available
from orchestrator.data.response import _record_turn_series, _turn_series_order
from orchestrator.graph.nodes import data as data_mod
from rules.post_classifier import apply_business_rules
from rules.post_classifier import ResolvedEntities

PIB = "F032.PIB.V12.R.Z.2018.Z.Z.0.T"
ACTS = [f"F032.PIB.V12.R.Z.2018.{i:02d}.Z.0.T" for i in range(1, 6)]


def _contrib_payload():
    def series(sid):
        return {"series_id": sid, "short_title": sid[-8:], "is_contribution": True, "derived_rates_enabled": False,
                "data": {"T": {"records": [{"period": p, "value": v} for p, v in
                                           (("2019-Q4", 0.3), ("2020-Q1", -0.4), ("2026-Q3", -1.09))]}}}
    return {"cuadro_name": "PIB por clase de actividad económica, contribución", "frequency": "T",
            "series": [series(PIB)] + [series(s) for s in ACTS]}


def _workspace():
    ent = ResolvedEntities(indicator_ent="pib", calc_mode_cls="contribution")
    hint = {"series_id": PIB, "frequency": "T", "period_start": "2020-Q1", "period_end": "2020-Q1",
            "series_ids": [PIB] + ACTS, "metric": "value"}
    return data_mod._build_workspace(match={"file_path": "/x/pib_contrib_T.json"}, observations=_contrib_payload(),
                                     ent=ent, previous={}, last_chart=None, series_hint=hint)


def test_turn_series_accumulates_get_series_and_ranking():
    acc = []
    _record_turn_series(acc, [PIB])
    _record_turn_series(acc, ACTS + [PIB])
    assert acc == [PIB] + ACTS
    assert _turn_series_order({"series_id": ACTS[0]}, acc)[0] == ACTS[0]
    big = []
    _record_turn_series(big, [f"S{i}" for i in range(40)])
    assert len(_turn_series_order({}, big)) == 16


def test_workspace_keeps_calc_mode_metric_period_and_all_series():
    ws = _workspace()
    assert ws["calc_mode"] == "contribution"
    assert ws["series_ids"] == [PIB] + ACTS
    assert ws["period_start"] == "2020-Q1" and ws["period_end"] == "2020-Q1"
    assert ws["view"]["metric"] == "value"


def test_alignment_inherits_calc_mode_and_rules_do_not_switch_to_yoy():
    ws = _workspace()
    # Lo que rellena el normalizador para "puedes graficarme lo anterior"
    ent = ResolvedEntities(indicator_ent="imacec", frequency_ent="m", calc_mode_cls="original", req_form_cls="latest",
                           activity_cls="general", period_ent=["2026-10-01", "2026-10-31"],
                           question="puedes graficarme lo anterior")
    data_mod._align_entities_with_workspace(ent, ws)
    assert ent.calc_mode_cls == "contribution" and ent.calc_mode_origin == "workspace"
    apply_business_rules(ent)
    assert ent.calc_mode_cls == "contribution"


def test_alignment_respects_calc_asked_in_question():
    ent = ResolvedEntities(indicator_ent="pib", calc_mode_cls="prev_period", req_form_cls="latest")
    data_mod._align_entities_with_workspace(ent, _workspace())
    assert ent.calc_mode_cls == "prev_period" and ent.calc_mode_origin is None


def test_cat21_unchanged_without_workspace():
    ent = ResolvedEntities(indicator_ent="pib", frequency_ent="q", calc_mode_cls="original", req_form_cls="latest",
                           activity_cls="none", activity_cls_resolved="none", region_cls="none", investment_cls="none",
                           question="cuanto crecio el pib el ultimo trimestre")
    apply_business_rules(ent)
    assert ent.calc_mode_cls == "yoy"


def test_turn_view_uses_previous_turn_view():
    view = tv.build_turn_view(workspace=_workspace(), reuse_workspace=True, calc_mode="contribution", force_plot=True)
    assert view.metric == "value" and view.metric_origin == "vista_anterior"
    assert view.frequency == "T"
    assert (view.period_start, view.period_end, view.period_origin) == ("2020-Q1", "2020-Q1", "workspace")
    # Aunque las reglas hubieran dejado yoy, la vista anterior manda
    view2 = tv.build_turn_view(workspace=_workspace(), reuse_workspace=True, calc_mode="yoy", force_plot=True)
    assert view2.metric == "value"


def test_classifier_medida_still_wins():
    view = tv.build_turn_view(hybrid_series=[{"medida": "yoy_pct"}], workspace=_workspace(), reuse_workspace=True)
    assert view.metric == "yoy_pct"


def test_align_plot_applies_previous_period_as_columns():
    view = tv.build_turn_view(workspace=_workspace(), reuse_workspace=True, calc_mode="contribution", force_plot=True)
    spec = {"metric": "value", "frequency": "T", "series": [{"series_id": s} for s in ACTS]}
    changes = view.align_plot(spec, last_period=lambda f: "2026-Q3", n_series=len(ACTS))
    assert spec["period_start"] == "2020-Q1" and spec["period_end"] == "2020-Q1"
    assert any("turno anterior" in c for c in changes)


def test_align_plot_single_series_single_point_shows_evolution():
    view = tv.build_turn_view(workspace=_workspace(), reuse_workspace=True, calc_mode="contribution", force_plot=True)
    spec = {"metric": "value", "frequency": "T", "series": [{"series_id": PIB}]}
    view.align_plot(spec, last_period=lambda f: "2026-Q3", n_series=1)
    assert spec["period_end"] == "2020-Q1" and spec["period_start"] < "2020-Q1"


def test_metric_available_detects_contribution_cuadro():
    payload = _contrib_payload()
    assert metric_available(payload, [PIB], "T", "value")
    assert not metric_available(payload, [PIB], "T", "yoy_pct")
    assert metric_available(payload, ["NO_EXISTE"], "T", "yoy_pct")   # sin datos: no decide


def test_align_plot_falls_back_to_value_when_metric_missing():
    payload = _contrib_payload()
    view = tv.TurnView(metric="yoy_pct", metric_origin="reglas", frequency="T")
    spec = {"metric": "yoy_pct", "frequency": "T", "series": [{"series_id": PIB}]}
    changes = view.align_plot(spec, last_period=lambda f: "2026-Q3",
                              metric_available=lambda f, m: metric_available(payload, [PIB], f, m), n_series=1)
    assert spec["metric"] == "value" and view.metric == "value"
    assert any("→value" in c for c in changes)


def test_filter_series_result_keeps_value_when_metric_missing():
    view = tv.TurnView(metric="yoy_pct", chart_turn=True)
    out = json.loads(view.filter_series_result(json.dumps({"records": [{"period": "2020-Q1", "value": -0.4}]})))
    assert out["records"] == [{"period": "2020-Q1", "value": -0.4}] and out["vista"]["metrica"] == "value"
    # Con la métrica presente se mantiene el filtro de siempre
    out2 = json.loads(view.filter_series_result(json.dumps({"records": [{"period": "2020-Q1", "value": 1, "yoy_pct": 2}]})))
    assert out2["records"] == [{"period": "2020-Q1", "yoy_pct": 2}]


def test_turn_series_trim_keeps_both_extremes_of_ranking():
    ranking = [f"R{i:02d}" for i in range(20)]          # R00 = mayor alza … R19 = mayor caída
    out = _turn_series_order({"series_id": "TOTAL"}, ["TOTAL"] + ranking)
    assert len(out) == 16 and out[0] == "TOTAL"
    assert "R00" in out and "R19" in out and "R18" in out


def test_plot_legend_uses_real_title_when_model_name_is_wrong():
    from orchestrator.data._tools import _handle_plot_series

    payload = _contrib_payload()
    payload["series"][0]["short_title"] = "PIB"
    payload["series"][1]["short_title"] = "Construcción"
    spec = {"metric": "value", "frequency": "T", "period_start": "2020-Q1", "period_end": "2020-Q1",
            "chart": {"type": "column", "title": "Contribuciones 1T 2020"},
            "series": [{"series_id": ACTS[0], "name": "Servicios personales"},
                       {"series_id": PIB, "name": "PIB trimestral"}]}
    out = json.loads(_handle_plot_series({"spec": spec}, payload))
    names = {x["series_id"]: x["name"] for x in out["_chart"]["spec"]["series"]}
    assert names[ACTS[0]] == "Construcción"
    assert names[PIB] == "PIB trimestral"          # contiene el título real: se respeta
