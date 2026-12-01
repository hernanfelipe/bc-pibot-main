"""PLAN_SYNC_BDE: ritmo, reintento ante bloqueo, presupuesto, enmascarado y sonda por cuadro."""
import json
import time

import pytest

from orchestrator.api import bde_client as bc


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("BDE_COOLDOWN_S", "0")
    monkeypatch.setenv("BDE_USER", "persona@correo.cl")
    from orchestrator.graph.nodes import data as data_mod

    monkeypatch.setattr(data_mod, "_DATA_STORE_DIR", tmp_path)
    bc._CACHE.clear()
    yield
    bc.end_run()


def test_mask_hides_user_and_password():
    url = "https://si3.bcentral.cl/x?user=persona%40correo.cl&pass=Secreta1&function=GetSeries"
    out = bc.mask(f"403 Client Error: Forbidden for url: {url}")
    assert "Secreta1" not in out and "persona" not in out and "pass=***" in out and "user=***" in out


def test_rate_limiter_respects_rps():
    lim = bc.RateLimiter(5)
    t0 = time.monotonic()
    for _ in range(6):
        lim.acquire()
    assert time.monotonic() - t0 >= 0.85


def test_block_streak_triggers_cooldown_and_halves_rate(monkeypatch):
    monkeypatch.setenv("BDE_BLOCK_STREAK", "3")
    lim = bc.RateLimiter(4)
    for _ in range(3):
        lim.blocked()
    assert lim.rps == 2.0 and lim.cooldowns == 1


def test_budget_per_run():
    b = bc.RequestBudget(run_max=2, day_max=100)
    b.consume(); b.consume()
    with pytest.raises(bc.BudgetExceeded):
        b.consume()


class _Resp:
    def __init__(self, status, payload=None, headers=None):
        self.status_code = status
        self._payload = payload or {}
        self.headers = headers or {}
        self.text = json.dumps(self._payload) if payload is not None else ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code} Client Error for url: https://x?user=persona%40correo.cl&pass=Secreta1")

    def json(self):
        return self._payload


class _Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, timeout=None):
        self.calls += 1
        return self.responses.pop(0)


def _client(monkeypatch, responses):
    from orchestrator.api import bde_client

    sess = _Session(responses)
    monkeypatch.setattr(bde_client, "_get_session", lambda: sess)
    monkeypatch.setattr(bde_client.time, "sleep", lambda s: None)
    return bde_client.BDEClient(), sess


OK = {"Codigo": 0, "Series": {"Obs": [{"indexDateString": "01-01-2026", "value": "1.0", "statusCode": "OK"}]}}


def test_403_is_retried_then_succeeds(monkeypatch):
    bc.start_run(rps=0)
    client, sess = _client(monkeypatch, [_Resp(403), _Resp(200, OK)])
    obs = client.fetch_series("S1", use_cache=False)
    assert obs and sess.calls == 2
    summary = bc.end_run()
    assert summary["reintentos"] == 1 and summary["bloqueos_403"] == 1


def test_403_exhausted_raises_throttled_without_credentials(monkeypatch):
    monkeypatch.setenv("BDE_THROTTLE_RETRIES", "1")
    bc.start_run(rps=0)
    client, _ = _client(monkeypatch, [_Resp(403), _Resp(403)])
    with pytest.raises(bc.Throttled) as exc:
        client.fetch_series("S1", use_cache=False)
    assert "pass=" not in str(exc.value) and bc.classify_error(str(exc.value)) == "bloqueo"


def test_api_codigo_error_not_retried(monkeypatch):
    bc.start_run(rps=0)
    client, sess = _client(monkeypatch, [_Resp(200, {"Codigo": -50, "Descripcion": "serie no existe"})])
    with pytest.raises(RuntimeError) as exc:
        client.fetch_series("S1", use_cache=False)
    assert sess.calls == 1 and bc.classify_error(str(exc.value)) == "serie_inexistente"


def test_http_error_message_is_masked(monkeypatch):
    bc.start_run(rps=0)
    client, _ = _client(monkeypatch, [_Resp(500)])
    with pytest.raises(RuntimeError) as exc:
        client.fetch_series("S1", use_cache=False)
    assert "Secreta1" not in str(exc.value) and "persona" not in str(exc.value)


def test_cache_avoids_repeated_request(monkeypatch):
    bc.start_run(rps=0)
    client, sess = _client(monkeypatch, [_Resp(200, OK)])
    client.fetch_series("S9")
    client.fetch_series("S9")
    assert sess.calls == 1 and bc.end_run()["desde_cache"] == 1


def test_classify_error_kinds():
    assert bc.classify_error("403 Client Error: Forbidden") == "bloqueo"
    assert bc.classify_error("BDE API error -50: x") == "serie_inexistente"
    assert bc.classify_error("ReadTimeout: timed out") == "timeout"
    assert bc.classify_error("tope de 10 solicitudes por ejecución alcanzado") == "presupuesto"


