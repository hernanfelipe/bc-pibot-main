"""PLAN_AJUSTES_5: comparaciones entre series en la ruta de análisis (y checklist / acceso de AJUSTES_4)."""
import json

from orchestrator.graph.nodes import hybrid as hybrid_mod


def _series(sid, title, freqs, cuadro_file, cuadro):
    recs = {
        "M": [{"period": f"2026-{m:02d}", "value": 100 + m, "yoy_pct": "1.0%", "pct": "0.1%"} for m in range(1, 10)],
        "T": [{"period": f"{y}-Q{q}", "value": 100.0, "yoy_pct": f"{q}.0%", "pct": "0.5%"} for y in (2025, 2026) for q in (1, 2, 3, 4)][:-1],
    }
    return {"series_id": sid, "short_title": title, "_cuadro_file": cuadro_file, "cuadro_name": cuadro,
            "source_url": f"https://bde/{cuadro}", "data": {f: {"records": recs[f]} for f in freqs}}


def test_comparison_context_common_frequency_metric_and_periods():
    obs = {"series": [_series("IMC", "IMACEC", ["M", "T"], "imc_M.json", "IMACEC"),
                      _series("PIB", "PIB", ["T"], "pib_T.json", "PIB")]}
    ctx = hybrid_mod.build_analysis_context(obs, ["IMC", "PIB"], metric="yoy_pct")
    assert [b["frecuencia"] for b in ctx["series"]] == ["T", "T"]
    assert ctx["series"][0]["conversion_frecuencia"] == "M→T"
    comp = ctx["comparacion"]
    assert comp["frecuencia"] == "T" and "variación anual" in comp["medida"]
    assert comp["filas"][-1] == {"period": "2026-Q3", "IMACEC": "3.0%", "PIB": "3.0%"}
    assert len(ctx["fuentes"]) == 2 and ctx["fuentes"][1]["source_url"] == "https://bde/PIB"


def test_single_series_context_unchanged():
    obs = {"series": [_series("IMC", "IMACEC", ["M"], "imc_M.json", "IMACEC")], "cuadro_name": "IMACEC"}
    ctx = hybrid_mod.build_analysis_context(obs, ["IMC"])
    assert "comparacion" not in ctx and ctx["series"][0]["frecuencia"] == "M"


def test_missing_series_reported():
    obs = {"series": [_series("IMC", "IMACEC", ["M"], "imc_M.json", "IMACEC")]}
    ctx = hybrid_mod.build_analysis_context(obs, ["IMC"], faltantes=["PIB desestacionalizado"])
    assert ctx["faltantes"] == ["PIB desestacionalizado"]


def test_prompt_never_mentions_internal_block_to_user():
    prompt = hybrid_mod._ANALYSIS_PROMPT
    assert "PROHIBIDO" in prompt and "pedirle datos al usuario" in prompt
    assert "bloque DATOS" not in prompt.replace("'bloque', 'DATOS'", "")


def test_analysis_loads_session_and_named_series(monkeypatch):
    from orchestrator.graph.nodes import data as data_mod

    ws_series = [_series("IMC", "IMACEC", ["M", "T"], "imc_M.json", "IMACEC")]
    monkeypatch.setattr(data_mod, "_extra_view_series", lambda ws, present, fs: ws_series)
    calls = []

    def fake_prepare(state, item):
        calls.append(item["indicador"])
        return {"series": item, "label": "PIB", "match": {"file_path": "/s/pib_T.json"},
                "obs": {"cuadro_name": "PIB", "source_url": "https://bde/PIB",
                        "series": [_series("PIB", "PIB", ["T"], "pib_T.json", "PIB")]}}

    monkeypatch.setattr(hybrid_mod, "prepare_series", fake_prepare)
    state = {"workspace": {"indicator": "imacec", "cuadro_file": "imc_M.json", "series_ids": ["IMC"]}}
    series = [{"indicador": "imacec", "referencia_sesion": True}, {"indicador": "pib", "referencia_sesion": False}]
    obs, ids, faltantes = hybrid_mod._analysis_observations(state, {"reuse_workspace": True}, series)
    assert calls == ["pib"] and faltantes == []
    assert ids == ["IMC", "PIB"] and {s["series_id"] for s in obs["series"]} == {"IMC", "PIB"}


