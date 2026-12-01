"""LLM-based nodes (RAG/fallback) for the PIBot graph."""

from __future__ import annotations

import os
import re
import logging
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from langgraph.types import StreamWriter

from ..state import (
    AgentState,
    _emit_stream_chunk,
    _emit_ui_event,
    _ensure_text,
)
from ...llm.llm_adapter import (
    CALENDAR_URL,
    CALENDAR_LINK_MD,
    CALENDAR_LINK_LABEL,
    _is_calendar_question,
)
from rules.post_classifier import _build_history_answer, _build_projection_answer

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

# Cuántos documentos cita el footer de metodología. Se bajó de 2 a 1: las
# fuentes llegan ordenadas por similitud, así que la primera es la relevante y
# la segunda solía añadir ruido (p.ej. "qué es el IMACEC" citaba además la nota
# técnica del IMACEC). Configurable por ambiente para poder revertirlo sin
# reconstruir la imagen.
_FOOTER_MAX_SOURCES = max(1, int(os.getenv("RAG_FOOTER_MAX_SOURCES", "1")))

# Detecta si la respuesta YA entrega una referencia (markdown link o URL cruda).
# Si el cuerpo ya cita un cuadro/enlace, NO se agrega el bloque
# "Para mayor información…": se prioriza el enlace entregado por la respuesta
# y se evita la doble referencia.
_CONTAINS_LINK_RE = re.compile(r"\[[^\]]+\]\(https?://[^)]+\)|https?://\S+", re.IGNORECASE)


def _contains_link(text: str) -> bool:
    """True si el texto ya contiene un enlace (markdown o URL cruda)."""
    return bool(_CONTAINS_LINK_RE.search(_ensure_text(text)))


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


def _build_methodology_footer(adapter, question: str = "", max_sources: int = 1) -> str:
    if adapter is None or not hasattr(adapter, "get_last_rag_sources"):
        sources: List = []
    else:
        try:
            sources = adapter.get_last_rag_sources()  # type: ignore[attr-defined]
        except Exception:
            sources = []
    if not isinstance(sources, list):
        sources = []

    # If the user asked about the calendar, the canonical calendar reference
    # must ALWAYS be the first entry in the footer. We strip any retrieved
    # duplicate (regardless of position) and prepend the canonical one, so it
    # is never truncated by `max_sources`.
    # `_is_calendar_question` excluye el EFECTO calendario: esas consultas son
    # metodológicas y deben citar sus propias fuentes, no el calendario de
    # publicaciones (que además ocuparía 1 de los 2 slots del footer).
    if question and _is_calendar_question(question):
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
    _registro = (((state.get("hybrid") or {}).get("result") or {}).get("registro"))
    if _registro == "simple":
        intent_info = {**(intent_info if isinstance(intent_info, dict) else {}), "registro": "simple"}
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


