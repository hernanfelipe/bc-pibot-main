"""Verificación end-to-end del grafo con router de árbol (backends stub).

Ejecuta el grafo compilado (ingest → classify → router → terminal → memory)
con un clasificador stub que devuelve router_scores por pregunta, y verifica:
  - ruta correcta por cada rama del árbol (route_decision, 6 valores),
  - el nodo fallback unificado responde según el caso (saludo / guardrail
    econ fuera de alcance / clarificación) y su generación NUNCA ve la
    conversación previa (invocación directa: solo prompt del caso + pregunta),
  - rag con calendario recibe el flag y responde con inyección.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("PREDICT_URL", "http://stub.invalid/predict")
os.environ.setdefault("OPENAI_API_KEY", "sk-stub")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator.classifier.models import (
    BinaryHeadPrediction,
    ClassificationResult,
    EntitySignals,
    RoutingSignals,
    SeriesSignals,
)
import orchestrator.graph.agent_graph as ag
import orchestrator.graph.nodes.classify as classify_mod
from orchestrator.graph.nodes.fallback import FALLBACK_SAFE_TEXT, OUT_OF_SCOPE_GUARDRAIL

# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------

SCORES = {
    "hola": dict(macro=0.04, scope=0.02, data=0.01, metodologia=0.01, calendario=0.01),
    "cuál es el ipc de marzo": dict(macro=0.97, scope=0.06, data=0.88, metodologia=0.05, calendario=0.02),
    "cuánto creció el pib en 2024": dict(macro=0.98, scope=0.96, data=0.95, metodologia=0.04, calendario=0.01),
    "cómo se calcula el imacec": dict(macro=0.97, scope=0.94, data=0.08, metodologia=0.91, calendario=0.03),
    "cuándo se publica el próximo imacec": dict(macro=0.96, scope=0.92, data=0.30, metodologia=0.42, calendario=0.93),
    "dame más detalles": dict(macro=0.72, scope=0.75, data=0.31, metodologia=0.28, calendario=0.05),
}


def _routing_signals(scores):
    if not scores:
        return RoutingSignals()
    return RoutingSignals(
        **{head: BinaryHeadPrediction(p_true=value) for head, value in scores.items()}
    )


def stub_classify(question):
    scores = SCORES.get(question.strip().lower())
    return ClassificationResult(
        routing=_routing_signals(scores),
        series=SeriesSignals(
            entities=EntitySignals(
                raw={"indicator": ["pib"]} if "pib" in question.lower() else {},
            ),
        ),
    )


class FakeMemory:
    saver = None

    def __init__(self):
        self.assistant_turns = []

    def on_user_turn(self, session_id, question):
        return 1

    def get_window_for_llm(self, session_id):
        # Memoria conversacional con datos personales: NO debe llegar al fallback.
        return [
            {"role": "user", "content": "me llamo Pedro y estudio economía"},
            {"role": "assistant", "content": "Hola Pedro"},
        ]

    def load_checkpoint(self, session_id):
        return None

    def save_checkpoint(self, session_id, payload, metadata=None):
        pass

    def on_assistant_turn(self, session_id, output, metadata=None):
        self.assistant_turns.append(output)

    def set_facts(self, session_id, facts):
        pass


class RecorderLLM:
    """Adapter falso del RAG: registra invocaciones y responde por streaming."""

    def __init__(self, mode):
        self.mode = mode
        self.calls = []

    def stream(self, question, history=None, *, intent_label=None, entities=None, calendar_intent=False):
        self.calls.append(
            {
                "question": question,
                "history": history,
                "intent_label": intent_label,
                "entities": entities,
                "calendar_intent": calendar_intent,
            }
        )
        if calendar_intent:
            yield "El próximo IMACEC se publica el 01-06-2026 (según calendario)."
        else:
            yield "El IMACEC se calcula agregando la actividad de los sectores económicos."

    def get_last_rag_sources(self):
        return []


class _FallbackChat:
    """Chat falso del nodo fallback unificado: responde según el caso que
    detecta en el system prompt y registra cada invocación."""

    def __init__(self):
        self.calls = []

    def invoke(self, msgs):
        self.calls.append(list(msgs))
        system_text = str(getattr(msgs[0], "content", msgs[0]))
        if "AMBIGUO" in system_text:
            reply = "¿Buscas un dato del PIB o el IMACEC, su metodología o sus fechas de publicación?"
        elif "FUERA DE ALCANCE" in system_text:
            reply = "¿Te gustaría consultar la variación trimestral del PIB o la variación mensual del IMACEC?"
        else:
            reply = "¡Hola! ¿Te gustaría consultar la variación mensual del IMACEC o la variación trimestral del PIB?"

        class _Out:
            content = reply

        return _Out()


class FallbackLLM:
    """Adapter falso del nodo fallback: solo expone _chat (contrato real)."""

    def __init__(self):
        self._chat = _FallbackChat()


def stub_make_data_node(memory_adapter):
    def data_node(state, *, writer=None):
        return {"output": f"[DATA-STUB] serie resuelta para: {state.get('question')}"}

    return data_node


# ---------------------------------------------------------------------------
# Build graph con stubs
# ---------------------------------------------------------------------------

fake_memory = FakeMemory()
rag_llm = RecorderLLM("rag")
fallback_llm = FallbackLLM()

# Ojo: _ensure_backends interpreta None como "no inicializado" y crearía los
# backends reales (Postgres/Redis). Todos los globals deben ser stubs no-None.
ag._MEMORY = fake_memory
ag._RAG_LLM = rag_llm
ag._FALLBACK_LLM = fallback_llm
# El nodo classify resuelve classify_question en su propio módulo, no en ag.
classify_mod.classify_question = stub_classify
ag.make_data_node = stub_make_data_node

graph = ag.build_graph()

# ---------------------------------------------------------------------------
# Casos canónicos
# ---------------------------------------------------------------------------

# La decisión del árbol se materializa COMPLETA en route_decision: seis rutas
# sobre tres nodos (calendar→rag; chitchat/econ_out_of_scope/ambiguous→fallback).
EXPECTED = {
    "hola": ("chitchat", "¡Hola!"),
    "cuál es el ipc de marzo": ("econ_out_of_scope", "Esta IA responde solamente"),
    "cuánto creció el pib en 2024": ("data", "[DATA-STUB]"),
    "cómo se calcula el imacec": ("rag", "se calcula"),
    "cuándo se publica el próximo imacec": ("calendar", "01-06-2026"),
    "dame más detalles": ("ambiguous", "metodología"),
}


def run(question, session_id):
    """Corre el turno completo y devuelve el estado final."""
    return graph.invoke({"question": question, "session_id": session_id})


failures = []
for question, (expected_route, expected_snippet) in EXPECTED.items():
    result = run(question, f"e2e-{abs(hash(question)) % 1000}")
    route = result.get("route_decision")
    output = result.get("output", "")
    status = "OK " if route == expected_route else "FAIL"
    if route != expected_route:
        failures.append(f"{question!r}: ruta={route} esperada={expected_route}")
    if expected_snippet and expected_snippet not in output:
        failures.append(f"{question!r}: falta {expected_snippet!r} en output: {output[:120]!r}")
        status = "FAIL"
    # El estado solo lleva lo que algún nodo consume: la razón del ruteo (y los
    # scores) quedan en la línea [ROUTER_NODE] PIBOT_TREE_ROUTE del log.
    print(f"[{status}] {question!r:45s} -> {route:<18s} | out={output[:80]!r}")

# --- Garantías del fallback unificado: sin memoria en la generación ---------
# Estructural: cada invocación al chat lleva exactamente 2 mensajes
# (system del caso + pregunta) y jamás contenido de la conversación previa.
memory_leak = False
for msgs in fallback_llm._chat.calls:
    joined = " ".join(str(getattr(m, "content", m)) for m in msgs)
    if len(msgs) != 2 or "Pedro" in joined:
        memory_leak = True
        failures.append(f"fallback filtró memoria o mensajes extra: {len(msgs)} msgs")
print(f"\n[CHECK] fallback invocado {len(fallback_llm._chat.calls)} veces, siempre 2 mensajes (caso+pregunta), sin memoria: {not memory_leak}")

# --- Garantía caso econ_out_of_scope: guardrail fijo primero ----------------
oos_result = run("cuál es el ipc de marzo", "e2e-oos2")
if not oos_result.get("output", "").startswith(OUT_OF_SCOPE_GUARDRAIL):
    failures.append(f"caso econ_out_of_scope sin guardrail: {oos_result.get('output', '')[:100]!r}")
print(f"[CHECK] caso econ_out_of_scope emite guardrail fijo: {oos_result.get('output', '').startswith(OUT_OF_SCOPE_GUARDRAIL)}")
if oos_result.get("route_decision") != "econ_out_of_scope":
    failures.append(f"route_decision inesperada: {oos_result.get('route_decision')!r}")

# --- Garantía rag: recibió historia (a diferencia del fallback) -------------
rag_got_history = any(c["history"] for c in rag_llm.calls)
print(f"[CHECK] rag SÍ recibe historia conversacional: {rag_got_history}")

print()
if failures:
    print("FALLAS:")
    for f in failures:
        print(" -", f)
    sys.exit(1)
print("E2E OK: las 6 ramas del árbol rutean y responden como se espera.")
