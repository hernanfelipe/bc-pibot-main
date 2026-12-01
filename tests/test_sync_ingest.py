"""Tests de ingest_series.run_sync (carga full/segmentada) con un cliente BDE falso."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from orchestrator.catalog.ingest_series import run_sync


def _obs_monthly(n: int = 30, base: float = 100.0):
    out = []
    for i in range(n):
        year, month = 2020 + i // 12, i % 12 + 1
        out.append({"date": f"01-{month:02d}-{year}", "value": base + i})
    return out


def _obs_quarterly(n: int = 12, base: float = 1000.0):
    out = []
    for i in range(n):
        year, q = 2020 + i // 4, i % 4
        out.append({"date": f"01-{q * 3 + 1:02d}-{year}", "value": base + i})
    return out


@pytest.fixture(autouse=True)
def _sin_pausa_bde(monkeypatch):
    # PLAN_SYNC_BDE: la segunda pasada espera BDE_COOLDOWN_S antes de reintentar; en pruebas, sin espera.
    monkeypatch.setenv("BDE_COOLDOWN_S", "0")
    monkeypatch.setenv("BDE_MAX_RPS", "0")


class FakeClient:
    def __init__(self, fail_ids=(), n_monthly: int = 30):
        self.calls: list[str] = []
        self.fail_ids = set(fail_ids)
        self.n_monthly = n_monthly
        self._lock = threading.Lock()

    def fetch_series(self, series_id: str):
        with self._lock:
            self.calls.append(series_id)
        if series_id in self.fail_ids:
            raise RuntimeError("timeout simulado")
        return _obs_monthly(self.n_monthly) if series_id.endswith(".M") else _obs_quarterly()


@pytest.fixture()
def catalog_path(tmp_path: Path) -> Path:
    catalog = {
        "Imacec original": {
            "classification": {"indicator": "imacec", "has_region": 0, "frequency": "m"},
            "source_url": "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/IMACEC_TEST",
            "series": [{"id": "IMC.A.M"}, {"id": "IMC.B.M"}],
        },
        "PIB trimestral": {
            "classification": {"indicator": "pib", "has_region": 0, "frequency": "q"},
            "series": [{"id": "PIB.A.T"}, {"id": "IMC.A.M"}],  # IMC.A.M repetida a propósito
        },
        "PIB regional": {
            "classification": {"indicator": "pib", "has_region": 1, "frequency": "q"},
            "series": [{"id": "PIBR.A.T"}],
        },
    }
    p = tmp_path / "catalog.json"
    p.write_text(json.dumps(catalog), encoding="utf-8")
    return p


def test_full_descarga_cada_serie_una_vez(catalog_path, tmp_path):
    client = FakeClient()
    out = tmp_path / "store"
    report = run_sync(str(catalog_path), str(out), client=client, workers=4)

    assert sorted(client.calls) == ["IMC.A.M", "IMC.B.M", "PIB.A.T", "PIBR.A.T"]
    assert report["series_unicas"] == 4
    assert report["series_referencias"] == 5
    assert report["cuadros_escritos"] == 3
    assert {"fetch_ms", "build_ms", "write_ms", "total_ms"} <= set(report["timings_ms"])
    files = sorted(p.name for p in out.glob("*.json"))
    assert files == [
        "imacec_original_A.json", "imacec_original_M.json", "imacec_original_T.json",
        "pib_regional_A.json", "pib_regional_T.json",
        "pib_trimestral_A.json", "pib_trimestral_M.json", "pib_trimestral_T.json",
    ]
    payload = json.loads((out / "imacec_original_M.json").read_text(encoding="utf-8"))
    assert payload["frequency"] == "M"
    assert len(payload["series"]) == 2
    # Sin temporales sueltos tras la escritura atómica.
    assert not list(out.glob(".*.tmp"))


def test_segmentada_solo_toca_el_grupo(catalog_path, tmp_path):
    client = FakeClient()
    out = tmp_path / "store"
    report = run_sync(str(catalog_path), str(out), groups=["pib_regional"], client=client)
    assert client.calls == ["PIBR.A.T"]
    assert report["cuadros_total"] == 1
    assert sorted(p.name for p in out.glob("*.json")) == ["pib_regional_A.json", "pib_regional_T.json"]


def test_filtro_por_frecuencia_nativa(catalog_path, tmp_path):
    client = FakeClient()
    report = run_sync(str(catalog_path), str(tmp_path / "s"), freqs=["M"], client=client)
    # Cuadros con alguna serie nativa M: IMACEC y PIB trimestral (trae IMC.A.M).
    assert report["cuadros_total"] == 2


def test_serie_fallida_conserva_archivo_existente(catalog_path, tmp_path):
    out = tmp_path / "store"
    out.mkdir()
    previo = out / "imacec_original_M.json"
    contenido = '{"series": [{"series_id": "IMC.A.M"}, {"series_id": "IMC.B.M"}]}\n'
    previo.write_text(contenido, encoding="utf-8")

    report = run_sync(str(catalog_path), str(out), groups=["imacec"], client=FakeClient(fail_ids={"IMC.B.M"}))

    assert report["cuadros_conservados"] == 1
    assert report["series_error"] == 1
    assert report["errores"][0]["series_id"] == "IMC.B.M"
    assert previo.read_text(encoding="utf-8") == contenido
    assert report["cuadros"][0]["status"] == "conservado"


def test_serie_que_nunca_estuvo_no_congela_el_cuadro(catalog_path, tmp_path):
    """Una serie con error permanente en la API BDE (p. ej. Codigo -50) que tampoco
    estaba en el archivo actual no debe impedir actualizar el resto del cuadro."""
    out = tmp_path / "store"
    out.mkdir()
    (out / "imacec_original_M.json").write_text(
        '{"series": [{"series_id": "IMC.A.M"}]}\n', encoding="utf-8"
    )
    report = run_sync(str(catalog_path), str(out), groups=["imacec"], client=FakeClient(fail_ids={"IMC.B.M"}))
    assert report["cuadros_parciales"] == 1
    assert report["cuadros_conservados"] == 0
    payload = json.loads((out / "imacec_original_M.json").read_text(encoding="utf-8"))
    assert payload["frequency"] == "M"


def test_serie_fallida_sin_archivo_previo_escribe_parcial(catalog_path, tmp_path):
    out = tmp_path / "store"
    report = run_sync(str(catalog_path), str(out), groups=["imacec"], client=FakeClient(fail_ids={"IMC.B.M"}))
    assert report["cuadros_parciales"] == 1
    payload = json.loads((out / "imacec_original_M.json").read_text(encoding="utf-8"))
    assert [s["series_id"] for s in payload["series"]] == ["IMC.A.M"]


def test_progreso_reporta_fases(catalog_path, tmp_path):
    events = []
    run_sync(str(catalog_path), str(tmp_path / "s"), client=FakeClient(), on_progress=events.append)
    phases = {e["phase"] for e in events}
    assert phases == {"fetch", "build"}
    last_fetch = [e for e in events if e["phase"] == "fetch"][-1]
    assert last_fetch["done"] == last_fetch["total"] == 4


def _snapshot(store: Path) -> dict:
    return {p.name: p.read_bytes() for p in store.glob("*.json")}


def test_primera_carga_reporta_archivos_nuevos(catalog_path, tmp_path):
    report = run_sync(str(catalog_path), str(tmp_path / "s"), groups=["imacec"], client=FakeClient())
    assert report["dry_run"] is False
    assert report["diff_resumen"]["estados"]["nuevo_archivo"] == 3
    assert set(report["cuadros"][0]["diff"]) == {"M", "T", "A"}


def test_carga_repetida_sin_datos_nuevos(catalog_path, tmp_path):
    out = tmp_path / "store"
    run_sync(str(catalog_path), str(out), groups=["imacec"], client=FakeClient())
    report = run_sync(str(catalog_path), str(out), groups=["imacec"], client=FakeClient())
    resumen = report["diff_resumen"]
    assert resumen["sin_datos_nuevos"] is True
    assert resumen["estados"]["sin_cambios"] == 3


def test_dry_run_detecta_datos_nuevos_sin_escribir(catalog_path, tmp_path):
    out = tmp_path / "store"
    run_sync(str(catalog_path), str(out), groups=["imacec"], client=FakeClient(n_monthly=30))
    antes = _snapshot(out)

    # La "API" trae un mes más: 2022-06 -> 2022-07.
    report = run_sync(str(catalog_path), str(out), groups=["imacec"], client=FakeClient(n_monthly=31),
                      dry_run=True)

    assert _snapshot(out) == antes
    assert report["dry_run"] is True
    assert report["archivos_escritos"] == 0
    assert report["cuadros_validados"] == 1
    assert report["cuadros"][0]["status"] == "validado"
    diff_m = report["cuadros"][0]["diff"]["M"]
    assert diff_m["estado"] == "datos_nuevos"
    assert (diff_m["latest_antes"], diff_m["latest_despues"]) == ("2022-06", "2022-07")
    assert diff_m["periodos_nuevos"] == 2  # una por cada serie del cuadro
    grupo_m = next(g for g in report["diff_resumen"]["grupos"] if g["group"] == "imacec" and g["freq"] == "M")
    assert grupo_m["latest_despues"] == "2022-07"
    assert grupo_m["estados"]["datos_nuevos"] == 1


def test_dry_run_no_crea_el_directorio(catalog_path, tmp_path):
    out = tmp_path / "no-existe"
    report = run_sync(str(catalog_path), str(out), groups=["imacec"], client=FakeClient(), dry_run=True)
    assert not out.exists()
    assert report["diff_resumen"]["estados"]["nuevo_archivo"] == 3


def test_dry_run_con_serie_fallida_reporta_conservaria(catalog_path, tmp_path):
    out = tmp_path / "store"
    run_sync(str(catalog_path), str(out), groups=["imacec"], client=FakeClient())
    # force_full: sin sonda se descargan todas las series (con sonda el cuadro sin cambios ni se pide).
    report = run_sync(str(catalog_path), str(out), groups=["imacec"],
                      client=FakeClient(fail_ids={"IMC.B.M"}), dry_run=True, force_full=True)
    assert report["cuadros"][0]["status"] == "conservaria"
    assert report["cuadros_conservados"] == 1


def test_reporte_incluye_link_del_cuadro(catalog_path, tmp_path):
    """El detalle por cuadro del panel /sync muestra el link BDE del catálogo."""
    report = run_sync(str(catalog_path), str(tmp_path / "s"), groups=["imacec"], client=FakeClient(), dry_run=True)
    entry = report["cuadros"][0]
    assert entry["cuadro"] == "Imacec original"
    assert entry["source_url"].endswith("/IMACEC_TEST")
    full = run_sync(str(catalog_path), str(tmp_path / "s2"), client=FakeClient())
    assert {c["cuadro"]: c["source_url"] for c in full["cuadros"]}["PIB trimestral"] == ""
