"""Tests de la pestaña "Credenciales API BDE" del panel /sync.

La API BDE se reemplaza por un doble: no hay red ni credenciales reales.
"""
from __future__ import annotations

import base64
import os
import stat

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend import admin_sync  # noqa: E402

GOOD_USER = "usuario.valido@example.com"
GOOD_PASS = "clave-buena-123"
OLD_USER = "usuario.antiguo@example.com"
OLD_PASS = "clave-vieja-456"

_OK_PAYLOAD = {
    "Codigo": 0,
    "Descripcion": "Success",
    "Series": {
        "descripEsp": "Imacec empalmado, serie original (índice 2018=100)",
        "seriesId": "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M",
        "Obs": [
            {"indexDateString": "01-12-2025", "value": "129.2022409563", "statusCode": "OK"},
            {"indexDateString": "01-01-2026", "value": "111.131073500979", "statusCode": "OK"},
            {"indexDateString": "01-02-2026", "value": "104.259780424746", "statusCode": "OK"},
        ],
    },
}
_BAD_PAYLOAD = {"Codigo": -5, "Descripcion": "Invalid username or password", "Series": {"Obs": None}}


class _Resp:
    def __init__(self, payload):
        self._payload = payload
        self.text = "x"

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeSession:
    """Acepta sólo GOOD_USER/GOOD_PASS; registra las llamadas."""

    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(dict(params or {}))
        if params.get("user") == GOOD_USER and params.get("pass") == GOOD_PASS:
            return _Resp(_OK_PAYLOAD)
        return _Resp(_BAD_PAYLOAD)


def _auth():
    token = base64.b64encode(b"adminpibot:clave-test").decode()
    return {"Authorization": f"Basic {token}"}


