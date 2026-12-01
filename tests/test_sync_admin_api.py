"""Tests de los endpoints /api/admin/* (panel /sync) y del colector de tiempos debug.

No usa la API BDE ni el LLM: ``run_sync`` y el grafo se reemplazan por dobles.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from typing import TypedDict

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from backend import admin_sync  # noqa: E402
from orchestrator import runtime as debug_timing


def _auth(user="adminpibot", password="clave-test"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


class _FakeGraph:
    """Imita graph.stream con stream_mode=["custom","updates"]."""

    def stream(self, input_state, config=None, stream_mode=None):
        with debug_timing.phase("data.search_data_store"):
            time.sleep(0.01)
        debug_timing.note("data.cuadro", {"cuadro_name": "IMACEC", "file": "imacec_m.json"})
        debug_timing.note("data.source_url", "https://si3.bcentral.cl/x")
        yield ("updates", {"ingest": {}})
        yield ("updates", {"router": {"route_decision": "data"}})
        yield ("custom", {"stream_chunks": "El IMACEC "})
        yield ("custom", {"stream_chunks": "creció 2%."})
        yield ("updates", {"data": {"output": "El IMACEC creció 2%."}})
        yield ("updates", {"memory": {"output": "El IMACEC creció 2%.\n\n##FOLLOWUP_START\n"
                                                 "suggestion_1=¿Y el PIB?\nsuggestion_2=¿Y el año pasado?\n"
                                                 "##FOLLOWUP_END"}})


class _FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value):
        self.data[key] = value


@pytest.fixture(autouse=True)
def _reset_maintenance(monkeypatch):
    monkeypatch.setattr(admin_sync, "_redis", lambda: None)
    monkeypatch.setattr(admin_sync, "_maintenance", {
        "enabled": False, "message": admin_sync._MAINTENANCE_DEFAULT_MSG, "since": None, "by": None,
    })
    monkeypatch.setattr(admin_sync, "_maintenance_checked_at", 0.0)


@pytest.fixture(autouse=True)
def _login_mode(monkeypatch):
    # Estas pruebas validan el modo CON login (ADMIN_AUTH_ENABLED=1); el default es acceso directo.
    monkeypatch.setenv("ADMIN_AUTH_ENABLED", "1")


@pytest.fixture(autouse=True)
def _no_bde_network(monkeypatch):
    # El preflight de POST /sync consulta la API BDE: en tests no hay red.
    monkeypatch.setattr(admin_sync, "_bde_preflight", lambda: None)


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_SYNC_USER", "adminpibot")
    monkeypatch.setenv("ADMIN_SYNC_PASS", "clave-test")
    monkeypatch.setattr(admin_sync, "_DATA_STORE_DIR", tmp_path)
    monkeypatch.setattr(admin_sync, "_running_job_id", None)
    admin_sync._JOBS.clear()
    app = FastAPI()
    app.include_router(admin_sync.build_admin_router(lambda: _FakeGraph()))
    return TestClient(app)


def test_sin_credenciales_401(client):
    assert client.get("/api/admin/sync/groups").status_code == 401
    assert client.get("/api/admin/sync/groups", headers=_auth(password="mala")).status_code == 401


def test_sin_variables_503(client, monkeypatch):
    monkeypatch.delenv("ADMIN_SYNC_PASS")
    assert client.get("/api/admin/sync/groups", headers=_auth()).status_code == 503


def test_groups_ok(client):
    r = client.get("/api/admin/sync/groups", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert [g["key"] for g in body["groups"]] == ["imacec", "pib", "pib_regional", "otros"]
    assert body["data_store"]["escribible"] is True


def test_sync_lanza_job_y_bloquea_concurrente(client, monkeypatch):
    release = threading.Event()
    calls = []

    def fake_run_sync(catalog_path, output_dir, *, groups=None, freqs=None, workers=None, on_progress=None,
                      dry_run=False, **_kw):  # rps/force_full/max_requests (PLAN_SYNC_BDE)
        calls.append((groups, freqs, workers))
        on_progress({"phase": "fetch", "done": 1, "total": 2})
        release.wait(5)
        return {"series_error": 0, "cuadros": [], "errores": [], "timings_ms": {"total_ms": 1.0}}

    monkeypatch.setattr(admin_sync, "run_sync", fake_run_sync)

    r = client.post("/api/admin/sync", json={"mode": "segmentada", "groups": ["imacec"]}, headers=_auth())
    assert r.status_code == 202
    job_id = r.json()["id"]

    r2 = client.post("/api/admin/sync", json={"mode": "full"}, headers=_auth())
    assert r2.status_code == 409

    release.set()
    for _ in range(100):
        job = client.get(f"/api/admin/sync/jobs/{job_id}", headers=_auth()).json()
        if job["status"] != "corriendo":
            break
        time.sleep(0.02)
    assert job["status"] == "ok"
    assert calls[0][0] == ["imacec"]
    assert client.get("/api/admin/sync/jobs", headers=_auth()).json()["jobs"][0]["id"] == job_id


def test_sync_segmentada_valida_seleccion(client):
    assert client.post("/api/admin/sync", json={"mode": "segmentada"}, headers=_auth()).status_code == 422
    assert client.post("/api/admin/sync", json={"mode": "segmentada", "groups": ["ipc"]},
                       headers=_auth()).status_code == 422


def test_sync_data_store_solo_lectura_409(client, monkeypatch, tmp_path):
    monkeypatch.setattr(admin_sync, "_DATA_STORE_DIR", tmp_path / "no-existe")
    r = client.post("/api/admin/sync", json={"mode": "full"}, headers=_auth())
    assert r.status_code == 409


def test_validacion_dry_run_con_data_store_solo_lectura(client, monkeypatch, tmp_path):
    """La validación solo lee: funciona aunque el data_store no sea escribible y
    el listado de jobs conserva el resumen de diferencias."""
    monkeypatch.setattr(admin_sync, "_DATA_STORE_DIR", tmp_path / "no-existe")
    calls = []

    def fake_run_sync(catalog_path, output_dir, *, groups=None, freqs=None, workers=None, on_progress=None,
                      dry_run=False, **_kw):  # rps/force_full/max_requests (PLAN_SYNC_BDE)
        calls.append(dry_run)
        return {"series_error": 0, "dry_run": dry_run, "cuadros": [{"cuadro": "x"}], "errores": [],
                "diff_resumen": {"archivos": 1, "sin_datos_nuevos": True}, "timings_ms": {"total_ms": 1.0}}

    monkeypatch.setattr(admin_sync, "run_sync", fake_run_sync)
    r = client.post("/api/admin/sync", json={"mode": "segmentada", "groups": ["imacec"], "dry_run": True},
                    headers=_auth())
    assert r.status_code == 202
    assert r.json()["dry_run"] is True
    job_id = r.json()["id"]
    for _ in range(100):
        job = client.get(f"/api/admin/sync/jobs/{job_id}", headers=_auth()).json()
        if job["status"] != "corriendo":
            break
        time.sleep(0.02)
    assert job["status"] == "ok"
    assert calls == [True]
    listed = client.get("/api/admin/sync/jobs", headers=_auth()).json()["jobs"][0]
    assert listed["report"]["diff_resumen"]["sin_datos_nuevos"] is True
    assert "cuadros" not in listed["report"]


def test_debug_query_desglosa_tiempos(client):
    r = client.post("/api/admin/debug/query", json={"question": "¿Cuánto creció el IMACEC?"}, headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert body["route"] == "data"
    assert body["answer"] == "El IMACEC creció 2%."
    assert [n["name"] for n in body["nodes"]] == ["ingest", "router", "data", "memory"]
    assert body["first_chunk_ms"] is not None
    assert any(p["name"] == "data.search_data_store" for p in body["phases"])
    assert body["notes"]["data.cuadro"]["cuadro_name"] == "IMACEC"
    assert body["suggestions"] == ["¿Y el PIB?", "¿Y el año pasado?"]
    # El colector no queda activo fuera de la request.
    assert debug_timing.active() is None


def _sse_events(response):
    return [json.loads(line[len("data: "):]) for line in response.text.splitlines() if line.startswith("data: ")]


def test_debug_chat_stream_emite_detalle(client):
    body = {
        "message": "¿Cuánto creció el IMACEC?",
        "session_id": "debug-test",
        "conversation_history": [{"role": "user", "content": "hola"}],
    }
    r = client.post("/api/admin/debug/chat", json=body, headers=_auth())
    assert r.status_code == 200
    events = _sse_events(r)
    types = [e["type"] for e in events]
    assert types[-2:] == ["debug_summary", "done"]
    assert "".join(e["content"] for e in events if e["type"] == "chunk") == "El IMACEC creció 2%."
    assert [e["name"] for e in events if e["type"] == "debug_node"] == ["ingest", "router", "data", "memory"]
    summary = events[-2]
    assert summary["route"] == "data"
    assert summary["session_id"] == "debug-test"
    assert summary["notes"]["data.source_url"] == "https://si3.bcentral.cl/x"
    assert summary["suggestions"] == ["¿Y el PIB?", "¿Y el año pasado?"]
    assert any(p["name"] == "data.search_data_store" for p in summary["phases"])
    assert events[-1]["content"] == "El IMACEC creció 2%."


def test_debug_chat_requiere_auth(client):
    assert client.post("/api/admin/debug/chat", json={"message": "x"}).status_code == 401


def test_split_followups():
    text, sug = admin_sync._split_followups("Hola\n\n##FOLLOWUP_START\nsuggestion_1=A\nsuggestion_2=B\n##FOLLOWUP_END")
    assert text == "Hola" and sug == ["A", "B"]
    assert admin_sync._split_followups("Sin bloque") == ("Sin bloque", [])


# ── Modo mantención ────────────────────────────────────────────────────


def test_mantencion_toggle_en_memoria(client):
    assert client.put("/api/admin/maintenance", json={"enabled": True}).status_code == 401
    r = client.put("/api/admin/maintenance", json={"enabled": True, "message": "Volvemos 18:00"}, headers=_auth())
    assert r.status_code == 200
    assert r.json()["enabled"] is True and r.json()["persistido"] is False
    state = client.get("/api/admin/maintenance", headers=_auth()).json()
    assert state["enabled"] is True and state["message"] == "Volvemos 18:00" and state["by"] == "adminpibot"
    client.put("/api/admin/maintenance", json={"enabled": False}, headers=_auth())
    assert admin_sync.get_maintenance()["enabled"] is False


def test_mantencion_persiste_en_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(admin_sync, "_redis", lambda: fake)
    admin_sync.set_maintenance(True, None, "adminpibot")
    assert json.loads(fake.data[admin_sync._MAINTENANCE_KEY])["enabled"] is True
    # Simula un pod nuevo: estado en memoria por defecto, Redis manda.
    monkeypatch.setattr(admin_sync, "_maintenance", {"enabled": False, "message": "", "since": None, "by": None})
    state = admin_sync.get_maintenance(force=True)
    assert state["enabled"] is True
    assert state["message"] == admin_sync._MAINTENANCE_DEFAULT_MSG


def test_debug_chat_funciona_en_mantencion(client):
    admin_sync.set_maintenance(True, None, "adminpibot")
    r = client.post("/api/admin/debug/chat", json={"message": "IMACEC"}, headers=_auth())
    assert _sse_events(r)[-1]["content"] == "El IMACEC creció 2%."


def test_chat_publico_bloqueado_en_mantencion(monkeypatch):
    main = pytest.importorskip("backend.main")

    class _NoGraph:
        def stream(self, *a, **k):
            raise AssertionError("el grafo no debe ejecutarse en mantención")

    monkeypatch.setattr(main, "_get_graph", lambda: _NoGraph())
    api = TestClient(main.app)
    admin_sync.set_maintenance(True, "En mantención", "adminpibot")

    assert api.get("/api/status").json() == {"maintenance": True, "message": "En mantención"}
    events = _sse_events(api.post("/api/chat", json={"message": "IMACEC"}))
    assert events[-1]["type"] == "done" and events[-1]["maintenance"] is True
    assert events[0]["content"] == "En mantención"
    assert api.post("/api/chat/invoke", json={"message": "IMACEC"}).json()["maintenance"] is True

    admin_sync.set_maintenance(False, None, "adminpibot")
    assert api.get("/api/status").json()["maintenance"] is False


# ── Colector de tiempos ────────────────────────────────────────────────


def test_colector_inactivo_no_registra():
    with debug_timing.phase("x"):
        pass
    debug_timing.record("y", 1.0)
    debug_timing.note("z", 1)
    assert debug_timing.active() is None


def test_notas_llegan_desde_un_thread_con_copy_context():
    import contextvars

    ctx = contextvars.copy_context()
    collector = ctx.run(debug_timing.start)
    t = threading.Thread(target=ctx.run, args=(debug_timing.note, "data.cuadro", {"file": "a.json"}))
    t.start()
    t.join()
    assert collector.notes_snapshot() == {"data.cuadro": {"file": "a.json"}}
    assert debug_timing.active() is None


def test_colector_se_propaga_a_nodos_langgraph():
    from langgraph.graph import END, START, StateGraph

    class S(TypedDict, total=False):
        x: int

    def node(state):
        with debug_timing.phase("node.inner"):
            pass
        return {"x": 1}

    builder = StateGraph(S)
    builder.add_node("n", node)
    builder.add_edge(START, "n")
    builder.add_edge("n", END)
    graph = builder.compile()

    result = {}

    def run():
        collector = debug_timing.start()
        list(graph.stream({}, stream_mode=["updates"]))
        result["names"] = [e["name"] for e in collector.snapshot()]

    t = threading.Thread(target=run)
    t.start()
    t.join()
    assert result["names"] == ["node.inner"]


# ── Historial persistente ─────────────────────────────────────────────


def _wait_job(client, job_id):
    for _ in range(200):
        job = client.get(f"/api/admin/sync/jobs/{job_id}", headers=_auth()).json()
        if job["status"] != "corriendo":
            return job
        time.sleep(0.02)
    raise AssertionError("el job no terminó")


def _fake_run_sync_ok(catalog_path, output_dir, *, groups=None, freqs=None, workers=None, on_progress=None,
                      dry_run=False, **_kw):  # rps/force_full/max_requests (PLAN_SYNC_BDE)
    return {"series_error": 0, "dry_run": dry_run, "timings_ms": {"total_ms": 1.0}, "errores": [],
            "cuadros": [{"cuadro": "IMACEC", "source_url": "https://si3.bcentral.cl/cuadro"}],
            "diff_resumen": {"archivos": 1, "sin_datos_nuevos": False}}


def test_historial_sobrevive_reinicio(client, monkeypatch, tmp_path):
    monkeypatch.setattr(admin_sync, "run_sync", _fake_run_sync_ok)
    r = client.post("/api/admin/sync", json={"mode": "segmentada", "groups": ["imacec"], "dry_run": True},
                    headers=_auth())
    job_id = r.json()["id"]
    _wait_job(client, job_id)

    history_file = tmp_path / "_admin" / "sync_history.jsonl"
    assert history_file.is_file()
    assert not list(tmp_path.glob("*.json")), "el historial no debe verse como archivo del data_store"

    admin_sync._JOBS.clear()  # simula un reinicio del backend
    listed = client.get("/api/admin/sync/history", headers=_auth()).json()["jobs"]
    assert [j["id"] for j in listed] == [job_id]
    assert "cuadros" not in listed[0]["report"]

    detail = client.get(f"/api/admin/sync/jobs/{job_id}", headers=_auth()).json()
    assert detail["report"]["cuadros"][0]["source_url"] == "https://si3.bcentral.cl/cuadro"


def test_historial_se_recorta_y_ordena(client, monkeypatch):
    monkeypatch.setattr(admin_sync, "run_sync", _fake_run_sync_ok)
    monkeypatch.setenv("SYNC_HISTORY_MAX", "2")
    ids = []
    for _ in range(3):
        r = client.post("/api/admin/sync", json={"mode": "full", "dry_run": True}, headers=_auth())
        ids.append(r.json()["id"])
        _wait_job(client, ids[-1])
        time.sleep(1.05)  # started_at tiene resolución de segundos
    admin_sync._JOBS.clear()
    listed = [j["id"] for j in client.get("/api/admin/sync/history", headers=_auth()).json()["jobs"]]
    assert listed == [ids[2], ids[1]]


def test_historial_tolera_lineas_corruptas(client, tmp_path):
    path = tmp_path / "_admin" / "sync_history.jsonl"
    path.parent.mkdir()
    path.write_text('{"id": "a1", "started_at": "2026-10-01T00:00:00Z", "report": null}\nno-es-json\n',
                    encoding="utf-8")
    listed = client.get("/api/admin/sync/history", headers=_auth()).json()["jobs"]
    assert [j["id"] for j in listed] == ["a1"]


def test_historial_sin_data_store_queda_en_memoria(client, monkeypatch, tmp_path):
    missing = tmp_path / "no-existe"
    monkeypatch.setattr(admin_sync, "_DATA_STORE_DIR", missing)
    monkeypatch.setattr(admin_sync, "run_sync", _fake_run_sync_ok)
    r = client.post("/api/admin/sync", json={"mode": "full", "dry_run": True}, headers=_auth())
    job = _wait_job(client, r.json()["id"])
    assert job["status"] == "ok"
    assert not missing.exists()
    assert client.get("/api/admin/sync/history", headers=_auth()).json()["jobs"][0]["id"] == job["id"]


def test_historial_requiere_auth(client):
    assert client.get("/api/admin/sync/history").status_code == 401


# ── Reporte de la sesión de debug ─────────────────────────────────────


def test_reporte_debug_xlsx(client):
    import io

    from openpyxl import load_workbook

    r = client.post("/api/admin/debug/chat", json={"message": "¿Cuánto creció el IMACEC?",
                                                   "session_id": "debug-abc"}, headers=_auth())
    summary = [e for e in _sse_events(r) if e["type"] == "debug_summary"][0]
    body = {"session_id": "debug-abc", "items": [
        {"question": "¿Cuánto creció el IMACEC?", "answer": "El IMACEC creció 2%.", "summary": summary},
        {"question": "=1+1", "answer": "", "error": "timeout", "summary": None},
    ]}
    r = client.post("/api/admin/debug/report", json=body, headers=_auth())
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert 'filename="pibot_debug_debug-abc_' in r.headers["content-disposition"]

    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["Resumen", "Tiempos", "Respuestas", "Detalle técnico"]
    ws = wb["Resumen"]
    rows = [row for row in ws.iter_rows(values_only=True)]
    header = rows[4]
    first = dict(zip(header, rows[5]))
    assert first["Ruta"] == "data"
    assert first["Cuadro"] == "IMACEC"
    assert first["Fuente BDE"] == "https://si3.bcentral.cl/x"
    assert first["Preguntas recomendadas"] == "¿Y el PIB?\n¿Y el año pasado?"
    second = dict(zip(header, rows[6]))
    assert second["Pregunta"] == "=1+1" and second["Error"] == "timeout"
    assert ws.cell(row=7, column=2).data_type == "s", "una pregunta con '=' no debe quedar como fórmula"

    tiempos = list(wb["Tiempos"].iter_rows(min_row=2, values_only=True))
    assert {t[2] for t in tiempos} == {"Nodo", "Sub-fase"}
    assert wb["Respuestas"].cell(row=2, column=3).value == "El IMACEC creció 2%."


def test_reporte_debug_valida_y_requiere_auth(client):
    assert client.post("/api/admin/debug/report", json={"session_id": "x", "items": []}).status_code == 401
    assert client.post("/api/admin/debug/report", json={"session_id": "x", "items": []},
                       headers=_auth()).status_code == 422
