"""PLAN_FIXED_251126: calendario JSON, respuestas deterministas, multiserie consolidada, sugerencias."""
import json
from datetime import date
from types import SimpleNamespace

import pytest

from orchestrator import calendar as store
from orchestrator.classifier.hybrid import HybridResult
from orchestrator.graph.nodes import hybrid as hy


@pytest.fixture
def cal(tmp_path, monkeypatch):
    monkeypatch.setenv("CALENDAR_PATH", str(tmp_path / "calendario_publicaciones.json"))
    store._cache["data"] = None
    yield tmp_path
    store._cache["data"] = None


ROWS = [
    {"fecha_publicacion": "2026-12-01", "publicacion": "imacec", "periodo_referencia": "2026-10", "titulo": "IMACEC octubre 2026"},
    {"fecha_publicacion": "2026-12-17", "publicacion": "ipom", "titulo": "IPoM diciembre 2026"},
    {"fecha_publicacion": "2027-02-02", "publicacion": "imacec", "periodo_referencia": "2026-12", "titulo": "IMACEC diciembre 2026"},
]


def test_calendar_falls_back_to_legacy_list_without_file(cal):
    data = store.load(force=True)
    assert data["origen"] == "respaldo" and any(e["publicacion"] == "imacec" for e in data["entradas"])


def test_calendar_save_validate_and_restore(cal):
    store.save(ROWS[:1], user="admin")
    store.save(ROWS, user="admin")
    assert store.load(force=True)["version"] == 2 and len(store.load()["entradas"]) == 3
    with pytest.raises(ValueError):
        store.save([{"fecha_publicacion": "xx", "publicacion": "imacec"}])
    with pytest.raises(ValueError):
        store.save([{"fecha_publicacion": "2026-12-01", "publicacion": "dolar"}])
    store.restore_previous(user="admin")
    assert len(store.load(force=True)["entradas"]) == 1


def test_calendar_answers_ipom_not_imacec(cal):
    store.save(ROWS)
    text = store.answer_calendar(["ipom"], "proxima", today=date(2026, 11, 25))
    assert "17-12-2026" in text and "IMACEC" not in text.split("**Fuente")[0]
    text = store.answer_calendar(["imacec"], "proxima", today=date(2026, 12, 2))
    assert "02-02-2027" in text


def test_calendar_without_ipom_says_so(cal):
    store.save(ROWS[:1])
    text = store.answer_calendar(["ipom"], today=date(2026, 11, 25))
    assert "No tengo registrada" in text and "IMACEC" not in text.split("**Fuente")[0]


def test_calendar_status_alerts_when_expired(cal):
    store.save(ROWS[:1])
    assert store.status(today=date(2027, 1, 1))["alerta"]


def test_calendar_upload_csv_and_json(cal):
    csv_bytes = store.template_csv().encode("utf-8-sig")
    rows = store.parse_upload("cal.csv", csv_bytes)
    assert rows[0]["publicacion"] == "imacec" and rows[1]["publicacion"] == "ipom"
    js = json.dumps({"entradas": ROWS}).encode()
    assert len(store.parse_upload("cal.json", js)) == 3


def test_deterministic_answers():
    h = HybridResult(metodologia=1, metodologia_tipo="historia", historia_concepto="pib")
    assert "1960" in hy.deterministic_answer("history", h, "x")
    assert "IPoM" in hy.deterministic_answer("projection", HybridResult(), "x")


def test_merge_prepared_tags_series_and_sources():
    prepared = [
        {"label": "IMACEC", "match": {"file_path": "/a/imacec.json", "frequency": "M"},
         "obs": {"cuadro_name": "IMACEC", "source_url": "u1", "series": [{"series_id": "S1"}]}},
        {"label": "PIB", "match": {"file_path": "/a/pib.json", "frequency": "T"},
         "obs": {"cuadro_name": "PIB", "source_url": "u2", "series": [{"series_id": "S2"}, {"series_id": "S1"}]}},
    ]
    merged = hy.merge_prepared(prepared)
    assert [s["series_id"] for s in merged["series"]] == ["S1", "S2"]
    assert merged["series"][1]["source_url"] == "u2"
    assert [m["frequency"] for m in merged["_multi_sources"]] == ["M", "T"]
    text = hy.multi_instruction(merged, ["PIB — Biobío"])
    assert "frecuencia M" in text and "frecuencia T" in text and "Biobío" in text and "UNA sola respuesta" in text


