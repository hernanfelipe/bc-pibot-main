"""Clasificador modular basado en el flujo legacy de original orchestrator"""
from __future__ import annotations

import json
import logging
import os
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from orchestrator.normalizer.normalizer import (
    coerce_specific_class_labels,
    coerce_req_form_from_period_and_frequency,
    normalize_entities,
)
from orchestrator.utils.http_client import post_json
from config import PREDICT_URL
from registry import get_intent_router, get_series_interpreter

logger = logging.getLogger(__name__)

# Timeouts
PREDICT_TIMEOUT_SECONDS = float(os.getenv("PREDICT_TIMEOUT_SECONDS", "10"))


def _use_local_jointbert() -> bool:
    return os.getenv("USE_JOINTBERT_CLASSIFIER", "false").lower() in {"1", "true", "yes", "on"}


# ============================================================
# DATA CLASSES
# ============================================================

@dataclass
class ClassificationResult:
    """Resultado de la clasificación de una consulta económica."""
    intent: Optional[str] = None  # Intención ('value', 'methodology', 'ambiguous', etc.)
    confidence: Optional[float] = None  # Confianza del modelo
    entities: Optional[dict] = None  # Entidades raw extraídas
    normalized: Optional[dict] = None  # Entidades normalizadas
    text: Optional[str] = None
    words: Optional[List[str]] = None
    slot_tags: Optional[List[str]] = None
    calc_mode: Optional[dict] = None
    activity: Optional[dict] = None
    region: Optional[dict] = None
    investment: Optional[dict] = None
    req_form: Optional[dict] = None
    macro: Optional[int] = None
    context: Optional[str] = None
    intent_raw: Optional[dict] = None
    predict_raw: Optional[dict] = None


# ============================================================
# SHARED MODEL ACCESSORS
# ============================================================

def get_router_model(path: Optional[str] = None):
    """Singleton IntentRouter (cached en registry.py)."""
    return get_intent_router(path)


def get_series_interpreter_model(path: Optional[str] = None):
    """Singleton SeriesInterpreter (cached en registry.py)."""
    return get_series_interpreter(path)


def load_intent_router(path: Optional[str] = None):
    """Alias simple para obtener el IntentRouter compartido."""
    return get_router_model(path)


def load_series_interpreter(path: Optional[str] = None):
    """Alias simple para obtener el SeriesInterpreter compartido."""
    return get_series_interpreter_model(path)


def predict_with_router(query: str) -> Any:
    """
    Predice la intención usando el IntentRouter compartido.

    Args:
        query: Texto a clasificar.

    Returns:
        Resultado retornado por el IntentRouter.
    """
    router = load_intent_router()
    if router is None:
        logger.debug("IntentRouter unavailable; returning None")
        return None
    return router.predict(query)


def predict_with_interpreter(query: str) -> Any:
    """
    Predice interpretaciones de series usando el SeriesInterpreter compartido.

    Args:
        query: Texto a interpretar.

    Returns:
        Resultado retornado por el SeriesInterpreter.
    """
    interpreter = load_series_interpreter()
    if interpreter is None:
        logger.debug("SeriesInterpreter unavailable; returning None")
        return None
    return interpreter.predict(query)


def predict_with_router_and_interpreter(query: str) -> Dict[str, Any]:
    """Ejecuta predicción usando IntentRouter y SeriesInterpreter con caché global.

    Args:
        query: Texto a clasificar/interpetar.

    Returns:
        Dict con llaves `router` y `interpreter` conteniendo las respuestas de cada modelo.
    """
    router_out = predict_with_router(query)
    interpreter_out = predict_with_interpreter(query)
    return {"router": router_out, "interpreter": interpreter_out}


# ============================================================
# HELPER FUNCTIONS
# ============================================================

