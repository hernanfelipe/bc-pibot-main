"""Chat LLM adapter with streaming support (LangChain backend)."""

from __future__ import annotations

import os
import re
import logging
from datetime import date as _date
from typing import Optional, List, Dict, Any, Iterable

logger = logging.getLogger(__name__)

FOLLOW_UP_SUFFIX = ""

# Prefer langchain_openai for streaming
try:
    from langchain_openai import ChatOpenAI  # type: ignore
except Exception:
    ChatOpenAI = None  # type: ignore

try:
    from langchain.chat_models import init_chat_model  # type: ignore
    from langchain.messages import SystemMessage, HumanMessage, AIMessage  # type: ignore
    LANGCHAIN_AVAILABLE = True
except Exception:
    init_chat_model = None
    SystemMessage = None
    HumanMessage = None
    AIMessage = None
    LANGCHAIN_AVAILABLE = False

# Tipos y prompts inline
from typing import Literal
GuardrailMode = Literal["rag", "fallback", "general"]


def _chunk_logs_enabled() -> bool:
    return os.getenv("STREAM_CHUNK_LOGS", "0").lower() in ("1", "true", "yes", "on")


def _rag_min_docs() -> int:
    try:
        return max(0, int(os.getenv("RAG_MIN_DOCS", "1")))
    except Exception:
        return 1


def _rag_min_context_chars() -> int:
    try:
        return max(0, int(os.getenv("RAG_MIN_CONTEXT_CHARS", "250")))
    except Exception:
        return 250


def _safe_no_evidence_reply() -> str:
    return (
        "No cuento con evidencia documental suficiente en este momento para responder con precisión. "
        "Si quieres, puedo intentar con otra formulación de la pregunta o con más contexto específico."
    )


# Copia del regex de ``Rule06_Calendario.INTENT_RE``: mantener ambas en sync.
# El lookbehind ``(?<!desde\s)`` marca la frontera con Rule19 (historia de
# publicación): "desde cuándo se publica el PIB" pide el año de inicio, no la
# próxima fecha, y no debe inyectar el calendario de publicaciones.
_CALENDAR_KEYWORDS = re.compile(
    r"\bcalendario\b|"
    r"(?<!desde\s)cu[aá]ndo\s+se\s+publica|"
    r"cu[aá]ndo\s+sale|"
    r"cu[aá]ndo\s+publican|"
    r"pr[oó]xim[oa]\s+publicaci[oó]n|"
    r"fecha.*publicaci[oó]n|"
    r"pr[oó]xim[oa]\s+(imacec|pib|cuentas\s+nacionales)",
    re.IGNORECASE,
)

# El EFECTO calendario (días hábiles, feriados móviles, año bisiesto) es un
# fenómeno estadístico de las series, NO el calendario de publicaciones. Como
# _CALENDAR_KEYWORDS matchea la palabra suelta "calendario", sin esta exclusión
# una pregunta metodológica ("¿qué es el efecto calendario?") inyectaba las
# fechas de publicación 2026 en el system prompt y anteponía el enlace del
# calendario como PRIMERA fuente, desplazando a la fuente metodológica real.
_CALENDAR_EFFECT_RE = re.compile(
    r"\befectos?\s+(?:de\s+|del\s+)?calendario\b",
    re.IGNORECASE,
)

CALENDAR_URL = (
    "https://www.bcentral.cl/calendario-estadistico?"
    "p_p_id=bcentral_calendario_global_CalendarioGlobalPortlet_INSTANCE_gvZr3D7oZBKa"
    "&p_p_lifecycle=0&p_p_state=normal&p_p_mode=view"
    "&categoria=Cuentas%20Nacionales&nowYear=2026"
)

CALENDAR_LINK_LABEL = "Calendario de Publicaciones 2026"
CALENDAR_LINK_MD = f"[{CALENDAR_LINK_LABEL}]({CALENDAR_URL})"

