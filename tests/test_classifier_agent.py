import types

import pytest

from orchestrator.classifier import classifier_agent as ca
from orchestrator.classifier.models import (
    BinaryHeadPrediction,
    ClassificationResult,
    EntitySignals,
    SeriesSignals,
)
from orchestrator.normalizer import normalize_entities
from orchestrator.rules import resolve_entities


def _classify_steps(result):
    """Lo que corre el nodo classify tras clasificar: traducir + aplicar reglas.

    Es **una sola llamada** a propósito: ``resolve_entities`` es atómica y el
    intermedio (la traducción sin reglas) nunca se publica.
    """
    return resolve_entities(result)


def test_predict_raw_uses_interpretation(monkeypatch):
    predict_response = {
        "text": "top-level",
        "interpretation": {
            "text": "interp-text",
            "words": ["cual", "fue", "el", "imacec"],
            "slot_tags": ["O", "O", "O", "B-indicator"],
            "entities": {"indicator": ["imacec"]},
        },
    }
    def fake_post_json(url, payload, timeout=None):
        return predict_response

    monkeypatch.setattr(ca, "PREDICT_URL", "predict-url")
    monkeypatch.setattr(ca, "post_json", fake_post_json)

    result = ca._classify_via_predict_api("q")

    assert result.predict_raw["text"] == predict_response["text"]
    assert result.predict_raw["interpretation"]["text"] == predict_response["interpretation"]["text"]
    # words/slot_tags ya no son campos del ClassificationResult: viven solo en
    # el payload crudo (predict_raw.interpretation).
    assert result.predict_raw["interpretation"]["words"] == predict_response["interpretation"]["words"]
    assert result.predict_raw["interpretation"]["slot_tags"] == predict_response["interpretation"]["slot_tags"]
    assert result.series.entities.raw["indicator"] == ["imacec"]
    # _classify_via_predict_api solo trae y guarda el payload crudo: entities.normalized
    # queda vacío y predict_raw sin entities_normalized hasta que el nodo classify
    # corra sus pasos (ver graph/nodes/classify.py).
    assert result.series.entities.normalized == {}
    assert "entities_normalized" not in result.predict_raw["interpretation"]

    # La NORMALIZACIÓN por sí sola no inventa la frecuencia: el usuario no la dijo, y
    # eso es una regla de negocio, no una traducción. Se comprueba sobre la función
    # pura, porque el intermedio nunca se publica en la clasificación (ver abajo).
    assert normalize_entities({"indicator": ["imacec"]})["frequency"] == []

    # resolve_entities es ATÓMICA: traduce y aplica las reglas de una. El IMACEC solo
    # se publica mensualmente (N12), así que la frecuencia sale resuelta.
    normalized = resolve_entities(result)

    assert normalized is result.series.entities.normalized
    assert result.series.entities.normalized["indicator"] == ["imacec"]
    assert result.series.entities.normalized["frequency"] == ["m"]
    assert result.predict_raw["interpretation"]["entities_normalized"]["indicator"] == ["imacec"]


def test_resolve_entities_es_atomico_si_las_reglas_fallan(monkeypatch):
    """Si las reglas revientan, ``normalized`` queda **vacío** — nunca a medio cocinar.

    Es la propiedad central de ``resolve_entities``, y la razón de que sea una sola
    llamada. La traducción por sí sola produce una cáscara:

        indicator []   <- "la economia" es generico: no se traduce
        activity  []   <- ni se intenta: su vocabulario depende del indicador FINAL

    Si esa cáscara se publicara y las reglas fallaran, el nodo data buscaría una
    serie con ``activity: []`` — **indistinguible** de "el usuario no mencionó
    ninguna actividad" — y correría con basura sin poder detectarlo. Vacío, en
    cambio, es un estado que sabe manejar.
    """
    import orchestrator.rules.entity_rules as er

    def boom(*args, **kwargs):
        raise RuntimeError("rules boom")

    monkeypatch.setattr(er, "apply_entity_rules", boom)

    result = ClassificationResult(
        series=SeriesSignals(
            entities=EntitySignals(raw={"indicator": ["la economia"], "activity": ["mineria"]})
        )
    )

    with pytest.raises(RuntimeError):
        er.resolve_entities(result)

    # La traducción intermedia NO se publicó en el estado.
    assert result.series.entities.normalized == {}


