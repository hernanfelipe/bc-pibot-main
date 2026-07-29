"""Nodo fallback unificado: atiende TODAS las rutas fuera de flujo del árbol
(chitchat, económica fuera de alcance, ambigua) con guardrails compartidos.
El caso lo determina ``state["route_decision"]`` — el router no publica un
campo aparte. Los prompts por caso viven en orchestrator/llm/system_prompt.py
(build_fallback_message).
"""

from __future__ import annotations

import re
import logging
from typing import Optional

from langgraph.types import StreamWriter

from ..state import (
    AgentState,
    _emit_stream_chunk,
    _ensure_text,
)
from ...llm.system_prompt import build_fallback_message
from .router import (
    ROUTE_AMBIGUOUS,
    ROUTE_CHITCHAT,
    ROUTE_ECON_OOS,
)

logger = logging.getLogger(__name__)

OUT_OF_SCOPE_GUARDRAIL = "Esta IA responde solamente consultas del PIB e IMACEC."

OUT_OF_SCOPE_FALLBACK_SUGGESTION = (
    "¿Te gustaría consultar algún valor del PIB o el IMACEC? Por ejemplo, "
    "puedes preguntar por la variación mensual del IMACEC o la variación "
    "trimestral del PIB en un período específico."
)

# Tokens prohibidos en la sugerencia (defensa contra fugas del LLM).
_OUT_OF_SCOPE_BLOCKLIST_RE = re.compile(
    r"\b("
    r"d[oó]lar(?:es)?|"
    r"euro|"
    r"yuan|"
    r"yen|"
    r"tipo\s+de\s+cambio|"
    r"paridad(?:es)?|"
    r"tpm|"
    r"tasa\s+de\s+pol[ií]tica|"
    r"ipc|"
    r"inflaci[oó]n|"
    r"uf|"
    r"utm|"
    r"bitcoin|cripto|"
    r"presidenta?|"
    r"consejer[oa]s?|"
    r"divisi[oó]n(?:es)?|"
    r"hern[aá]n\s+fern[aá]ndez"
    r")\b",
    re.IGNORECASE,
)

_GUARDRAIL_ECHO_RE = re.compile(
    r"esta\s+ia\s+responde\s+solamente\s+consultas\s+del\s+pib\s+e\s+imacec\.?",
    re.IGNORECASE,
)