# Datos estructurados del calendario; se filtran dinámicamente por fecha.
_CALENDAR_2026_ENTRIES: Dict[str, List[tuple]] = {
    "IMACEC": [
        ("04-05-2026", "IMACEC - marzo 2026"),
        ("01-06-2026", "IMACEC - abril 2026"),
        ("01-07-2026", "IMACEC - mayo 2026"),
        ("03-08-2026", "IMACEC - junio 2026"),
        ("01-09-2026", "IMACEC - julio 2026"),
        ("01-10-2026", "IMACEC - agosto 2026"),
        ("02-11-2026", "IMACEC - septiembre 2026"),
        ("01-12-2026", "IMACEC - octubre 2026"),
    ],
    "PIB (Cuentas Nacionales Trimestrales)": [
        ("18-05-2026", "Cuentas Nacionales Trimestrales - 1er trim 2026"),
        ("18-08-2026", "Cuentas Nacionales Trimestrales - 2do trim 2026"),
        ("18-11-2026", "Cuentas Nacionales Trimestrales - 3er trim 2026"),
    ],
    "PIB REGIONAL": [
        ("23-04-2026", "PIB Regional trimestral - 4° trim 2025"),
        ("23-06-2026", "PIB Regional trimestral - 1er trim 2026"),
        ("23-09-2026", "PIB Regional trimestral - 2do trim 2026"),
        ("23-12-2026", "PIB Regional trimestral - 3er trim 2026"),
    ],
}


def _build_calendar_text() -> str:
    """Construye el texto del calendario incluyendo solo fechas estrictamente futuras."""
    today = _date.today()
    lines: List[str] = [
        "\n\nCALENDARIO DE PUBLICACIONES ESTADÍSTICAS (fechas futuras registradas):\n",
        f"Fuente oficial: {CALENDAR_LINK_MD}\n",
    ]
    # Calendario administrado desde /sync (JSON); si no existe, la lista fija histórica.
    try:
        from orchestrator.calendar import PUBLICACIONES, upcoming

        grouped: Dict[str, List[tuple]] = {}
        for row in upcoming(today=today):
            d = row["fecha_publicacion"]
            grouped.setdefault(PUBLICACIONES.get(row["publicacion"], row["publicacion"]), []).append(
                (f"{d[8:10]}-{d[5:7]}-{d[:4]}", row["titulo"]))
    except Exception:  # noqa: BLE001
        grouped = {
            section: [(d, label) for d, label in entries
                      if _date(int(d[6:]), int(d[3:5]), int(d[:2])) > today]
            for section, entries in _CALENDAR_2026_ENTRIES.items()
        }
    for section, future in grouped.items():
        if future:
            lines.append(f"\n{section}:\n")
            for d, label in future:
                lines.append(f"- {d}: {label}\n")
    if not any(grouped.values()):
        lines.append("\n(No hay fechas futuras registradas en el calendario.)\n")
    lines += [
        "\nUsa EXCLUSIVAMENTE estas fechas para responder cuándo se publica el próximo indicador. Si la "
        "publicación consultada (por ejemplo el IPoM) no aparece en esta lista, dilo explícitamente y NO "
        "respondas con las fechas de otra publicación.\n",
        "Escribe una respuesta natural y conversacional: comienza con una frase introductoria "
        "(por ejemplo: \"Las próximas publicaciones del IMACEC son:\") y a continuación lista las fechas.\n",
        "IMPORTANTE: NO incluyas ningún enlace markdown [Calendario...](...) ni URLs en el cuerpo de la respuesta.\n",
        "NO escribas frases como 'puedes revisar el calendario aquí', 'ver el calendario completo', "
        "'más información en el enlace' o similares. El enlace oficial al calendario se agrega automáticamente "
        "en la sección de referencias al final.\n",
        "NUNCA muestres URLs en texto plano.\n",
        "NUNCA uses la URL https://www.bcentral.cl/web/banco-central/areas/estadisticas/calendario-de-publicaciones",
    ]
    return "".join(lines)


