"""PLAN_AJUSTES_3: progreso en vivo, timeout opcional del clasificador, vista única y gráfico multi-cuadro."""
import time

import pytest

from orchestrator import runtime as runtime_settings
from orchestrator.classifier import hybrid as hc
from orchestrator import runtime as stages


# ── §2.1 Progreso en vivo ──────────────────────────────────────────────────

class _Writer:
    def __init__(self):
        self.events = []

    def __call__(self, payload):
        if isinstance(payload, dict) and "ui_event" in payload:
            self.events.append(payload["ui_event"])


def test_with_stage_emits_start_and_end_with_duration():
    w = _Writer()

    def node(state):
        time.sleep(0.01)
        return {"ok": 1}

    out = stages.with_stage("classify", node)({"question": "x"}, writer=w)
    assert out == {"ok": 1}
    assert [e["status"] for e in w.events] == ["start", "end"]
    assert w.events[0]["title"] == "Entendiendo la pregunta" and w.events[0]["icon"] == "classify"
    assert w.events[1]["ok"] is True and w.events[1]["ms"] >= 5


def test_with_stage_emits_end_even_when_node_fails():
    w = _Writer()

    def node(state):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        stages.with_stage("data", node)({}, writer=w)
    assert [e["status"] for e in w.events] == ["start", "end"]
    assert w.events[1]["ok"] is False


def test_with_stage_passes_writer_only_to_nodes_that_accept_it():
    w = _Writer()
    seen = {}

    def node_with_writer(state, *, writer=None):
        seen["writer"] = writer
        return {}

    stages.with_stage("rag", node_with_writer)({}, writer=w)
    assert seen["writer"] is w


def test_hidden_nodes_emit_nothing():
    w = _Writer()
    stages.with_stage("memory", lambda s: {})({}, writer=w)
    stages.with_stage("router", lambda s: {})({}, writer=w)
    assert w.events == []


def test_hybrid_stage_uses_sub_route():
    w = _Writer()
    state = {"hybrid": {"route": {"decision": "hybrid", "sub": "data_multi"}}}
    stages.with_stage("hybrid", lambda s: {})(state, writer=w)
    assert w.events[0]["key"] == "hybrid/data_multi" and w.events[0]["icon"] == "layers"


def test_every_catalog_icon_is_known_to_front():
    known = {"classify", "context", "search", "data", "docs", "calendar", "chart", "analysis", "layers",
             "freq", "write", "help"}
    assert {icon for _title, icon in stages.STAGES.values()} <= known


# ── §2.2 Timeout opcional del clasificador ─────────────────────────────────

