"""PLAN_GRAFICO_INDICADOR_NUEVO.

Caso real: con un gráfico activo del PIB (contribuciones), "que actividad afecto el aumento del imacec,
graficalo" respondía con el PIB: el LLM híbrido marcaba graficar_modo=actualizar con sólo la serie del
IMACEC (nombrada) y la ruta reutilizaba el cuadro activo. Además la respuesta sola del IMACEC mezclaba
el total y agregados (Imacec, Producción de bienes, No minero) con las actividades.
"""
import json
import random

from orchestrator.classifier.hybrid import HybridResult
from orchestrator.classifier.hybrid import other_indicator_only, resolve_hybrid_route
from orchestrator.data._tools import _handle_rank_series, series_levels
from orchestrator.graph.nodes import data as data_mod


def _graph(series, modo="actualizar"):
    return HybridResult(datos=1, graficar=1, graficar_modo=modo, confianza=0.9, series=series)


def _s(ind, ref=False, **kw):
    return {"indicador": ind, "referencia_sesion": ref, **kw}


# ---------------------------------------------------------------- 2.1 ruta híbrida
def test_other_indicator_with_active_chart_is_new_chart():
    r = resolve_hybrid_route(_graph([_s("imacec", medida="yoy_pct")]), has_workspace=True, workspace_indicator="pib")
    assert r.decision == "data" and not r.reuse_workspace and r.force_plot
    assert r.rule == "7_graficar_serie_indicador_nuevo"


def test_add_series_to_active_chart_still_updates():
    r = resolve_hybrid_route(_graph([_s("pib", ref=True), _s("imacec")]), has_workspace=True,
                             workspace_indicator="pib")
    assert r.rule == "7_actualizar_grafico" and r.reuse_workspace


def test_session_series_or_no_series_still_updates():
    for series in ([_s("pib", ref=True)], []):
        r = resolve_hybrid_route(_graph(series), has_workspace=True, workspace_indicator="pib")
        assert r.rule == "7_actualizar_grafico" and r.reuse_workspace


def test_same_indicator_named_still_updates():
    r = resolve_hybrid_route(_graph([_s("pib", actividad="mineria")]), has_workspace=True, workspace_indicator="pib")
    assert r.rule == "7_actualizar_grafico"
    r = resolve_hybrid_route(_graph([_s("imacec minero")]), has_workspace=True, workspace_indicator="imacec")
    assert r.rule == "7_actualizar_grafico"


def test_without_workspace_indicator_behaviour_unchanged():
    r = resolve_hybrid_route(_graph([_s("imacec")]), has_workspace=True)
    assert r.rule == "7_actualizar_grafico"


def test_other_indicator_only_helper():
    assert other_indicator_only([_s("IMACEC")], "pib")
    assert not other_indicator_only([_s("imacec"), _s("pib", ref=True)], "pib")
    assert not other_indicator_only([_s("PIB")], "pib")
    assert not other_indicator_only([], "pib")


# ---------------------------------------------------------------- 2.2 barrera en el nodo de datos
def test_data_node_drops_reuse_when_route_names_other_indicator():
    state = {"context": {"reuse_workspace": True}, "workspace": {"indicator": "pib"},
             "hybrid": {"route": {"series": [_s("imacec")]}}}
    out = data_mod._drop_reuse_for_other_indicator(state)
    assert out["context"]["reuse_workspace"] is False
    assert state["context"]["reuse_workspace"] is True          # no muta el estado original


def test_data_node_keeps_reuse_for_session_series():
    state = {"context": {"reuse_workspace": True}, "workspace": {"indicator": "pib"},
             "hybrid": {"route": {"series": [_s("pib", ref=True), _s("imacec")]}}}
    assert data_mod._drop_reuse_for_other_indicator(state) is state


# ---------------------------------------------------------------- 2.3 niveles por datos
_IMC = {
    "Z": "Imacec", "PB": "Producción de bienes", "03": "Minería", "04": "Industria", "RB": "Resto de bienes",
    "COM": "Comercio", "SERV": "Servicios", "IMP": "Impuestos sobre los productos", "N03": "No minero",
}


def _imacec_contrib_payload():
    rnd = random.Random(7)
    periods = [f"2025-{m:02d}" for m in range(1, 13)] + ["2026-01", "2026-02", "2026-03"]
    base = {k: [round(rnd.uniform(-1.5, 1.5), 2) for _ in periods] for k in ("03", "04", "RB", "COM", "SERV", "IMP")}
    raw = dict(base)
    raw["PB"] = [base["03"][i] + base["04"][i] + base["RB"][i] for i in range(len(periods))]
    raw["N03"] = [sum(base[k][i] for k in ("04", "RB", "COM", "SERV", "IMP")) for i in range(len(periods))]
    raw["Z"] = [raw["N03"][i] + base["03"][i] for i in range(len(periods))]
    series = []
    for code, title in _IMC.items():
        sid = f"F032.IMC.V12.Z.Z.2018.{code}.Z.0.M"
        recs = [{"period": p, "value": round(v, 1)} for p, v in zip(periods, raw[code])]   # publicado a 1 decimal
        series.append({"series_id": sid, "short_title": title, "data": {"M": {"records": recs}}})
    last = periods[-1]
    rankings = {"M": {last: [{"series_id": s["series_id"], "value": s["data"]["M"]["records"][-1]["value"]}
                             for s in series]}}
    return {"series": series, "cuadro_summaries": {"rankings": rankings}}, last