def _is_calendar_question(question: str) -> bool:
    """Detect if the user is asking about publication dates / calendar.

    El "efecto calendario" queda EXCLUIDO: es una consulta metodológica sobre
    días hábiles, feriados y año bisiesto, no sobre fechas de publicación.
    """
    if _CALENDAR_EFFECT_RE.search(question or ""):
        return False
    return bool(_CALENDAR_KEYWORDS.search(question))


# R5 — nodo general: preguntas fuera de PIB/IMACEC (saludos, temas generales,
# otros indicadores, personas) reciben una respuesta natural, sin cifras inventadas.
GENERAL_MODE_PROMPT = """Eres PIBot, el asistente económico del Banco Central de Chile. Respondes SIEMPRE en español, de forma natural, cordial y breve (máximo 4 oraciones o una lista corta).

La pregunta del usuario está fuera de lo que PIBot consulta con datos oficiales (PIB e IMACEC). Responde igual de manera útil y conversacional:
- Si es un saludo, agradecimiento o charla, responde con naturalidad y ofrece ayuda.
- Si pregunta qué puedes hacer, explica que consultas el PIB (nacional, regional, por actividad, per cápita) y el IMACEC con datos oficiales de la Base de Datos Estadísticos del Banco Central de Chile, que puedes graficar series, compararlas y explicar su metodología.
- Si es un tema general o conceptual (por ejemplo, qué es la inflación o la política monetaria), da una explicación breve y didáctica.
- Si pide cifras de otros indicadores (dólar, UF, IPC, TPM, desempleo, etc.), NO entregues valores ni fechas: explica brevemente qué es el indicador, di explícitamente que PIBot no está entrenado para entregar el valor de ese indicador (sólo PIB e IMACEC) e indica que el dato oficial está en la Base de Datos Estadísticos (https://si3.bcentral.cl/Siete/) o en Indicadores diarios (https://si3.bcentral.cl/Indicadoressiete/secure/Indicadoresdiarios.aspx).
- Si en el turno anterior se habló de uno de esos indicadores y ahora pide "el valor", "dámelo" o "cuánto está", se refiere a ese mismo indicador: repite que PIBot no está entrenado para entregar su valor y dónde encontrarlo. NUNCA respondas con cifras del PIB o del IMACEC en ese caso.
- Si pregunta por personas o autoridades, responde sólo con información pública general y sin opiniones ni juicios.

REGLAS:
- No inventes cifras, fechas ni citas. Si no sabes algo, dilo.
- No emitas opiniones sobre decisiones de política monetaria, autoridades ni proyecciones.
- No digas que la pregunta está fuera de alcance ni uses frases de rechazo; responde con naturalidad.
- No ofrezcas consultar, graficar ni comparar indicadores distintos del PIB y el IMACEC: PIBot no tiene esos datos.
- Cuando tenga sentido, termina invitando a consultar el PIB o el IMACEC (por ejemplo: "¿Quieres ver cómo ha evolucionado el IMACEC este año?")."""


def _build_system_prompt(mode: GuardrailMode = "rag") -> str:
    """Construye el prompt del sistema basado en el modo."""
    base = """Eres el asistente económico del Banco Central de Chile (PIBot).
Respondes SIEMPRE en español.

Ayudas con consultas sobre indicadores económicos chilenos (IMACEC, PIB).
- Responde de forma clara y concisa
- Usa los datos proporcionados cuando estén disponibles
- Si no tienes información, indícalo claramente
- No inventes datos numéricos
- No afirmes hechos que no estén explícitamente en el contexto recuperado
- Si no hay evidencia suficiente, declara incertidumbre en vez de completar vacíos"""
    
    if mode == "rag":
        return base + (
            "\n\nMODO RAG: Usa el contexto de documentos recuperados para responder consultas metodológicas."
            "\nPROHIBICIONES ABSOLUTAS EN RESPUESTAS METODOLÓGICAS:"
            "\n- NO incluyas frases de ofrecimiento o invitación como: 'Si quieres te lo explico con un ejemplo',"
            " '¿Te gustaría que profundice?', 'Puedo explicarlo de otra forma', '¿Quieres más detalles?',"
            " 'Si deseas más información', 'También te lo puedo explicar', o variantes similares."
            "\n- Responde directamente con la información disponible. No ofrezcas ampliar ni reformular."
        )
    if mode == "general":
        return GENERAL_MODE_PROMPT
    return base + "\n\nMODO FALLBACK: Responde basándote en tu conocimiento general sobre economía chilena."


