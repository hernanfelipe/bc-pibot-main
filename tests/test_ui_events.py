"""Canal de eventos UI (patrón eStudio): _emit_ui_event, stream_data_response y SSE.

Sin red ni LLM: el cliente OpenAI y el grafo se reemplazan por dobles.
Con los flags apagados el comportamiento debe ser idéntico al anterior.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
from orchestrator.data import response as response_mod
from orchestrator.graph.state import _emit_ui_event

DATA_STORE = Path(__file__).resolve().parent.parent / "orchestrator" / "memory" / "data_store"
IMACEC_FILE = DATA_STORE / "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_M.json"


# ── Dobles de OpenAI ──────────────────────────────────────────────────


def _chunk(content=None, tool_calls=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])


def _tool_call_chunk(name, arguments, call_id="call_1"):
    fn = SimpleNamespace(name=name, arguments=arguments)
    return _chunk(tool_calls=[SimpleNamespace(index=0, id=call_id, function=fn)])


class FakeOpenAI:
    """1ª llamada: pide una tool; 2ª: responde texto. Guarda los mensajes enviados."""

    script: list = []
    calls: list = []

    def __init__(self, *args, **kwargs):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        FakeOpenAI.calls.append(kwargs)
        idx = len(FakeOpenAI.calls) - 1
        return iter(FakeOpenAI.script[min(idx, len(FakeOpenAI.script) - 1)])


@pytest.fixture()
def fake_openai(monkeypatch):
    FakeOpenAI.calls = []
    FakeOpenAI.script = [
        [_tool_call_chunk("list_series", "{}")],
        [_chunk(content="El IMACEC creció.")],
    ]
    monkeypatch.setattr(response_mod, "_OpenAI", FakeOpenAI)
    monkeypatch.setattr(response_mod, "_get_httpx_client", None)
    return FakeOpenAI


def _payload():
    if not IMACEC_FILE.is_file():
        pytest.skip("data_store local no disponible")
    observations = json.loads(IMACEC_FILE.read_text(encoding="utf-8"))
    return {"question": "¿cómo va el imacec?", "observations": observations, "entities": {}}


# ── _emit_ui_event ────────────────────────────────────────────────────


def test_emit_ui_event_usa_writer():
    sent = []
    _emit_ui_event({"type": "tool", "name": "x"}, sent.append)
    assert sent == [{"ui_event": {"type": "tool", "name": "x"}}]


def test_emit_ui_event_sin_type_no_emite():
    sent = []
    _emit_ui_event({"name": "x"}, sent.append)
    _emit_ui_event("no-dict", sent.append)  # type: ignore[arg-type]
    assert sent == []


# ── stream_data_response ──────────────────────────────────────────────


def test_flags_apagados_solo_texto(fake_openai, monkeypatch):
    monkeypatch.setattr(config, "UI_EVENTS_ENABLED", False)
    chunks = list(response_mod.stream_data_response(_payload()))
    assert chunks and all(isinstance(c, str) for c in chunks)
    assert "El IMACEC creció." in "".join(chunks)


def test_flags_apagados_mismas_tools(fake_openai, monkeypatch):
    monkeypatch.setattr(config, "UI_EVENTS_ENABLED", False)
    monkeypatch.setattr(config, "CHART_TOOLS_ENABLED", False)
    monkeypatch.setattr(config, "INSPECT_VIEW_ENABLED", False)
    list(response_mod.stream_data_response(_payload()))
    from orchestrator.data._tools import TOOLS

    sent_names = [t["function"]["name"] for t in fake_openai.calls[0]["tools"]]
    assert sent_names == [t["function"]["name"] for t in TOOLS]


def test_ui_events_tool_start_end(fake_openai, monkeypatch):
    monkeypatch.setattr(config, "UI_EVENTS_ENABLED", True)
    chunks = list(response_mod.stream_data_response(_payload()))
    events = [c["ui_event"] for c in chunks if isinstance(c, dict)]
    assert [(e["type"], e["name"], e["status"]) for e in events] == [
        ("tool", "list_series", "start"), ("tool", "list_series", "end"),
    ]
    assert events[0]["title"] == "Buscando series"
    assert events[1]["ok"] is True
    # El texto sigue intacto
    assert "El IMACEC creció." in "".join(c for c in chunks if isinstance(c, str))


# ── SSE /api/chat ─────────────────────────────────────────────────────


class _FakeGraph:
    def stream(self, input_state, config=None, stream_mode=None):
        yield ("custom", {"ui_event": {"type": "tool", "name": "list_series", "status": "start", "title": "Buscando series"}})
        yield ("custom", {"stream_chunks": "Hola."})
        yield ("updates", {"data": {"output": "Hola."}})
        yield ("updates", {"memory": {"output": "Hola.\n\n##FOLLOWUP_START\nsuggestion_1=¿Y el PIB?\n"
                                                "suggestion_2=¿Y el año pasado?\n##FOLLOWUP_END"}})


def _sse_events(text):
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


@pytest.fixture()
def chat_client(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from backend import main as main_mod

    monkeypatch.setattr(main_mod, "_graph", _FakeGraph())
    monkeypatch.setattr(main_mod, "get_maintenance", lambda *a, **k: {"enabled": False, "message": ""})
    return TestClient(main_mod.app)


def test_sse_flags_apagados_igual_que_antes(chat_client, monkeypatch):
    monkeypatch.setattr(config, "UI_EVENTS_ENABLED", False)
    events = _sse_events(chat_client.post("/api/chat", json={"message": "hola"}).text)
    assert [e["type"] for e in events] == ["chunk", "done"]
    assert events[-1]["content"] == "Hola."


def test_sse_con_eventos_ui(chat_client, monkeypatch):
    monkeypatch.setattr(config, "UI_EVENTS_ENABLED", True)
    events = _sse_events(chat_client.post("/api/chat", json={"message": "hola"}).text)
    types = [e["type"] for e in events]
    assert types == ["tool", "chunk", "suggestions", "done"]
    assert events[2]["items"] == ["¿Y el PIB?", "¿Y el año pasado?"]
    assert "##FOLLOWUP" not in events[-1]["content"]