def _rag_trace(question: str, answer: str, adapter: Any, session_id: Optional[str],
               writer: Optional[StreamWriter]) -> Optional[Dict[str, Any]]:
    """Traza RAG de la respuesta + evento UI 'sources'. Nunca lanza."""
    try:
        from orchestrator.rag import admin as retrieval_trace

        if not retrieval_trace.enabled() or adapter is None or not hasattr(adapter, "get_last_rag_docs"):
            return None
        docs = adapter.get_last_rag_docs()
        if not docs or _is_generation_error_output(answer):
            return None
        trace = retrieval_trace.build_trace(question, answer, docs, session_id=session_id, route="rag")
        if trace:
            _emit_ui_event(retrieval_trace.ui_event(trace), writer)
        return trace
    except Exception:  # noqa: BLE001
        logger.warning("[RAG_NODE] traza RAG no disponible", exc_info=True)
        return None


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

        logger.info(
            "[RAG_NODE] Iniciando | intent=%s | question=%s | history_len=%d | session=%s",
            intent,
            question[:100] if question else "(vacío)",
            len(history),
            session_id[:12] if session_id else "(vacío)",
        )

        # Respuesta determinista de HISTORIA (Rule19): "¿desde cuándo se publica
        # el PIB?", "¿cuál es el PIB más antiguo?", "¿qué compilaciones de
        # referencia existen?". Se responde sin invocar al LLM y con UN solo
        # enlace al cuadro de la BDE (sin footer ⇒ sin doble referencia).
        history_answer = _build_history_answer(question)
        if history_answer:
            logger.info("[RAG_NODE] Respuesta determinista de historia (Rule19)")
            _emit_stream_chunk(history_answer, writer)
            return {"output": history_answer}

        # Respuesta determinista de PROYECCIONES (Rule22): el BCCh no publica
        # proyecciones en la BDE, se derivan al IPoM. Igual que Rule19: sin
        # llamar al LLM y con UN solo enlace (el return temprano evita el
        # footer de metodología).
        projection_answer = _build_projection_answer(question)
        if projection_answer:
            logger.info("[RAG_NODE] Respuesta determinista de proyecciones (Rule22)")
            _emit_stream_chunk(projection_answer, writer)
            return {"output": projection_answer}

        result = _run_llm(state, llm_adapter, writer=writer)
        current_output = _ensure_text(result.get("output"))
        current_output = _fix_calendar_url(current_output)
        current_output = _strip_calendar_from_body(current_output)
        current_output = _dedup_calendar_refs(current_output)
        result["output"] = current_output
        # Cita por respaldo (PLAN_RAG_DETALLE): el pie cita el documento que respalda la respuesta, no el primero
        # recuperado; el detalle (fragmentos con puntaje) viaja como evento "sources".
        footer_adapter = llm_adapter
        trace = _rag_trace(question, current_output, llm_adapter, session_id, writer)
        if trace and trace.get("citas"):
            from orchestrator.rag.admin import footer_sources

            _sources = footer_sources(trace)
            footer_adapter = SimpleNamespace(get_last_rag_sources=lambda: _sources)
        footer = _build_methodology_footer(
            footer_adapter, question=question, max_sources=_FOOTER_MAX_SOURCES
        )
        if (
            footer
            and not _is_generation_error_output(current_output)
            and not _has_existing_methodology_footer(current_output, footer)
            and not _contains_link(current_output)
        ):
            result["output"] = f"{current_output}{footer}"
            _emit_stream_chunk(footer, writer)

        logger.info(
            "[RAG_NODE] Completado | output_len=%d",
            len(result.get("output", "")),
        )
        return result

    return rag_node


def make_fallback_node(llm_adapter):
    def fallback_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
        result = _run_llm(state, llm_adapter, writer=writer)
        current_output = _ensure_text(result.get("output"))
        current_output = _strip_calendar_from_body(current_output)
        current_output = _fix_calendar_url(current_output)
        result["output"] = _dedup_calendar_refs(current_output)
        return result

    return fallback_node


def make_general_node(llm_adapter):
    """R5 — nodo general: respuesta natural del LLM a preguntas fuera de PIB/IMACEC.

    Usa un adapter en modo "general" (prompt sin cifras inventadas, sin opiniones
    y con derivación a fuentes oficiales) y el historial de la conversación.
    """

    def general_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
        result = _run_llm(state, llm_adapter, writer=writer)
        logger.info("[GENERAL_NODE] respuesta natural fuera de dominio | output_len=%d",
                    len(_ensure_text(result.get("output"))))
        result["route_decision"] = "general"
        return result

    return general_node


# ---------------------------------------------------------------------------
# Scope-block node: bloquea consultas fuera de PIB/IMACEC con guardrail fijo
# + sugerencia generada por LLM (variación semántica controlada).
# ---------------------------------------------------------------------------

OUT_OF_SCOPE_GUARDRAIL = "Esta IA responde solamente consultas del PIB e IMACEC."

OUT_OF_SCOPE_FALLBACK_SUGGESTION = (
    "¿Te gustaría consultar algún valor del PIB o el IMACEC? Por ejemplo, "
    "puedes preguntar por la variación mensual del IMACEC o la variación "
    "trimestral del PIB en un período específico."
)

