import types

from orchestrator.graph import agent_graph as ag
from orchestrator.graph.nodes import classify as classify_mod
from orchestrator.graph.nodes import router as router_mod
from orchestrator.classifier.models import (
    BinaryHeadPrediction,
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


def test_ingest_node_registers_user_turn(monkeypatch):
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
    state = {"question": "Hola", "session_id": "sess-1"}
    result = ag.ingest_node(state)
    assert stub_memory.user_turns == [("sess-1", "Hola")]
    assert result["session_id"] == "sess-1"


def test_classify_node_publishes_only_classification(monkeypatch):
    """El nodo classify trae la clasificación y la normaliza en el mismo paso.

    Publica UNA sola clave: el estado no lleva un campo de status (la
    degradación es observable en la propia clasificación; el detalle va al log
    del nodo).
    """

    def fake_classify(question):
        return ClassificationResult()

    monkeypatch.setattr(classify_mod, "classify_question", fake_classify)

    classify_node = classify_mod.make_classify_node()
    state = {"question": "hola", "session_id": "sess-2"}
    result = classify_node(state)

    assert set(result.keys()) == {"classification"}
    assert isinstance(result["classification"], ClassificationResult)


def test_classify_node_degrades_to_none_when_api_fails(monkeypatch):
    """classify_question falla → classification=None (el router rutea a ambiguous)."""

    def fake_classify(question):
        raise RuntimeError("intent-api caída")

    monkeypatch.setattr(classify_mod, "classify_question", fake_classify)

    classify_node = classify_mod.make_classify_node()
    result = classify_node({"question": "hola"})

    assert result == {"classification": None}


def test_classify_node_leaves_normalized_empty_when_rules_fail(monkeypatch):
    """classify_question OK pero resolve_entities falla.

    Lo que de verdad importa: ``entities.normalized`` queda **vacío**, no a medio
    cocinar. ``resolve_entities`` es atómica: si revienta, el nodo data ve un dict
    vacío (detectable) en vez de uno con ``activity: []``, que sería indistinguible
    de "el usuario no mencionó ninguna actividad". La clasificación sigue siendo
    válida, así que el ruteo no se degrada.
    """

    def fake_classify(question):
        return ClassificationResult()

    def fake_resolve(classification):
        raise RuntimeError("rules boom")

    monkeypatch.setattr(classify_mod, "classify_question", fake_classify)
    monkeypatch.setattr(classify_mod, "resolve_entities", fake_resolve)

    classify_node = classify_mod.make_classify_node()
    result = classify_node({"question": "hola"})

    assert isinstance(result["classification"], ClassificationResult)
    assert result["classification"].series.entities.normalized == {}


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
            macro=BinaryHeadPrediction(p_true=0.95),
            scope=BinaryHeadPrediction(p_true=0.9),
            data=BinaryHeadPrediction(p_true=0.1),
            metodologia=BinaryHeadPrediction(p_true=0.85),
            calendario=BinaryHeadPrediction(p_true=0.05),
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
            "classification": classification,
        }
    )

    assert result == {"route_decision": "rag"}
    assert router_mod.intent_label_for_route(result["route_decision"]) == "method"