def test_macro_zero_from_intent_api_is_not_overwritten_by_routing(monkeypatch):
    predict_response = {
        "text": "q",
        "interpretation": {
            "entities_normalized": {"indicator": ["imacec"]},
        },
        "routing": {
            "macro": {"label": 1, "confidence": 0.95},
            "intent": {"label": "value", "confidence": 0.95},
            "context": {"label": "standalone", "confidence": 0.9},
        },
    }
    def fake_post_json(url, payload, timeout=None):
        return predict_response

    monkeypatch.setattr(ca, "PREDICT_URL", "predict-url")
    monkeypatch.setattr(ca, "post_json", fake_post_json)

    result = ca._classify_via_predict_api("q")

    # El bloque routing crudo (incluye entradas legacy intent/context) se
    # preserva en routing.raw; el intent/macro definitivos los deriva el nodo
    # router desde routing.scores.
    assert result.routing.raw["macro"]["label"] == 1
    assert result.routing.raw["intent"]["label"] == "value"


def test_keeps_other_when_intent_api_says_other_even_with_predict_value(monkeypatch):
    predict_response = {
        "text": "q",
        "routing": {
            "macro": {"label": 1, "confidence": 0.97},
            "intent": {"label": "value", "confidence": 0.97},
            "context": {"label": "standalone", "confidence": 0.89},
        },
        "interpretation": {
            "entities_normalized": {
                "indicator": ["imacec"],
                "seasonality": ["sa"],
                "frequency": ["m"],
            },
            "intents": {
                "calc_mode": {"label": "prev_period", "confidence": 0.99},
                "req_form": {"label": "latest", "confidence": 0.88},
            },
        },
    }
    def fake_post_json(url, payload, timeout=None):
        return predict_response

    monkeypatch.setattr(ca, "PREDICT_URL", "predict-url")
    monkeypatch.setattr(ca, "post_json", fake_post_json)

    result = ca._classify_via_predict_api("q")

    assert result.routing.raw["intent"]["label"] == "value"
    assert result.routing.raw["macro"]["label"] == 1
    assert result.series.req_form.label == "latest"
    assert result.series.calc_mode.label == "prev_period"
    # Cada head conserva su propia confianza (antes calc_mode/req_form la perdían).
    assert result.series.calc_mode.confidence == pytest.approx(0.99)
    assert result.series.req_form.confidence == pytest.approx(0.88)


def test_non_value_intent_keeps_empty_indicator_when_frequency_missing(monkeypatch):
    predict_response = {
        "text": "explica metodologia",
        "routing": {
            "macro": {"label": 2, "confidence": 0.97},
            "intent": {"label": "methodology", "confidence": 0.97},
            "context": {"label": "standalone", "confidence": 0.89},
        },
        "interpretation": {
            "entities": {
                "indicator": [],
                "frequency": [],
            },
            "intents": {
                "calc_mode": {"label": "original", "confidence": 0.99},
                "req_form": {"label": "point", "confidence": 0.88},
            },
        },
    }

    def fake_post_json(url, payload, timeout=None):
        return predict_response

    monkeypatch.setattr(ca, "PREDICT_URL", "predict-url")
    monkeypatch.setattr(ca, "post_json", fake_post_json)

    result = ca._classify_via_predict_api("q")

    assert result.routing.raw["intent"]["label"] == "methodology"
    assert result.series.entities.raw["indicator"] == []
    assert result.series.entities.raw["frequency"] == []


