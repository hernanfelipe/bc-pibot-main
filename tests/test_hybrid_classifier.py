"""Clasificador híbrido: contrato de la tool, parseo y degradación."""
import json
from types import SimpleNamespace

from orchestrator.classifier import hybrid as hc


def _fake_client(arguments=None, exc=None, capture=None):
    def create(**kwargs):
        if capture is not None:
            capture.update(kwargs)
        if exc:
            raise exc
        call = SimpleNamespace(function=SimpleNamespace(arguments=json.dumps(arguments)))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))])
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


BASE = {
    "metodologia": 0, "datos": 1, "graficar": 0, "analisis": 0, "fuera_de_alcance": 0,
    "informacion_insuficiente": 0, "faltantes": [], "pregunta_reformulada": "", "complejidad": "baja",
    "confianza": 0.9,
    "series": [
        {"indicador": "imacec", "actividad": None, "region": None, "componente": None, "frecuencia": "M",
         "periodo": "último", "medida": "yoy_pct", "referencia_sesion": False},
        {"indicador": "pib", "actividad": None, "region": None, "componente": None, "frecuencia": "T",
         "periodo": "último", "medida": None, "referencia_sesion": False},
    ],
}


def test_schema_is_strict_and_requires_every_property():
    params = hc.TOOL["function"]["parameters"]
    assert hc.TOOL["function"]["strict"] is True
    assert set(params["required"]) == set(params["properties"])
    item = params["properties"]["series"]["items"]
    assert set(item["required"]) == set(item["properties"])
    assert params["additionalProperties"] is False and item["additionalProperties"] is False


def test_forces_the_tool_and_parses_two_series():
    captured = {}
    result = hc.classify_hybrid("últimos valores del IMACEC y el PIB", client=_fake_client(BASE, capture=captured),
                                model="m")
    assert captured["tool_choice"] == {"type": "function", "function": {"name": hc.TOOL_NAME}}
    assert captured["tools"] == [hc.TOOL]
    assert result.datos == 1 and [s["indicador"] for s in result.series] == ["imacec", "pib"]
    assert result.series[1]["frecuencia"] == "T" and result.model == "m"


def test_session_context_includes_history_and_workspace():
    msgs = hc.build_messages("grafícala", [{"role": "user", "content": "PIB trimestral"}],
                             {"cuadro_name": "PIB trimestral", "indicator": "pib", "last_spec": {"x": 1}})
    ctx = msgs[1]["content"]
    assert "HISTORIAL" in ctx and "WORKSPACE" in ctx and '"grafico_activo": true' in ctx


def test_returns_none_when_llm_fails():
    assert hc.classify_hybrid("x", client=_fake_client(exc=TimeoutError("t"))) is None


def test_parse_tolerates_bad_values():
    r = hc.parse_tool_arguments({"datos": "1", "series": [{"indicador": ""}, {"indicador": "pib", "frecuencia": "X"}],
                                 "complejidad": "rara", "confianza": 7})
    assert r.datos == 1 and len(r.series) == 1 and r.series[0]["frecuencia"] is None
    assert r.complejidad == "baja" and r.confianza == 1.0


def test_round_trip_dict():
    r = hc.parse_tool_arguments(BASE, model="m", latency_ms=12.34)
    again = hc.HybridResult.from_dict(r.to_dict())
    assert again.series == r.series and again.latency_ms == 12.3