def test_consolidated_multi_runs_data_node_once(monkeypatch):
    def fake_prepare(state, series):
        ind = series["indicador"]
        return {"series": series, "label": ind.upper(), "match": {"file_path": f"/{ind}.json", "frequency": "M"},
                "obs": {"cuadro_name": ind, "source_url": f"u-{ind}", "series": [{"series_id": ind}]}}

    monkeypatch.setattr(hy, "prepare_series", fake_prepare)
    calls = []

    def data_node(state, writer=None):
        calls.append(state)
        return {"output": "IMACEC -0,1% y PIB -1,1%", "workspace": {"cuadro_file": "x"}}

    S = lambda i: {"indicador": i, "actividad": None, "region": None, "componente": None, "frecuencia": None,
                   "periodo": None, "medida": None, "referencia_sesion": False}
    out = hy.run_consolidated(data_node, {"question": "q"}, [S("imacec"), S("pib")], None)
    assert len(calls) == 1 and [s["series_id"] for s in calls[0]["_hybrid_observations"]["series"]] == ["imacec", "pib"]
    assert "CONSULTA DE VARIAS SERIES" in calls[0]["_hybrid_extra"]()
    assert len(out["workspace"]["multi_series"]) == 2


def test_consolidated_falls_back_when_less_than_two_found(monkeypatch):
    monkeypatch.setattr(hy, "prepare_series", lambda state, s: None)
    S = {"indicador": "x", "referencia_sesion": False}
    assert hy.run_consolidated(lambda *a, **k: {}, {}, [S, dict(S, indicador="y")], None) is None


def test_session_series_filled_from_workspace():
    s = hy._fill_from_workspace({"indicador": "", "frecuencia": None, "referencia_sesion": True},
                                {"indicator": "pib", "frequency": "q"})
    assert s["indicador"] == "pib" and s["frecuencia"] == "T"


def test_contextual_suggestions_follow_the_thread():
    from orchestrator.graph.suggestions import contextual_suggestions

    state = {"route_decision": "data", "workspace": {"indicator": "imacec", "frequency": "M"}, "entities": []}
    sug = contextual_suggestions(state)
    assert sug[0].startswith("Grafica esta serie") and "mes" in sug[1] and "PIB" in sug[2]
    state["workspace"]["last_spec"] = {"x": 1}
    assert "columnas" in contextual_suggestions(state)[0]
    state = {"route_decision": "hybrid", "hybrid": {"route": {"sub": "data_multi"}},
             "workspace": {"indicator": "pib", "multi_series": [{}, {}]}}
    assert "estas series" in contextual_suggestions(state)[0]
    assert contextual_suggestions({"route_decision": "rag"}) is None   # sin indicador → plantillas por indicador


def test_bert_indicator_differs():
    from orchestrator.graph.nodes.ingest import _bert_indicator_differs

    cls = SimpleNamespace(normalized={"indicator": ["pib"]})
    assert _bert_indicator_differs(cls, {"indicador": "imacec"}) is True
    assert _bert_indicator_differs(cls, {"indicador": "PIB"}) is False


def test_chart_update_route_beats_multi_series():
    from orchestrator.classifier.hybrid import resolve_hybrid_route as route

    S = lambda i, ref=False: {"indicador": i, "actividad": None, "region": None, "componente": None, "frecuencia": None,
                              "periodo": None, "medida": None, "referencia_sesion": ref}
    r = route(HybridResult(graficar=1, graficar_modo="actualizar", datos=1,
                           series=[S("imacec", True), S("imacec no minero")]), has_workspace=True)
    assert (r.decision, r.force_plot, r.reuse_workspace, r.rule) == ("data", True, True, "7_actualizar_grafico")


def test_suggestions_for_greeting_and_ipom_calendar():
    from orchestrator.graph.suggestions import contextual_suggestions

    assert "IMACEC" in contextual_suggestions({"route_decision": "general"})[0]
    st = {"route_decision": "hybrid", "hybrid": {"route": {"sub": "calendar"}, "result": {"calendario_publicacion": ["ipom"]}}}
    assert "IPoM" in contextual_suggestions(st)[2]


def test_series_without_datos_flag_do_not_imply_data():
    from orchestrator.classifier.hybrid import parse_tool_arguments

    r = parse_tool_arguments({"metodologia": 1, "datos": 0, "series": [{"indicador": "imacec"}]})
    assert r.datos == 0


def test_session_reference_without_workspace_counts_as_named():
    from orchestrator.classifier.hybrid import resolve_hybrid_route as route

    r = route(HybridResult(graficar=1, datos=1, series=[{"indicador": "pib", "referencia_sesion": True}]),
              has_workspace=False)
    assert (r.decision, r.force_plot) == ("data", True)


# ---------------- Ajustes 2: frecuencias ----------------

def test_frequency_rules_table():
    from orchestrator.classifier.hybrid import frequency_allowed as ok

    assert ok("imacec", "M") and ok("imacec", "T") and ok("imacec", "A")
    assert ok("pib", "T") and ok("pib", "A") and ok("PIB regional", "anual")
    assert not ok("pib", "M") and not ok("pib", "D") and not ok("PIB per cápita", "mensual")
    assert not ok("imacec", "D") and not ok("imacec", "S")
    assert ok("ahorro externo", "M")   # indicador fuera de la tabla: no se restringe