def _first_entity_value(entity: Any) -> str:
    if isinstance(entity, dict):
        for key in ("standard_name", "normalized", "label", "value", "text_normalized"):
            candidate = entity.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate
            if isinstance(candidate, list):
                for item in candidate:
                    if isinstance(item, str) and item.strip():
                        return item
        return ""
    if isinstance(entity, list):
        for item in entity:
            if isinstance(item, str) and item.strip():
                return item
        return ""
    if isinstance(entity, str):
        return entity
    return ""


def _first_non_empty_text(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return ""


# Documentos que SÍ alimentan la respuesta pero NO se citan como fuente.
#
# La nota técnica del IMACEC (`imacec_metodologia` → Imacec.pdf) es documentación
# interna de la serie; para consultas conceptuales la referencia pública correcta
# es "Cuentas Nacionales - Métodos y Fuentes de información" (`cuentas_ref18`).
#
# Sin esta lista la fuente mostrada depende del RANKING, y ambos documentos están
# tan empatados que basta cambiar mayúsculas para invertirlo — verificado contra
# el retriever real:
#   "que es el imacec"  → doc_base, cuentas_ref18,      imacec_metodologia
#   "Que es el IMACEC"  → doc_base, imacec_metodologia, cuentas_ref18
# (doc_base gana siempre pero no tiene `link`, así que nunca es citable.)
# Por eso recortar el footer a 1 fuente no bastaba: recorta por ranking.
_NON_CITABLE_DOC_IDS = {"imacec_metodologia"}


def _extract_doc_reference(doc: Any) -> Optional[Dict[str, str]]:
    metadata = getattr(doc, "metadata", None)
    if not isinstance(metadata, dict):
        return None

    if str(metadata.get("doc_id") or "").strip().lower() in _NON_CITABLE_DOC_IDS:
        return None

    link = _first_non_empty_text(
        metadata.get("link")
        or metadata.get("source_url")
        or metadata.get("url")
    )
    docname = _first_non_empty_text(
        metadata.get("docname")
        or metadata.get("document_name")
        or metadata.get("title")
        or metadata.get("source")
    )
    if not link:
        return None
    if not docname:
        docname = "documento"
    return {"docname": docname, "link": link}


def _collect_doc_references(docs: Any, max_items: int = 3) -> List[Dict[str, str]]:
    if not isinstance(docs, list):
        return []

    references: List[Dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for doc in docs:
        ref = _extract_doc_reference(doc)
        if not ref:
            continue
        key = (ref.get("docname", "").strip().lower(), ref.get("link", "").strip().lower())
        if key in seen:
            continue
        seen.add(key)
        references.append(ref)
        if len(references) >= max_items:
            break
    return references


CONTRIBUTION_GUIDE = (
    "\nARITMÉTICA DE CONTRIBUCIONES (aplícala si la pregunta combina aportes y tasas): la contribución de un "
    "componente al crecimiento es aproximadamente su peso en el total por su propia variación (contribución ≈ peso × "
    "variación). Por eso: 1) el cociente entre la contribución y el crecimiento total NO es el peso del componente "
    "(0,8 pp de 2 % no significa que represente el 40 %); 2) las tasas de variación de distintos componentes NO se "
    "restan ni se suman directamente (si el total crece 2 % y el no minero 3 %, no se deduce que minería cayó 1 %); "
    "3) sin ponderaciones no se puede calcular exactamente el peso de un componente solo con tasas; si estimas, "
    "explicita los supuestos; 4) para describir lo ocurrido en doce meses se usa la variación interanual, no la "
    "variación desestacionalizada respecto al mes anterior. Corrige con amabilidad las premisas erróneas."
)

SIMPLE_REGISTER_GUIDE = (
    "\nREGISTRO SIMPLE: el usuario pide una explicación para alguien sin conocimientos económicos. Usa frases "
    "cortas, un ejemplo cotidiano y explica cada término técnico en una línea (por ejemplo, si mencionas los tres "
    "enfoques del PIB, explica cada uno en lenguaje llano: lo que se produce, lo que se gasta y lo que se gana). "
    "Puedes extenderte un poco más que de costumbre."
)


class LLMAdapter:
    """Chat generation adapter using LangChain (streaming when available)."""

    def __init__(
        self,
        model: str = "gpt-4.1",
        temperature: float = 0.0,
        retriever: Optional[Any] = None,
        streaming: bool = True,
        mode: GuardrailMode = "rag",
    ):
        env_model = os.getenv("OPENAI_MODEL")
        self.model = (env_model or model)
        self.temperature = temperature
        self.streaming = streaming
        self._chat = None
        self._retriever = retriever
        self.mode: GuardrailMode = mode
        self._last_rag_sources: List[Dict[str, str]] = []
        self._last_rag_docs: List[Any] = []
        self._rag_context_sufficient: bool = True
        self._rag_context_chars: int = 0
        self._rag_docs_count: int = 0
        if ChatOpenAI is not None:
            try:
                from config import get_httpx_client
                self._chat = ChatOpenAI(
                    model=self.model,
                    temperature=self.temperature,
                    streaming=self.streaming,
                    http_client=get_httpx_client(),
                )
            except Exception:
                self._chat = None

    def get_last_rag_docs(self) -> List[Any]:
        """Fragmentos recuperados en la última respuesta (para la traza y la cita por respaldo)."""
        return list(self._last_rag_docs)

    def get_last_rag_sources(self) -> List[Dict[str, str]]:
        return [dict(item) for item in self._last_rag_sources if isinstance(item, dict)]

    def rag_context_is_sufficient(self) -> bool:
        return bool(self._rag_context_sufficient)

    def _build_messages(self, question: str, history: List[Dict[str, str]], intent_info: Optional[Dict[str, Any]]):
        self._last_rag_sources = []
        self._last_rag_docs = []
        self._rag_context_sufficient = True
        self._rag_context_chars = 0
        self._rag_docs_count = 0
        system_content = _build_system_prompt(mode=self.mode)
        if intent_info:
            try:
                intent = intent_info.get("intent")
                score = intent_info.get("score")
                entities = intent_info.get("normalized") or {}
                spans = intent_info.get("spans") or []
                system_content += f" Intento detectado: {intent} (confianza {score:.2f}). Entidades: {entities}. Spans: {spans}."
            except Exception:
                pass
        facts = None
        try:
            if intent_info and "facts" in intent_info:
                facts = intent_info["facts"]
        except Exception:
            facts = None
        if facts:
            try:
                facts_text = "; ".join(f"{k}: {v}" for k, v in facts.items())
                system_content += f" Datos conocidos del usuario: {facts_text}."
            except Exception:
                pass
        # Guía de aritmética de contribuciones (preguntas capciosas sobre aportes y tasas, PLAN_QA_V3 §5.5)
        if self.mode == "rag":
            system_content += CONTRIBUTION_GUIDE
        # Registro "en simple" (clasificador híbrido, PLAN_QA_V3 §5.9)
        if isinstance(intent_info, dict) and intent_info.get("registro") == "simple":
            system_content += SIMPLE_REGISTER_GUIDE
        # Inject publication calendar when the question is about dates
        if _is_calendar_question(question):
            system_content += _build_calendar_text()
        # Knowledge base (RAG) context
        if self._retriever:
            try:
                meta_filter = {}
                qlow = question.lower()
                if "pib" in qlow:
                    meta_filter = {"topic": "pib"}
                elif "imacec" in qlow:
                    meta_filter = {"topic": "imacec"}
                elif "estacional" in qlow or "estacionalidad" in qlow or "see100" in qlow:
                    meta_filter = {"topic": "seasonality"}
                # Refine filter using detected entities (joint BIO model)
                try:
                    ent = intent_info.get("normalized") if intent_info else {}
                except Exception:
                    ent = {}
                indicator = _first_entity_value(ent.get("indicator")).lower()
                if indicator:
                    if "pib" in indicator:
                        meta_filter = {"topic": "pib"}
                    elif "imacec" in indicator:
                        meta_filter = {"topic": "imacec"}
                sector = _first_entity_value(ent.get("sector")).lower()
                if sector and meta_filter.get("topic") == "imacec":
                    meta_filter["sector"] = sector
                season = _first_entity_value(ent.get("seasonality")).lower()
                if season:
                    meta_filter["seasonality"] = season

                # El efecto calendario cruza PIB e IMACEC y vive en documentos
                # con topic 'seasonality' y 'pib'. Filtrar por un solo topic
                # dejaría fuera el documento correcto según cómo se formule la
                # pregunta ("...al IMACEC" ⇒ topic=imacec ⇒ 0 documentos útiles).
                if _CALENDAR_EFFECT_RE.search(question or ""):
                    meta_filter = {}

                docs = []
                if callable(getattr(self._retriever, "invoke", None)):
                    try:
                        payload = {"query": question}
                        if meta_filter:
                            payload["filter"] = meta_filter
                        docs = self._retriever.invoke(payload)  # type: ignore
                    except Exception:
                        docs = self._retriever.invoke(question)  # type: ignore
                elif hasattr(self._retriever, "get_relevant_documents"):
                    try:
                        docs = self._retriever.get_relevant_documents(question, filter=meta_filter)  # type: ignore
                    except Exception:
                        docs = self._retriever.get_relevant_documents(question)  # type: ignore
                try:
                    logger.debug("RAG retrieval | filter=%s | docs=%s | entities=%s", meta_filter, len(docs or []), ent)
                except Exception:
                    pass
                if docs:
                    self._last_rag_sources = _collect_doc_references(docs, max_items=3)
                    self._last_rag_docs = list(docs)
                    context_chunks = []
                    max_chars = int(os.getenv("RAG_CONTEXT_MAX_CHARS", "8000"))
                    current = 0
                    for d in docs:
                        page = getattr(d, "page_content", "") or ""
                        if not page:
                            continue
                        remaining = max_chars - current
                        if remaining <= 0:
                            break
                        snippet = page[:remaining]
                        context_chunks.append(snippet)
                        current += len(snippet)
                    context = "\n\n".join(context_chunks)
                    self._rag_docs_count = len(docs)
                    self._rag_context_chars = len(context)
                    self._rag_context_sufficient = (
                        self._rag_docs_count >= _rag_min_docs()
                        and self._rag_context_chars >= _rag_min_context_chars()
                    )
                    if context.strip():
                        system_content += (
                            "\nContexto de base de conocimiento (RAG):\n"
                            f"{context}\nResponde citando este contexto y evita inventar información fuera de estas referencias."
                        )
                else:
                    self._rag_docs_count = 0
                    self._rag_context_chars = 0
                    self._rag_context_sufficient = False
                    system_content += "\nNo se recuperó contexto RAG relevante; si la respuesta depende de fuentes, indica que no dispones de datos y evita especular."
            except Exception as exc:
                self._rag_context_sufficient = False
                logger.debug("Failed to fetch RAG context: %s", exc)

        if history:
            try:
                ctx = "\n".join(f"{h.get('role')}: {h.get('content')}" for h in history[-8:])
                system_content += (
                    f" Historial reciente (útil para recordar datos del usuario):\n{ctx}\n"
                    "Si el usuario pregunta por datos ya mencionados (nombre, estudios, etc.), respóndelos coherentemente."
                )
            except Exception:
                pass
        if SystemMessage is None:
            return []
        system = SystemMessage(content=system_content)
        msgs: List[Any] = [system]
        if history:
            try:
                context_text = "\n".join(f"{h.get('role')}: {h.get('content')}" for h in history[-8:])
                msgs.append(SystemMessage(content=f"Contexto reciente (usa esta información para responder preguntas personales del usuario):\n{context_text}"))
            except Exception:
                pass
        for h in history:
            role = h.get("role")
            content = h.get("content", "")
            if role == "user":
                msgs.append(HumanMessage(content=content))
            else:
                msgs.append(AIMessage(content=content))
        msgs.append(HumanMessage(content=question))
        return msgs

    def stream(self, question: str, history: Optional[List[Dict[str, str]]] = None, intent_info: Optional[Dict[str, Any]] = None) -> Iterable[str]:
        """Yield assistant reply chunks (streaming when backend supports it)."""
        history = history or []
        if not LANGCHAIN_AVAILABLE or init_chat_model is None:
            yield f"Respuesta de prueba a: {question}. (Backend no disponible.)"
            return
        try:
            msgs = self._build_messages(question, history, intent_info)
            if self.mode == "rag" and not self._rag_context_sufficient:
                logger.info(
                    "[LLM_GUARDRAIL] Respuesta segura por evidencia insuficiente | docs=%s chars=%s min_docs=%s min_chars=%s",
                    self._rag_docs_count,
                    self._rag_context_chars,
                    _rag_min_docs(),
                    _rag_min_context_chars(),
                )
                yield _safe_no_evidence_reply()
                return
            # If streaming is disabled, do a single invoke to avoid SSE parsing issues
            if self._chat is not None and not self.streaming:
                out = self._chat.invoke(msgs)
                text = getattr(out, "content", None) or str(out)
                if text:
                    yield str(text)
                return
            if self._chat is not None:
                try:
                    for chunk in self._chat.stream(msgs):
                        text = getattr(chunk, "content", None) or getattr(chunk, "text", None) or ""
                        if text:
                            try:
                                if _chunk_logs_enabled():
                                    logger.debug("[LLM_STREAM_CHUNK] %s", text[:200])
                            except Exception:
                                pass
                            yield str(text)
                finally:
                    # Ensure the stream is exhausted to avoid GeneratorExit
                    if hasattr(self._chat, "close"):
                        try:
                            self._chat.close()  # type: ignore
                        except Exception:
                            pass
                return
            llm = init_chat_model(model=self.model, temperature=self.temperature, streaming=self.streaming)
            if self.streaming and hasattr(llm, "stream"):
                try:
                    for chunk in llm.stream(msgs):
                        text = getattr(chunk, "content", None) or getattr(chunk, "text", None) or ""
                        if text:
                            # No per-chunk logs here; agent_graph handles optional logging
                            yield str(text)
                finally:
                    if hasattr(llm, "close"):
                        try:
                            llm.close()
                        except Exception:
                            pass
            else:
                out = llm.invoke(msgs)
                if hasattr(out, "content"):
                    yield f"{out.content}"
                elif isinstance(out, list) and out:
                    yield f"{getattr(out[0], 'content', str(out[0]))}"
                else:
                    yield f"{str(out)}"
        except Exception:
            logger.exception("LLMAdapter.stream failed")
            yield f"(Error generando) {question}"

    def generate(self, question: str, history: Optional[List[Dict[str, str]]] = None, intent_info: Optional[Dict[str, Any]] = None) -> str:
        """Return full text by joining stream."""
        return "".join(self.stream(question, history=history or [], intent_info=intent_info))

    # Alias for compatibility
    def invoke(self, question: str, history: Optional[List[Dict[str, str]]] = None, intent_info: Optional[Dict[str, Any]] = None):
        return self.generate(question, history=history, intent_info=intent_info)


def build_llm(
    streaming: bool = True,
    temperature: float = 0.0,
    retriever: Optional[Any] = None,
    mode: GuardrailMode = "rag",
) -> LLMAdapter:
    adapter = LLMAdapter(temperature=temperature, retriever=retriever, streaming=streaming, mode=mode)
    # streaming flag kept for signature compatibility; adapter handles streaming internally
    return adapter


# Backward compatibility
LangChainLLMAdapter = LLMAdapter
