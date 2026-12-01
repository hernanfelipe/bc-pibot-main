"""R3 — workspace de sesión: "grafica la serie anterior" reutiliza el cuadro previo.

Sin LLM ni clasificador: el intent node corre con classification=None (servicio
caído) y el data node con stream_data_response reemplazado por un doble.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from orchestrator.data import response as response_mod
from orchestrator.graph.nodes import data as data_mod
from orchestrator.graph.nodes import ingest as ingest_mod

DATA_STORE = Path(__file__).resolve().parent.parent / "orchestrator" / "memory" / "data_store"
IMACEC_NAME = "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_M.json"
IMACEC_SERIES = "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"

WORKSPACE = {
    "cuadro_file": IMACEC_NAME,
    "cuadro_name": "IMACEC",
    "frequency": "M",
    "indicator": "imacec",
    "series_ids": [IMACEC_SERIES],
}


@pytest.fixture()
def flag_on(monkeypatch):
    monkeypatch.setattr(config, "CONTEXT_WORKSPACE_ENABLED", True)


def _intent(question, history=None):
    node = ingest_mod.make_intent_node(None, None)
    state = {
        "question": question,
        "session_id": "s-test",
        "classification": None,
        "history": history,
        "entities": [],
        "intent": {},
        "context": {"session_id": "s-test"},
    }
    return node(state)


# ── Detección de referencias ──────────────────────────────────────────


@pytest.mark.parametrize("question", [
    "grafica la serie anterior", "grafícala", "muéstramela desde 2020",
    "compárala con el IMACEC no minero", "la misma serie pero desestacionalizada",
])
def test_detecta_referencias(question):
    assert ingest_mod._is_referential_followup(question)


@pytest.mark.parametrize("question", ["¿Cuánto creció el PIB en 2024?", "hola", "¿y el dólar?"])
def test_no_detecta_preguntas_nuevas(question):
    assert not ingest_mod._is_referential_followup(question)


def test_otro_indicador_nombrado_en_el_texto_no_reusa():
    f = ingest_mod._question_names_other_indicator
    assert f("compárala con el PIB", "imacec") is True
    assert f("graficame la serie anterior", "imacec") is False          # no nombra ninguno
    assert f("grafícalo del PIB desde 2015", "pib") is False            # el mismo indicador
    assert f("grafícalo del PIB", "pib_per_capita") is False            # familia PIB
    assert f("compara el IMACEC con el PIB", "imacec") is False         # incluye el del workspace
    assert f("grafica el ahorro externo", "pib") is True


# ── Intent node ───────────────────────────────────────────────────────


def test_referencia_con_workspace_va_a_data(flag_on):
    out = _intent("grafica la serie anterior", history={"workspace": WORKSPACE})
    assert out["route_decision"] == "data"
    assert out["context"]["reuse_workspace"] is True
    assert out["workspace"]["cuadro_file"] == IMACEC_NAME


def test_sin_workspace_comportamiento_actual(flag_on):
    out = _intent("grafica la serie anterior", history=None)
    assert out["route_decision"] == "fallback"
    assert "workspace" not in out


def test_flag_apagado_comportamiento_actual(monkeypatch):
    monkeypatch.setattr(config, "CONTEXT_WORKSPACE_ENABLED", False)
    out = _intent("grafica la serie anterior", history={"workspace": WORKSPACE})
    assert out["route_decision"] == "fallback"
    assert "context" not in out


def test_blocklist_no_reusa_cuadro(flag_on):
    out = _intent("grafícame el dólar", history={"workspace": WORKSPACE})
    assert out["route_decision"] != "data"


# ── Ingest arrastra el workspace ──────────────────────────────────────


class _FakeMemory:
    def on_user_turn(self, session_id, question):
        return 2

    def get_window_for_llm(self, session_id):
        return [{"role": "user", "content": "¿Cómo va el IMACEC?"}]

    def load_checkpoint(self, session_id):
        return {"checkpoint": {"agent_state": {"question": "¿Cómo va el IMACEC?", "workspace": WORKSPACE}}}


def test_ingest_arrastra_workspace(flag_on):
    out = ingest_mod.make_ingest_node(_FakeMemory())({"question": "grafícala", "session_id": "s-test"})
    assert out["workspace"]["cuadro_file"] == IMACEC_NAME
    assert out["history"]["workspace"]["series_ids"] == [IMACEC_SERIES]


# ── Data node reutiliza el cuadro ─────────────────────────────────────


def test_data_node_reutiliza_cuadro_y_actualiza_workspace(flag_on, monkeypatch):
    if not (DATA_STORE / IMACEC_NAME).is_file():
        pytest.skip("data_store local no disponible")
    seen = {}

    def fake_stream(payload):
        seen["payload"] = payload
        yield "Gráfico listo."
        yield {"workspace_hint": {"series_id": IMACEC_SERIES, "frequency": "M"}}

    def no_search(*args, **kwargs):  # no debe buscar: reutiliza el workspace
        raise AssertionError("search_output_payloads no debía llamarse")

    monkeypatch.setattr(data_mod, "stream_data_response", fake_stream)
    monkeypatch.setattr(data_mod, "search_output_payloads", no_search)
    state = {
        "question": "grafica la serie anterior",
        "session_id": "s-test",
        "context": {"reuse_workspace": True},
        "workspace": dict(WORKSPACE),
        "entities": [{"indicator": "imacec"}],
        "conversation_history": [
            {"role": "user", "content": "¿Cómo va el IMACEC?"},
            {"role": "assistant", "content": "Creció 2%.\n##CSV_DOWNLOAD_START\npath=/tmp/x.xlsx\n##CSV_DOWNLOAD_END"},
        ],
    }
    out = data_mod.make_data_node(None)(state, writer=lambda _e: None)
    assert out["output"] == "Gráfico listo."
    payload = seen["payload"]
    assert payload["observations"]["cuadro_id"].startswith("imacec_volumen")
    assert payload["workspace"]["series_ids"] == [IMACEC_SERIES]
    assert all("CSV_DOWNLOAD" not in h["content"] for h in payload["conversation_history"])
    assert out["workspace"]["cuadro_file"] == IMACEC_NAME
    assert out["workspace"]["series_ids"] == [IMACEC_SERIES]
    assert out["workspace"]["frequency"] == "M"


def test_data_node_flag_apagado_sin_workspace(monkeypatch):
    monkeypatch.setattr(config, "CONTEXT_WORKSPACE_ENABLED", False)
    monkeypatch.setattr(data_mod, "search_output_payloads", lambda *a, **k: [])
    monkeypatch.setattr(data_mod, "handle_no_series", lambda **k: {"output": "sin datos"})
    out = data_mod.make_data_node(None)({"question": "x", "entities": []}, writer=lambda _e: None)
    assert "workspace" not in out


# ── Mensajes al LLM ───────────────────────────────────────────────────


def test_mensajes_serie_activa_e_historial():
    msgs = response_mod._build_workspace_messages({
        "conversation_history": [{"role": "user", "content": "¿Cómo va el IMACEC?"}],
        "workspace": dict(WORKSPACE, period_start="2020-01"),
    })
    text = "\n".join(m["content"] for m in msgs)
    assert "HISTORIAL RECIENTE" in text and "¿Cómo va el IMACEC?" in text
    assert "SERIE ACTIVA" in text and IMACEC_SERIES in text and "2020-01" in text
    assert all(m["role"] == "system" for m in msgs)


def test_mensaje_grafico_activo(monkeypatch):
    monkeypatch.setattr(config, "CHART_TOOLS_ENABLED", True)
    spec = {"chart": {"title": "IMACEC"}, "frequency": "M", "series": [{"series_id": IMACEC_SERIES}]}
    msgs = response_mod._build_workspace_messages({"workspace": dict(WORKSPACE, last_spec=spec)})
    assert any("HAY UN GRÁFICO ACTIVO" in m["content"] and "plot_series" in m["content"] for m in msgs)
    monkeypatch.setattr(config, "CHART_TOOLS_ENABLED", False)
    msgs = response_mod._build_workspace_messages({"workspace": dict(WORKSPACE, last_spec=spec)})
    assert not any("HAY UN GRÁFICO ACTIVO" in m["content"] for m in msgs)


def test_session_snapshot_persiste_workspace():
    from orchestrator.graph.session import _coerce_agent_state, _snapshot_agent_state

    snap = _snapshot_agent_state({"question": "q", "workspace": WORKSPACE})
    assert snap["workspace"]["cuadro_file"] == IMACEC_NAME
    assert _coerce_agent_state(snap)["workspace"]["series_ids"] == [IMACEC_SERIES]
    assert json.dumps(snap, default=str)


# ── El pipeline rellena entidades por defecto en los seguimientos ──────


def test_seguimiento_con_indicador_por_defecto_del_clasificador_reusa_el_workspace(flag_on):
    """Caso real: 'graficame la serie anterior' llega con indicator=imacec/último mes inventados."""
    classification = SimpleNamespace(
        intent="value", context="followup", macro=1, confidence=0.99, intent_raw={},
        predict_raw={"interpretation": {"entities_normalized": {
            "indicator": ["imacec"], "seasonality": ["nsa"], "frequency": ["m"],
            "period": ["2026-10-01", "2026-10-31"]}}},
    )
    pib = {"cuadro_file": IMACEC_NAME, "cuadro_name": "PIB", "frequency": "A", "indicator": "pib", "series_ids": ["X"]}
    node = ingest_mod.make_intent_node(None, None)
    out = node({"question": "graficame la serie anterior", "session_id": "s", "classification": classification,
                "history": {"workspace": pib}, "entities": [], "intent": {}, "context": {}})
    assert out["route_decision"] == "data" and out["context"]["reuse_workspace"] is True


def test_alinear_entidades_con_el_workspace():
    from rules.post_classifier import ResolvedEntities

    ent = ResolvedEntities(indicator_ent="imacec", seasonality_ent="nsa", frequency_ent="m",
                           period_ent=["2026-10-01", "2026-10-31"], activity_ent="grafica",
                           activity_cls="specific", activity_cls_resolved="specific")
    data_mod._align_entities_with_workspace(ent, {"indicator": "pib", "frequency": "A"})
    assert ent.indicator_ent == "pib" and ent.frequency_ent == "a"
    assert ent.period_ent == [] and ent.seasonality_ent is None
    assert ent.activity_ent is None and ent.activity_cls == "none"
    data_mod._align_entities_with_workspace(ent, {"indicator": "imacec", "frequency": "T"})
    assert ent.frequency_ent == "q"


def test_grafico_con_clasificador_dudando_metodologia_reusa_el_workspace(flag_on):
    """'grafícalo' llega como methodology (conf. 0,41) -> rag; el verbo de gráfico manda."""
    classification = SimpleNamespace(
        intent="method", context="followup", macro=1, confidence=0.41, intent_raw={}, predict_raw={},
    )
    node = ingest_mod.make_intent_node(None, None)
    state = {"question": "grafícalo", "session_id": "s", "classification": classification,
             "history": {"workspace": WORKSPACE}, "entities": [], "intent": {}, "context": {}}
    assert node(state)["route_decision"] == "data"


@pytest.mark.parametrize("question, es_grafico", [
    ("grafícalo", True), ("graficame la serie anterior", True), ("plotea el PIB", True), ("visualiza el IMACEC", True),
    ("compárala con la metodología anterior", False), ("¿cómo se calcula el IMACEC?", False),
])
def test_verbo_de_grafico(question, es_grafico):
    assert bool(ingest_mod._CHART_VERB_RE.search(question)) is es_grafico


# ── Seguimientos de valor y frecuencia nombrada ────────────────────────


def _followup_state(question, context="followup", intent="value", macro=1):
    classification = SimpleNamespace(intent=intent, context=context, macro=macro, confidence=0.99,
                                     intent_raw={}, predict_raw={})
    return {"question": question, "session_id": "s", "classification": classification,
            "history": {"workspace": WORKSPACE}, "entities": [], "intent": {}, "context": {}}


@pytest.mark.parametrize("question", ["¿y el trimestre anterior?", "¿y en marzo?", "¿y el año pasado?"])
def test_seguimiento_de_valor_reusa_la_serie_activa(flag_on, question):
    out = ingest_mod.make_intent_node(None, None)(_followup_state(question))
    assert out["route_decision"] == "data" and out["context"]["reuse_workspace"] is True


def test_seguimiento_que_nombra_otro_indicador_no_reusa(flag_on):
    out = ingest_mod.make_intent_node(None, None)(_followup_state("¿y el PIB?"))
    assert out["route_decision"] != "data" or not out.get("context", {}).get("reuse_workspace")


def test_pregunta_independiente_o_fuera_de_dominio_no_reusa(flag_on):
    node = ingest_mod.make_intent_node(None, None)
    standalone = node(_followup_state("¿cuál es la capital de Chile?", context="standalone", intent="other", macro=0))
    assert not standalone.get("context", {}).get("reuse_workspace")
    off_domain_followup = node(_followup_state("¿y la capital de Chile?", macro=0))
    assert not off_domain_followup.get("context", {}).get("reuse_workspace")


def test_seguimiento_sin_workspace_o_con_flag_apagado_igual_que_antes(flag_on, monkeypatch):
    state = _followup_state("¿y el trimestre anterior?")
    state["history"] = None
    assert ingest_mod.make_intent_node(None, None)(state)["route_decision"] != "data"
    monkeypatch.setattr(config, "CONTEXT_WORKSPACE_ENABLED", False)
    out = ingest_mod.make_intent_node(None, None)(_followup_state("¿y el trimestre anterior?"))
    assert out["route_decision"] != "data" and "context" not in out


@pytest.mark.parametrize("values, question, esperada", [
    (["a", "q"], "Grafica la variación anual del PIB trimestral desde 2015", "q"),   # el caso de la captura
    (["a", "m"], "variación anual del IMACEC mensual", "m"),
    (["a", "q"], "¿Cuánto creció el PIB en 2025 anual y trimestral?", "q"),
    (["a", "q"], "variación anual del PIB", "a"),                                    # no nombra otra: primera
    (["a"], "variación trimestral", "a"),                                            # una sola candidata
    (["q"], "PIB trimestral", "q"),
    (None, "PIB", None),
])
def test_frecuencia_nombrada_en_el_texto_manda(values, question, esperada):
    assert data_mod._pick_frequency(values, question) == esperada


# ── Período de la última consulta ──────────────────────────────────────


@pytest.mark.parametrize("args, esperado", [
    ({"period": "2025-08"}, {"period_start": "2025-08", "period_end": "2025-08"}),
    ({"period_start": "2020-01", "period_end": "2024-12"}, {"period_start": "2020-01", "period_end": "2024-12"}),
    ({"period_start": "2020"}, {"period_start": "2020"}),
    ({"last_n": 4}, {}),
    ({}, {}),
])
def test_periodo_consultado_desde_los_args_de_la_tool(args, esperado):
    assert response_mod._period_ctx_from_args(args) == esperado


def test_mensaje_serie_activa_indica_el_periodo_consultado():
    msgs = response_mod._build_workspace_messages({"workspace": dict(WORKSPACE, period_start="2025-08", period_end="2025-08")})
    text = " ".join(m["content"] for m in msgs)
    assert "Período consultado en el turno anterior: 2025-08 a 2025-08" in text
    assert "conserva el año" in text


def test_workspace_toma_el_periodo_de_lo_que_consulto_el_modelo():
    from rules.post_classifier import ResolvedEntities

    ws = data_mod._build_workspace(
        match={"file_path": "/x/" + IMACEC_NAME}, observations={"cuadro_name": "IMACEC", "series": [], "frequency": "M"},
        ent=ResolvedEntities(indicator_ent="imacec"), previous={"period_start": "2020-01", "period_end": "2020-12"},
        last_chart=None, series_hint={"series_id": IMACEC_SERIES, "frequency": "M", "period_start": "2025-09", "period_end": "2025-09"},
    )
    assert (ws["period_start"], ws["period_end"]) == ("2025-09", "2025-09")
    # Sin período nuevo se conserva el del turno anterior
    ws2 = data_mod._build_workspace(
        match={"file_path": "/x/" + IMACEC_NAME}, observations={"cuadro_name": "IMACEC", "series": [], "frequency": "M"},
        ent=ResolvedEntities(indicator_ent="imacec"), previous={"period_start": "2020-01", "period_end": "2020-12"},
        last_chart=None, series_hint={"series_id": IMACEC_SERIES, "frequency": "M"},
    )
    assert (ws2["period_start"], ws2["period_end"]) == ("2020-01", "2020-12")
