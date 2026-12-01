"""R10 — manifest y validación del data_store."""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import pytest

from orchestrator.catalog.sync import build_manifest, read_manifest, validate_data_store, write_manifest

DATA_STORE = Path(__file__).resolve().parent.parent / "orchestrator" / "memory" / "data_store"


def _cuadro(periods, values=None, snapshot=None):
    values = values or [100.0 + i for i in range(len(periods))]
    return {
        "cuadro_id": "test_cuadro",
        "cuadro_name": "Test",
        "frequency": "M",
        "latest_available": {"M": periods[-1]},
        "dataset_meta": {"generated_at_utc": "2026-11-01T00:00:00Z"},
        "series": [{
            "series_id": "S1",
            "data": {"M": {"records": [{"period": p, "value": v} for p, v in zip(periods, values)]}},
            "latest_snapshot": {"M": {"period": snapshot or periods[-1]}},
        }],
    }


def test_manifest_data_store_real():
    if not DATA_STORE.is_dir() or not any(DATA_STORE.glob("*.json")):
        pytest.skip("data_store local no disponible")
    manifest = build_manifest(DATA_STORE)
    assert manifest["schema_version"] == 1
    assert manifest["archivos"] >= 100
    assert all(c["cuadro_id"] for c in manifest["cuadros"])


def test_validacion_data_store_real_se_reporta():
    if not DATA_STORE.is_dir() or not any(DATA_STORE.glob("*.json")):
        pytest.skip("data_store local no disponible")
    errors = validate_data_store(DATA_STORE)
    print(f"errores de validación en el data_store real: {len(errors)}")
    assert isinstance(errors, list)


def test_detecta_duplicados_orden_nan_y_snapshot(tmp_path):
    (tmp_path / "ok_M.json").write_text(json.dumps(_cuadro(["2024-01", "2024-02"])), encoding="utf-8")
    (tmp_path / "dup_M.json").write_text(json.dumps(_cuadro(["2024-01", "2024-01"])), encoding="utf-8")
    (tmp_path / "orden_M.json").write_text(json.dumps(_cuadro(["2024-02", "2024-01"], snapshot="2024-01")), encoding="utf-8")
    (tmp_path / "nan_M.json").write_text(json.dumps(_cuadro(["2024-01"], values=["x"])), encoding="utf-8")
    (tmp_path / "snap_M.json").write_text(json.dumps(_cuadro(["2024-01", "2024-02"], snapshot="2024-01")), encoding="utf-8")
    errors = "\n".join(validate_data_store(tmp_path))
    assert "dup_M.json:S1:M: períodos duplicados" in errors
    assert "orden_M.json:S1:M: períodos fuera de orden" in errors
    assert "nan_M.json:S1:M: value no numérico" in errors
    assert "snap_M.json:S1:M: latest_snapshot 2024-01 != último period 2024-02" in errors
    assert "ok_M.json" not in errors


def test_write_y_read_manifest_excluye_admin(tmp_path):
    (tmp_path / "ok_M.json").write_text(json.dumps(_cuadro(["2024-01"])), encoding="utf-8")
    path = write_manifest(tmp_path)
    assert path == tmp_path / "_admin" / "manifest.json"
    manifest = read_manifest(tmp_path)
    assert manifest["archivos"] == 1 and manifest["cuadros"][0]["file"] == "ok_M.json"


# ── Integración con el panel ──────────────────────────────────────────


@pytest.fixture()
def client(monkeypatch, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend import admin_sync

    monkeypatch.setenv("ADMIN_SYNC_USER", "adminpibot")
    monkeypatch.setenv("ADMIN_SYNC_PASS", "clave-test")
    monkeypatch.setattr(admin_sync, "_DATA_STORE_DIR", tmp_path)
    monkeypatch.setattr(admin_sync, "_running_job_id", None)
    monkeypatch.setattr(admin_sync, "_bde_preflight", lambda: None)
    monkeypatch.setattr(admin_sync, "_redis", lambda: None)
    admin_sync._JOBS.clear()
    app = FastAPI()
    app.include_router(admin_sync.build_admin_router(lambda: None))
    return TestClient(app), admin_sync, tmp_path


def _auth():
    return {"Authorization": "Basic " + base64.b64encode(b"adminpibot:clave-test").decode()}


def test_sync_real_valida_y_escribe_manifest(client, monkeypatch):
    test_client, admin_sync, store = client
    (store / "ok_M.json").write_text(json.dumps(_cuadro(["2024-01"])), encoding="utf-8")
    monkeypatch.setattr(admin_sync, "run_sync", lambda *a, **k: {"series_error": 0})
    assert test_client.get("/api/admin/manifest", headers=_auth()).status_code == 404
    job = test_client.post("/api/admin/sync", json={"mode": "full"}, headers=_auth()).json()
    for _ in range(100):
        body = test_client.get(f"/api/admin/sync/jobs/{job['id']}", headers=_auth()).json()
        if body["status"] != "corriendo":
            break
        time.sleep(0.02)
    assert body["report"]["validation_errors"] == 0
    assert body["report"]["manifest_written"] is True
    manifest = test_client.get("/api/admin/manifest", headers=_auth()).json()
    assert manifest["archivos"] == 1
