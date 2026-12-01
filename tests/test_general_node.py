"""R5 — nodo general: toda pregunta fuera de PIB/IMACEC recibe respuesta natural.

Sin LLM: el adapter se reemplaza por un doble. Con GENERAL_NODE_ENABLED=0 el
ruteo es el de antes (scope_block / fallback).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import config
from orchestrator.graph.agent_graph import _route_from_router
from orchestrator.graph.nodes import ingest as ingest_mod
from orchestrator.graph.nodes.llm import make_general_node
from orchestrator.llm.llm_adapter import GENERAL_MODE_PROMPT, _build_system_prompt


def _intent(question, classification=None, history=None):
    node = ingest_mod.make_intent_node(None, None)
    return node({
        "question": question,
        "session_id": "s-general",
        "classification": classification,
        "history": history,
        "entities": [],
        "intent": {},
        "context": {},
    })


def _cls(intent="other", context="standalone", macro=0):
    return SimpleNamespace(intent=intent, context=context, macro=macro, confidence=0.9,
                           intent_raw={}, predict_raw={})


@pytest.fixture()
def general_on(monkeypatch):
    monkeypatch.setattr(config, "GENERAL_NODE_ENABLED", True)


@pytest.fixture()
def general_off(monkeypatch):
    monkeypatch.setattr(config, "GENERAL_NODE_ENABLED", False)


def test_saludo_va_a_general(general_on):
    assert _intent("hola")["route_decision"] == "general"
    assert _intent("hola", classification=_cls())["route_decision"] == "general"


def test_blocklist_va_a_general(general_on):
    # Decisión del usuario: también los temas de la blocklist reciben respuesta natural.
    assert _intent("¿cuánto está el dólar hoy?")["route_decision"] == "general"


def test_fuera_de_dominio_con_clasificador(general_on):
    assert _intent("dame una receta de pan amasado", classification=_cls())["route_decision"] == "general"


def test_followup_ambiguo_con_clasificador_caido_sigue_en_fallback(general_on):
    # Puede ser de dominio ("¿y en marzo?"): no se le responde como fuera de alcance.
    assert _intent("¿y en marzo?")["route_decision"] == "fallback"


def test_flag_apagado_comportamiento_actual(general_off):
    assert _intent("¿cuánto está el dólar hoy?")["route_decision"] == "out_of_scope"
    assert _intent("hola")["route_decision"] == "fallback"


def test_referencia_al_workspace_gana_a_general(general_on, monkeypatch):
    monkeypatch.setattr(config, "CONTEXT_WORKSPACE_ENABLED", True)
    ws = {"cuadro_file": "imacec.json", "series_ids": ["X"], "indicator": "imacec"}
    out = _intent("grafícala", classification=_cls(), history={"workspace": ws})
    assert out["route_decision"] == "data"


def test_router_acepta_general():
    assert _route_from_router({"route_decision": "general"}) == "general"
    assert _route_from_router({"route_decision": "greeting"}) == "fallback"


class _FakeAdapter:
    def __init__(self):
        self.calls = []

    def stream(self, question, history=None, intent_info=None):
        self.calls.append({"question": question, "history": history})
        yield "¡Hola! "
        yield "Puedo ayudarte con el PIB y el IMACEC."


def test_nodo_general_responde_con_historial():
    adapter = _FakeAdapter()
    sent = []
    out = make_general_node(adapter)(
        {"question": "hola", "conversation_history": [{"role": "user", "content": "previo"}]},
        writer=sent.append,
    )
    assert out["output"] == "¡Hola! Puedo ayudarte con el PIB y el IMACEC."
    assert out["route_decision"] == "general"
    assert adapter.calls[0]["history"] == [{"role": "user", "content": "previo"}]
    assert [s["stream_chunks"] for s in sent] == ["¡Hola! ", "Puedo ayudarte con el PIB y el IMACEC."]


def test_prompt_general_sin_cifras_ni_rechazo():
    prompt = _build_system_prompt("general")
    assert prompt == GENERAL_MODE_PROMPT
    assert "No inventes cifras" in prompt
    assert "NO entregues valores" in prompt
    assert "si3.bcentral.cl" in prompt
    assert "Esta IA responde solamente" not in prompt
