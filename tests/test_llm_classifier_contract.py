"""El clasificador LLM debe cumplir el contrato de `/predict`, byte por byte.

La sustitución de JointBERT solo es viable si el proveedor nuevo devuelve
exactamente el mismo shape: todo el pipeline aguas abajo —parseo, normalizador,
las 22 reglas de negocio, selección de cuadro— consume ese dict, no el modelo.
Un campo con el tipo equivocado (p. ej. `macro` como string en vez de entero)
degrada en silencio hacia `fallback`, sin error visible.

Estas pruebas no llaman a ningún LLM: inyectan un cliente falso.
"""
from __future__ import annotations

import json
from typing import Any, Dict

import pytest

from orchestrator.classifier import hybrid as mod
from orchestrator.classifier.hybrid import CALC_MODE_LABELS, CLS_LABELS, CONTEXT_LABELS, ENTITY_KEYS, INTENT_LABELS, REQ_FORM_LABELS, _classification_schema, _slot_tags, predict_with_llm


RESPUESTA_LLM = {
    "macro": 1,
    "intent": "value",
    "context": "standalone",
    "calc_mode": "original",
    "req_form": "latest",
    "activity_cls": "none",
    "region_cls": "specific",
    "investment_cls": "none",
    "entities": {
        "indicator": ["pib"],
        "region": ["región de atacama"],
        "seasonality": [], "frequency": [], "activity": [],
        "investment": [], "price": [], "period": [],
    },
}


class _FakeClient:
    """Imita `client.chat.completions.create(...)` devolviendo un JSON fijo."""

    def __init__(self, payload: Dict[str, Any]):
        self._payload = payload
        self.kwargs: Dict[str, Any] = {}
        self.chat = self  # type: ignore[assignment]
        self.completions = self  # type: ignore[assignment]

    def create(self, **kwargs):
        self.kwargs = kwargs
        content = json.dumps(self._payload, ensure_ascii=False)
        return type("R", (), {
            "choices": [type("C", (), {"message": type("M", (), {"content": content})()})()]
        })()


@pytest.fixture
def fake(monkeypatch):
    client = _FakeClient(RESPUESTA_LLM)
    monkeypatch.setattr(mod, "_client", lambda: client)
    return client


# ---------------------------------------------------------------------------
# Forma del contrato
# ---------------------------------------------------------------------------

def test_shape_identico_al_de_predict(fake):
    out = predict_with_llm("cuál es el pib de la región de atacama")

    assert set(out) == {"text", "routing", "interpretation"}
    assert set(out["routing"]) == {"macro", "intent", "context"}
    interp = out["interpretation"]
    assert set(interp) == {"words", "intents", "slot_tags", "entities"}
    assert set(interp["intents"]) == {
        "calc_mode", "activity", "region", "investment", "req_form"
    }
    for head in out["routing"].values():
        assert "label" in head
    for head in interp["intents"].values():
        assert "label" in head


def test_macro_es_entero(fake):
    """`ingest.py` compara `macro_label in (0, "0", False)`; JointBERT emite int."""
    out = predict_with_llm("cuál es el pib")
    assert isinstance(out["routing"]["macro"]["label"], int)


def test_entidades_son_listas_de_strings(fake):
    out = predict_with_llm("cuál es el pib de la región de atacama")
    for key, values in out["interpretation"]["entities"].items():
        assert key in ENTITY_KEYS
        assert isinstance(values, list)
        assert all(isinstance(v, str) for v in values)


def test_no_emite_entities_normalized(fake):
    """Sería descartado igualmente: `classifier_agent` lo recalcula. Emitirlo
    solo induciría a pensar que el LLM normaliza, que es justo lo que no hace."""
    assert "entities_normalized" not in predict_with_llm("cuál es el pib")["interpretation"]


def test_no_emite_confidence(fake):
    """Se omite a propósito: la guarda aguas abajo es `if conf_raw is not None`,
    así que sin el campo el umbral de 0,65 no se aplica y se respeta la etiqueta."""
    out = predict_with_llm("cuál es el pib")
    assert "confidence" not in out["routing"]["intent"]
    assert "confidence" not in out["interpretation"]["intents"]["calc_mode"]


# ---------------------------------------------------------------------------
# Esquema estricto
# ---------------------------------------------------------------------------

