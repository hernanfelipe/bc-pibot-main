"""Tests del nodo fallback unificado (3 casos) y su sanitizador compartido.

Con el router de árbol, todos los casos fuera de flujo convergen en UN nodo
(`make_fallback_node`), diferenciado por ``state["fallback_case"]`` que
escribe el router (la política de ruteo se testea en tests/test_tree_router.py;
las garantías por-pregunta viven en la suite de evaluación del modelo setfit):

  - ``chitchat``           (macro<τ)  → saludo + invitación, sin línea dura.
  - ``econ_out_of_scope``  (scope<τ)  → guardrail fijo determinista + sugerencia.
  - ``ambiguous``          (piso tipo / degradación) → clarificación.

Garantía estructural de no-memoria: la generación es una invocación directa
``_chat.invoke([system(case), human(question)])`` — no existe parámetro de
historia; aquí se asserta que el chat recibe exactamente esos 2 mensajes.
"""

from types import SimpleNamespace
from typing import List

import pytest

from orchestrator.graph.nodes.fallback import (
    AMBIGUOUS_SAFE_TEXT,
    FALLBACK_SAFE_TEXT,
    OUT_OF_SCOPE_FALLBACK_SUGGESTION,
    OUT_OF_SCOPE_GUARDRAIL,
    _sanitize_scope_suggestion,
    make_fallback_node,
)

# Muestra representativa de preguntas económicas fuera de alcance (la
# cobertura completa por-pregunta es evaluación del modelo, no del nodo).
SAMPLE_OOS_QUESTIONS: List[str] = [
    "cuál es el valor del dólar observado",
    "cuál es la TPM actual",
    "cuál es el IPC de marzo",
    "cuánto es la inflación",
    "quien es la presidenta del banco central",
]


# ---------------------------------------------------------------------------
# Stubs: adapter falso con _chat.invoke (mismo contrato que LLMAdapter)
# ---------------------------------------------------------------------------


class _FakeChat:
    def __init__(self, reply: str):
        self.reply = reply
        self.calls: List[list] = []

    def invoke(self, msgs):
        self.calls.append(list(msgs))
        return SimpleNamespace(content=self.reply)


class _FakeAdapter:
    def __init__(self, reply: str = "¡Hola! ¿Te gustaría consultar la variación mensual del IMACEC o la variación trimestral del PIB?"):
        self._chat = _FakeChat(reply)


# ---------------------------------------------------------------------------
# Caso econ_out_of_scope (ex scope_block): guardrail fijo + sugerencia
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("question", SAMPLE_OOS_QUESTIONS)
def test_econ_oos_emits_guardrail_and_suggestion(question: str):
    node = make_fallback_node(llm_adapter=None)  # forzamos texto determinístico
    out = node({"question": question, "fallback_case": "econ_out_of_scope"})
    assert out["output"].startswith(OUT_OF_SCOPE_GUARDRAIL)
    assert "\n\n" in out["output"]
    body = out["output"].split("\n\n", 1)[1]
    assert ("PIB" in body) or ("IMACEC" in body)
    # Sin tokens prohibidos
    for forbidden in ("dólar", "dolar", "tipo de cambio", "TPM", "IPC", "presidenta"):
        assert forbidden.lower() not in body.lower(), (
            f"Token prohibido '{forbidden}' filtrado en sugerencia: {body!r}"
        )


def test_econ_oos_uses_deterministic_suggestion_without_adapter():
    node = make_fallback_node(llm_adapter=None)
    out = node({"question": "cuál es el dólar", "fallback_case": "econ_out_of_scope"})
    assert OUT_OF_SCOPE_FALLBACK_SUGGESTION in out["output"]


def test_econ_oos_guardrail_not_dependent_on_llm_reply():
    """La línea dura sale siempre, aunque el LLM se fugue (salida rechazada)."""
    adapter = _FakeAdapter(reply="El dólar cerró en $950 y la TPM está en 5%.")
    node = make_fallback_node(adapter)
    out = node({"question": "cuál es el dólar", "fallback_case": "econ_out_of_scope"})
    assert out["output"].startswith(OUT_OF_SCOPE_GUARDRAIL)
    assert OUT_OF_SCOPE_FALLBACK_SUGGESTION in out["output"]
    assert "dólar" not in out["output"].split("\n\n", 1)[1].lower()