def _build_history_text(history: Optional[List[Dict[str, str]]]) -> str:
    """Concatena el historial en formato 'role: content' por línea."""
    if not history:
        return ""
    try:
        return "\n".join(f"{m.get('role', '')}: {m.get('content', '')}" for m in history)
    except Exception:
        logger.exception("Failed to build history_text")
        return ""


def _extract_normalized_scalar(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
        return None
    if isinstance(value, dict):
        for key in ("standard_name", "normalized", "label", "value", "text_normalized"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
            if isinstance(candidate, list):
                for item in candidate:
                    if isinstance(item, str) and item.strip():
                        return item.strip()
    return None


def _extract_label(value: Any) -> Any:
    if isinstance(value, dict):
        return value.get("label")
    return value


def _extract_confidence(value: Any) -> Optional[float]:
    if isinstance(value, dict):
        confidence = value.get("confidence")
        return confidence if isinstance(confidence, (int, float)) else None
    return value if isinstance(value, (int, float)) else None


def _coalesce_defined(primary: Any, fallback: Any) -> Any:
    if primary is None:
        return fallback
    if isinstance(primary, str) and not primary.strip():
        return fallback
    return primary


def _intent_label_from_interpretation(predict_source: Dict[str, Any], key: str) -> Any:
    intents = predict_source.get("intents") if isinstance(predict_source, dict) else {}
    intents = intents if isinstance(intents, dict) else {}
    payload = intents.get(key)
    return _extract_label(payload)


def _intent_payload_from_interpretation(predict_source: Dict[str, Any], key: str) -> Any:
    intents = predict_source.get("intents") if isinstance(predict_source, dict) else {}
    intents = intents if isinstance(intents, dict) else {}
    payload = intents.get(key)
    if isinstance(payload, dict):
        return payload
    label = _extract_label(payload)
    return {"label": label} if label is not None else None


def _coerce_entities_payload(entities_payload: Any) -> Dict[str, List[str]]:
    if not isinstance(entities_payload, dict):
        return {}

    coerced: Dict[str, List[str]] = {}
    for key, value in entities_payload.items():
        key_text = str(key).strip()
        if not key_text:
            continue

        values: List[str] = []
        if isinstance(value, list):
            for item in value:
                if item is None:
                    continue
                item_text = str(item).strip()
                if item_text:
                    values.append(item_text)
        elif value is not None:
            value_text = str(value).strip()
            if value_text:
                values.append(value_text)

        coerced[key_text] = values

    return coerced


def _normalize_for_classifier(question: str) -> str:
    """Despoja acentos SOLO en el texto que ve el clasificador.

    La pregunta original se conserva intacta para las reglas, el RAG y la
    respuesta: aquí solo se toca el payload del modelo.

    Por qué existe: el tokenizer WordPiece del JointBERT produce sub-tokens
    distintos para ``cuál`` y ``cual``. Medido sobre las 128 preguntas de
    ``qa/PAUTA_QA.xlsx``, **10 de las 60 acentuadas (16,7%) cambian alguna
    cabecera** al quitar la tilde. Normalizando siempre, la invariancia pasa a
    ser 100% POR CONSTRUCCIÓN: la misma pregunta produce la misma clasificación
    esté acentuada o no.

    Por qué viene APAGADA por defecto: normalizar también cambia el resultado
    en el 23,3% de las preguntas acentuadas a nivel post-reglas, y **no está
    verificado que el cambio sea a mejor**. Hay un argumento a favor —el corpus
    de entrenamiento parece no acentuado (``qa/questions.txt``: 38 ``cual`` y 0
    ``cuál``), así que la forma sin tilde está en distribución y la acentuada
    no—, pero es un indicio, no una prueba. Actívala con
    ``CLASSIFIER_NORMALIZE_INPUT=true`` y contrasta con
    ``tools/score_classifier.py`` antes de dejarla puesta.
    """
    if os.getenv("CLASSIFIER_NORMALIZE_INPUT", "false").strip().lower() not in {"1", "true", "yes", "on"}:
        return question
    if not question:
        return question
    # Solo acentos: no se toca el caso ni la puntuación, para minimizar el delta
    # respecto del texto con el que se entrenó el modelo.
    normalized = unicodedata.normalize("NFKD", question)
    normalized = "".join(c for c in normalized if not unicodedata.combining(c))
    if normalized != question:
        logger.debug("[CLASSIFIER] entrada normalizada: %r -> %r", question[:80], normalized[:80])
    return normalized


def _post_predict_with_retry(question: str) -> Any:
    """Llama al servicio de clasificación; reintenta si falla o agota el timeout.

    El servicio remoto a veces tarda más que el timeout en la primera llamada (arranque en frío):
    sin reintento la consulta queda sin clasificar y se enruta a ``fallback``, que responde
    "no tengo acceso a la serie" aunque el usuario pida algo tan simple como graficar el IMACEC.
    ``PREDICT_RETRIES`` (default 1) son reintentos adicionales; 0 desactiva.
    """
    retries = max(0, int(os.getenv("PREDICT_RETRIES", "1")))
    for attempt in range(retries + 1):
        try:
            return post_json(PREDICT_URL, {"text": question}, timeout=PREDICT_TIMEOUT_SECONDS)
        except Exception as exc:
            if attempt >= retries:
                raise
            logger.warning(
                "[CLASSIFIER_API] intento %d/%d falló (%s: %s); reintentando",
                attempt + 1, retries + 1, type(exc).__name__, exc,
            )


def _fetch_prediction(question: str) -> Any:
    """Obtiene el dict de clasificación del backend configurado.

    Es la ÚNICA costura entre el modelo y el resto del pipeline: todo lo que
    viene después (parseo, normalización, reglas de negocio, selección de cuadro)
    consume este dict, no el modelo. Por eso cambiar de clasificador no obliga a
    tocar nada más.

    ``CLASSIFIER_BACKEND``:
      - ``jointbert`` (default) — servicio externo en PREDICT_URL. Sin cambios.
      - ``llm``                 — clasificación con LLM (orchestrator/classifier/llm_classifier).
      - ``shadow``              — JointBERT manda y el LLM corre en paralelo solo
                                  para registrar el diff. Riesgo cero para el
                                  usuario; sirve para acumular evidencia real
                                  antes de decidir el cambio.
    """
    backend = os.getenv("CLASSIFIER_BACKEND", "jointbert").strip().lower()
    question = _normalize_for_classifier(question)

    if backend == "llm":
        from orchestrator.classifier.hybrid import predict_with_llm
        return predict_with_llm(question)

    authoritative = _post_predict_with_retry(question)

    if backend == "shadow":
        try:
            from orchestrator.classifier.hybrid import predict_with_llm
            _log_shadow_diff(question, authoritative, predict_with_llm(question))
        except Exception as exc:
            logger.warning("[SHADOW] el clasificador LLM falló: %s: %s", type(exc).__name__, exc)

    return authoritative


def _log_shadow_diff(question: str, ref: Any, alt: Any) -> None:
    """Registra, cabecera a cabecera, en qué difiere el LLM de JointBERT."""
    def heads(payload: Any) -> Dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        routing = payload.get("routing") or {}
        intents = ((payload.get("interpretation") or {}).get("intents")) or {}
        out: Dict[str, Any] = {}
        for name, src in (("macro", routing), ("intent", routing), ("context", routing)):
            out[name] = _extract_label(src.get(name))
        for name in ("calc_mode", "req_form", "activity", "region", "investment"):
            out[name] = _extract_label(intents.get(name))
        return out

    a, b = heads(ref), heads(alt)
    diffs = {k: (a.get(k), b.get(k)) for k in a if a.get(k) != b.get(k)}
    logger.info(
        "[SHADOW] question=%r diffs=%d %s",
        question[:120], len(diffs),
        json.dumps(diffs, ensure_ascii=False, default=str) if diffs else "(idénticos)",
    )


def _classify_with_jointbert(question: str) -> ClassificationResult:
    """
    Clasificación usando APIs remotas (o modelo local si está habilitado).
    Clasificación usando APIs remotas (o modelo local si está habilitado).
    """
    if _use_local_jointbert():
        logger.warning("USE_JOINTBERT_CLASSIFIER enabled but local classifier is unavailable; using API flow")

    predict_result = _fetch_prediction(question)
    return classification_from_prediction(question, predict_result)


def classification_from_prediction(question: str, predict_result: Any) -> ClassificationResult:
    """Convierte una respuesta con el shape de ``/predict`` en ``ClassificationResult``.

    Separada de ``_classify_with_jointbert`` para reutilizarla con payloads armados en
    código (clasificador híbrido: una clasificación por serie). Sin cambios de lógica.
    """
    logger.debug("[PREDICT_API] response=%s", predict_result)
    predict_result_dict: Dict[str, Any] = predict_result if isinstance(predict_result, dict) else {}
    interpretation = predict_result_dict.get("interpretation")
    predict_raw_for_state: Dict[str, Any] = dict(predict_result_dict) if isinstance(predict_result_dict, dict) else {}
    if isinstance(interpretation, dict):
        predict_source = interpretation
        if not isinstance(predict_raw_for_state.get("interpretation"), dict):
            predict_raw_for_state["interpretation"] = interpretation
    else:
        predict_source = predict_result_dict
        fallback_interpretation = predict_source if isinstance(predict_source, dict) else {}
        predict_raw_for_state = {
            **predict_raw_for_state,
            "interpretation": fallback_interpretation,
        }
    predict_result = predict_result_dict

    entities_api_raw = predict_source.get("entities")
    if entities_api_raw is None and isinstance(predict_result_dict.get("entities"), dict):
        entities_api_raw = predict_result_dict.get("entities")
    entities_api = _coerce_entities_payload(entities_api_raw)

    routing_payload = predict_result_dict.get("routing")
    if not isinstance(routing_payload, dict):
        routing_payload = predict_source.get("routing")
    routing_payload = routing_payload if isinstance(routing_payload, dict) else {}
    routing_intent = routing_payload.get("intent") if isinstance(routing_payload.get("intent"), dict) else {}
    routing_macro = routing_payload.get("macro") if isinstance(routing_payload.get("macro"), dict) else {}
    routing_context = routing_payload.get("context") if isinstance(routing_payload.get("context"), dict) else {}
    routing_intent_label = _extract_label(routing_intent)
    routing_context_label = _extract_label(routing_context)

    calc_mode_label = _intent_label_from_interpretation(predict_source, "calc_mode")
    req_form_label = _intent_label_from_interpretation(predict_source, "req_form")
    activity_payload = _intent_payload_from_interpretation(predict_source, "activity")
    region_payload = _intent_payload_from_interpretation(predict_source, "region")
    investment_payload = _intent_payload_from_interpretation(predict_source, "investment")
    activity_label = _extract_label(activity_payload)
    region_label = _extract_label(region_payload)
    investment_label = _extract_label(investment_payload)
    try:
        normalized = normalize_entities(
            entities=entities_api,
            calc_mode=calc_mode_label,
            req_form=req_form_label,
            intents={
                "intent": routing_intent_label,
                "context": routing_context_label,
                "activity": activity_payload,
                "region": region_payload,
                "investment": investment_payload,
            },
        )
    except Exception as exc:
        logger.exception("[CLASSIFIER_API] Failed to recompute entities_normalized")
        raise RuntimeError("Failed to recompute entities_normalized from /predict response") from exc

    req_form_label = coerce_req_form_from_period_and_frequency(req_form_label, normalized)
    activity_label, region_label, investment_label = coerce_specific_class_labels(
        activity_label=activity_label,
        region_label=region_label,
        investment_label=investment_label,
        normalized_entities=normalized,
    )

    interpretation_state = predict_raw_for_state.get("interpretation")
    if isinstance(interpretation_state, dict):
        interpretation_state = dict(interpretation_state)
    else:
        interpretation_state = {}
    interpretation_state["entities"] = entities_api
    interpretation_state["entities_normalized"] = normalized
    predict_raw_for_state["interpretation"] = interpretation_state

    # Extraer intención y entidades desde el payload unificado de PREDICT_URL
    intent = routing_intent_label
    entities = entities_api
    macro = _extract_label(routing_macro)
    context = routing_context_label
    confidence = _extract_confidence(routing_intent)

    # Mostrar predicción completa
    logger.info("[CLASSIFIER_API] intent=%s confidence=%s macro=%s context=%s", intent, confidence, macro, context)
    logger.debug("[CLASSIFIER_API] Raw entities: %s", entities)
    logger.debug("[CLASSIFIER_API] Normalized entities: %s", normalized)
    
    text = (
        interpretation.get("text")
        if isinstance(interpretation, dict)
        else None
    ) or predict_result_dict.get("text") or question

    return ClassificationResult(
        intent=intent,
        confidence=confidence,
        entities=entities,
        normalized=normalized,
        text=text,
        words=predict_source.get("words") or [],
        slot_tags=predict_source.get("slot_tags") or predict_source.get("slots") or [],
        calc_mode=calc_mode_label,
        activity=activity_payload,
        region=region_payload,
        investment=investment_payload,
        req_form=req_form_label,
        macro=macro,
        context=context,
        intent_raw={"routing": routing_payload},
        predict_raw=predict_raw_for_state,
    )

def classify_question_with_history(
    question: str, history: Optional[List[Dict[str, str]]]
) -> Tuple[ClassificationResult, str]:
    """Clasificación y construcción de history_text."""
    
    t_start = time.perf_counter()
    logger.info("[CLASSIFICATION] Iniciando clasificación de la consulta | question='%s'", question)
    try:
        classification = _classify_with_jointbert(question)
    except Exception as exc:
        t_end = time.perf_counter()
        logger.error("[CLASSIFICATION] ERROR al clasificar | time='%s' | error=%s", t_end - t_start, exc)
        raise
    
    # Extraer indicador normalizado
    indicator: Optional[str] = None
    if classification.normalized and isinstance(classification.normalized, dict):
        indicator = _extract_normalized_scalar(classification.normalized.get('indicator'))
    
    t_end = time.perf_counter()
    logger.info(
        "[CLASSIFICATION] Clasificación finalizada (%.3fs) | intent=%s | confidence=%.3f | indicator=%s",
        t_end - t_start,
        classification.intent,
        classification.confidence or 0.0,
        indicator,
    )
    
    
    # Fallback: asegurarse de que quede registrado en el archivo de log configurado por RUN_MAIN_LOG,
    # pero sin truncar ni reescribir; solo append.
    try:
        logs_dir = os.path.join(os.path.abspath(os.path.dirname(__file__)), "..", "logs")
        os.makedirs(logs_dir, exist_ok=True)
        fixed = os.getenv("RUN_MAIN_LOG", "").strip() or "run_main.log"
        path = os.path.join(logs_dir, fixed)
        predict_raw = classification.predict_raw or {}
        interpretation = predict_raw.get("interpretation") if isinstance(predict_raw.get("interpretation"), dict) else predict_raw
        interpretation = interpretation if isinstance(interpretation, dict) else {}
        interpretation_intents = interpretation.get("intents") or {}
        entities_normalized = interpretation.get("entities_normalized") or {}
        routing = predict_raw.get("routing") or {}

        def _first_or_none(value: Any) -> Any:
            if isinstance(value, list):
                return next((item for item in value if item not in (None, "")), None)
            return value

        def _intent_label(key: str) -> Any:
            intent_payload = interpretation_intents.get(key)
            if isinstance(intent_payload, dict):
                return intent_payload.get("label")
            return intent_payload

        mapped = {
            "indicator": _first_or_none(entities_normalized.get("indicator"))
            or _first_or_none((classification.normalized or {}).get("indicator")),
            "seasonality": _first_or_none(entities_normalized.get("seasonality"))
            or _first_or_none((classification.normalized or {}).get("seasonality")),
            "frequency": _first_or_none(entities_normalized.get("frequency"))
            or _first_or_none((classification.normalized or {}).get("frequency")),
            "period": entities_normalized.get("period")
            or (classification.normalized or {}).get("period"),
            "calc_mode_cls": _intent_label("calc_mode"),
            "activity_cls": _intent_label("activity"),
            "region_cls": _intent_label("region"),
            "investment_cls": _intent_label("investment"),
            "req_form_cls": _intent_label("req_form"),
            "macro_cls": (routing.get("macro") or {}).get("label"),
            "intent_cls": (routing.get("intent") or {}).get("label"),
            "context_cls": (routing.get("context") or {}).get("label"),
        }
        statuses = {
            key: "PRESENT" if value not in (None, "", [], {}) else "MISSING"
            for key, value in mapped.items()
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(
                "[CLASSIFIER_FILE] intent=%s confidence=%.3f indicator=%s\n"
                % (classification.intent, classification.confidence or 0.0, indicator)
            )
            f.write("[CLASSIFIER_FILE] PREDICT_RAW=%s\n" % (predict_raw,))
            f.write("[CLASSIFIER_FILE] MAPPED_PARAMS=\n")
            f.write("Key                                  | Status     | Value\n")
            f.write("-------------------------------------+------------+--------------------------\n")
            for key in sorted(mapped.keys()):
                status = statuses.get(key, "MISSING")
                raw_value = mapped.get(key)
                value = "(empty)" if raw_value in (None, "", [], {}) else str(raw_value)
                f.write(f"{key:<37} | {status:<10} | {value}\n")
            f.write("[CLASSIFIER_FILE] PREDICT_RAW=%s\n" % (predict_raw,))
            f.write("[CLASSIFIER_FILE] MAPPED_PARAMS=\n")
            f.write("Key                                  | Status     | Value\n")
            f.write("-------------------------------------+------------+--------------------------\n")
            for key in sorted(mapped.keys()):
                status = statuses.get(key, "MISSING")
                raw_value = mapped.get(key)
                value = "(empty)" if raw_value in (None, "", [], {}) else str(raw_value)
                f.write(f"{key:<37} | {status:<10} | {value}\n")
    except Exception:
        pass
    history_text = _build_history_text(history)
    return classification, history_text


def build_intent_info(cls: Optional[ClassificationResult]) -> Optional[Dict[str, Any]]:
    """Normaliza el resultado del clasificador al intent_info que consume el LLM."""
    if cls is None:
        return None
    try:
        # Extraer indicador desde normalized
        indicator: Optional[str] = None
        if cls.normalized and isinstance(cls.normalized, dict):
            indicator = _extract_normalized_scalar(cls.normalized.get('indicator'))
        
        return {
            "intent": cls.intent or "unknown",
            "score": cls.confidence or 0.0,
            "entities": cls.entities or {},
            "normalized": cls.normalized or {},
            "intent_raw": cls.intent_raw or {},
            "predict_raw": cls.predict_raw or {},
            "indicator": indicator,
            "spans": [],
            "macro": cls.macro,
            "context": cls.context,
            "calc_mode": cls.calc_mode,
            "activity": cls.activity,
            "region": cls.region,
            "investment": cls.investment,
            "req_form": cls.req_form,
            "words": cls.words or [],
            "slot_tags": cls.slot_tags or [],
            "text": cls.text,
        }
    except Exception:
        logger.exception("build_intent_info failed")
        return None