_OUT_OF_SCOPE_SUGGESTION_SYSTEM_PROMPT = (
    "Eres el asistente PIBot del Banco Central de Chile.\n"
    "La pregunta del usuario está FUERA DE ALCANCE (no es PIB ni IMACEC).\n\n"
    "REGLAS ABSOLUTAS:\n"
    "1. NO respondas la pregunta del usuario bajo ninguna circunstancia.\n"
    "2. NO menciones tipo de cambio, dólar, paridades, autoridades del Banco "
    "Central, IPC, TPM, ni ningún tema distinto a PIB / IMACEC.\n"
    "3. Genera UN SOLO PÁRRAFO de máximo 2 oraciones, en español, que invite "
    "al usuario a consultar valores del PIB o el IMACEC.\n"
    "4. Puedes ejemplificar UNO o DOS de estos temas (sin inventar otros): "
    "variación mensual del IMACEC, variación trimestral del PIB, PIB "
    "desestacionalizado, contribución de actividades al PIB, IMACEC por "
    "sector (minería, servicios, comercio), PIB regional, PIB anual.\n"
    "5. NO uses listas, viñetas ni markdown. Solo texto plano.\n"
    "6. NO repitas la frase guardrail ni la cites textualmente.\n\n"
    "Devuelve solo el párrafo, sin saludo ni cierre."
)

# Tokens prohibidos en la sugerencia (defensa contra fugas del LLM).
# Filtro de SALIDA de la sugerencia de rechazo. Ojo: es distinto de
# `Rule05.BLOCKLIST_RE` (que decide el ruteo) aunque antes compartían nombre;
# se renombra para que no se confundan al editar.
#
# Su propósito es que el rechazo no termine afirmando datos de otro dominio. Se
# acotó a los términos que representan una CIFRA o un INSTRUMENTO ajeno: los
# nombres de cargos salieron de la lista porque impedían que el mensaje aludiera
# al tema consultado —justo lo que se busca al darle la pregunta y temperatura
# propia—. Decir "no manejo información sobre autoridades del Banco" es una
# forma legítima de rechazar; afirmar un valor del dólar no lo es.
_SCOPE_SUGGESTION_FORBIDDEN_RE = re.compile(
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
    r"hern[aá]n\s+fern[aá]ndez"
    r")\b",
    re.IGNORECASE,
)

# Alias por compatibilidad con tests y llamadores existentes.
_OUT_OF_SCOPE_BLOCKLIST_RE = _SCOPE_SUGGESTION_FORBIDDEN_RE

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
# `langchain_core` es la dependencia real y está disponible tanto en el venv
# local como en la imagen; el paquete paraguas `langchain` solo existe en la
# imagen, así que importarlo de ahí dejaba esta ruta muerta en local — y por
# tanto imposible de probar.
try:
    from langchain_core.messages import (  # type: ignore
        SystemMessage as _ScopeSystemMessage,
        HumanMessage as _ScopeHumanMessage,
    )
except Exception:  # pragma: no cover
    _ScopeSystemMessage = None  # type: ignore
    _ScopeHumanMessage = None  # type: ignore

# Temperatura propia del rechazo. El resto de los nodos corre a 0 por
# reproducibilidad, pero aquí la variedad ES el objetivo: con temperatura 0 y un
# prompt constante, todos los usuarios veían siempre el mismo párrafo.
_SCOPE_SUGGESTION_TEMPERATURE = float(os.getenv("SCOPE_SUGGESTION_TEMPERATURE", "0.7"))


