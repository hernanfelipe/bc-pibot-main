"""Deploy PROD dic-2026: la etapa "ingest" del Dockerfile no tiene rules/ y credenciales inválidas cortan la carga."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from orchestrator.api import bde_client as bc

ROOT = Path(__file__).resolve().parents[1]
INVALIDAS = {"Codigo": -5, "Descripcion": "Invalid username or password"}


class _Resp:
    status_code = 200
    headers: dict = {}

    def __init__(self, payload):
        self._payload = payload
        self.text = json.dumps(payload)

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _Session:
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def get(self, url, timeout=None):
        self.calls += 1
        return _Resp(self.payload)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("BDE_COOLDOWN_S", "0")
    monkeypatch.setenv("BDE_MAX_RPS", "0")
    from orchestrator.graph.nodes import data as data_mod

    monkeypatch.setattr(data_mod, "_DATA_STORE_DIR", tmp_path / "store")
    bc._CACHE.clear()
    yield
    bc.end_run()


def _session(monkeypatch, payload=INVALIDAS) -> _Session:
    sess = _Session(payload)
    monkeypatch.setattr(bc, "_get_session", lambda: sess)
    return sess


def test_bde_client_no_importa_el_grafo_ni_rules():
    """Como en la etapa ingest: importar bde_client y cerrar una ejecución sin cargar orchestrator.graph."""
    code = (
        "import sys; from orchestrator.api import bde_client as bc\n"
        "p = bc._DayCounter._path(); bc.start_run(rps=0); bc.end_run()\n"
        "assert 'orchestrator.graph.nodes.data' not in sys.modules, 'importó el grafo'\n"
        "assert 'rules' not in sys.modules, 'importó rules'\n"
        "print(p)"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    expected = ROOT / "orchestrator" / "memory" / "data_store" / "_admin" / "bde_requests.json"
    assert Path(out.stdout.strip()) == expected


def test_ruta_respeta_data_store_del_grafo_si_esta_cargado(tmp_path):
    assert bc._DayCounter._path() == tmp_path / "store" / "_admin" / "bde_requests.json"


def test_credenciales_invalidas_cortan_sin_mas_solicitudes(monkeypatch):
    sess = _session(monkeypatch)
    bc.start_run(rps=0)
    client = bc.BDEClient()
    for sid in ("S1", "S2", "S3"):
        with pytest.raises(bc.InvalidCredentials) as exc:
            client.fetch_series(sid, use_cache=False)
        assert bc.classify_error(str(exc.value)) == "credenciales"
    assert sess.calls == 1
    summary = bc.end_run()
    assert summary["credenciales_invalidas"] is True and summary["solicitudes"] == 1


def test_otro_codigo_sigue_como_serie_inexistente(monkeypatch):
    sess = _session(monkeypatch, {"Codigo": -50, "Descripcion": "Serie no existe"})
    bc.start_run(rps=0)
    client = bc.BDEClient()
    for sid in ("S1", "S2"):
        with pytest.raises(RuntimeError) as exc:
            client.fetch_series(sid, use_cache=False)
        assert not isinstance(exc.value, bc.InvalidCredentials)
        assert bc.classify_error(str(exc.value)) == "serie_inexistente"
    assert sess.calls == 2 and bc.end_run()["credenciales_invalidas"] is False


def _catalog(tmp_path: Path) -> Path:
    catalog = {
        "Imacec original": {"classification": {"indicator": "imacec", "has_region": 0, "frequency": "m"},
                            "series": [{"id": f"IMC.{i}.M"} for i in range(6)]},
        "PIB trimestral": {"classification": {"indicator": "pib", "has_region": 0, "frequency": "q"},
                           "series": [{"id": f"PIB.{i}.T"} for i in range(6)]},
    }
    p = tmp_path / "catalog.json"
    p.write_text(json.dumps(catalog), encoding="utf-8")
    return p


def test_run_sync_con_credenciales_invalidas(monkeypatch, tmp_path):
    from orchestrator.catalog.ingest_series import run_sync

    sess = _session(monkeypatch)
    out = tmp_path / "out"
    report = run_sync(str(_catalog(tmp_path)), str(out), client=bc.BDEClient(), workers=1)
    assert sess.calls == 1
    assert report["solicitudes"]["credenciales_invalidas"] is True
    assert [e["tipo"] for e in report["errores_resumen"]] == ["credenciales"]
    assert not list(out.glob("*.json")) if out.exists() else True


def test_cli_termina_con_error_ante_credenciales_invalidas(monkeypatch, tmp_path, capsys):
    from orchestrator.catalog import ingest_series

    _session(monkeypatch)
    monkeypatch.setattr(ingest_series, "BDEClient", bc.BDEClient, raising=False)
    monkeypatch.setattr(sys, "argv", ["ingest_series", "--catalog", str(_catalog(tmp_path)),
                                      "--output", str(tmp_path / "out"), "--workers", "1"])
    with pytest.raises(SystemExit) as exc:
        ingest_series.main()
    assert "credenciales BDE inválidas" in str(exc.value.code)