@pytest.fixture()
def session(monkeypatch):
    fake = _FakeSession()
    from orchestrator.api import bde_client

    monkeypatch.setattr(bde_client, "_get_session", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def _login_mode(monkeypatch):
    # Modo CON login (ADMIN_AUTH_ENABLED=1); el default del panel es acceso directo.
    monkeypatch.setenv("ADMIN_AUTH_ENABLED", "1")


@pytest.fixture()
def client(monkeypatch, tmp_path, session):
    monkeypatch.setenv("ADMIN_SYNC_USER", "adminpibot")
    monkeypatch.setenv("ADMIN_SYNC_PASS", "clave-test")
    for key, value in (("BDE_USER", OLD_USER), ("BCCH_USER", OLD_USER), ("BDE_PASS", OLD_PASS), ("BCCH_PASS", OLD_PASS)):
        monkeypatch.setenv(key, value)
    import config

    for key in ("BDE_USER", "BDE_PASS", "BCCH_USER", "BCCH_PASS"):
        if hasattr(config, key):
            monkeypatch.setattr(config, key, getattr(config, key))  # se restauran al terminar
    monkeypatch.setattr(admin_sync, "_ENV_DEFAULTS", {
        "BDE_USER": OLD_USER, "BDE_PASS": OLD_PASS, "BCCH_USER": OLD_USER, "BCCH_PASS": OLD_PASS,
    })
    monkeypatch.setattr(admin_sync, "_DATA_STORE_DIR", tmp_path)
    monkeypatch.delenv("BDE_CREDENTIALS_PATH", raising=False)
    monkeypatch.setattr(admin_sync, "_running_job_id", None)
    monkeypatch.setattr(admin_sync, "_redis", lambda: None)
    admin_sync._JOBS.clear()
    app = FastAPI()
    app.include_router(admin_sync.build_admin_router(lambda: None))
    return TestClient(app)


def test_requiere_auth(client):
    assert client.get("/api/admin/bde/credentials").status_code == 401
    assert client.post("/api/admin/bde/test", json={}).status_code == 401


def test_info_enmascara_y_no_expone_clave(client):
    r = client.get("/api/admin/bde/credentials", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert body["origen"] == "entorno"
    assert body["usuario"] == "us***@example.com"
    assert body["clave_configurada"] is True
    assert body["consulta_prueba"] == {
        "series": "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M", "firstdate": "2025-12-01", "lastdate": "2026-02-01",
    }
    assert OLD_PASS not in r.text and OLD_USER not in r.text


def test_probar_conexion_actual_rechazada(client, session):
    r = client.post("/api/admin/bde/test", json={}, headers=_auth())
    body = r.json()
    assert r.status_code == 200
    assert body["ok"] is False and body["codigo"] == -5
    assert body["descripcion"] == "Invalid username or password"
    # Consulta por defecto = la del enlace del usuario
    assert session.calls[-1]["firstdate"] == "2025-12-01"
    assert session.calls[-1]["lastdate"] == "2026-02-01"
    assert session.calls[-1]["timeseries"] == "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"
    assert OLD_PASS not in r.text
    assert "pass=***" in body["url"]


def test_probar_con_formulario_devuelve_datos(client):
    r = client.post("/api/admin/bde/test", json={"user": GOOD_USER, "password": GOOD_PASS}, headers=_auth())
    body = r.json()
    assert body["ok"] is True and body["codigo"] == 0
    assert body["origen"] == "formulario"
    assert [o["periodo"] for o in body["obs"]] == ["01-12-2025", "01-01-2026", "01-02-2026"]
    assert body["serie"]["id"] == "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"
    assert GOOD_PASS not in r.text


def test_codigo_cero_sin_datos_no_es_ok(client, session, monkeypatch):
    monkeypatch.setattr(session, "get", lambda url, params=None, timeout=None: _Resp(
        {"Codigo": 0, "Descripcion": "Success", "Series": {"Obs": []}}))
    body = client.post("/api/admin/bde/test", json={}, headers=_auth()).json()
    assert body["ok"] is False and body["sin_datos"] is True


def test_validacion_de_parametros(client):
    assert client.post("/api/admin/bde/test", json={"firstdate": "01-12-2025"}, headers=_auth()).status_code == 422
    assert client.post("/api/admin/bde/test", json={"series": "x; rm -rf"}, headers=_auth()).status_code == 422


def test_guardar_invalidas_no_guarda(client, tmp_path):
    r = client.put("/api/admin/bde/credentials", json={"user": GOOD_USER, "password": "mala"}, headers=_auth())
    assert r.status_code == 422
    assert not (tmp_path / "_admin" / "bde_credentials.json").exists()
    assert os.environ["BDE_USER"] == OLD_USER
    assert "mala" not in r.text


def test_guardar_validas_aplica_y_persiste(client, tmp_path):
    r = client.put("/api/admin/bde/credentials", json={"user": GOOD_USER, "password": GOOD_PASS}, headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["persistido"] is True and body["prueba"]["ok"] is True
    assert GOOD_PASS not in r.text
    # Aplicadas al entorno del proceso (BDEClient las lee por llamada)
    assert os.environ["BDE_USER"] == GOOD_USER and os.environ["BDE_PASS"] == GOOD_PASS
    assert os.environ["BCCH_USER"] == GOOD_USER and os.environ["BCCH_PASS"] == GOOD_PASS
    path = tmp_path / "_admin" / "bde_credentials.json"
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    info = client.get("/api/admin/bde/credentials", headers=_auth()).json()
    assert info["origen"] == "panel" and info["updated_by"] == "adminpibot"
    # La prueba "actual" ahora usa las nuevas
    assert client.post("/api/admin/bde/test", json={}, headers=_auth()).json()["ok"] is True


def test_carga_al_arrancar(client, tmp_path, monkeypatch):
    client.put("/api/admin/bde/credentials", json={"user": GOOD_USER, "password": GOOD_PASS}, headers=_auth())
    # Simula reinicio: el entorno vuelve a las viejas y se monta el router de nuevo
    monkeypatch.setenv("BDE_USER", OLD_USER)
    monkeypatch.setenv("BDE_PASS", OLD_PASS)
    admin_sync.build_admin_router(lambda: None)
    assert os.environ["BDE_USER"] == GOOD_USER and os.environ["BDE_PASS"] == GOOD_PASS


def test_restablecer_vuelve_al_entorno(client, tmp_path):
    client.put("/api/admin/bde/credentials", json={"user": GOOD_USER, "password": GOOD_PASS}, headers=_auth())
    r = client.delete("/api/admin/bde/credentials", headers=_auth())
    assert r.status_code == 200 and r.json()["origen"] == "entorno"
    assert not (tmp_path / "_admin" / "bde_credentials.json").exists()
    assert os.environ["BDE_USER"] == OLD_USER and os.environ["BDE_PASS"] == OLD_PASS


def test_preflight_bloquea_sync_con_credenciales_rechazadas(client):
    r = client.post("/api/admin/sync", json={"mode": "full"}, headers=_auth())
    assert r.status_code == 409
    assert "Codigo -5" in r.json()["detail"]
    assert admin_sync._JOBS == {} or len(admin_sync._JOBS) == 0


def test_preflight_no_bloquea_validacion(client, monkeypatch):
    monkeypatch.setattr(admin_sync, "run_sync", lambda *a, **k: {"series_error": 0})
    r = client.post("/api/admin/sync", json={"mode": "full", "dry_run": True}, headers=_auth())
    assert r.status_code == 202