def _sanitize_scope_suggestion(text: str) -> str:
    """Sanea la sugerencia generada por el LLM. Retorna '' si debe descartarse."""
    if not text:
        return ""
    cleaned = _ensure_text(text).strip()
    if not cleaned:
        return ""
    # Elimina eco del guardrail.
    cleaned = _GUARDRAIL_ECHO_RE.sub("", cleaned).strip()
    # Colapsa saltos de línea.
    cleaned = re.sub(r"\s*\n\s*", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if not cleaned:
        return ""
    # Rechaza si menciona temas prohibidos.
    if _OUT_OF_SCOPE_BLOCKLIST_RE.search(cleaned):
        return ""
    # Debe mencionar PIB o IMACEC.
    if not re.search(r"\b(pib|imacec)\b", cleaned, re.IGNORECASE):
        return ""
    # Sin markdown / viñetas.
    if cleaned.startswith(("-", "*", "•", "#", "[")):
        return ""
    # Truncado defensivo.
    if len(cleaned) > 320:
        cut = cleaned[:320]
        idx = cut.rfind(".")
        cleaned = (cut[: idx + 1] if idx > 0 else cut).strip()
    return cleaned


# Importes diferidos para evitar ciclo y para entornos sin langchain.
try:
    from langchain.messages import SystemMessage as _ScopeSystemMessage, HumanMessage as _ScopeHumanMessage  # type: ignore
except Exception:  # pragma: no cover
    _ScopeSystemMessage = None  # type: ignore
    _ScopeHumanMessage = None  # type: ignore


# Textos determinísticos de respaldo por caso: se usan cuando el LLM no está
# disponible, falla, o su salida no pasa el sanitizador compartido.
FALLBACK_SAFE_TEXT = (
    "Puedo ayudarte con consultas sobre el PIB y el IMACEC de Chile. Por "
    "ejemplo, puedes preguntarme por la variación mensual del IMACEC o la "
    "variación trimestral del PIB."
)

AMBIGUOUS_SAFE_TEXT = (
    "No me quedó claro qué necesitas. Puedo entregarte un dato del PIB o el "
    "IMACEC, explicarte su metodología o indicarte sus fechas de publicación "
    "— ¿qué prefieres?"
)

_CASE_SAFE_TEXT = {
    ROUTE_CHITCHAT: FALLBACK_SAFE_TEXT,
    ROUTE_ECON_OOS: OUT_OF_SCOPE_FALLBACK_SUGGESTION,
    ROUTE_AMBIGUOUS: AMBIGUOUS_SAFE_TEXT,
}


def _generate_fallback_reply(llm_adapter, question: str, case: str) -> str:
    """Genera la respuesta del caso con UNA invocación directa al chat.

    No pasa por ``_build_messages``: el LLM solo ve el prompt del caso y la
    pregunta — estructuralmente imposible que se filtre historia, facts o
    contexto RAG. Retorna '' si falla o no hay backend.
    """
    if llm_adapter is None:
        return ""
    chat = getattr(llm_adapter, "_chat", None)
    if chat is None or _ScopeSystemMessage is None or _ScopeHumanMessage is None:
        return ""
    try:
        msgs = [
            _ScopeSystemMessage(content=build_fallback_message(case)),
            _ScopeHumanMessage(content=question),
        ]
        out = chat.invoke(msgs)
        text = getattr(out, "content", None) or str(out)
        return _ensure_text(text)
    except Exception:
        logger.exception("[FALLBACK_NODE] Reply generation failed (case=%s)", case)
        return ""


def make_fallback_node(llm_adapter=None):
    """Nodo fallback unificado: todas las rutas fuera de flujo del árbol.

    Comportamiento por ``state["route_decision"]`` (lo escribe el router):
      - chitchat           → saludo cordial + invitación a PIB/IMACEC.
      - econ_out_of_scope  → guardrail fijo (determinista, siempre primero)
                             + sugerencia sanitizada.
      - ambiguous          → clarificación (dato / metodología / calendario).
                             También es el default si la ruta no se reconoce.

    Garantías compartidas:
      - Sin memoria: la generación no recibe historia ni señales del clasificador
        (invocación directa con solo prompt del caso + pregunta).
      - Buffer completo antes de emitir; salida por el sanitizador compartido
        (blocklist, exige PIB/IMACEC, sin markdown, truncado defensivo).
      - Texto seguro determinístico por caso si la generación no sobrevive.
    """

    def fallback_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
        question = state.get("question", "")
        if not question:
            text = "No recibí una pregunta para responder."
            _emit_stream_chunk(text, writer)
            return {"output": text}

        case = str(state.get("route_decision") or "").strip().lower()
        if case not in _CASE_SAFE_TEXT:
            case = ROUTE_AMBIGUOUS

        # Guardrail institucional: solo para económicas fuera de alcance,
        # emitido primero y de forma determinista (no depende del LLM).
        prefix = ""
        if case == ROUTE_ECON_OOS:
            prefix = OUT_OF_SCOPE_GUARDRAIL + "\n\n"
            _emit_stream_chunk(prefix, writer)

        raw = _generate_fallback_reply(llm_adapter, question, case)
        reply = _sanitize_scope_suggestion(raw)
        if not reply:
            reply = _CASE_SAFE_TEXT[case]

        _emit_stream_chunk(reply, writer)
        output = f"{prefix}{reply}"
        logger.info(
            "[FALLBACK_NODE] case=%s | output_len=%d | deterministic=%s",
            case,
            len(output),
            reply == _CASE_SAFE_TEXT[case],
        )
        return {"output": output}

    return fallback_node


__all__ = [
    "make_fallback_node",
    "OUT_OF_SCOPE_GUARDRAIL",
    "OUT_OF_SCOPE_FALLBACK_SUGGESTION",
    "FALLBACK_SAFE_TEXT",
    "AMBIGUOUS_SAFE_TEXT",
]
