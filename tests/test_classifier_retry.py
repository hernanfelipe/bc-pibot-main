"""Reintento del servicio de clasificación ante timeout (arranque en frío del servicio remoto)."""
import pytest

from orchestrator.classifier import classifier_agent as ca


def test_retries_once_after_timeout(monkeypatch):
    calls = []

    def fake_post(url, payload, timeout=10.0):
        calls.append(payload)
        if len(calls) == 1:
            raise TimeoutError("timed out")
        return {"ok": True}

    monkeypatch.setattr(ca, "post_json", fake_post)
    monkeypatch.delenv("PREDICT_RETRIES", raising=False)
    assert ca._post_predict_with_retry("Grafica el IMACEC desde 2020") == {"ok": True}
    assert len(calls) == 2


def test_raises_when_all_attempts_fail(monkeypatch):
    def fake_post(url, payload, timeout=10.0):
        raise TimeoutError("timed out")

    monkeypatch.setattr(ca, "post_json", fake_post)
    monkeypatch.setenv("PREDICT_RETRIES", "1")
    with pytest.raises(TimeoutError):
        ca._post_predict_with_retry("x")


def test_retries_can_be_disabled(monkeypatch):
    calls = []

    def fake_post(url, payload, timeout=10.0):
        calls.append(1)
        raise RuntimeError("down")

    monkeypatch.setattr(ca, "post_json", fake_post)
    monkeypatch.setenv("PREDICT_RETRIES", "0")
    with pytest.raises(RuntimeError):
        ca._post_predict_with_retry("x")
    assert len(calls) == 1