# ---------------------------------------------------------------------------
# Caso chitchat: saludo + invitación (sin línea dura)
# ---------------------------------------------------------------------------


def test_chitchat_accepts_valid_greeting_reply():
    adapter = _FakeAdapter()
    node = make_fallback_node(adapter)
    out = node({"question": "hola", "fallback_case": "chitchat"})
    assert "IMACEC" in out["output"]
    assert not out["output"].startswith(OUT_OF_SCOPE_GUARDRAIL)
    assert out["output"] != FALLBACK_SAFE_TEXT


def test_chitchat_sanitizes_forbidden_topics():
    adapter = _FakeAdapter(reply="El IPC de marzo fue 0,4%. También te puedo contar del PIB.")
    node = make_fallback_node(adapter)
    out = node({"question": "cuál es el ipc", "fallback_case": "chitchat"})
    assert out["output"] == FALLBACK_SAFE_TEXT
    assert "ipc" not in out["output"].lower()


def test_chitchat_rejects_reply_without_scope_anchor():
    adapter = _FakeAdapter(reply="¡Hola! ¿En qué te puedo ayudar hoy?")
    node = make_fallback_node(adapter)
    out = node({"question": "hola", "fallback_case": "chitchat"})
    assert out["output"] == FALLBACK_SAFE_TEXT


def test_chitchat_uses_safe_text_without_adapter():
    node = make_fallback_node(None)
    out = node({"question": "hola", "fallback_case": "chitchat"})
    assert out["output"] == FALLBACK_SAFE_TEXT


# ---------------------------------------------------------------------------
# Caso ambiguous: clarificación (también default y degradación)
# ---------------------------------------------------------------------------


def test_ambiguous_uses_clarification_safe_text_without_adapter():
    node = make_fallback_node(None)
    out = node({"question": "dame más detalles", "fallback_case": "ambiguous"})
    assert out["output"] == AMBIGUOUS_SAFE_TEXT


def test_missing_case_defaults_to_ambiguous():
    node = make_fallback_node(None)
    out = node({"question": "algo raro"})
    assert out["output"] == AMBIGUOUS_SAFE_TEXT


def test_unknown_case_defaults_to_ambiguous():
    node = make_fallback_node(None)
    out = node({"question": "algo raro", "fallback_case": "no-existe"})
    assert out["output"] == AMBIGUOUS_SAFE_TEXT


# ---------------------------------------------------------------------------
# Garantías transversales
# ---------------------------------------------------------------------------


def test_generation_never_sees_conversation_memory():
    """Estructural: el chat recibe exactamente [system(case), human(question)],
    aunque el state traiga historia y facts."""
    adapter = _FakeAdapter()
    node = make_fallback_node(adapter)
    state = {
        "question": "hola",
        "fallback_case": "chitchat",
        "conversation_history": [
            {"role": "user", "content": "me llamo Pedro y estudio economía"},
            {"role": "assistant", "content": "Hola Pedro"},
        ],
        "intent_info": {"facts": {"nombre": "Pedro"}},
    }
    node(state)
    assert len(adapter._chat.calls) == 1
    msgs = adapter._chat.calls[0]
    assert len(msgs) == 2  # solo prompt del caso + pregunta
    joined = " ".join(str(getattr(m, "content", m)) for m in msgs)
    assert "Pedro" not in joined
    assert "hola" in joined  # la pregunta sí llega


def test_generation_error_falls_back_to_safe_text():
    class _BrokenChat:
        def invoke(self, msgs):
            raise RuntimeError("boom")

    adapter = SimpleNamespace(_chat=_BrokenChat())
    node = make_fallback_node(adapter)
    out = node({"question": "recomiéndame un libro", "fallback_case": "chitchat"})
    assert out["output"] == FALLBACK_SAFE_TEXT


def test_handles_empty_question():
    node = make_fallback_node(None)
    out = node({"question": ""})
    assert out["output"] == "No recibí una pregunta para responder."


@pytest.mark.parametrize(
    "safe_text",
    [FALLBACK_SAFE_TEXT, OUT_OF_SCOPE_FALLBACK_SUGGESTION, AMBIGUOUS_SAFE_TEXT],
)
def test_safe_texts_are_self_compliant(safe_text: str):
    """Los textos determinísticos deben pasar su propio sanitizador."""
    assert _sanitize_scope_suggestion(safe_text) == safe_text


# ---------------------------------------------------------------------------
# Sanitizador compartido (todos los casos)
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
