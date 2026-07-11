import types

from orchestrator.graph import agent_graph as ag
from orchestrator.graph.nodes import classify as classify_mod
from orchestrator.graph.nodes import router as router_mod
from orchestrator.classifier.models import (
    ClassificationResult,
    EntitySignals,
    RoutingSignals,
    SeriesSignals,
)


class DummyChunk:
    def __init__(self, text: str):
        delta = types.SimpleNamespace(content=text)
        choice = types.SimpleNamespace(delta=delta)
        self.choices = [choice]


def test_yield_openai_stream_chunks_iterable():
    stream = [DummyChunk("hola "), DummyChunk("mundo")]
    pieces = list(ag._yield_openai_stream_chunks(stream))
    assert pieces == ["hola ", "mundo"]


def test_yield_openai_stream_chunks_non_iterable_with_content():
    message = types.SimpleNamespace(content="completo")
    choice = types.SimpleNamespace(message=message)
    stream = types.SimpleNamespace(choices=[choice])
    assert list(ag._yield_openai_stream_chunks(stream)) == ["completo"]


def test_yield_openai_stream_chunks_non_iterable_no_content():
    class NoIter:
        pass

    assert list(ag._yield_openai_stream_chunks(NoIter())) == []


def test_ingest_node_captures_user_turn_id(monkeypatch):
    class StubMemory:
        def __init__(self):
            self.user_turns = []

        def on_user_turn(self, session_id, message, *, metadata=None):
            self.user_turns.append((session_id, message))
            return 42

        def get_window_for_llm(self, session_id):
            return []

    stub_memory = StubMemory()
    monkeypatch.setattr(ag, "_MEMORY", stub_memory, raising=False)
    state = {"question": "Hola", "history": [], "context": {"session_id": "sess-1"}}
    result = ag.ingest_node(state)
    assert result["user_turn_id"] == 42


def test_classify_node_populates_state(monkeypatch):
    """El nodo classify solo trae la clasificación cruda y el intent_info base."""

    def fake_classify(question):
        return ClassificationResult()

    def fake_build_intent_info(cls):
        return {"intent": "unknown", "score": 0.0}

    monkeypatch.setattr(classify_mod, "classify_question", fake_classify)
    monkeypatch.setattr(classify_mod, "build_intent_info", fake_build_intent_info)

    classify_node = classify_mod.make_classify_node()
    state = {"question": "hola", "history": [], "session_id": "sess-2", "user_turn_id": 99}
    result = classify_node(state)

    assert isinstance(result["classification"], ClassificationResult)
    assert result["intent_info"] == {"intent": "unknown", "score": 0.0}


def test_router_node_routes_with_tree_scores(monkeypatch):
    """El router de árbol lee router_scores (setfit 5 cabezas) y decide la ruta.

    Reemplaza al antiguo test de herencia followup vía intent store: el
    followup quedó pospuesto (fase 2) y el ruteo ahora es lectura pura de
    los scores del clasificador.
    """
    for var in ("ROUTER_TAU_MACRO", "ROUTER_TAU_SCOPE", "ROUTER_TAU_TYPE"):
        monkeypatch.delenv(var, raising=False)

    classification = ClassificationResult(
        routing=RoutingSignals(
            scores={
                "macro": 0.95,
                "scope": 0.9,
                "data": 0.1,
                "metodologia": 0.85,
                "calendario": 0.05,
            }
        ),
        # El router consume el NER crudo: la clasificación llega sin
        # normalizar (la normalización corre en el nodo data).
        series=SeriesSignals(entities=EntitySignals(raw={"indicator": ["pib"]})),
    )

    # Nodo construido directo con su factory (sin deps): evita que
    # ag.router_node dispare _ensure_backends() y exija Postgres/Redis reales.
    router_node = router_mod.make_router_node()
    result = router_node(
        {
            "question": "como se calcula el pib",
            "session_id": "sess-tree",
            "user_turn_id": 5,
            "classification": classification,
            "entities": [],
        }
    )

    assert result["route_decision"] == "rag"
    assert result["intent"]["intent_cls"] == "method"
    assert result["intent"]["macro_cls"] == 1
    assert result["intent"]["context_cls"] == "standalone"
    assert result["entities"][0]["indicator"] == ["pib"]
    assert result["routing_reason"].startswith("metodologia=")