def test_analysis_reports_missing_named_series(monkeypatch):
    from orchestrator.graph.nodes import data as data_mod

    monkeypatch.setattr(data_mod, "_extra_view_series", lambda ws, present, fs: [_series("IMC", "IMACEC", ["M"], "imc_M.json", "IMACEC")])
    monkeypatch.setattr(hybrid_mod, "prepare_series", lambda state, item: None)
    state = {"workspace": {"indicator": "imacec", "cuadro_file": "imc_M.json", "series_ids": ["IMC"]}}
    series = [{"indicador": "imacec", "referencia_sesion": True}, {"indicador": "pib", "referencia_sesion": False}]
    obs, ids, faltantes = hybrid_mod._analysis_observations(state, {"reuse_workspace": True}, series)
    assert faltantes == ["PIB"] and ids == ["IMC"]


# ── AJUSTES_4: series del gráfico activo, título, acceso a /sync y checklist ──

def test_extra_view_series_legacy_workspace_without_view(tmp_path, monkeypatch):
    from orchestrator.graph.nodes import data as data_mod

    (tmp_path / "imc_M.json").write_text(json.dumps({"cuadro_name": "IMACEC", "series": [{"series_id": "IMC"}, {"series_id": "X"}]}))
    monkeypatch.setattr(data_mod, "_DATA_STORE_DIR", tmp_path)
    out = data_mod._extra_view_series({"cuadro_file": "imc_M.json", "series_ids": ["IMC"]}, ["PIB"], None)
    assert [x["series_id"] for x in out] == ["IMC"] and out[0]["_cuadro_file"] == "imc_M.json"
    assert data_mod._extra_view_series({"cuadro_file": "imc_M.json", "series_ids": ["IMC"]}, ["IMC"], None) == []


def test_chart_title_fixed_when_series_missing():
    from orchestrator.data.response import _fix_chart_title

    payload = {"spec": {"chart": {"title": "IMACEC desde 2020 con PIB"}, "period_start": "2020-Q1",
                        "series": [{"series_id": "PIB.T", "name": "PIB"}]}, "sources": [{"cuadro_name": "PIB, referencia 2018"}]}
    _fix_chart_title(payload)
    assert payload["spec"]["chart"]["title"] == "PIB desde 2020"
    ok = {"spec": {"chart": {"title": "IMACEC y PIB"}, "series": [{"series_id": "a", "name": "IMACEC"}, {"series_id": "b", "name": "PIB"}]}}
    _fix_chart_title(ok)
    assert ok["spec"]["chart"]["title"] == "IMACEC y PIB"


def test_admin_direct_access_by_default(monkeypatch):
    import pytest
    from fastapi import HTTPException

    from backend import admin_sync

    monkeypatch.delenv("ADMIN_AUTH_ENABLED", raising=False)
    assert admin_sync.require_admin(None) == "sync"
    monkeypatch.setenv("ADMIN_AUTH_ENABLED", "1")
    monkeypatch.setenv("ADMIN_SYNC_USER", "u")
    monkeypatch.setenv("ADMIN_SYNC_PASS", "p")
    with pytest.raises(HTTPException) as exc:
        admin_sync.require_admin(None)
    assert exc.value.status_code == 401


def test_health_checks_report_and_never_raise(monkeypatch):
    from backend import admin_sync as hc

    def boom():
        raise RuntimeError("sin conexión a redis://user:secreto@host:6379")

    monkeypatch.setattr(hc, "CHECKS", [("a", "A", lambda: ("ok", "bien"), True), ("b", "B", boom, False)])
    rep = hc.run_checks()
    assert rep["ok"] is True and rep["checks"][1]["estado"] == "error"
    assert "secreto" not in rep["checks"][1]["detalle"]
    monkeypatch.setattr(hc, "CHECKS", [("a", "A", boom, True)])
    assert hc.run_checks()["ok"] is False
