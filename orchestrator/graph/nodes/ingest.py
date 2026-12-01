"""Ingest and routing nodes for the PIBot LangGraph."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import uuid

from ..state import (
    AgentState,
    _clone_entities,
    _ensure_entity_slot,
    _ensure_list,
    _ensure_text,
    _merge_entity_fields,
)
from ..session import extract_latest_entity_from_history, load_previous_agent_state
from orchestrator.utils.component_normalizer import drop_non_activity_words

# Reglas post-clasificador centralizadas (predicates + regex).
# Se importan desde rules.post_classifier para mantener un único punto de
# mantenimiento. Los nombres se reexportan a nivel módulo para preservar
# el contrato público de ingest.py.
from rules.post_classifier import (
    _CALENDAR_INTENT_RE,
    _GREETING_RE,
    _OUT_OF_SCOPE_ALLOWLIST_RE,
    _OUT_OF_SCOPE_BLOCKLIST_RE,
    _VALUE_DESEST_RE,
    _is_calendar_intent,
    _is_greeting,
    _is_history_method_intent,
    _is_out_of_scope,
    _is_projection_intent,
    _is_value_desestacionalizado,
)

logger = logging.getLogger(__name__)


_PIB_ACTIVITY_HINTS = {
    "agropecuario",
    "pesca",
    "industria",
    "electricidad",
    "construccion",
    "construcción",
    "restaurantes",
    "transporte",
    "comunicaciones",
    "servicio_financieros",
    "servicios_financieros",
    "servicios_empresariales",
    "servicio_viviendas",
    "servicios_vivienda",
    "servicio_personales",
    "servicios_personales",
    "admin_publica",
    "administracion_publica",
    "administración_pública",
    "impuestos",
}

_IMACEC_ACTIVITY_HINTS = {
    "bienes",
    "mineria",
    "minería",
    "industria",
    "resto_bienes",
    "servicios",
    "no_mineria",
    "no_minería",
}

_PREVIOUS_ACTIVITY_HINTS = {
    "comercio",
    "impuesto",
}

# R3 — "grafica la serie anterior": frases que remiten al cuadro/serie del turno
# previo. Sólo se usan si hay un workspace guardado y CONTEXT_WORKSPACE_ENABLED.
_REFERENTIAL_RE = re.compile(
    r"\b(serie|series|gr[aá]fico|cuadro|dato|datos|indicador)\s+(anterior|anteriores|previ[oa]s?|de\s+antes)\b"
    r"|\b(la|esa|esta|las|esas|estas)\s+(misma\s+|mismas\s+)?series?\b"
    r"|\b(el|ese|este)\s+(mismo\s+)?(gr[aá]fico|cuadro|indicador)\b"
    r"|\bgr[aá]f[ií]c(a|ala|alo|alas|alos|ar|arla|arlo|ame|amela|amelo)\b"
    r"|\bplot(ea|éa|ear)?(la|lo)?\b"
    r"|\bmu[eé]str(a|ame)(la|lo|las|los)\b"
    r"|\bcomp[aá]r(a|ala|alo|alas|alos|arla|arlo)\b"
    r"|\b(mismo|misma)\s+per[ií]odo\b"
    # "puedes hacer lo mismo con…", "lo mismo pero anual" (seguimiento sobre la serie/gráfico activo)
    r"|\b(hacer|haz|hagas|haga|hace)\s+lo\s+mismo\b|\blo\s+mismo\s+(pero|con|en|para)\b"
    r"|\bvuelve\s+a\s+(mensual|trimestral|anual)\b",
    re.IGNORECASE,
)


def _context_workspace_enabled() -> bool:
    try:
        import config

        return bool(getattr(config, "CONTEXT_WORKSPACE_ENABLED", False))
    except Exception:  # pragma: no cover
        return False


# Pedir un gráfico nunca es una pregunta de metodología, aunque el clasificador dude (p. ej. "grafícalo").
_CHART_VERB_RE = re.compile(r"\bgr[aá]f\w*|\bplot\w*|\bvisualiz\w*|\bdibuj\w*", re.IGNORECASE)


def _general_node_enabled() -> bool:
    try:
        import config

        return bool(getattr(config, "GENERAL_NODE_ENABLED", False))
    except Exception:  # pragma: no cover
        return False


def _is_referential_followup(question: str) -> bool:
    return bool(_REFERENTIAL_RE.search(question or ""))


_INDICATOR_MENTION_RES = {
    "imacec": re.compile(r"\bimacec\b", re.IGNORECASE),
    "pib": re.compile(r"\bpib\b|producto\s+interno\s+bruto", re.IGNORECASE),
    "ahorro_externo": re.compile(r"ahorro\s+externo", re.IGNORECASE),
}


def _question_names_other_indicator(question: str, workspace_indicator: Any) -> bool:
    """True si el TEXTO de la pregunta nombra un indicador distinto al del workspace.

    Se mira el texto y no las entidades del clasificador: para un seguimiento como
    "graficame la serie anterior" el pipeline rellena indicador/período por defecto
    (p. ej. imacec, último mes) aunque el usuario no nombró ninguno.
    """
    workspace = str(workspace_indicator or "").strip().lower()
    mentioned = {name for name, rx in _INDICATOR_MENTION_RES.items() if rx.search(question or "")}
    if not workspace or not mentioned:
        return False
    return not any(workspace == m or workspace.startswith(m) for m in mentioned)


def _bert_indicator_differs(classification: Any, series: Dict[str, Any]) -> bool:
    """True si el indicador normalizado por BERT no corresponde a la serie que nombró el LLM."""
    import unicodedata

    def plain(text: Any) -> str:
        return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().strip().lower()

    norm = getattr(classification, "normalized", None) or {}
    bert_ind = norm.get("indicator") if isinstance(norm, dict) else None
    bert_ind = plain(bert_ind[0] if isinstance(bert_ind, list) and bert_ind else bert_ind)
    llm_ind = plain(series.get("indicador"))
    if not bert_ind or not llm_ind:
        return False
    # PIB per cápita es otro indicador (otro cuadro, anual, USD) aunque contenga "pib": se compara con la señal
    # per cápita del normalizador (vocabulario existente), no por inclusión de texto (PLAN_MEDIDA_PAUTA, filas 121-122).
    try:
        from orchestrator.normalizer.normalizer import _has_per_capita_signal

        llm_pc, bert_pc = _has_per_capita_signal(None, series.get("indicador")), bert_ind == "pib_per_capita"
        if llm_pc != bert_pc:
            return True
        if llm_pc and bert_pc:
            return False
    except Exception:  # noqa: BLE001
        pass
    return not (bert_ind in llm_ind or llm_ind in bert_ind)


def _previous_workspace(state: AgentState) -> Dict[str, Any]:
    ws = state.get("workspace")
    if isinstance(ws, dict) and ws.get("cuadro_file"):
        return ws
    history = state.get("history")
    ws = history.get("workspace") if isinstance(history, dict) else None
    return ws if isinstance(ws, dict) and ws.get("cuadro_file") else {}


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _label(value: Any) -> Any:
    if isinstance(value, dict):
        return value.get("label")
    return value


def _is_empty_value(value: Any) -> bool:
    if value in (None, "", "none", "None", "null", "NULL"):
        return True
    if isinstance(value, (list, tuple, set, dict)) and len(value) == 0:
        return True
    return False


def _first_non_empty(value: Any) -> Any:
    if isinstance(value, list):
        for item in value:
            if not _is_empty_value(item):
                return item
        return None
    return None if _is_empty_value(value) else value


def _normalize_intent_label(intent_label: Any) -> str:
    raw = str(intent_label or "").strip().lower()
    if raw == "methodology":
        return "method"
    return raw


def _predict_payload_root(predict_raw: Any) -> Dict[str, Any]:
    payload = _as_dict(predict_raw)
    interpretation = payload.get("interpretation")
    if isinstance(interpretation, dict):
        return interpretation
    return payload


def _has_explicit_indicator(payload_root: Dict[str, Any]) -> bool:
    if not isinstance(payload_root, dict):
        return False
    entities = _as_dict(payload_root.get("entities"))
    if not _is_empty_value(entities.get("indicator")):
        return True
    slot_tags = payload_root.get("slot_tags")
    if isinstance(slot_tags, list):
        for tag in slot_tags:
            if str(tag or "").strip().lower() == "b-indicator":
                return True
    return False


def _extract_previous_turn_payload(
    intent_store: Any,
    session_id: str,
    current_turn_id: Optional[int],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    if not intent_store or not hasattr(intent_store, "history") or not session_id:
        return {}, {}
    try:
        records = intent_store.history(session_id, k=10) or []
    except Exception:
        logger.debug("[INTENT_NODE] Unable to read intent history", exc_info=True)
        return {}, {}
    if not isinstance(records, list) or not records:
        return {}, {}

    for rec in reversed(records):
        turn_id = getattr(rec, "turn_id", None)
        if current_turn_id is not None and isinstance(turn_id, int) and turn_id >= current_turn_id:
            continue
        prev_intent_raw = _as_dict(getattr(rec, "intent_raw", None))
        prev_predict_raw = _as_dict(getattr(rec, "predict_raw", None))
        if prev_intent_raw or prev_predict_raw:
            return prev_intent_raw, prev_predict_raw
    return {}, {}


def _backfill_time_fields(current_norm: Dict[str, Any], prev_norm: Dict[str, Any]) -> None:
    for key in ("period", "frequency", "seasonality"):
        if _is_empty_value(current_norm.get(key)) and not _is_empty_value(prev_norm.get(key)):
            current_norm[key] = prev_norm.get(key)


def _build_intent_info_from_state(
    state: AgentState,
    classification: Any,
    intent_raw: Dict[str, Any],
    predict_raw: Dict[str, Any],
    normalized_intent: str,
    context_label: str,
    macro_label: Any,
) -> Dict[str, Any]:
    base = state.get("intent_info") if isinstance(state.get("intent_info"), dict) else {}
    intent_info = dict(base)
    if "intent" not in intent_info:
        intent_info["intent"] = normalized_intent or getattr(classification, "intent", None) or "unknown"
    if "score" not in intent_info:
        intent_info["score"] = getattr(classification, "confidence", 0.0) or 0.0
    intent_info["intent_raw"] = intent_raw
    intent_info["predict_raw"] = predict_raw
    intent_info["macro"] = macro_label
    intent_info["context"] = context_label
    return intent_info


def make_ingest_node(memory_adapter: Any):
    def ingest_node(state: AgentState) -> AgentState:
        question = _ensure_text(state.get("question", "")).strip()
        incoming_history = _ensure_list(state.get("conversation_history") or state.get("history"))
        context = dict(state.get("context") or {})
        session_id = context.get("session_id") or state.get("session_id") or f"graph-{uuid.uuid4().hex}"
        context["session_id"] = session_id
        conversation_history: List[Dict[str, str]] = incoming_history
        previous_agent_state: Optional[AgentState] = None
        user_turn_id: Optional[int] = None
        if memory_adapter and session_id:
            try:
                if question:
                    user_turn_id = memory_adapter.on_user_turn(session_id, question)
                memory_history = memory_adapter.get_window_for_llm(session_id)
                if memory_history:
                    conversation_history = memory_history
                previous_agent_state = load_previous_agent_state(memory_adapter, session_id)
            except Exception:
                logger.debug("[GRAPH] Unable to prime memory for ingest", exc_info=True)
        next_state: AgentState = {
            "question": question,
            "history": previous_agent_state,
            "conversation_history": conversation_history,
            "context": context,
            "session_id": session_id,
            "intent": {
                "macro_cls": None,
                "intent_cls": None,
                "context_cls": None,
                "intent": None,
                "context_mode": None,
            },
            "entities": [],
        }
        if user_turn_id is not None:
            next_state["user_turn_id"] = user_turn_id
        # R3: el workspace (cuadro/series activos) sobrevive a turnos que no son de datos.
        if _context_workspace_enabled() and isinstance(previous_agent_state, dict):
            prev_ws = previous_agent_state.get("workspace")
            if isinstance(prev_ws, dict) and prev_ws.get("cuadro_file"):
                next_state["workspace"] = dict(prev_ws)
        return next_state

    return ingest_node


def make_intent_node(memory_adapter: Any, intent_store: Any = None, predict_with_router=None):
    if predict_with_router is None and callable(intent_store) and not hasattr(intent_store, "history"):
        predict_with_router = intent_store
        intent_store = None

    def intent_node(state: AgentState) -> AgentState:
        question = state.get("question", "")
        session_id = state.get("session_id", "")
        current_turn_id = state.get("user_turn_id")

        classification = state.get("classification")
        intent_label: Any = ""
        context_label: Any = ""
        macro_label = None
        intent_raw: Dict[str, Any] = {}
        predict_raw: Dict[str, Any] = {}
        if classification is not None:
            intent_label = (getattr(classification, "intent", None) or "")
            context_label = (getattr(classification, "context", None) or "")
            macro_label = getattr(classification, "macro", None)
            intent_raw = _as_dict(getattr(classification, "intent_raw", None))
            predict_raw = _as_dict(getattr(classification, "predict_raw", None))
        elif callable(predict_with_router):
            results = predict_with_router(question)
            intent_label = (
                getattr(getattr(results, "intent_cls", None), "label", "")
                or getattr(getattr(results, "intent", None), "label", "")
                or ""
            )
            context_label = (
                getattr(getattr(results, "context_cls", None), "label", "")
                or getattr(getattr(results, "context_mode", None), "label", "")
                or ""
            )
            macro_label = getattr(getattr(results, "macro_cls", None), "label", None)

        if not intent_raw:
            current_intent_info = state.get("intent_info") if isinstance(state.get("intent_info"), dict) else {}
            intent_raw = _as_dict(current_intent_info.get("intent_raw"))
        if not predict_raw:
            current_intent_info = state.get("intent_info") if isinstance(state.get("intent_info"), dict) else {}
            predict_raw = _as_dict(current_intent_info.get("predict_raw"))

        intent_raw_context_label = _label(_as_dict(intent_raw.get("context")).get("label") if isinstance(intent_raw.get("context"), dict) else intent_raw.get("context"))
        intent_raw_intent_label = _label(_as_dict(intent_raw.get("intent")).get("label") if isinstance(intent_raw.get("intent"), dict) else intent_raw.get("intent"))
        intent_raw_macro_label = _label(_as_dict(intent_raw.get("macro")).get("label") if isinstance(intent_raw.get("macro"), dict) else intent_raw.get("macro"))

        if _is_empty_value(context_label):
            context_label = intent_raw_context_label
        if _is_empty_value(intent_label):
            intent_label = intent_raw_intent_label
        if macro_label is None:
            macro_label = intent_raw_macro_label

        context_label = str(context_label or "").strip().lower()
        normalized_intent = _normalize_intent_label(intent_label)
        # Etiquetas de BERT antes de las reglas regex: con resultado híbrido se restauran, para que
        # las regex no influyan en la ruta ni en las etiquetas (enrutamiento híbrido sin regex).
        bert_intent_label, bert_context_label = normalized_intent, context_label

        # Deterministic override for calendar/publication-date questions.
        # The ML classifier is inconsistent across indicators for the same
        # semantic intent, so we force methodology routing here.
        if _is_calendar_intent(question):
            if normalized_intent != "method":
                logger.info(
                    "[INTENT_NODE] Calendar override: forcing intent 'method' (was=%s) for question=%r",
                    normalized_intent,
                    question[:120],
                )
            normalized_intent = "method"
            # Calendar questions are always self-contained; don't let the
            # follow-up branch swallow them.
            if context_label != "standalone":
                context_label = "standalone"

        # Override determinístico para "valor desestacionalizado": el
        # clasificador oscila entre method/value con baja confianza, pero el
        # usuario pide el valor de la serie. Forzamos intent='value' para
        # enrutar a data y dejar que las reglas de negocio resuelvan
        # calc_mode='prev_period' (variación t-1).
        if (
            normalized_intent == "method"
            and _is_value_desestacionalizado(question)
            and not _is_calendar_intent(question)
        ):
            logger.info(
                "[INTENT_NODE] Value-desestacionalizado override: intent 'method'->'value' for question=%r",
                question[:120],
            )
            normalized_intent = "value"

        payload_root = _predict_payload_root(predict_raw)
        current_intents = _as_dict(payload_root.get("intents"))
        current_norm = _as_dict(payload_root.get("entities_normalized"))
        # Un verbo de pedido ("Grafica…") etiquetado como actividad no debe pasar al contexto de la sesión.
        _activity_clean, _had_request_word = drop_non_activity_words(current_norm.get("activity"))
        if _had_request_word:
            current_norm["activity"] = _activity_clean

        # Override determinístico "primer dato" (req_form=earliest): las preguntas
        # por el PRIMER valor de PIB/IMACEC deben enrutar a DATA, no a RAG. El head
        # req_form del clasificador es muy confiable (>0.99), pero el head intent
        # oscila entre method/value para frases como "primer IMACEC" / "primer PIB",
        # lo que las derivaba a methodology (RAG). Enrutamos a data por la entidad
        # req_form, no por regex sobre el texto.
        _rf = current_intents.get("req_form") if isinstance(current_intents, dict) else None
        _req_form_label = str((_rf or {}).get("label") if isinstance(_rf, dict) else _rf or "").strip().lower()
        _indicator_norm = str(_first_non_empty(current_norm.get("indicator")) or "").strip().lower()
        if (
            normalized_intent in ("method", "other")
            and _req_form_label == "earliest"
            and _indicator_norm in ("pib", "imacec")
            and not _is_calendar_intent(question)
        ):
            logger.info(
                "[INTENT_NODE] Earliest override: intent '%s'->'value' (req_form=earliest, indicator=%s) for question=%r",
                normalized_intent, _indicator_norm, question[:120],
            )
            normalized_intent = "value"

        # Override determinístico "historia de publicación" (Rule19): preguntas
        # como "¿desde cuándo se publica el PIB?", "¿cuándo se publicó el primer
        # PIB?", "¿cuál es el PIB más antiguo?" o "¿qué compilaciones de
        # referencia existen?" NO piden una cifra: piden el año de inicio y el
        # cuadro de la BDE. Debe ir DESPUÉS del override earliest para ganarle
        # (el head req_form=earliest las arrastraba a DATA) y el nodo RAG las
        # responde de forma determinista con un solo enlace.
        # Rule22 (proyecciones) comparte este override: "cuál es la proyección
        # del PIB" tampoco pide una cifra publicada. Sin esto caería en DATA y
        # respondería el último trimestre en vez de derivar al IPoM.
        if _is_history_method_intent(question) or _is_projection_intent(question):
            if normalized_intent != "method":
                logger.info(
                    "[INTENT_NODE] Historia/proyección override: intent '%s'->'method' for question=%r",
                    normalized_intent, question[:120],
                )
            normalized_intent = "method"

        # Snapshot de entidades NER ANTES de cualquier mutación followup.
        # El gate out-of-scope debe juzgar la pregunta original (lo que el
        # clasificador extrajo del texto), no las entidades enriquecidas
        # con el indicador del turno previo. Sin este snapshot, una pregunta
        # fuera de alcance dentro de una sesión multi-turno hereda
        # indicator=pib/imacec del backfill y nunca dispararía el gate.
        _scope_snapshot_norm: Dict[str, Any] = {
            "indicator": current_norm.get("indicator"),
            "activity": current_norm.get("activity"),
            "region": current_norm.get("region"),
            "investment": current_norm.get("investment"),
        }

        if context_label == "followup":
            prev_intent_raw, prev_predict_raw = _extract_previous_turn_payload(intent_store, session_id, current_turn_id)
            prev_root = _predict_payload_root(prev_predict_raw)
            prev_norm = _as_dict(prev_root.get("entities_normalized"))
            indicator_missing = _is_empty_value(current_norm.get("indicator"))
            explicit_indicator = _has_explicit_indicator(payload_root)

            is_first_turn = bool(current_turn_id in (None, 0, 1))
            if is_first_turn or (not prev_intent_raw and not prev_predict_raw):
                if normalized_intent == "value" and explicit_indicator and not indicator_missing:
                    decision = "data"
                    context_label = "standalone"
                elif normalized_intent == "method" and explicit_indicator and not indicator_missing:
                    decision = "rag"
                    context_label = "standalone"
                else:
                    decision = "fallback"
            else:
                if macro_label in (0, "0") or normalized_intent in {"", "none", "other"}:
                    prev_macro = _label(_as_dict(prev_intent_raw.get("macro")).get("label") if isinstance(prev_intent_raw.get("macro"), dict) else prev_intent_raw.get("macro"))
                    prev_intent = _label(_as_dict(prev_intent_raw.get("intent")).get("label") if isinstance(prev_intent_raw.get("intent"), dict) else prev_intent_raw.get("intent"))
                    if macro_label in (0, "0") and prev_macro is not None:
                        macro_label = prev_macro
                    if normalized_intent in {"", "none", "other"} and not _is_empty_value(prev_intent):
                        normalized_intent = _normalize_intent_label(prev_intent)

                prev_indicator = _first_non_empty(prev_norm.get("indicator"))

                if normalized_intent == "value":
                    region_label = str(_label(current_intents.get("region")) or "").strip().lower()
                    activity_label = str(_label(current_intents.get("activity")) or "").strip().lower()
                    investment_label = str(_label(current_intents.get("investment")) or "").strip().lower()
                    activity_value = str(_first_non_empty(current_norm.get("activity")) or "").strip().lower()

                    applied_rule = False

                    if region_label == "specific" and not _is_empty_value(current_norm.get("region")) and indicator_missing:
                        if not _is_empty_value(prev_indicator):
                            current_norm["indicator"] = prev_indicator
                            applied_rule = True
                    elif activity_label == "specific" and indicator_missing and activity_value in _PIB_ACTIVITY_HINTS:
                        current_norm["indicator"] = "pib"
                        applied_rule = True
                    elif activity_label == "specific" and indicator_missing and activity_value in _IMACEC_ACTIVITY_HINTS:
                        current_norm["indicator"] = "imacec"
                        applied_rule = True
                    elif activity_label == "specific" and indicator_missing and activity_value in _PREVIOUS_ACTIVITY_HINTS:
                        if not _is_empty_value(prev_indicator):
                            current_norm["indicator"] = prev_indicator
                            applied_rule = True
                    elif investment_label == "specific" and not _is_empty_value(current_norm.get("investment")) and indicator_missing:
                        if not _is_empty_value(prev_indicator):
                            current_norm["indicator"] = prev_indicator
                            applied_rule = True

                    if applied_rule:
                        _backfill_time_fields(current_norm, prev_norm)
                        decision = "data"
                    else:
                        decision = "fallback"

                elif normalized_intent == "method":
                    if not explicit_indicator:
                        if _is_empty_value(prev_indicator):
                            decision = "fallback"
                        else:
                            current_norm["indicator"] = prev_indicator
                            decision = "rag"
                    elif indicator_missing:
                        if _is_empty_value(prev_indicator):
                            decision = "fallback"
                        else:
                            current_norm["indicator"] = prev_indicator
                            decision = "rag"
                    else:
                        decision = "rag"
                else:
                    decision = "fallback"

        else:
            if normalized_intent == "method":
                decision = "rag"
            elif macro_label in (0, "0", False):
                decision = "fallback"
            elif normalized_intent == "other" and context_label == "standalone":
                decision = "fallback"
            elif normalized_intent == "value":
                decision = "data"
            else:
                # Catch-all: el intent no es method/value/other conocido. Ocurre
                # cuando el clasificador devuelve una etiqueta fuera del conjunto
                # esperado (p. ej. variation/share/contribution, que metric_policy
                # sí entiende pero este árbol no) o cuando viene vacío. Degrada a
                # fallback SIN error visible, así que se registra: es la firma de
                # una etiqueta desconocida, no de una pregunta fuera de dominio.
                logger.warning(
                    "[INTENT_NODE] intent no reconocido en el árbol de ruteo -> fallback | "
                    "intent=%r macro=%r context=%r question=%r",
                    normalized_intent, macro_label, context_label, question[:120],
                )
                decision = "fallback"

        # Greeting gate: si la pregunta es solo un saludo, redirigimos al
        # nodo greeting (responde con saludo + invitación a consultar PIB/IMACEC).
        if _is_greeting(question):
            logger.info(
                "[INTENT_NODE] Greeting detected; overriding decision=%s -> 'greeting' for question=%r",
                decision,
                question[:120],
            )
            decision = "greeting"

        # Out-of-scope gate (capa A). Override final: si la pregunta no es
        # sobre PIB ni IMACEC, redirigimos al nodo scope_block. Usamos el
        # snapshot pre-followup para no contaminar el juicio con el
        # indicador heredado del turno previo.
        try:
            prev_indicator_for_scope = _first_non_empty(prev_norm.get("indicator")) if "prev_norm" in locals() else None
        except Exception:
            prev_indicator_for_scope = None

        # Si el clasificador no respondió (timeout o servicio caído), NO se
        # juzga el alcance: el gate correría con las entidades vacías y
        # `_indicator_not_allowed({})` devuelve True, de modo que cualquier
        # pregunta que no matchee la allowlist textual recibiría el guardrail
        # "Esta IA responde solamente consultas del PIB e IMACEC". Preguntas
        # legítimas como "¿y en marzo?" acaban rechazadas por una caída de
        # infraestructura. En ese caso se deja pasar a `fallback`, donde el LLM
        # sí recibe historial y entidades y puede intentar responder.
        # La BLOCKLIST sí se respeta: es puramente textual (dólar, TPM, IPC,
        # autoridades…) y no necesita entidades, así que el guardrail sigue
        # protegiendo los temas claramente ajenos incluso durante la caída.
        classifier_down = classification is None
        if classifier_down:
            if _OUT_OF_SCOPE_BLOCKLIST_RE.search(question or ""):
                logger.warning(
                    "[INTENT_NODE] sin clasificación, pero la consulta matchea la blocklist: "
                    "se mantiene fuera de alcance | question=%r", question[:120],
                )
                decision = "out_of_scope"
            else:
                logger.warning(
                    "[INTENT_NODE] sin clasificación (servicio caído o timeout): se omite el gate "
                    "de fuera de alcance y se enruta a fallback | question=%r", question[:120],
                )
                decision = "fallback"

        if not classifier_down and decision != "greeting" and _is_out_of_scope(
            question=question,
            current_norm=_scope_snapshot_norm,
            prev_indicator=prev_indicator_for_scope,
            context_label=context_label,
        ):
            logger.info(
                "[INTENT_NODE] Out-of-scope detected; overriding decision=%s -> 'out_of_scope' for question=%r",
                decision,
                question[:120],
            )
            decision = "out_of_scope"

        # R5 — preguntas fuera de PIB/IMACEC → nodo general (respuesta natural del LLM).
        # Incluye la blocklist (decisión de negocio 23-nov-2026). Los fallback ambiguos
        # (follow-ups sin regla, clasificador caído) siguen en fallback: pueden ser de dominio.
        if _general_node_enabled():
            clearly_out_of_domain = (
                macro_label in (0, "0", False)
                or (normalized_intent in ("other", "none", "") and context_label == "standalone")
            )
            if decision in ("greeting", "out_of_scope") or _is_greeting(question) or (
                decision == "fallback" and not classifier_down and clearly_out_of_domain
            ):
                logger.info("[INTENT_NODE] Fuera de dominio: decision=%s -> 'general' | question=%r",
                            decision, question[:120])
                decision = "general"

        # R3 — referencia al turno anterior ("grafica la serie anterior", "compárala…"):
        # si hay workspace guardado, se enruta a data reutilizando ese cuadro. Va al final
        # para ganarle a fallback/general; la blocklist (dólar, TPM…) nunca reusa el cuadro.
        reuse_workspace = False
        prev_workspace = _previous_workspace(state) if _context_workspace_enabled() else {}
        # Seguimiento de valor sin entidad nueva ("¿y el trimestre anterior?", "¿y en marzo?"): antes iba a
        # fallback (LLM sin datos: "no tengo el dato en el contexto"). Con serie activa se responde con datos.
        followup_value = (
            context_label == "followup"
            and normalized_intent in ("value", "")
            and decision in ("fallback", "out_of_scope")   # "¿y en marzo?" no nombra indicador: la compuerta lo marca fuera de alcance
            and macro_label not in (0, "0", False)            # el clasificador lo ve como tema económico
            and not classifier_down
        )
        if (
            prev_workspace
            and (_is_referential_followup(question) or followup_value)
            and not _OUT_OF_SCOPE_BLOCKLIST_RE.search(question or "")
            and (decision not in ("rag",) or _CHART_VERB_RE.search(question or ""))
            and not _question_names_other_indicator(question, prev_workspace.get("indicator"))
        ):
            logger.info(
                "[INTENT_NODE] Referencia al turno anterior: decision=%s -> 'data' reutilizando cuadro=%s",
                decision, prev_workspace.get("cuadro_name") or prev_workspace.get("cuadro_file"),
            )
            decision = "data"
            context_label = "followup"
            reuse_workspace = True

        # Clasificador híbrido (sólo con el modo activo en /sync): los estados del LLM deciden la
        # ruta según la tabla de hybrid_route.py; sin resultado del LLM se mantiene lo anterior.
        hybrid_out: Optional[Dict[str, Any]] = None
        fuera_tema: Optional[bool] = None   # turno sobre un tema ajeno (dólar, UF…): lo lee el turno siguiente
        hybrid_state = state.get("hybrid") if isinstance(state.get("hybrid"), dict) else None
        if hybrid_state and hybrid_state.get("result"):
            try:
                from orchestrator.classifier.hybrid import HybridResult
                from orchestrator.classifier.hybrid import classification_for_series
                from orchestrator.classifier.hybrid import resolve_hybrid_route

                hybrid_ws = _previous_workspace(state)
                hybrid_result = HybridResult.from_dict(hybrid_state["result"])
                # Sin blocklist: fuera de alcance lo decide el LLM (persona + PIB queda en alcance).
                # Turno anterior sobre un tema ajeno: en session_facts (persiste con Postgres; el checkpoint del
                # estado del agente no conserva el contexto) y, de respaldo, en el contexto del turno anterior.
                _prev_ctx = _as_dict(_as_dict(state.get("history")).get("context"))
                _prev_out = bool(_prev_ctx.get("fuera_tema"))
                if memory_adapter and session_id and hasattr(memory_adapter, "get_facts"):
                    try:
                        _prev_out = _prev_out or str((memory_adapter.get_facts(session_id) or {}).get("fuera_tema")) == "1"
                    except Exception:
                        logger.debug("[INTENT_NODE] facts de sesión no disponibles", exc_info=True)
                hybrid_route = resolve_hybrid_route(hybrid_result, has_workspace=bool(hybrid_ws),
                                                    workspace_indicator=(hybrid_ws or {}).get("indicator"),
                                                    prev_out_of_scope=_prev_out,
                                                    question=question)
                if _prev_out:
                    logger.info("[INTENT_NODE] turno anterior fuera de alcance (tema ajeno); regla=%s",
                                hybrid_route.rule if hybrid_route else None)
                fuera_tema = bool(hybrid_route is not None and hybrid_route.rule.startswith(
                    ("1_fuera_de_alcance_tema_ajeno", "1b_fuera_de_alcance")))
                if memory_adapter and session_id and hasattr(memory_adapter, "set_facts"):
                    try:
                        memory_adapter.set_facts(session_id, {"fuera_tema": "1" if fuera_tema else "0"})
                    except Exception:
                        logger.debug("[INTENT_NODE] no se pudo guardar fuera_tema", exc_info=True)
                if hybrid_route is not None:
                    logger.info("[INTENT_NODE] híbrido: decision=%s -> %s%s (regla %s)", decision,
                                hybrid_route.decision, f"/{hybrid_route.sub}" if hybrid_route.sub else "",
                                hybrid_route.rule)
                    decision = hybrid_route.decision
                    # Las reglas regex no deciden: se descartan sus cambios de etiquetas y de workspace.
                    normalized_intent, context_label = bert_intent_label, bert_context_label
                    reuse_workspace = bool(hybrid_route.reuse_workspace and hybrid_ws)
                    if reuse_workspace:
                        prev_workspace = hybrid_ws
                        context_label = "followup"
                    named_series = [x for x in hybrid_route.series if not x.get("referencia_sesion")]
                    # BERT caído: la clasificación se arma con la serie del LLM (mismo normalizador).
                    if classification is None and decision == "data" and hybrid_route.series:
                        classification = classification_for_series(question, hybrid_route.series[0], None)
                        normalized_intent = "value"
                        intent_raw = classification.intent_raw
                        predict_raw = classification.predict_raw
                    # Una serie nombrada distinta de la que tomó BERT (BERT colapsa al primer valor):
                    # manda la serie del LLM.
                    elif decision == "data" and not reuse_workspace and len(named_series) == 1 \
                            and _bert_indicator_differs(classification, named_series[0]):
                        logger.info("[INTENT_NODE] híbrido: se usa la serie del LLM (%s) en vez de la de BERT",
                                    named_series[0].get("indicador"))
                        classification = classification_for_series(question, named_series[0], classification)
                        intent_raw = classification.intent_raw
                        predict_raw = classification.predict_raw
                    hybrid_out = {
                        **hybrid_state,
                        "route": {**hybrid_route.to_dict(), "series": hybrid_route.series},
                        "force_plot": hybrid_route.force_plot,
                    }
                else:
                    hybrid_out = {**hybrid_state, "route": None, "force_plot": False}
            except Exception:
                logger.exception("[INTENT_NODE] resolución híbrida falló; se mantiene decision=%s", decision)

        if isinstance(payload_root, dict):
            payload_root["entities_normalized"] = current_norm

        if classification is not None:
            try:
                classification.intent = normalized_intent
                classification.context = context_label
                classification.macro = macro_label
                classification.intent_raw = intent_raw
                classification.predict_raw = predict_raw
            except Exception:
                logger.debug("[INTENT_NODE] Unable to mutate classification payload", exc_info=True)

        logger.info(
            "[INTENT_NODE] PIBOT_INTENT_ROUTE | intent_cls=%s | context_cls=%s | decision=%s",
            normalized_intent,
            context_label,
            decision,
        )

        intent_envelope = dict(state.get("intent") or {})
        intent_envelope["macro_cls"] = macro_label
        intent_envelope["intent_cls"] = normalized_intent
        intent_envelope["context_cls"] = context_label
        intent_envelope["intent"] = normalized_intent
        intent_envelope["context_mode"] = decision

        entities = _clone_entities(state.get("entities"))
        primary_entity = _ensure_entity_slot(entities, 0)

        prior_entity = extract_latest_entity_from_history(state.get("history"))
        if prior_entity:
            _merge_entity_fields(
                primary_entity,
                {
                    "indicator": prior_entity.get("indicator") or prior_entity.get("indicador"),
                    "activity": prior_entity.get("activity"),
                    "seasonality": prior_entity.get("seasonality"),
                    "region": prior_entity.get("region"),
                    "period": prior_entity.get("period"),
                },
            )

        for key in ("indicator", "activity", "seasonality", "region", "period"):
            primary_entity.setdefault(key, None)

        indicator_value = current_norm.get("indicator")
        if not _is_empty_value(indicator_value):
            primary_entity["indicator"] = indicator_value
            primary_entity["indicador"] = indicator_value
        for key in ("activity", "seasonality", "region", "period", "frequency"):
            value = current_norm.get(key)
            if not _is_empty_value(value):
                primary_entity[key] = value

        intent_info = _build_intent_info_from_state(
            state,
            classification,
            intent_raw,
            predict_raw,
            normalized_intent,
            context_label,
            macro_label,
        )

        result: Dict[str, Any] = {
            "route_decision": decision,
            "intent": intent_envelope,
            "entities": entities,
            "intent_info": intent_info,
            "classification": classification,
        }
        if reuse_workspace or fuera_tema is not None:
            context = dict(state.get("context") or {})
            if reuse_workspace:
                context["reuse_workspace"] = True
                result["workspace"] = dict(prev_workspace)
            if fuera_tema is not None:
                context["fuera_tema"] = fuera_tema
            result["context"] = context
        if hybrid_out is not None:
            result["hybrid"] = hybrid_out
        return result

    return intent_node


def make_router_node():
    def router_node(state: AgentState) -> AgentState:
        decision = state.get("route_decision", "fallback")
        entities = _clone_entities(state.get("entities"))
        primary_entity = _ensure_entity_slot(entities, 0)
        history_entity = extract_latest_entity_from_history(state.get("history"))
        history_payload = {}
        if history_entity:
            history_payload = {
                "indicator": history_entity.get("indicator") or history_entity.get("indicador"),
                "activity": history_entity.get("activity"),
                "seasonality": history_entity.get("seasonality"),
                "region": history_entity.get("region"),
                "investment": history_entity.get("investment"),
                "price": history_entity.get("price"),
                "frequency": history_entity.get("frequency"),
                "period": history_entity.get("period"),
            }
        _merge_entity_fields(primary_entity, history_payload)

        logger.info("[ROUTER_NODE] routing=%s", decision)
        return {"route_decision": decision, "entities": entities}

    return router_node


__all__ = [
    "make_ingest_node",
    "make_intent_node",
    "make_router_node",
]