# ── run_sync: sonda por cuadro, segunda pasada y presupuesto ─────────────

def _catalog(tmp_path):
    cat = {
        "Cuadro A": {"classification": {"indicator": "imacec", "frequency": ["m"]}, "source_url": "u",
                     "series": [{"id": "A1", "short_title": "a1"}, {"id": "A2", "short_title": "a2"}]},
        "Cuadro B": {"classification": {"indicator": "imacec", "frequency": ["m"]}, "source_url": "u",
                     "series": [{"id": "B1", "short_title": "b1"}, {"id": "B2", "short_title": "b2"}]},
    }
    p = tmp_path / "catalog.json"
    p.write_text(json.dumps(cat), encoding="utf-8")
    return p


class _FakeClient:
    def __init__(self, fail_first=()):
        self.calls = []
        self.fail_first = set(fail_first)

    def fetch_series(self, sid, kind="descarga", use_cache=True):
        self.calls.append((sid, kind))
        if sid in self.fail_first:
            self.fail_first.discard(sid)
            raise bc.Throttled("Bloqueo temporal de la API BDE (HTTP 403) tras 3 reintentos")
        return [{"date": f"01-{m:02d}-2026", "value": float(m)} for m in range(1, 7)]


def test_probe_skips_unchanged_cuadros(tmp_path, monkeypatch):
    from orchestrator.catalog import ingest_series as ing

    cat = _catalog(tmp_path)
    out = tmp_path / "store"
    first = ing.run_sync(str(cat), str(out), client=_FakeClient(), rps=0)
    assert first["cuadros_escritos"] == 2
    fake = _FakeClient()
    second = ing.run_sync(str(cat), str(out), client=fake, rps=0, dry_run=True)
    kinds = [k for _, k in fake.calls]
    assert kinds.count("sonda") == 2 and "descarga" not in kinds      # 2 solicitudes en vez de 4
    assert second["cuadros_sin_cambios"] == 2 and second["solicitudes"]["evitadas_por_sonda"] == 2
    forced = _FakeClient()
    ing.run_sync(str(cat), str(out), client=forced, rps=0, dry_run=True, force_full=True)
    assert len(forced.calls) == 4


def test_second_pass_recovers_blocked_series(tmp_path):
    from orchestrator.catalog import ingest_series as ing

    cat = _catalog(tmp_path)
    rep = ing.run_sync(str(cat), str(tmp_path / "s"), client=_FakeClient(fail_first={"A2"}), rps=0)
    assert rep["series_error"] == 0 and rep["cuadros_escritos"] == 2


def test_errors_in_report_are_masked_and_summarized(tmp_path):
    from orchestrator.catalog import ingest_series as ing

    class Bad(_FakeClient):
        def fetch_series(self, sid, kind="descarga", use_cache=True):
            raise RuntimeError("BDE API error -50: https://x?user=persona%40correo.cl&pass=Secreta1")

    rep = ing.run_sync(str(_catalog(tmp_path)), str(tmp_path / "s2"), client=Bad(), rps=0, dry_run=True)
    assert all("Secreta1" not in e["error"] and "persona" not in e["error"] for e in rep["errores"])
    assert rep["errores_resumen"][0]["tipo"] == "serie_inexistente"


def test_scrub_history_masks_saved_credentials(tmp_path, monkeypatch):
    from backend import admin_sync

    hist = tmp_path / "hist.jsonl"
    hist.write_text(json.dumps({"id": "x", "error": "url?user=persona%40correo.cl&pass=Secreta1"}) + "\n", encoding="utf-8")
    monkeypatch.setenv("SYNC_HISTORY_PATH", str(hist))
    assert admin_sync.scrub_history_credentials() == 1
    text = hist.read_text(encoding="utf-8")
    assert "Secreta1" not in text and "persona" not in text


def test_probe_downloads_cuadro_when_catalog_has_series_missing_in_file(tmp_path):
    """Código corregido o serie nueva en el catálogo: la sonda no puede marcar el cuadro 'sin cambios'."""
    from orchestrator.catalog import ingest_series as ing

    cat = _catalog(tmp_path)
    out = tmp_path / "store"
    ing.run_sync(str(cat), str(out), client=_FakeClient(), rps=0)
    data = json.loads(cat.read_text(encoding="utf-8"))
    data["Cuadro A"]["series"].append({"id": "A3", "short_title": "a3"})
    cat.write_text(json.dumps(data), encoding="utf-8")
    fake = _FakeClient()
    rep = ing.run_sync(str(cat), str(out), client=fake, rps=0, dry_run=True)
    fetched = {sid for sid, k in fake.calls if k == "descarga"}
    assert {"A2", "A3"} <= fetched and not fetched & {"B1", "B2"}
    assert rep["cuadros_sin_cambios"] == 1