# ---------------------------------------------------------------------------
# router_scores: extracción desde el bloque `routing` (API 1.1.0, {label,
# confidence} por cabeza)
# ---------------------------------------------------------------------------


def _predict_with(monkeypatch, predict_response):
    def fake_post_json(url, payload, timeout=None):
        return predict_response

    monkeypatch.setattr(ca, "PREDICT_URL", "predict-url")
    monkeypatch.setattr(ca, "post_json", fake_post_json)
    return ca._classify_via_predict_api("q")


def test_router_scores_from_routing_label_confidence(monkeypatch):
    """Formato API 1.1.0: score = confidence si label==1, si no 1-confidence."""
    result = _predict_with(
        monkeypatch,
        {
            "text": "q",
            "interpretation": {"entities": {}},
            "routing": {
                "macro": {"label": 1, "confidence": 0.96},
                "scope": {"label": 1, "confidence": 0.99},
                "data": {"label": 1, "confidence": 0.9},
                "metodologia": {"label": 0, "confidence": 0.99},
                "calendario": {"label": 0, "confidence": 0.98},
            },
        },
    )
    scores = result.routing.scores
    assert scores["macro"] == pytest.approx(0.96)
    assert scores["scope"] == pytest.approx(0.99)
    assert scores["data"] == pytest.approx(0.9)
    assert scores["metodologia"] == pytest.approx(0.01)
    assert scores["calendario"] == pytest.approx(0.02)


def test_router_scores_confident_negative_scope_stays_low(monkeypatch):
    """Caso dólar: scope label=0 con confianza alta debe dar score BAJO.

    Coercer la confianza cruda (0.9997) pasaría el gate TAU_SCOPE=0.7 y
    mandaría una pregunta fuera de alcance al nodo de datos.
    """
    result = _predict_with(
        monkeypatch,
        {
            "text": "cual es el valor del dolar hoy",
            "interpretation": {"entities": {}},
            "routing": {
                "macro": {"label": 1, "confidence": 0.96},
                "scope": {"label": 0, "confidence": 0.9997},
                "data": {"label": 1, "confidence": 0.9997},
                "metodologia": {"label": 0, "confidence": 0.9998},
                "calendario": {"label": 0, "confidence": 0.9999},
            },
        },
    )
    assert result.routing.scores["scope"] == pytest.approx(0.0003)

    from orchestrator.graph.nodes.router import resolve_tree_route

    decision, _reason, _calendar, label, case = resolve_tree_route(result.routing.scores)
    assert decision == "out_of_scope"
    assert case == "econ_out_of_scope"


def test_router_scores_ignore_legacy_routing_entries(monkeypatch):
    """`routing` legacy trae intent/context con labels string: no son cabezas."""
    result = _predict_with(
        monkeypatch,
        {
            "text": "q",
            "interpretation": {"entities": {}},
            "routing": {
                "macro": {"label": 1, "confidence": 0.95},
                "intent": {"label": "value", "confidence": 0.95},
                "context": {"label": "standalone", "confidence": 0.9},
            },
        },
    )
    assert result.routing.scores == {"macro": pytest.approx(0.95)}


def test_router_scores_absent_when_no_routing_blocks(monkeypatch):
    result = _predict_with(
        monkeypatch,
        {"text": "q", "interpretation": {"entities": {}}},
    )
    assert result.routing.scores is None


def test_routing_signals_keep_head_provenance(monkeypatch):
    """Formato 1.1.0: cada cabeza tipada conserva label/confidence originales
    además del P(clase 1) canónico (antes solo recuperables buceando en raw)."""
    result = _predict_with(
        monkeypatch,
        {
            "text": "cual es el valor del dolar hoy",
            "interpretation": {"entities": {}},
            "routing": {
                "macro": {"label": 1, "confidence": 0.96},
                "scope": {"label": 0, "confidence": 0.9997},
            },
        },
    )
    assert result.routing.macro.p_true == pytest.approx(0.96)
    assert result.routing.scope.p_true == pytest.approx(0.0003)
    assert result.routing.scope.label == 0
    assert result.routing.scope.confidence == pytest.approx(0.9997)
    # Cabeza sin señal en el payload: vacía, y fuera de scores.
    assert result.routing.calendario.p_true is None
    assert "calendario" not in (result.routing.scores or {})


