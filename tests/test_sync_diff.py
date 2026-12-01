"""Tests de sync_diff: comparación del data_store actual contra una carga nueva."""
from __future__ import annotations

from orchestrator.catalog.sync import diff_freq_payload, summarize_diffs


def _payload(freq: str, series: dict) -> dict:
    """series: {series_id: [(period, value), ...]}"""
    latest = max((p for recs in series.values() for p, _ in recs), default=None)
    return {
        "dataset_meta": {"generated_at_utc": "2026-01-01T00:00:00Z"},
        "frequency": freq,
        "latest_available": {freq: latest} if latest else {},
        "series": [
            {"series_id": sid, "data": {freq: {"records": [{"period": p, "value": v} for p, v in recs]}}}
            for sid, recs in series.items()
        ],
    }


BASE = {"S1.M": [("2026-04", 100.0), ("2026-05", 101.0)], "S2.M": [("2026-04", 50.0), ("2026-05", 51.0)]}


def test_nuevo_archivo():
    d = diff_freq_payload(None, _payload("M", BASE), "M")
    assert d["estado"] == "nuevo_archivo"
    assert d["latest_antes"] is None and d["latest_despues"] == "2026-05"
    assert d["periodos_nuevos"] == 0


def test_sin_cambios_ignora_generated_at():
    old, new = _payload("M", BASE), _payload("M", BASE)
    new["dataset_meta"]["generated_at_utc"] = "2026-10-14T00:00:00Z"
    new["series"][0]["data"]["M"]["records"][0]["value"] = 100.0000001  # bajo la tolerancia
    assert diff_freq_payload(old, new, "M")["estado"] == "sin_cambios"


def test_datos_nuevos():
    nuevo = {k: v + [("2026-06", v[-1][1] + 1)] for k, v in BASE.items()}
    d = diff_freq_payload(_payload("M", BASE), _payload("M", nuevo), "M")
    assert d["estado"] == "datos_nuevos"
    assert (d["latest_antes"], d["latest_despues"]) == ("2026-05", "2026-06")
    assert d["periodos_nuevos"] == 2
    assert d["periodos_nuevos_ej"] == ["S1.M@2026-06", "S2.M@2026-06"]


def test_revisado():
    rev = {**BASE, "S1.M": [("2026-04", 100.0), ("2026-05", 101.5)]}
    d = diff_freq_payload(_payload("M", BASE), _payload("M", rev), "M")
    assert d["estado"] == "revisado"
    assert d["valores_revisados"] == 1
    assert d["valores_revisados_ej"][0] == {"serie": "S1.M", "periodo": "2026-05", "antes": 101.0, "despues": 101.5}


def test_datos_nuevos_con_revision_prioriza_datos_nuevos():
    nuevo = {"S1.M": [("2026-04", 99.0), ("2026-05", 101.0), ("2026-06", 102.0)], "S2.M": BASE["S2.M"]}
    d = diff_freq_payload(_payload("M", BASE), _payload("M", nuevo), "M")
    assert d["estado"] == "datos_nuevos"
    assert d["valores_revisados"] == 1


def test_retroceso_por_periodo_perdido():
    menos = {k: v[:1] for k, v in BASE.items()}
    d = diff_freq_payload(_payload("M", BASE), _payload("M", menos), "M")
    assert d["estado"] == "retroceso"
    assert d["periodos_perdidos"] == 2
    assert d["latest_despues"] == "2026-04"


def test_serie_quitada_y_agregada():
    cambio = {"S1.M": BASE["S1.M"], "S3.M": [("2026-05", 1.0)]}
    d = diff_freq_payload(_payload("M", BASE), _payload("M", cambio), "M")
    assert d["series_quitadas"] == ["S2.M"]
    assert d["series_agregadas"] == ["S3.M"]
    assert d["estado"] == "retroceso"


def test_serie_agregada_sola_es_dato_nuevo():
    mas = {**BASE, "S3.M": [("2026-05", 1.0)]}
    d = diff_freq_payload(_payload("M", BASE), _payload("M", mas), "M")
    assert d["estado"] == "datos_nuevos"
    assert d["series_agregadas"] == ["S3.M"]


def test_frecuencia_que_ya_no_se_genera():
    d = diff_freq_payload(_payload("M", BASE), None, "M")
    assert d["estado"] == "retroceso"
    assert d["latest_despues"] is None


def test_summarize_diffs_por_grupo_y_frecuencia():
    cuadros = [
        {"group": "imacec", "diff": {
            "M": {"estado": "datos_nuevos", "latest_antes": "2026-05", "latest_despues": "2026-06"},
            "A": {"estado": "sin_cambios", "latest_antes": "2025", "latest_despues": "2025"},
        }},
        {"group": "imacec", "diff": {
            "M": {"estado": "sin_cambios", "latest_antes": "2026-04", "latest_despues": "2026-04"},
        }},
        {"group": "pib", "diff": {"T": {"estado": "revisado", "latest_antes": "2026-Q2", "latest_despues": "2026-Q2"}}},
        {"group": "pib", "status": "conservado", "diff": {}},
    ]
    r = summarize_diffs(cuadros)
    assert r["archivos"] == 4
    assert r["estados"]["sin_cambios"] == 2
    assert r["sin_datos_nuevos"] is False
    assert [(g["group"], g["freq"]) for g in r["grupos"]] == [("imacec", "M"), ("imacec", "A"), ("pib", "T")]
    imacec_m = r["grupos"][0]
    assert (imacec_m["latest_antes"], imacec_m["latest_despues"]) == ("2026-05", "2026-06")
    assert imacec_m["estados"]["datos_nuevos"] == 1 and imacec_m["estados"]["sin_cambios"] == 1


def test_summarize_todo_sin_cambios():
    r = summarize_diffs([{"group": "imacec", "diff": {"M": {"estado": "sin_cambios"}}}])
    assert r["sin_datos_nuevos"] is True
    assert summarize_diffs([])["sin_datos_nuevos"] is False
