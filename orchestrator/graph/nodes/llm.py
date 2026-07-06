"""LLM-based nodes (RAG/fallback) for the PIBot graph."""

from __future__ import annotations

import os
import re
import logging
from typing import List, Optional

from langgraph.types import StreamWriter

from ..state import (
    AgentState,
    _emit_stream_chunk,
    _ensure_text,
)
from ...llm.llm_adapter import (
    CALENDAR_URL,
    CALENDAR_LINK_MD,
    CALENDAR_LINK_LABEL,
)
from ...llm.system_prompt import build_fallback_message
from .router import (
    FALLBACK_CASE_AMBIGUOUS,
    FALLBACK_CASE_CHITCHAT,
    FALLBACK_CASE_ECON_OOS,
)

logger = logging.getLogger(__name__)

_OLD_CALENDAR_URL = "https://www.bcentral.cl/web/banco-central/areas/estadisticas/calendario-de-publicaciones"

# Regex to detect the raw CALENDAR_URL NOT already inside a markdown link
_RAW_URL_RE = re.compile(
    r"(?<!\]\()(?<!\()"           # not preceded by '](' or '('
    + re.escape(CALENDAR_URL)
    + r"(?!\))"                    # not followed by ')'
)


def _fix_calendar_url(text: str) -> str:
    """Replace hallucinated / raw calendar URLs with a clean markdown link."""
    # 1. Replace old hallucinated URL (inside markdown links or raw)
    if _OLD_CALENDAR_URL in text:
        text = text.replace(_OLD_CALENDAR_URL, CALENDAR_URL)

    # 2. Replace any standalone raw CALENDAR_URL with markdown link
    text = _RAW_URL_RE.sub(CALENDAR_LINK_MD, text)
    return text


# Regex for a markdown link whose text contains "calendario"
_CALENDAR_LINK_RE = re.compile(
    r"-?\s*\[([^\]]*calendario[^\]]*)\]\([^\)]+\)\s*\n?",
    re.IGNORECASE,
)

# Matches a sentence or list bullet in the body that references the calendar link.
_BODY_CALENDAR_SENTENCE_RE = re.compile(
    r"(?:(?<=[.!?\n])|^)[^.!?\n]*\[[^\]]*calendario[^\]]*\]\([^)]+\)[^.!?\n]*[.!?]?\s*",
    re.IGNORECASE,
)

_FOOTER_MARKER = "para mayor información"


def _strip_calendar_from_body(text: str) -> str:
    """Remove any sentence/bullet in the body that references the calendar link.

    The calendar reference is always surfaced via the methodology footer instead,
    so we avoid showing it twice.
    """
    marker_pos = text.lower().find(_FOOTER_MARKER)
    if marker_pos < 0:
        body, footer = text, ""
    else:
        body, footer = text[:marker_pos], text[marker_pos:]
    cleaned_body = _BODY_CALENDAR_SENTENCE_RE.sub("", body)
    cleaned_body = re.sub(r"\n{3,}", "\n\n", cleaned_body)
    return cleaned_body + footer


def _dedup_calendar_refs(text: str) -> str:
    """If the calendar link appears both in the body and the footer, remove it from the footer."""
    marker_pos = text.lower().find(_FOOTER_MARKER)
    if marker_pos < 0:
        return text
    body = text[:marker_pos]
    footer = text[marker_pos:]

    # Only deduplicate if body already contains a calendar link
    if not _CALENDAR_LINK_RE.search(body):
        return text

    # Remove calendar-link lines from footer only
    cleaned_footer = _CALENDAR_LINK_RE.sub("", footer)
    return body + cleaned_footer


def _is_generation_error_output(text: str) -> bool:
    normalized = _ensure_text(text).strip().lower()
    return normalized.startswith("(error generando)") or normalized.startswith("tuve un problema generando")


def _has_existing_methodology_footer(output: str, footer: str) -> bool:
    current = _ensure_text(output)
    built_footer = _ensure_text(footer)
    if not current or not built_footer:
        return False

    normalized_current = current.lower()
    if "para mayor información, puedes consultar los documentos disponibles en la web oficial del banco central de chile" in normalized_current:
        return True

    for line in built_footer.splitlines():
        candidate = _ensure_text(line).strip()
        if candidate.startswith("- [") and candidate in current:
            return True
    return False


def _build_methodology_footer(adapter, calendar_intent: bool = False, max_sources: int = 2) -> str:
    if adapter is None or not hasattr(adapter, "get_last_rag_sources"):
        sources: List = []
    else:
        try:
            sources = adapter.get_last_rag_sources()  # type: ignore[attr-defined]
        except Exception:
            sources = []
    if not isinstance(sources, list):
        sources = []

    # If the router flagged calendar intent, the canonical calendar reference
    # must ALWAYS be the first entry in the footer. We strip any retrieved
    # duplicate (regardless of position) and prepend the canonical one, so it
    # is never truncated by `max_sources`.
    if calendar_intent:
        sources = [
            s for s in sources
            if not (
                isinstance(s, dict)
                and CALENDAR_URL in _ensure_text(s.get("link"))
            )
        ]
        sources = [{"docname": CALENDAR_LINK_LABEL, "link": CALENDAR_URL}] + list(sources)

    lines: List[str] = []
    seen: set[tuple[str, str]] = set()
    for item in sources:
        if not isinstance(item, dict):
            continue
        docname = _ensure_text(item.get("docname")).strip()
        link = _ensure_text(item.get("link")).strip()
        if not link:
            continue
        if not docname:
            docname = "documento"
        key = (docname.lower(), link.lower())
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"- [{docname}]({link})")
        if len(lines) >= max_sources:
            break

    if not lines:
        return ""

    return (
        "\n\nPara mayor información, puedes consultar los documentos disponibles en la web oficial del Banco Central de Chile:\n"
        + "\n".join(lines)
    )