def test_series_levels_detects_total_and_aggregates_from_data():
    payload, _ = _imacec_contrib_payload()
    lv = {next(s["short_title"] for s in payload["series"] if s["series_id"] == k): v
          for k, v in series_levels(payload["series"]).items()}
    assert lv["Imacec"] == "total"
    assert lv["Producción de bienes"] == "agregado" and lv["No minero"] == "agregado"
    for t in ("Minería", "Industria", "Resto de bienes", "Comercio", "Servicios", "Impuestos sobre los productos"):
        assert lv[t] == "principal"


def test_rank_series_principal_excludes_total_and_aggregates():
    payload, last = _imacec_contrib_payload()
    out = json.loads(_handle_rank_series({"frequency": "M", "period": last, "metric": "value"}, payload))
    titles = [x["short_title"] for x in out["ranking"]]
    assert out["nivel"] == "principal"
    assert not {"Imacec", "Producción de bienes", "No minero"} & set(titles)
    assert len(titles) == 6


def test_series_levels_unchanged_without_aggregates_or_with_code_detail():
    # Sin agregados (series independientes) → {} como antes
    rnd = random.Random(3)
    plain = [{"series_id": f"F032.X.V12.Z.Z.2018.{c}.Z.0.M",
              "data": {"M": {"records": [{"period": f"2025-{m:02d}", "value": round(rnd.uniform(-2, 2), 1)}
                                         for m in range(1, 13)]}}} for c in ("Z", "A1", "B2", "C3", "D4")]
    assert series_levels(plain) == {}
    # PIB por actividad: el código manda (grupo con Z + subgrupo)
    pib = [{"series_id": "F032.PIB.V12.R.Z.2018.Z.Z.0.T"}, {"series_id": "F032.PIB.V12.R.Z.2018.03.Z.0.T"},
           {"series_id": "F032.PIB.V12.R.Z.2018.03.05.0.T"}, {"series_id": "F032.PIB.V12.R.Z.2018.08.19.0.T"}]
    assert series_levels(pib) == {pib[0]["series_id"]: "total", pib[1]["series_id"]: "principal",
                                  pib[2]["series_id"]: "detalle", pib[3]["series_id"]: "principal"}


def test_rank_series_todos_or_detalle_never_mix_total_and_aggregates():
    payload, last = _imacec_contrib_payload()
    for nivel in ("todos", "detalle"):
        out = json.loads(_handle_rank_series({"frequency": "M", "period": last, "metric": "value", "nivel": nivel},
                                             payload))
        titles = {x["short_title"] for x in out["ranking"]}
        assert not {"Imacec", "Producción de bienes", "No minero"} & titles, nivel
        assert len(titles) == 6


def test_list_series_labels_levels_and_plot_drops_aggregates_mixed_with_activities():
    from orchestrator.data._tools import _handle_list_series, _handle_plot_series

    payload, last = _imacec_contrib_payload()
    listed = {x["short_title"]: x.get("nivel") for x in json.loads(_handle_list_series({}, payload))}
    assert listed["Imacec"] == "total" and listed["No minero"] == "agregado" and listed["Minería"] == "principal"
    spec = {"metric": "value", "frequency": "M", "period_start": last, "period_end": last,
            "chart": {"type": "column", "title": "IMACEC: contribuciones"},
            "series": [{"series_id": s["series_id"]} for s in payload["series"]]}
    out = json.loads(_handle_plot_series({"spec": spec}, payload))
    names = [x["name"] for x in out["plotted"]]
    assert "Producción de bienes" not in names and "No minero" not in names
    assert "Imacec" in names and len(names) == 7          # total + 6 actividades
    assert "nota_niveles" in out


def test_plot_keeps_aggregate_when_asked_alone():
    from orchestrator.data._tools import _handle_plot_series

    payload, _ = _imacec_contrib_payload()
    pb = next(s["series_id"] for s in payload["series"] if s["short_title"] == "Producción de bienes")
    spec = {"metric": "value", "frequency": "M", "chart": {"type": "line", "title": "Producción de bienes"},
            "series": [{"series_id": pb}]}
    out = json.loads(_handle_plot_series({"spec": spec}, payload))
    assert [x["name"] for x in out["plotted"]] == ["Producción de bienes"] and "nota_niveles" not in out


def test_series_levels_per_cuadro_in_mixed_payload():
    payload, _ = _imacec_contrib_payload()
    imc = [{**s, "_cuadro_file": "imacec_contrib_M.json"} for s in payload["series"]]
    pib = [{"series_id": sid, "_cuadro_file": "pib_contrib_T.json"} for sid in
           ("F032.PIB.V12.R.Z.2018.Z.Z.0.T", "F032.PIB.V12.R.Z.2018.03.Z.0.T", "F032.PIB.V12.R.Z.2018.03.05.0.T")]
    lv = series_levels(imc + pib)
    pb = next(s["series_id"] for s in imc if s["short_title"] == "Producción de bienes")
    assert lv[pb] == "agregado"
    assert lv["F032.PIB.V12.R.Z.2018.03.05.0.T"] == "detalle"


def test_active_chart_series_not_loaded_for_other_indicator():
    state = {"hybrid": {"route": {"series": [_s("imacec")]}}}
    assert data_mod._route_names_other_indicator(state, {"indicator": "pib"})
    state = {"hybrid": {"route": {"series": [_s("pib", ref=True), _s("imacec")]}}}
    assert not data_mod._route_names_other_indicator(state, {"indicator": "pib"})
    assert not data_mod._route_names_other_indicator({}, {"indicator": "pib"})