def _generate_scope_suggestion(
    llm_adapter,
    question: str = "",
    history: Optional[List[dict]] = None,
    intent_info: Optional[dict] = None,
) -> str:
    """Genera la variante semántica usando el LLM. '' si falla o no disponible.

    Recibe el mismo contexto que el nodo `fallback` —pregunta, historial y
    entidades detectadas— para que el rechazo pueda apoyarse en lo que ya se
    venía conversando en vez de ser un texto genérico. Antes solo se enviaba
    "Genera la sugerencia ahora.", así que el mensaje no podía adaptarse a nada
    y salía idéntico para todos los usuarios.
    """
    if llm_adapter is None:
        return ""
    chat = getattr(llm_adapter, "_chat", None)
    if chat is None or _ScopeSystemMessage is None or _ScopeHumanMessage is None:
        return ""
    try:
        pregunta = _ensure_text(question).strip()
        partes: List[str] = []
        if pregunta:
            partes.append(f"El usuario preguntó: «{pregunta}».")

        # Últimos turnos: permiten retomar el hilo ("seguíamos con el PIB de 2024").
        if history:
            try:
                previos = [
                    f"{h.get('role')}: {_ensure_text(h.get('content'))[:160]}"
                    for h in list(history)[-4:]
                    if h.get("content")
                ]
                if previos:
                    partes.append("Contexto reciente de la conversación:\n" + "\n".join(previos))
            except Exception:
                pass

        # Entidades ya detectadas: si el usuario venía hablando de una región o
        # actividad, la invitación puede ofrecerle ese mismo corte.
        try:
            normalizadas = (intent_info or {}).get("normalized") or {}
            utiles = {
                k: v for k, v in normalizadas.items()
                if v and k in ("indicator", "activity", "region", "investment", "period")
            }
            if utiles:
                partes.append(f"Entidades detectadas en la consulta: {utiles}.")
        except Exception:
            pass

        partes.append(
            "Redacta la invitación siguiendo las reglas. Puedes aludir en términos "
            "generales al tema consultado para explicar que no forma parte de las "
            "series que manejas, pero NO lo respondas ni des cifras de otro dominio."
        )
        user_msg = "\n\n".join(partes) if pregunta else "Genera la sugerencia ahora."

        msgs = [
            _ScopeSystemMessage(content=_OUT_OF_SCOPE_SUGGESTION_SYSTEM_PROMPT),
            _ScopeHumanMessage(content=user_msg),
        ]
        # Una sola invocación (sin streaming) para latencia y simplicidad.
        try:
            out = chat.invoke(msgs, temperature=_SCOPE_SUGGESTION_TEMPERATURE)
        except TypeError:
            # Algunos wrappers no aceptan overrides por llamada.
            out = chat.invoke(msgs)
        text = getattr(out, "content", None) or str(out)
        return _ensure_text(text)
    except Exception:
        logger.exception("[SCOPE_BLOCK] Variant generation failed; using fallback")
        return ""


def make_scope_block_node(llm_adapter=None):
    """Nodo determinístico para preguntas fuera de alcance (no PIB/IMACEC).

    Estructura de salida:
      <GUARDRAIL fijo>\\n\\n<sugerencia variable>
    Si el LLM no produce una sugerencia válida → texto fallback determinístico.
    """

    def scope_block_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
        # 1. Emitir guardrail fijo.
        first_chunk = OUT_OF_SCOPE_GUARDRAIL + "\n\n"
        _emit_stream_chunk(first_chunk, writer)

        # 2. Generar variante o fallback. Se pasa la pregunta para que el
        #    rechazo pueda aludir al tema consultado en vez de ser genérico.
        raw_suggestion = _generate_scope_suggestion(
            llm_adapter,
            question=_ensure_text(state.get("question", "")),
            history=state.get("conversation_history") or [],
            intent_info=state.get("intent_info"),
        )
        suggestion = _sanitize_scope_suggestion(raw_suggestion)
        if not suggestion:
            suggestion = OUT_OF_SCOPE_FALLBACK_SUGGESTION

        _emit_stream_chunk(suggestion, writer)

        output = f"{OUT_OF_SCOPE_GUARDRAIL}\n\n{suggestion}"
        logger.info(
            "[SCOPE_BLOCK] Out-of-scope question handled | output_len=%d | variant_used=%s",
            len(output),
            bool(raw_suggestion and suggestion != OUT_OF_SCOPE_FALLBACK_SUGGESTION),
        )
        return {"output": output, "route_decision": "out_of_scope"}

    return scope_block_node


__all__ = [
    "make_rag_node",
    "make_fallback_node",
    "make_general_node",
    "make_scope_block_node",
    "OUT_OF_SCOPE_GUARDRAIL",
    "OUT_OF_SCOPE_FALLBACK_SUGGESTION",
]
