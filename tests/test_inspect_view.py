"""R8 — tool inspect_view: estadísticas deterministas para comentar cifras."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import config
from orchestrator.data._tools import INSPECT_VIEW_TOOL, TOOLS, build_tools, handle_tool_call

DATA_STORE = Path(__file__).resolve().parent.parent / "orchestrator" / "memory" / "data_store"
IMACEC_FILE = DATA_STORE / "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_M.json"
SID = "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"


@pytest.fixture(scope="module")
def payload():
    if not IMACEC_FILE.is_file():
        pytest.skip("data_store local no disponible")
    return json.loads(IMACEC_FILE.read_text(encoding="utf-8"))


def _series(payload):
    return next(s for s in payload["series"] if s["series_id"] == SID)


def test_last_period_coincide_con_snapshot(payload):
    out = json.loads(handle_tool_call("inspect_view", {"series_ids": [SID], "frequency": "M"}, payload))
    item = out["series"][0]
    assert item["last_period"] == _series(payload)["latest_snapshot"]["M"]["period"]
    assert item["observations"] > 100


def test_min_media_max_ordenados(payload):
    out = json.loads(handle_tool_call("inspect_view", {"series_ids": [SID], "frequency": "M",
                                                       "period_start": "2020-01"}, payload))
    item = out["series"][0]
    assert item["first_period"] == "2020-01"
    assert item["min_value"]["value"] <= item["mean_value"] <= item["max_value"]["value"]


def test_porcentajes_son_strings(payload):
    item = json.loads(handle_tool_call("inspect_view", {"series_ids": [SID], "frequency": "M"}, payload))["series"][0]
    for rec in (item["last"], item["previous"]):
        for key, value in rec.items():
            if "pct" in key or key.startswith("acceleration") or key == "YTYPCT":
                assert value is None or (isinstance(value, str) and value.endswith("%")), (key, value)


def test_serie_inexistente_no_rompe_al_resto(payload):
    out = json.loads(handle_tool_call("inspect_view", {"series_ids": ["NO.EXISTE", SID], "frequency": "M"}, payload))
    assert out["series"][0]["error"]
    assert out["series"][1]["series_id"] == SID and "error" not in out["series"][1]


def test_parametros_invalidos(payload):
    assert "error" in json.loads(handle_tool_call("inspect_view", {"series_ids": [SID]}, payload))
    assert "error" in json.loads(handle_tool_call("inspect_view", {"frequency": "M"}, payload))


def test_build_tools_inspect_flag(monkeypatch):
    monkeypatch.setattr(config, "CHART_TOOLS_ENABLED", False)
    monkeypatch.setattr(config, "INSPECT_VIEW_ENABLED", True)
    tools = build_tools()
    assert len(tools) == len(TOOLS) + 1 and tools[-1] is INSPECT_VIEW_TOOL