def test_el_esquema_cierra_los_enums():
    """Con `strict: true` los enums los garantiza el decoding: desaparece la
    clase de fallo 'etiqueta inventada -> fallback silencioso'."""
    props = _classification_schema()["properties"]
    assert props["intent"]["enum"] == INTENT_LABELS
    assert props["context"]["enum"] == CONTEXT_LABELS
    assert props["calc_mode"]["enum"] == CALC_MODE_LABELS
    assert props["req_form"]["enum"] == REQ_FORM_LABELS
    assert props["macro"]["enum"] == [0, 1]
    for key in ("activity_cls", "region_cls", "investment_cls"):
        assert props[key]["enum"] == CLS_LABELS


def test_se_pide_structured_output_estricto_y_temperatura_cero(fake):
    predict_with_llm("cuál es el pib")
    rf = fake.kwargs["response_format"]
    assert rf["type"] == "json_schema"
    assert rf["json_schema"]["strict"] is True
    assert fake.kwargs["temperature"] == 0


def test_intent_no_ofrece_etiquetas_que_el_ruteo_no_entiende():
    """`metric_policy` entiende variation/share/contribution, pero el árbol de
    `ingest.py` no: si el modelo las emitiera, caerían en fallback."""
    for prohibida in ("variation", "share", "contribution"):
        assert prohibida not in INTENT_LABELS


# ---------------------------------------------------------------------------
# slot_tags reconstruidas
# ---------------------------------------------------------------------------

def test_slot_tags_marcan_el_indicador():
    """`b-indicator` es la única etiqueta que el pipeline consulta de verdad."""
    words = "cuál es el pib de la región de atacama".split()
    tags = _slot_tags(words, {"indicator": ["pib"], "region": ["región de atacama"]})
    assert len(tags) == len(words)
    assert "B-indicator" in tags
    assert tags[words.index("pib")] == "B-indicator"


def test_slot_tags_alineadas_con_words(fake):
    out = predict_with_llm("cuál es el pib de la región de atacama")
    assert len(out["interpretation"]["slot_tags"]) == len(out["interpretation"]["words"])


# ---------------------------------------------------------------------------
# Selector de backend
# ---------------------------------------------------------------------------

def test_default_sigue_siendo_jointbert(monkeypatch):
    """El cambio es aditivo: sin configurar nada, el comportamiento no cambia."""
    from orchestrator.classifier import classifier_agent as ca

    monkeypatch.delenv("CLASSIFIER_BACKEND", raising=False)
    llamadas = {}
    monkeypatch.setattr(ca, "post_json", lambda url, payload, timeout=None: llamadas.setdefault("url", url) or {"ok": True})

    ca._fetch_prediction("cuál es el pib")
    assert "url" in llamadas, "con el default debe consultarse PREDICT_URL"


def test_backend_llm_no_llama_al_servicio_externo(monkeypatch, fake):
    from orchestrator.classifier import classifier_agent as ca

    monkeypatch.setenv("CLASSIFIER_BACKEND", "llm")

    def _boom(*a, **k):
        raise AssertionError("no debe llamarse a PREDICT_URL con backend=llm")

    monkeypatch.setattr(ca, "post_json", _boom)
    out = ca._fetch_prediction("cuál es el pib")
    assert out["routing"]["intent"]["label"] == "value"


def test_backend_shadow_devuelve_jointbert(monkeypatch, fake):
    """En sombra, JointBERT sigue siendo la autoridad: el LLM solo se registra."""
    from orchestrator.classifier import classifier_agent as ca

    monkeypatch.setenv("CLASSIFIER_BACKEND", "shadow")
    referencia = {"routing": {"intent": {"label": "methodology"}}}
    monkeypatch.setattr(ca, "post_json", lambda *a, **k: referencia)

    assert ca._fetch_prediction("cuál es el pib") is referencia


def test_shadow_no_propaga_fallos_del_llm(monkeypatch):
    """Si el LLM falla en sombra, la respuesta del usuario no debe verse afectada."""
    from orchestrator.classifier import classifier_agent as ca

    monkeypatch.setenv("CLASSIFIER_BACKEND", "shadow")
    referencia = {"routing": {"intent": {"label": "value"}}}
    monkeypatch.setattr(ca, "post_json", lambda *a, **k: referencia)
    monkeypatch.setattr(mod, "_client", lambda: (_ for _ in ()).throw(RuntimeError("sin API key")))

    assert ca._fetch_prediction("cuál es el pib") is referencia