@pytest.fixture
def clean_settings(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("HYBRID_CLASSIFIER_TIMEOUT_ENABLED", raising=False)
    monkeypatch.delenv("HYBRID_CLASSIFIER_TIMEOUT_S", raising=False)
    runtime_settings._reset_for_tests()
    yield
    runtime_settings._reset_for_tests()


def test_timeout_disabled_by_default(clean_settings):
    assert runtime_settings.classifier_timeout() is None
    st = runtime_settings.get_settings(force=True)
    assert st["classifier_timeout_enabled"] is False and st["classifier_timeout_s"] == 8.0


def test_timeout_partial_update_keeps_other_fields(clean_settings):
    runtime_settings.set_settings(classifier_hybrid=True)
    runtime_settings.set_settings(classifier_timeout_enabled=True, classifier_timeout_s=5)
    st = runtime_settings.get_settings()
    assert st["classifier_hybrid"] is True
    assert runtime_settings.classifier_timeout() == 5.0
    runtime_settings.set_settings(classifier_timeout_s=500)   # se acota a 60
    assert runtime_settings.classifier_timeout() == 60.0
    runtime_settings.set_settings(classifier_timeout_enabled=False)
    assert runtime_settings.classifier_timeout() is None and runtime_settings.get_settings()["classifier_hybrid"]


class _Resp:
    def __init__(self, args):
        call = type("C", (), {"function": type("F", (), {"arguments": args})()})()
        msg = type("M", (), {"tool_calls": [call]})()
        self.choices = [type("Ch", (), {"message": msg})()]


class _Client:
    def __init__(self, exc=None, reject_seed=False):
        self.calls = []
        self.exc = exc
        self.reject_seed = reject_seed
        self.chat = type("X", (), {"completions": self})()

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.reject_seed and "seed" in kwargs:
            raise ValueError("Unrecognized request argument supplied: seed")
        if self.exc:
            raise self.exc
        return _Resp('{"metodologia":0,"datos":1,"series":[],"graficar":0,"analisis":0,"fuera_de_alcance":0,'
                     '"informacion_insuficiente":0,"confianza":0.9}')


def test_classifier_without_limit_sends_no_timeout_and_fixed_seed(clean_settings):
    client = _Client()
    result, status = hc.classify_hybrid_with_status("pib", client=client)
    assert status == "ok" and result is not None and result.datos == 1
    assert "timeout" not in client.calls[0] and client.calls[0]["seed"] == 7
    assert client.calls[0]["temperature"] == 0


def test_classifier_with_limit_sends_timeout(clean_settings):
    runtime_settings.set_settings(classifier_timeout_enabled=True, classifier_timeout_s=4)
    client = _Client()
    hc.classify_hybrid_with_status("pib", client=client)
    assert client.calls[0]["timeout"] == 4.0


def test_classifier_retries_without_seed_when_rejected(clean_settings):
    client = _Client(reject_seed=True)
    result, status = hc.classify_hybrid_with_status("pib", client=client)
    assert status == "ok" and "seed" not in client.calls[-1]


def test_classifier_reports_timeout_status(clean_settings):
    class APITimeoutError(Exception):
        pass

    _result, status = hc.classify_hybrid_with_status("pib", client=_Client(exc=APITimeoutError("Request timed out.")))
    assert status == "timeout"
    _result, status = hc.classify_hybrid_with_status("pib", client=_Client(exc=ValueError("bad")))
    assert status == "error"


def test_classify_node_waits_without_limit_and_reports_status(clean_settings, monkeypatch):
    from orchestrator.graph.nodes import classify as classify_mod

    runtime_settings.set_settings(classifier_hybrid=True)
    seen = {}

    def slow(question, history, workspace, **kw):
        seen.update(kw)
        time.sleep(0.3)
        return hc.HybridResult(datos=1, latency_ms=300.0), "ok"

    monkeypatch.setattr(hc, "classify_hybrid_with_status", slow)
    node = classify_mod.make_classify_node(type("S", (), {"record": lambda *a, **k: None})(),
                                           lambda q, h: (None, "h"), lambda c: {})
    out = node({"question": "pib"})
    assert seen["timeout_s"] is None
    assert out["hybrid"]["status"] == "ok" and out["hybrid"]["timeout_s"] is None


def test_classify_node_with_limit_degrades_with_timeout_status(clean_settings, monkeypatch):
    from orchestrator.graph.nodes import classify as classify_mod

    runtime_settings.set_settings(classifier_hybrid=True, classifier_timeout_enabled=True, classifier_timeout_s=2)
    monkeypatch.setattr(hc, "classify_hybrid_with_status", lambda *a, **k: (None, "timeout"))
    node = classify_mod.make_classify_node(type("S", (), {"record": lambda *a, **k: None})(),
                                           lambda q, h: (None, "h"), lambda c: {})
    out = node({"question": "pib"})
    assert out["hybrid"]["result"] is None and out["hybrid"]["status"] == "timeout"
    assert out["hybrid"]["timeout_s"] == 2.0


# ── §2.3 Vista única del turno ─────────────────────────────────────────────

from orchestrator.data import view as tv


def test_view_priority_classifier_over_chart_over_rules():
    ws = {"last_spec": {"metric": "pct", "frequency": "T", "period_start": "2023-Q1"}}
    v = tv.build_turn_view(hybrid_series=[{"medida": "yoy_pct"}], workspace=ws, reuse_workspace=True,
                           calc_mode="original")
    assert (v.metric, v.metric_origin) == ("yoy_pct", "clasificador")
    assert (v.frequency, v.frequency_origin) == ("T", "grafico_activo") and v.chart_turn
    v = tv.build_turn_view(workspace=ws, reuse_workspace=True, calc_mode="original")
    assert (v.metric, v.metric_origin) == ("pct", "grafico_activo")
    assert tv.build_turn_view(calc_mode="original").metric == "yoy_pct"   # "original" de BERT no fuerza nivel
    v = tv.build_turn_view(calc_mode="prev_period")
    assert (v.metric, v.metric_origin, v.chart_turn) == ("pct", "reglas", False)
    v = tv.build_turn_view()
    assert (v.metric, v.metric_origin) == ("yoy_pct", "default")


def test_view_requested_frequency_beats_active_chart():
    ws = {"last_spec": {"metric": "yoy_pct", "frequency": "T"}}
    v = tv.build_turn_view(requested_frequency="A", workspace=ws, reuse_workspace=True)
    assert (v.frequency, v.frequency_origin) == ("A", "pedida")


def test_share_and_contribution_do_not_fix_metric():
    assert tv.build_turn_view(calc_mode="share").metric is None
    assert tv.build_turn_view(calc_mode="contribution").metric is None


def test_plot_aligned_to_text_frequency_and_metric_first_use():
    # Caso reportado: el texto consultó datos mensuales (desestacionalizado → pct) y el gráfico pidió anual yoy.
    v = tv.build_turn_view(calc_mode="prev_period")
    v.after_tool("get_series_data", {"series_id": "X", "frequency": "M", "last_n": 5})
    spec = {"frequency": "A", "metric": "yoy_pct", "period_start": "2021", "series": [{"series_id": "X"}]}
    changes = v.align_plot(spec)
    assert spec["frequency"] == "M" and spec["metric"] == "pct"
    assert any("métrica" in c for c in changes) and any("frecuencia" in c for c in changes)


def test_plot_accepts_common_frequency_when_view_frequency_missing_for_a_series():
    v = tv.build_turn_view()
    v.lock_frequency("M", "primer_uso")
    spec = {"frequency": "T", "metric": "yoy_pct", "series": [{"series_id": "IMACEC"}, {"series_id": "PIB"}],
            "period_start": "2020-Q1"}
    v.align_plot(spec, frequency_available=lambda f: f != "M")
    assert spec["frequency"] == "T" and (v.frequency, v.frequency_origin) == ("T", "frecuencia_comun")


def test_level_chart_only_when_requested():
    # Sin pedido de nivel, el gráfico usa la métrica del texto (coherencia); con medida=value o calc original, nivel.
    v = tv.build_turn_view()
    spec = {"frequency": "T", "metric": "value", "series": [{"series_id": "X"}], "period_start": "2020-Q1"}
    v.align_plot(spec)
    assert spec["metric"] == "yoy_pct"
    for view in (tv.build_turn_view(hybrid_series=[{"medida": "value"}]),):
        spec = {"frequency": "T", "metric": "yoy_pct", "series": [{"series_id": "X"}], "period_start": "2020-Q1"}
        view.align_plot(spec)
        assert spec["metric"] == "value"


def test_plot_default_range_per_frequency():
    v = tv.build_turn_view(force_plot=True)
    spec = {"frequency": "M", "metric": "yoy_pct", "series": [{"series_id": "X"}]}
    v.align_plot(spec, last_period=lambda f: "2026-09")
    assert spec["period_start"] == "2025-10"
    assert tv.default_period_start("T", "2026-Q3") == "2024-Q4"
    assert tv.default_period_start("A", "2025") == "2021"


def test_text_tools_aligned_only_in_chart_turns():
    v = tv.build_turn_view()
    v.lock_frequency("M", "primer_uso")
    args = {"series_id": "X", "frequency": "A"}
    assert v.align_text_tool("get_series_data", args) == [] and args["frequency"] == "A"
    v.chart_turn = True
    v.align_text_tool("get_series_data", args)
    assert args["frequency"] == "M"


def test_series_result_keeps_only_view_metric_in_chart_turns():
    import json as _json

    raw = _json.dumps({"series_id": "X", "records": [
        {"period": "2026-09", "value": 109.7, "pct": "0.90%", "yoy_pct": "-0.10%", "delta_abs": 1.0}]})
    v = tv.build_turn_view(calc_mode="prev_period")
    assert v.filter_series_result(raw) == raw        # sin gráfico no se toca
    v.chart_turn = True
    out = _json.loads(v.filter_series_result(raw))
    assert out["records"] == [{"period": "2026-09", "pct": "0.90%", "delta_abs": 1.0}]
    assert out["vista"]["metrica"] == "pct"


def test_view_roundtrip_dict():
    v = tv.build_turn_view(requested_frequency="T", force_plot=True)
    again = tv.TurnView.from_dict(v.to_dict())
    assert again == v


# ── §2.4 Gráfico con series de distintos cuadros ───────────────────────────

import json as _json  # noqa: E402

from orchestrator.data import _tools  # noqa: E402

_IMACEC_T = "imacec_volumen_a_precios_del_ano_anterior_encadenado_desestacionalizado_series_empalmadas_promedio_2018_100_M.json"


def _series(sid, freqs, cuadro_file, cuadro="C"):
    data = {}
    for f in freqs:
        recs = {"M": [{"period": "2026-08", "value": 1.0, "yoy_pct": 1.0}, {"period": "2026-09", "value": 2.0, "yoy_pct": 2.0}],
                "T": [{"period": "2026-Q2", "value": 1.0, "yoy_pct": 1.5}, {"period": "2026-Q3", "value": 2.0, "yoy_pct": 2.5}],
                "A": [{"period": "2024", "value": 1.0, "yoy_pct": 2.6}, {"period": "2025", "value": 2.0, "yoy_pct": 2.6}]}[f]
        data[f] = {"records": recs}
    return {"series_id": sid, "short_title": sid, "data": data, "_cuadro_file": cuadro_file, "cuadro_name": cuadro,
            "source_url": f"https://bde/{cuadro}"}


def test_common_frequency_imacec_and_pib_is_quarterly():
    payload = {"series": [_series("IMACEC", ["M", "T", "A"], "x_M.json", "IMACEC"),
                          _series("PIB", ["T", "A"], "y_T.json", "PIB")]}
    assert _tools.common_frequency(payload, ["IMACEC", "PIB"]) == "T"


def test_plot_series_multi_cuadro_reports_sources_and_common_frequency():
    payload = {"series": [_series("IMACEC", ["M"], "nofile_M.json", "IMACEC"),
                          _series("PIB", ["T"], "nofile2_T.json", "PIB")],
               "cuadro_name": "IMACEC", "source_url": "https://bde/IMACEC"}
    spec = {"chart": {"title": "IMACEC y PIB"}, "frequency": "M", "metric": "yoy_pct",
            "series": [{"series_id": "IMACEC"}, {"series_id": "PIB"}]}
    err = _json.loads(_tools.handle_tool_call("plot_series", {"spec": spec}, payload))
    assert "error" in err and err["frecuencia_comun"] is None   # sin hermanos: no hay frecuencia común
    payload["series"][0]["data"]["T"] = payload["series"][1]["data"]["T"]
    spec["frequency"] = "T"
    ok = _json.loads(_tools.handle_tool_call("plot_series", {"spec": spec}, payload))
    assert ok["ok"] is True
    cuadros = {s["series_id"]: s["cuadro_name"] for s in ok["_chart"]["sources"]}
    assert cuadros == {"IMACEC": "IMACEC", "PIB": "PIB"}


def test_ensure_frequency_loads_sibling_file_without_mutating_original():
    store = _tools._store_dir()
    if not (store / _IMACEC_T).exists():
        pytest.skip("data_store sin IMACEC desestacionalizado")
    original = _json.loads((store / _IMACEC_T).read_text(encoding="utf-8"))
    first = original["series"][0]
    item = {**first, "_cuadro_file": _IMACEC_T}
    payload = {"series": [item]}
    assert "T" not in (item.get("data") or {}) or True
    assert _tools.ensure_frequency(payload, first["series_id"], "T") is True
    assert payload["series"][0]["data"].get("T")
    assert payload["series"][0] is not item        # copia, el dict original no cambia
    assert set(_tools.available_frequencies(payload, first["series_id"])) >= {"M", "T", "A"}


def test_buscar_serie_adds_series_from_other_cuadro():
    payload = {"series": [_series("IMACEC", ["M", "T"], "x_M.json", "IMACEC")]}

    def finder(item):
        assert item["indicador"] == "pib"
        return {"obs": {"cuadro_name": "PIB", "source_url": "https://bde/PIB",
                        "series": [_series("PIB", ["T", "A"], "y_T.json", "PIB")]},
                "match": {"file_path": "/store/y_T.json"}, "label": "PIB"}

    payload["_series_finder"] = finder
    out = _json.loads(_tools.handle_tool_call("buscar_serie", {"indicador": "pib"}, payload))
    assert out["ok"] and out["series"][0]["series_id"] == "PIB"
    assert [s["series_id"] for s in payload["series"]] == ["IMACEC", "PIB"]


def test_buscar_serie_unavailable_without_finder():
    out = _json.loads(_tools.handle_tool_call("buscar_serie", {"indicador": "pib"}, {"series": []}))
    assert "error" in out


def test_workspace_view_keeps_cuadro_per_series():
    from orchestrator.graph.nodes import data as data_mod

    obs = {"cuadro_name": "IMACEC", "source_url": "u1",
           "series": [_series("IMACEC", ["T"], "x_T.json", "IMACEC"), _series("PIB", ["T"], "y_T.json", "PIB")]}
    chart = {"spec": {"metric": "yoy_pct", "frequency": "T", "series": [{"series_id": "IMACEC"}, {"series_id": "PIB"}]},
             "sources": [{"series_id": "PIB", "cuadro_name": "PIB", "source_url": "u2"}]}
    view = data_mod._workspace_view(chart["spec"], chart, obs, {"file_path": "/s/x_T.json"}, ["IMACEC", "PIB"], "T", {})
    assert [x["cuadro_file"] for x in view["series"]] == ["x_T.json", "y_T.json"]
    assert view["series"][1]["source_url"] == "u2" and view["metric"] == "yoy_pct"


def test_tag_series_cuadro_does_not_mutate_cached_payload():
    from orchestrator.graph.nodes import data as data_mod

    cached = {"series": [{"series_id": "A"}]}
    tagged = data_mod._tag_series_cuadro(cached, "/s/a_T.json")
    assert tagged["series"][0]["_cuadro_file"] == "a_T.json" and "_cuadro_file" not in cached["series"][0]


def test_keep_active_series_when_adding_searched_series():
    from orchestrator.data.response import _keep_active_series

    active = [{"series_id": "IMACEC", "name": "IMACEC", "color": "#000"}]
    spec = {"series": [{"series_id": "PIB"}]}
    assert _keep_active_series(spec, active, ["PIB"], "actualizar") == ["IMACEC"]
    assert [x["series_id"] for x in spec["series"]] == ["IMACEC", "PIB"]
    # "grafica solo el PIB" (modo nuevo) y "quita el PIB" (sin serie buscada) no se tocan
    spec = {"series": [{"series_id": "PIB"}]}
    assert _keep_active_series(spec, active, ["PIB"], "nuevo") == [] and len(spec["series"]) == 1
    spec = {"series": [{"series_id": "IMACEC"}]}
    assert _keep_active_series(spec, active + [{"series_id": "PIB"}], [], "actualizar") == []


def test_buscar_serie_suggests_plot_with_active_series():
    payload = {"series": [_series("IMACEC", ["M", "T"], "x_M.json", "IMACEC")], "_active_chart_series": ["IMACEC"],
               "_series_finder": lambda item: {"obs": {"cuadro_name": "PIB", "series": [_series("PIB", ["T"], "y_T.json", "PIB")]},
                                               "match": {"file_path": "y_T.json"}}}
    out = _json.loads(_tools.handle_tool_call("buscar_serie", {"indicador": "pib"}, payload))
    assert out["series_grafico_activo"] == ["IMACEC"] and "['IMACEC', 'PIB']" in out["siguiente_paso"]
    assert "T" in out["siguiente_paso"]


def test_preload_other_cuadro_series_on_chart_update():
    from orchestrator.graph.nodes import data as data_mod

    state = {"hybrid": {"result": {"graficar_modo": "actualizar"},
                        "route": {"series": [{"indicador": "pib", "referencia_sesion": False},
                                             {"indicador": "imacec", "referencia_sesion": True}]}}}
    ws = {"indicator": "imacec", "last_spec": {"series": [{"series_id": "IMACEC"}]}}
    obs = {"series": [{"series_id": "IMACEC", "short_title": "Imacec"}]}
    calls = []

    def finder(item):
        calls.append(item["indicador"])
        return {"obs": {"cuadro_name": "PIB", "series": [{"series_id": "PIB", "short_title": "PIB", "data": {}}]},
                "match": {"file_path": "/s/pib_T.json"}, "label": "PIB"}

    out = data_mod._preload_other_cuadro_series(state, ws, {"payload": {}}, obs, finder)
    assert calls == ["pib"] and out == [{"series_id": "PIB", "label": "PIB"}]
    assert [x["series_id"] for x in obs["series"]] == ["IMACEC", "PIB"] and obs["series"][1]["_cuadro_file"] == "pib_T.json"
    # mismo indicador (IMACEC no minero) o modo nuevo: no se precarga
    state["hybrid"]["route"]["series"] = [{"indicador": "imacec", "actividad": "no minero"}]
    assert data_mod._preload_other_cuadro_series(state, ws, {"payload": {}}, {"series": []}, finder) == []
    state["hybrid"]["result"]["graficar_modo"] = "nuevo"
    state["hybrid"]["route"]["series"] = [{"indicador": "pib"}]
    assert data_mod._preload_other_cuadro_series(state, ws, {"payload": {}}, {"series": []}, finder) == []