def _run_llm(
    state: AgentState,
    adapter,
    *,
    writer: Optional[StreamWriter] = None,
):
    question = state.get("question", "")
    history = state.get("conversation_history") or []
    intent_info = state.get("intent_info")
    if not question:
        text = "No recibí una pregunta para responder."
        _emit_stream_chunk(text, writer)
        return {"output": text}
    if adapter is None:
        text = "No pude inicializar el modelo de lenguaje para esta ruta."
        _emit_stream_chunk(text, writer)
        return {"output": text}
    collected: List[str] = []

    try:
        for chunk in adapter.stream(question, history=history, intent_info=intent_info):
            chunk_text = _ensure_text(chunk)
            if not chunk_text:
                continue
            try:
                if os.getenv("STREAM_CHUNK_LOGS", "0").lower() in {"1", "true", "yes", "on"}:
                    logger.debug("[GRAPH_LLM_CHUNK] %s", chunk_text[:200])
            except Exception:
                pass
            collected.append(chunk_text)
            _emit_stream_chunk(chunk_text, writer)
    except Exception:
        logger.exception("[GRAPH] LLM streaming failed")
        if not collected:
            fallback = "Tuve un problema generando la respuesta."
            collected.append(fallback)
            _emit_stream_chunk(fallback, writer)
        return {"output": "".join(collected)}
    return {"output": "".join(collected)}


def _calendar_intent_from_state(state: AgentState) -> bool:
    if state.get("calendar_intent"):
        return True
    intent_info = state.get("intent_info")
    if isinstance(intent_info, dict) and intent_info.get("calendar_intent"):
        return True
    return False


def make_rag_node(llm_adapter):
    def rag_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
        intent_payload = state.get("intent")
        if isinstance(intent_payload, dict):
            intent = intent_payload.get("intent", "")
        else:
            intent = _ensure_text(intent_payload)
        question = state.get("question", "")
        history = state.get("conversation_history", [])
        session_id = state.get("session_id", "")
        calendar_intent = _calendar_intent_from_state(state)

        logger.info(
            "[RAG_NODE] Iniciando | intent=%s | calendar=%s | question=%s | history_len=%d | session=%s",
            intent,
            calendar_intent,
            question[:100] if question else "(vacío)",
            len(history),
            session_id[:12] if session_id else "(vacío)",
        )

        result = _run_llm(state, llm_adapter, writer=writer)
        current_output = _ensure_text(result.get("output"))
        current_output = _fix_calendar_url(current_output)
        current_output = _strip_calendar_from_body(current_output)
        current_output = _dedup_calendar_refs(current_output)
        result["output"] = current_output
        footer = _build_methodology_footer(llm_adapter, calendar_intent=calendar_intent, max_sources=2)
        if footer and not _is_generation_error_output(current_output) and not _has_existing_methodology_footer(current_output, footer):
            result["output"] = f"{current_output}{footer}"
            _emit_stream_chunk(footer, writer)

        logger.info(
            "[RAG_NODE] Completado | output_len=%d",
            len(result.get("output", "")),
        )
        return result

    return rag_node


# El nodo fallback unificado se define más abajo, después del sanitizador
# compartido y los textos de respaldo (ver sección guardrail).


# ---------------------------------------------------------------------------
# Nodo fallback unificado: atiende TODOS los casos fuera de flujo del árbol
# (chitchat, económica fuera de alcance, ambiguo) con guardrails compartidos.
# Los prompts por caso viven en orchestrator/llm/system_prompt.py
# (build_fallback_message).
# ---------------------------------------------------------------------------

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
    FALLBACK_CASE_CHITCHAT: FALLBACK_SAFE_TEXT,
    FALLBACK_CASE_ECON_OOS: OUT_OF_SCOPE_FALLBACK_SUGGESTION,
    FALLBACK_CASE_AMBIGUOUS: AMBIGUOUS_SAFE_TEXT,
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
    """Nodo fallback unificado: todos los casos fuera de flujo del árbol.

    Comportamiento por ``state["fallback_case"]`` (lo escribe el router):
      - chitchat           → saludo cordial + invitación a PIB/IMACEC.
      - econ_out_of_scope  → guardrail fijo (determinista, siempre primero)
                             + sugerencia sanitizada.
      - ambiguous          → clarificación (dato / metodología / calendario).
                             También es el default si el caso falta.

    Garantías compartidas:
      - Sin memoria: la generación no recibe historia ni intent_info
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

        case = state.get("fallback_case") or FALLBACK_CASE_AMBIGUOUS
        if case not in _CASE_SAFE_TEXT:
            case = FALLBACK_CASE_AMBIGUOUS

        # Guardrail institucional: solo para económicas fuera de alcance,
        # emitido primero y de forma determinista (no depende del LLM).
        prefix = ""
        if case == FALLBACK_CASE_ECON_OOS:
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
    "make_rag_node",
    "make_fallback_node",
    "OUT_OF_SCOPE_GUARDRAIL",
    "OUT_OF_SCOPE_FALLBACK_SUGGESTION",
    "FALLBACK_SAFE_TEXT",
    "AMBIGUOUS_SAFE_TEXT",
]
