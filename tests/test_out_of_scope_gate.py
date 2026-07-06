"""Tests de los nodos guardrail: scope_block, fallback endurecido y sanitizador.

Con el router de árbol, el bloqueo fuera-de-alcance ya no depende de un
predicado regex sobre el texto: lo decide la cabeza ``scope`` del clasificador
setfit (score < ROUTER_TAU_SCOPE → decision 'out_of_scope'; la política se
testea en tests/test_tree_router.py, y las garantías por-pregunta viven en la
suite de evaluación del repo del modelo).

Aquí se testea la RESPUESTA de los nodos terminales de bloqueo:
  - scope_block: guardrail fijo + sugerencia sanitizada.
  - fallback: sin memoria (history=[] e intent_info=None hacia el LLM),
    salida saneada con el sanitizador compartido, texto seguro determinístico
    cuando la generación falla o se fuga un tema prohibido.
"""

from typing import List

import pytest

from orchestrator.graph.nodes.llm import (
    FALLBACK_SAFE_TEXT,
    OUT_OF_SCOPE_FALLBACK_SUGGESTION,
    OUT_OF_SCOPE_GUARDRAIL,
    _sanitize_scope_suggestion,
    make_fallback_node,
    make_scope_block_node,
)

# Muestra representativa de preguntas que el modelo debe enviar a scope_block
# (la cobertura completa por-pregunta es evaluación del modelo, no del nodo).
SAMPLE_OOS_QUESTIONS: List[str] = [
    "cuál es el valor del dólar observado",
    "cuál es la TPM actual",
    "cuál es el IPC de marzo",
    "cuánto es la inflación",
    "quien es la presidenta del banco central",
]


# ---------------------------------------------------------------------------
# scope_block node
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("question", SAMPLE_OOS_QUESTIONS)
def test_scope_block_node_emits_guardrail_and_suggestion(question: str):
    node = make_scope_block_node(llm_adapter=None)  # forzamos fallback determinístico
    out = node({"question": question})
    assert out["route_decision"] == "out_of_scope"
    assert out["output"].startswith(OUT_OF_SCOPE_GUARDRAIL)
    assert "\n\n" in out["output"]
    body = out["output"].split("\n\n", 1)[1]
    assert ("PIB" in body) or ("IMACEC" in body)
    # Sin tokens prohibidos
    for forbidden in ("dólar", "dolar", "tipo de cambio", "TPM", "IPC", "presidenta"):
        assert forbidden.lower() not in body.lower(), (
            f"Token prohibido '{forbidden}' filtrado en sugerencia: {body!r}"
        )


def test_scope_block_node_uses_fallback_when_no_adapter():
    node = make_scope_block_node(llm_adapter=None)
    out = node({"question": "cuál es el dólar"})
    assert OUT_OF_SCOPE_FALLBACK_SUGGESTION in out["output"]


# ---------------------------------------------------------------------------
# fallback node (endurecido: sin memoria + sanitizado)
# ---------------------------------------------------------------------------


class _RecorderAdapter:
    """Adapter falso que registra los argumentos con que se le invoca."""

    def __init__(self, reply: str = "¡Hola! ¿Te gustaría consultar la variación mensual del IMACEC o la variación trimestral del PIB?"):
        self.calls = []
        self.reply = reply

    def stream(self, question, history=None, intent_info=None):
        self.calls.append(
            {"question": question, "history": history, "intent_info": intent_info}
        )
        yield self.reply


def test_fallback_node_does_not_pass_memory_to_llm():
    """Garantía central: la generación del fallback no ve historia ni facts."""
    adapter = _RecorderAdapter()
    node = make_fallback_node(adapter)
    state = {
        "question": "hola",
        "conversation_history": [
            {"role": "user", "content": "me llamo Pedro y estudio economía"},
            {"role": "assistant", "content": "Hola Pedro"},
        ],
        "intent_info": {"facts": {"nombre": "Pedro"}},
    }
    out = node(state)
    assert len(adapter.calls) == 1
    assert adapter.calls[0]["history"] == []
    assert adapter.calls[0]["intent_info"] is None
    assert out["output"]