def test_unsupported_frequency_route_and_answer():
    from orchestrator.classifier.hybrid import resolve_hybrid_route as route

    r = route(HybridResult(datos=1, series=[{"indicador": "pib", "frecuencia": "M", "referencia_sesion": False}]),
              has_workspace=False)
    assert (r.decision, r.sub) == ("hybrid", "freq_unsupported")
    state = {"question": "PIB mensual", "hybrid": {"result": HybridResult(datos=1).to_dict(),
                                                   "route": {"decision": "hybrid", "sub": "freq_unsupported",
                                                             "series": r.series}}}
    out = hy.make_hybrid_node(lambda *a, **k: {"output": "NO"})(state, writer=None)
    assert "no existe con frecuencia mensual" in out["output"] and "IMACEC" in out["output"]
    # una frecuencia válida sigue la ruta normal
    r = route(HybridResult(datos=1, series=[{"indicador": "imacec", "frecuencia": "T", "referencia_sesion": False}]),
              has_workspace=False)
    assert r.decision == "data"


def test_sibling_cuadro_for_frequency_switch(tmp_path, monkeypatch):
    from orchestrator.graph.nodes import data as data_mod

    monkeypatch.setattr(data_mod, "_DATA_STORE_DIR", tmp_path)
    serie = {"series_id": "S1", "data": {}}
    (tmp_path / "pib_desest_T.json").write_text(json.dumps({"cuadro_name": "PIB", "frequency": "T", "series": [serie]}))
    (tmp_path / "pib_desest_A.json").write_text(json.dumps({"cuadro_name": "PIB", "frequency": "A", "series": [serie]}))
    state = {"context": {"reuse_workspace": True},
             "workspace": {"cuadro_file": "pib_desest_T.json", "indicator": "pib", "frequency": "T"},
             "hybrid": {"route": {"series": [{"indicador": "pib", "frecuencia": "A"}]}}}
    m = data_mod._load_workspace_cuadro(state)
    assert m["file_path"].endswith("pib_desest_A.json") and m["_freq_switch"] == ("T", "A")
    # sin hermano: se informa que no está disponible y se mantiene el cuadro
    state["hybrid"]["route"]["series"][0]["frecuencia"] = "T"
    state["workspace"]["cuadro_file"] = "pib_desest_A.json"; state["workspace"]["frequency"] = "A"
    (tmp_path / "pib_desest_T.json").unlink()
    m = data_mod._load_workspace_cuadro(state)
    assert m["file_path"].endswith("pib_desest_A.json") and m["_freq_unavailable"] == ("T", "A")
    # frecuencia inexistente para el indicador: no se busca hermano
    state["hybrid"]["route"]["series"][0]["frecuencia"] = "M"
    m = data_mod._load_workspace_cuadro(state)
    assert m["_freq_switch"] is None and m["_freq_unavailable"] is None


def test_requested_frequency_uses_bert_span_not_defaults():
    from orchestrator.graph.nodes.data import _requested_frequency

    cls = SimpleNamespace(entities={"frequency": ["anual"]})
    assert _requested_frequency({"classification": cls}) == "A"
    assert _requested_frequency({"classification": SimpleNamespace(entities={})}) is None


def test_chart_request_wins_over_analysis():
    from orchestrator.classifier.hybrid import resolve_hybrid_route as route

    r = route(HybridResult(graficar=1, analisis=1, datos=1,
                           series=[{"indicador": "pib", "referencia_sesion": True}]), has_workspace=True)
    assert (r.decision, r.force_plot, r.reuse_workspace) == ("data", True, True)


def test_follow_up_keeps_active_chart_metric():
    from orchestrator.data._tools import reconcile_chart_metric as rc

    # "vuelve a trimestral" con un gráfico activo en variación anual: no cambia a variación trimestral
    assert rc("pct", "vuelve a trimestral", calc_mode="prev_period", prev_metric="yoy_pct") == "yoy_pct"
    # pedido explícito en el margen sí cambia
    assert rc("pct", "muéstralo respecto al trimestre anterior", prev_metric="yoy_pct") == "pct"


def test_plot_series_returns_formatted_plotted_values():
    from orchestrator.data._tools import _handle_plot_series

    payload = {"series": [{"series_id": "S1", "short_title": "PIB",
                           "data": {"A": {"records": [{"period": str(y), "value": 100 + y - 2020, "yoy_pct": v}
                                                      for y, v in ((2022, 2.08), (2023, 0.78), (2024, 2.59), (2025, 2.6))]}}}]}
    out = json.loads(_handle_plot_series({"spec": {"chart": {"title": "t"}, "frequency": "A", "metric": "yoy_pct",
                                                   "series": [{"series_id": "S1"}]}}, payload))
    vals = out["plotted"][0]["valores_graficados"]
    assert {"period": "2023", "valor": "0.78%"} in vals and all(isinstance(v["valor"], str) for v in vals)


def test_convert_period_range_between_frequencies():
    from orchestrator.graph.nodes.data import _convert_period_range as conv

    assert conv("2023-Q1", "2026-Q3", "A") == ("2023", "2026")
    assert conv("2023", "2025", "T") == ("2023-Q1", "2025-Q4")
    assert conv("2023", None, "M") == ("2023-01", None)
    assert conv(None, None, "A") == (None, None)
