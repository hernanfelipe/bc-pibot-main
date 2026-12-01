"""Nodo classify: BERT y LLM en paralelo, interruptor y degradación."""
import time

import pytest

from orchestrator import runtime as runtime_settings
from orchestrator.classifier import hybrid as hybrid_classifier
from orchestrator.classifier.hybrid import HybridResult
from orchestrator.graph.nodes import classify as classify_mod


class _Store:
    def record(self, *a, **k):
        pass


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("CLASSIFIER_HYBRID_ENABLED", raising=False)
    runtime_settings._reset_for_tests()
    yield
    runtime_settings._reset_for_tests()


def _node(bert_delay=0.0):
    def classify_fn(question, history):
        time.sleep(bert_delay)
        return None, "h"
    return classify_mod.make_classify_node(_Store(), classify_fn, lambda c: {"intent": None})


def test_off_switch_keeps_current_behavior(monkeypatch):
    called = []
    monkeypatch.setattr(hybrid_classifier, "classify_hybrid_with_status", lambda *a, **k: called.append(1))
    out = _node()({"question": "hola"})
    assert out["hybrid"] is None and not called
    assert set(out) == {"classification", "history_text", "intent_info", "hybrid"}


def test_runs_bert_and_llm_in_parallel(monkeypatch):
    runtime_settings.set_settings(classifier_hybrid=True)

    def slow_llm(question, history, workspace, **kw):
        time.sleep(0.6)
        return HybridResult(datos=1, latency_ms=600.0), "ok"

    monkeypatch.setattr(hybrid_classifier, "classify_hybrid_with_status", slow_llm)
    t0 = time.perf_counter()
    out = _node(bert_delay=0.6)({"question": "pib"})
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0, f"secuencial: {elapsed:.2f}s"
    assert out["hybrid"]["result"]["datos"] == 1
    lat = out["hybrid"]["latency"]
    assert lat["llm_ms"] == 600.0 and lat["bert_ms"] >= 550


def test_llm_failure_degrades_to_bert(monkeypatch):
    runtime_settings.set_settings(classifier_hybrid=True)
    monkeypatch.setattr(hybrid_classifier, "classify_hybrid_with_status", lambda *a, **k: (None, "error"))
    out = _node()({"question": "pib"})
    assert out["hybrid"]["result"] is None and out["history_text"] == "h"
    assert out["hybrid"]["status"] == "error"


def test_settings_without_redis_live_in_memory():
    st = runtime_settings.set_settings(classifier_hybrid=True, user="admin")
    assert st["persistido"] is False and runtime_settings.hybrid_classifier_enabled() is True
    runtime_settings.set_settings(classifier_hybrid=False)
    assert runtime_settings.hybrid_classifier_enabled() is False


def test_env_default(monkeypatch):
    monkeypatch.setenv("CLASSIFIER_HYBRID_ENABLED", "1")
    runtime_settings._reset_for_tests()
    assert runtime_settings.hybrid_classifier_enabled() is True