def test_fallback_node_accepts_valid_greeting_reply():
    adapter = _RecorderAdapter()
    node = make_fallback_node(adapter)
    out = node({"question": "hola"})
    assert "IMACEC" in out["output"]
    assert out["output"] != FALLBACK_SAFE_TEXT


def test_fallback_node_sanitizes_forbidden_topics():
    """Si el LLM se fuga con un tema prohibido, se reemplaza por el texto seguro."""
    adapter = _RecorderAdapter(reply="El IPC de marzo fue 0,4%. También te puedo contar del PIB.")
    node = make_fallback_node(adapter)
    out = node({"question": "cuál es el ipc"})
    assert out["output"] == FALLBACK_SAFE_TEXT
    assert "ipc" not in out["output"].lower()


def test_fallback_node_rejects_reply_without_scope_anchor():
    """Respuestas que no mencionan PIB/IMACEC se descartan (sanitizador compartido)."""
    adapter = _RecorderAdapter(reply="¡Hola! ¿En qué te puedo ayudar hoy?")
    node = make_fallback_node(adapter)
    out = node({"question": "hola"})
    assert out["output"] == FALLBACK_SAFE_TEXT


def test_fallback_node_uses_safe_text_without_adapter():
    node = make_fallback_node(None)
    out = node({"question": "hola"})
    assert out["output"] == FALLBACK_SAFE_TEXT


def test_fallback_node_uses_safe_text_on_generation_error():
    class _BrokenAdapter:
        def stream(self, question, history=None, intent_info=None):
            raise RuntimeError("boom")

    node = make_fallback_node(_BrokenAdapter())
    out = node({"question": "recomiéndame un libro"})
    assert out["output"] == FALLBACK_SAFE_TEXT


def test_fallback_node_handles_empty_question():
    node = make_fallback_node(None)
    out = node({"question": ""})
    assert out["output"] == "No recibí una pregunta para responder."


def test_fallback_safe_text_is_self_compliant():
    """El texto determinístico debe pasar su propio sanitizador."""
    assert _sanitize_scope_suggestion(FALLBACK_SAFE_TEXT) == FALLBACK_SAFE_TEXT


# ---------------------------------------------------------------------------
# Sanitizador compartido (scope_block + fallback)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected_empty",
    [
        ("", True),
        ("   ", True),
        ("Puedes consultar el dólar y el PIB.", True),  # blocklist
        ("Pregunta por la TPM o el PIB.", True),
        ("Información sobre el IPC.", True),
        ("Texto general sin temas relevantes.", True),  # no menciona PIB/IMACEC
        ("- Pregunta por el PIB.", True),  # markdown bullet
        # Aceptados
        ("Puedes consultar la variación trimestral del PIB.", False),
        ("¿Te interesa el IMACEC mensual o el PIB anual?", False),
        ("Pregunta por el PIB desestacionalizado del último trimestre.", False),
    ],
)
def test_sanitizer_behavior(raw: str, expected_empty: bool):
    out = _sanitize_scope_suggestion(raw)
    if expected_empty:
        assert out == "", f"Debió rechazarse: {raw!r} -> {out!r}"
    else:
        assert out, f"Debió aceptarse: {raw!r}"
        # No tokens prohibidos
        for forbidden in ("dólar", "dolar", "TPM", "IPC", "presidenta"):
            assert forbidden.lower() not in out.lower()


def test_sanitizer_strips_guardrail_echo():
    raw = (
        "Esta IA responde solamente consultas del PIB e IMACEC. "
        "Pregunta por la variación mensual del IMACEC."
    )
    out = _sanitize_scope_suggestion(raw)
    assert out
    assert "Esta IA responde" not in out
    assert "IMACEC" in out


def test_sanitizer_truncates_long_text():
    raw = ("Puedes consultar el PIB. " * 40).strip()
    out = _sanitize_scope_suggestion(raw)
    assert out
    assert len(out) <= 320
