"""R6 — tool plot_series: spec declarativa, datos por canal lateral, flags."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from orchestrator.data import response as response_mod
from orchestrator.data._tools import PLOT_SERIES_TOOL, TOOLS, build_tools, handle_tool_call

DATA_STORE = Path(__file__).resolve().parent.parent / "orchestrator" / "memory" / "data_store"
IMACEC_FILE = DATA_STORE / "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_M.json"
SID = "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"


@pytest.fixture(scope="module")
def payload():
    if not IMACEC_FILE.is_file():
        pytest.skip("data_store local no disponible")
    return json.loads(IMACEC_FILE.read_text(encoding="utf-8"))


def _spec(**over):
    spec = {"chart": {"title": "IMACEC"}, "frequency": "M", "period_start": "2020-01", "series": [{"series_id": SID}]}
    spec.update(over)
    return {"spec": spec}


def test_plot_ok(payload):
    out = json.loads(handle_tool_call("plot_series", _spec(), payload))
    assert out["ok"] is True
    p = out["plotted"][0]
    assert p["series_id"] == SID and p["points"] > 0 and p["first_period"] == "2020-01"
    chart = out["_chart"]
    assert chart["data"][SID][0][0] == "2020-01"
    assert isinstance(chart["data"][SID][0][1], float)
    assert chart["spec"]["series"][0]["name"]  # short_title por defecto
    assert chart["spec"]["series"][0]["color"].startswith("#")
    assert chart["source_url"].startswith("https://")


def test_plot_metric_yoy(payload):
    out = json.loads(handle_tool_call("plot_series", _spec(metric="yoy_pct"), payload))
    assert out["metric"] == "yoy_pct" and out["_chart"]["spec"]["metric"] == "yoy_pct"


def test_plot_serie_inexistente(payload):
    out = json.loads(handle_tool_call("plot_series", _spec(series=[{"series_id": "NO.EXISTE"}]), payload))
    assert "error" in out and "available_series" in out


def test_plot_spec_invalida(payload):
    nine = [{"series_id": f"S{i}"} for i in range(9)]
    assert "error" in json.loads(handle_tool_call("plot_series", _spec(series=nine), payload))
    dup = [{"series_id": SID}, {"series_id": SID}]
    assert "error" in json.loads(handle_tool_call("plot_series", _spec(series=dup), payload))
    assert "error" in json.loads(handle_tool_call("plot_series", {"spec": {"frequency": "M"}}, payload))


def test_plot_frecuencia_no_disponible(payload):
    out = json.loads(handle_tool_call("plot_series", _spec(frequency="A"), payload))
    assert "error" in out


def test_plot_un_solo_periodo_pide_ampliar(payload):
    out = json.loads(handle_tool_call("plot_series", _spec(period_start="2024-01", period_end="2024-01"), payload))
    assert "error" in out and "hint" in out


def test_build_tools_segun_flags(monkeypatch):
    monkeypatch.setattr(config, "CHART_TOOLS_ENABLED", False)
    monkeypatch.setattr(config, "INSPECT_VIEW_ENABLED", False)
    assert build_tools() == list(TOOLS)
    monkeypatch.setattr(config, "CHART_TOOLS_ENABLED", True)
    tools = build_tools()
    # PLAN_AJUSTES_3 §2.4: con gráficos también se ofrece buscar_serie (series de otro cuadro).
    names = [t["function"]["name"] for t in tools]
    assert len(tools) == len(TOOLS) + 2 and PLOT_SERIES_TOOL in tools and names[-1] == "buscar_serie"


# ── Integración con stream_data_response (OpenAI simulado) ────────────


def _chunk(content=None, tool_calls=None):
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=content, tool_calls=tool_calls))])


def _tool_call(name, args):
    fn = SimpleNamespace(name=name, arguments=json.dumps(args))
    return _chunk(tool_calls=[SimpleNamespace(index=0, id="call_1", function=fn)])


class _FakeOpenAI:
    calls: list = []

    def __init__(self, *a, **k):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        _FakeOpenAI.calls.append(kwargs)
        if len(_FakeOpenAI.calls) == 1:
            return iter([_tool_call("plot_series", _spec())])
        return iter([_chunk(content="Listo.")])


def test_chart_por_canal_lateral_y_no_al_llm(payload, monkeypatch):
    _FakeOpenAI.calls = []
    monkeypatch.setattr(response_mod, "_OpenAI", _FakeOpenAI)
    monkeypatch.setattr(response_mod, "_get_httpx_client", None)
    monkeypatch.setattr(config, "UI_EVENTS_ENABLED", True)
    monkeypatch.setattr(config, "CHART_TOOLS_ENABLED", True)
    chunks = list(response_mod.stream_data_response(
        {"question": "grafica el imacec desde 2020", "observations": payload, "entities": {}}))
    events = [c["ui_event"] for c in chunks if isinstance(c, dict) and "ui_event" in c]
    charts = [e for e in events if e["type"] == "chart"]
    assert len(charts) == 1 and SID in charts[0]["data"]
    assert [e["status"] for e in events if e["type"] == "tool"] == ["start", "end"]
    # El mensaje tool que vuelve al LLM no trae los datos
    second_call_msgs = _FakeOpenAI.calls[1]["messages"]
    tool_msg = next(m for m in second_call_msgs if m.get("role") == "tool")
    assert "_chart" not in tool_msg["content"] and '"plotted"' in tool_msg["content"]
    # La tool y la instrucción se envían
    assert any(t["function"]["name"] == "plot_series" for t in _FakeOpenAI.calls[0]["tools"])
    assert any("plot_series" in (m.get("content") or "") for m in _FakeOpenAI.calls[0]["messages"]
               if m.get("role") == "system")


def test_comparar_con_grafico_activo_exige_plot_series(payload, monkeypatch):
    _FakeOpenAI.calls = []
    monkeypatch.setattr(response_mod, "_OpenAI", _FakeOpenAI)
    monkeypatch.setattr(response_mod, "_get_httpx_client", None)
    monkeypatch.setattr(config, "UI_EVENTS_ENABLED", True)
    monkeypatch.setattr(config, "CHART_TOOLS_ENABLED", True)
    ws = {"cuadro_name": "IMACEC", "series_ids": [SID], "frequency": "M",
          "last_spec": {"chart": {"title": "IMACEC"}, "frequency": "M", "series": [{"series_id": SID}]}}
    list(response_mod.stream_data_response({"question": "ahora compárala con el IMACEC no minero",
                                            "observations": payload, "entities": {}, "workspace": ws}))
    system_text = " ".join(m.get("content") or "" for m in _FakeOpenAI.calls[0]["messages"] if m.get("role") == "system")
    assert "DEBES llamar plot_series" in system_text
    # Sin gráfico activo no se fuerza
    _FakeOpenAI.calls = []
    list(response_mod.stream_data_response({"question": "ahora compárala con el IMACEC no minero",
                                            "observations": payload, "entities": {}}))
    system_text = " ".join(m.get("content") or "" for m in _FakeOpenAI.calls[0]["messages"] if m.get("role") == "system")
    assert "DEBES llamar plot_series" not in system_text