# ---------------------------------------------------------------------------
# BinaryHeadPrediction.from_payload: coerción por-valor de una cabeza binaria
# ---------------------------------------------------------------------------


def test_binary_head_from_float_is_p_true_without_provenance():
    head = BinaryHeadPrediction.from_payload(0.85)
    assert head.p_true == pytest.approx(0.85)
    assert head.label is None
    assert head.confidence is None


def test_binary_head_from_label_confidence_keeps_provenance():
    positive = BinaryHeadPrediction.from_payload({"label": 1, "confidence": 0.96})
    assert positive.p_true == pytest.approx(0.96)
    assert positive.label == 1
    assert positive.confidence == pytest.approx(0.96)

    negative = BinaryHeadPrediction.from_payload({"label": 0, "confidence": 0.9997})
    assert negative.p_true == pytest.approx(0.0003)
    assert negative.label == 0
    assert negative.confidence == pytest.approx(0.9997)


def test_binary_head_from_score_key():
    assert BinaryHeadPrediction.from_payload({"score": 0.42}).p_true == pytest.approx(0.42)


def test_binary_head_label_without_confidence():
    head = BinaryHeadPrediction.from_payload({"label": 1})
    assert head.p_true == pytest.approx(1.0)
    assert head.label == 1


def test_binary_head_bool_payloads_are_guarded():
    # bool es subclase de int: sin las guardas, True pasaría como 1.0.
    assert BinaryHeadPrediction.from_payload(True).p_true is None
    # label bool no cuenta como binario: la confianza se toma directa (sin invertir).
    unlabeled = BinaryHeadPrediction.from_payload({"label": True, "confidence": 0.9})
    assert unlabeled.label is None
    assert unlabeled.p_true == pytest.approx(0.9)
    # confidence bool se descarta; queda el label binario como señal.
    assert BinaryHeadPrediction.from_payload({"label": 1, "confidence": True}).p_true == pytest.approx(1.0)


def test_binary_head_from_garbage_is_empty():
    for payload in (None, "alto", ["x"], {"label": "si"}):
        head = BinaryHeadPrediction.from_payload(payload)
        assert head.p_true is None
        assert head.label is None
        assert head.confidence is None


def test_req_form_point_is_coerced_to_range_when_period_spans_multiple_quarters(monkeypatch):
    predict_response = {
        "text": "pib trimestral 2020",
        "routing": {
            "macro": {"label": 1, "confidence": 0.95},
            "intent": {"label": "value", "confidence": 0.95},
            "context": {"label": "standalone", "confidence": 0.9},
        },
        "interpretation": {
            "entities": {
                "indicator": ["pib"],
                "frequency": ["trimestral"],
                "period": ["2020"],
            },
            "intents": {
                "calc_mode": {"label": "original", "confidence": 0.99},
                "req_form": {"label": "point", "confidence": 0.88},
            },
        },
    }

    def fake_post_json(url, payload, timeout=None):
        return predict_response

    monkeypatch.setattr(ca, "PREDICT_URL", "predict-url")
    monkeypatch.setattr(ca, "post_json", fake_post_json)

    result = ca._classify_via_predict_api("q")

    # Al clasificar se conserva el label crudo de la API; la coerción
    # point→range es una REGLA (necesita el período ya resuelto).
    assert result.series.req_form.label == "point"

    _classify_steps(result)

    assert result.series.req_form.label == "range"
    # La coerción conserva la confianza reportada por el modelo.
    assert result.series.req_form.confidence == pytest.approx(0.88)