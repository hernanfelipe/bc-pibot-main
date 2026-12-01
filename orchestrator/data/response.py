"""Punto de entrada del nodo DATA: generación de respuesta en streaming.

Orquesta el loop de function calling OpenAI para responder preguntas sobre
series del Banco Central de Chile. Importa los módulos desacoplados:
  - _tools.py        → TOOLS, handle_tool_call, _sanitize_contribution_tool_result
  - _prompt.py       → SYSTEM_PROMPT, _build_initial_messages
  - _instructions.py → instrucciones dinámicas por contexto
  - _export.py       → CSV/XLSX y source footer
  - _prefetch.py     → prefetch determinista nivel/participación

Flujo de stream_data_response:
  1. Inicializar cliente OpenAI.
  2. Construir mensajes: system_prompt + context_payload + instrucciones dinámicas.
  3. Prefetch si aplica (nivel o participación).
  4. Loop de tool calling (hasta MAX_TOOL_LOOPS=16):
     a. LLM genera texto o tool_calls.
     b. Si tool_calls → ejecutar handle_tool_call y appender resultado.
     c. Si sin tool_calls → respuesta final, agregar footer + CSV marker.
  5. Yield de cada fragmento de texto al caller (LangGraph StreamWriter).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import asdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from langgraph.types import StreamWriter

from orchestrator import runtime as debug_timing
from orchestrator.data._export import (
    _build_csv_markers,
    _build_fallback_csv_marker,
    _build_filtered_source_url,
    _build_full_history_csv_marker,
    _build_source_footer,
    _resolve_selected_series_context,
)
from orchestrator.data._instructions import (
    _BDE_SERIES_BROWSER_URL,
    _MONTH_NAMES,
    _QUARTER_LABELS,
    _build_annual_pib_completeness_instruction,
    _build_contribution_activity_focus_instruction,
    _build_contribution_ranking_polarity_instruction,
    _build_earliest_data_instruction,
    _build_economy_wording_instruction,
    _build_historical_imacec_instruction,
    _build_historical_pib_yoy_instruction,
    _build_incomplete_period_instruction,
    _build_metric_priority_instruction,
    _build_missing_activity_instruction,
    _build_no_explicit_period_latest_instruction,
    _build_original_series_force_instruction,
    _build_prevalidated_missing_specific_activity_instruction,
    _build_recommendation_length_instruction,
    _build_region_alias_note_instruction,
    _build_relative_period_fallback_instruction,
    _build_seasonality_strict_instruction,
    _build_specific_contribution_directness_instruction,
    _build_special_query_mapping_instruction,
    _build_value_no_rescale_instruction,
    _is_participation_cuadro,
    _is_participation_level_query,
    _is_specific_contribution_query,
)
from orchestrator.data._prefetch import (
    _build_level_prefetch_messages,
    _build_share_prefetch_messages,
)
from orchestrator.data._prompt import _build_initial_messages
from orchestrator.data import view as _turn_view
from orchestrator.data._tools import (
    BUSCAR_SERIE_INSTRUCTION,
    INSPECT_VIEW_INSTRUCTION,
    PLOT_SERIES_INSTRUCTION,
    TOOLS,
    _sanitize_contribution_tool_result,
    build_tools,

    ensure_frequency,
    handle_tool_call,
    last_period,
    metric_available,
    reconcile_chart_metric,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Eventos UI (patrón eStudio): pasos de tools y gráficos por un canal lateral.
# stream_data_response hace yield de dicts {"ui_event": {...}} sólo con
# UI_EVENTS_ENABLED; el nodo data los emite y nunca los mezcla con el texto.
# ---------------------------------------------------------------------------
TOOL_TITLES: Dict[str, str] = {
    "list_series": "Buscando series",
    "get_series_data": "Consultando datos",
    "search_periods": "Buscando períodos",
    "rank_series": "Ordenando series",
    "get_extrema": "Buscando máximos y mínimos",
    "get_metadata": "Leyendo metadata",
    "plot_series": "Actualizando gráfico",
    "inspect_view": "Leyendo vista",
    "forecast_series": "Calculando pronóstico",
}


# Con un gráfico activo, estas frases piden actualizarlo (comparar, agregar, cambiar tipo o rango).
_CHART_UPDATE_RE = re.compile(
    r"\bcomp[aá]r|\bagreg|\ba[nñ]ad|\bsuma(le|r)?\b|\bquit|\bsaca|\bcambi|\ben\s+barras|\bcolumnas|"
    r"\b[aá]rea\b|\bdesde\s+(19|20)\d{2}|\bhasta\s+(19|20)\d{2}|\bjunto\s+(a|con)\b|\bversus\b|\bvs\.?\b",
    re.IGNORECASE,
)

_CHART_REQUEST_RE = re.compile(
    r"gr[aá]f(ic|íc)|\bplot|visualiz|\bchart\b|mu[eé]str(a|ame)(la|lo|las|los)?\s+(en\s+)?(un\s+)?gr",
    re.IGNORECASE,
)


def _flag(name: str) -> bool:
    try:
        import config

        return bool(getattr(config, name, False))
    except Exception:  # pragma: no cover
        return False


def _ui_events_enabled() -> bool:
    return _flag("UI_EVENTS_ENABLED")


def _period_ctx_from_args(args: Dict[str, Any]) -> Dict[str, str]:
    """Período pedido en una llamada a get_series_data: {'period_start', 'period_end'} (vacío si no hay)."""
    if not isinstance(args, dict):
        return {}
    if args.get("period"):
        value = str(args["period"])
        return {"period_start": value, "period_end": value}
    out: Dict[str, str] = {}
    if args.get("period_start"):
        out["period_start"] = str(args["period_start"])
    if args.get("period_end"):
        out["period_end"] = str(args["period_end"])
    return out


_TURN_SERIES_MAX = 16   # mismo tope que chart_spec


def _record_turn_series(acc: List[str], ids: Any) -> None:
    """Acumula series consultadas en el turno sin repetir (el tope se aplica al final, ver _turn_series_order)."""
    for sid in ids or []:
        sid = str(sid or "").strip()
        if sid and sid not in acc and len(acc) < 4 * _TURN_SERIES_MAX:
            acc.append(sid)


def _turn_series_order(final_ctx: Dict[str, Any], ids: List[str]) -> List[str]:
    """La serie principal primero; si sobran series se recorta el MEDIO del orden consultado.

    El ranking viene ordenado (mayores alzas … mayores caídas): cortar el final dejaba fuera justo las mayores
    incidencias negativas (p. ej. Servicios personales -1,1 pp en el PIB del 1T 2020).
    """
    main = str((final_ctx or {}).get("series_id") or "")
    rest = [x for x in ids if x != main]
    room = _TURN_SERIES_MAX - (1 if main else 0)
    if len(rest) > room:
        head = (room + 1) // 2
        rest = rest[:head] + rest[len(rest) - (room - head):]
    return ([main] if main else []) + rest


def _build_workspace_messages(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    """R3: historial reciente + serie activa del turno anterior como mensajes de sistema."""
    out: List[Dict[str, str]] = []
    history = payload.get("conversation_history") or []
    if isinstance(history, list) and history:
        lines = [f"{h.get('role')}: {h.get('content')}" for h in history if isinstance(h, dict)]
        out.append({
            "role": "system",
            "content": (
                "HISTORIAL RECIENTE DE LA CONVERSACION (sólo para entender referencias como "
                "'la serie anterior', 'grafícala' o 'compárala'; no repitas cifras del historial "
                "sin volver a consultarlas con las tools):\n" + "\n".join(lines)
            ),
        })
    ws = payload.get("workspace") if isinstance(payload.get("workspace"), dict) else None
    if ws and ws.get("series_ids"):
        rango = ""
        if ws.get("period_start") or ws.get("period_end"):
            rango = (
                f" Período consultado en el turno anterior: {ws.get('period_start') or 'inicio'} a "
                f"{ws.get('period_end') or 'último dato'}. Si el usuario pide otro período relativo "
                "('¿y en septiembre?', 'el trimestre anterior', 'el mismo mes del año pasado'), "
                "interprétalo respecto a ese período y conserva el año salvo que indique otro."
            )
        out.append({
            "role": "system",
            "content": (
                f"SERIE ACTIVA DEL TURNO ANTERIOR: cuadro '{ws.get('cuadro_name')}', "
                f"series_id {', '.join(map(str, ws['series_ids']))}, frecuencia {ws.get('frequency') or '—'}.{rango} "
                "Si el usuario se refiere a 'la serie anterior', 'la misma serie', 'grafícala' o similar, "
                "usa exactamente estas series. Si pide comparar con otra serie, búscala con list_series "
                "en el cuadro actual."
            ),
        })
    last_spec = ws.get("last_spec") if ws else None
    if isinstance(last_spec, dict) and _flag("CHART_TOOLS_ENABLED"):
        out.append({
            "role": "system",
            "content": (
                "HAY UN GRÁFICO ACTIVO en el panel del usuario: "
                + json.dumps(last_spec, ensure_ascii=False)
                + ". Si el usuario pide comparar, agregar, quitar o cambiar series, el rango o el tipo de "
                "gráfico, vuelve a llamar plot_series con la spec actualizada (mismo rango salvo que pida otro) "
                "y comenta las cifras clave."
            ),
        })
    return out


def _wording_instruction(view_freq: Optional[str], entities_ctx: Dict[str, Any], observations: Dict[str, Any]) -> Optional[str]:
    """Redacción según la frecuencia (anual → "en términos anuales") y la valoración del PIB (del nombre del cuadro)."""
    from orchestrator.classifier.hybrid import indicator_family, normalize_freq

    fent = entities_ctx.get("frequency_ent")
    fent = (fent[0] if fent else None) if isinstance(fent, (list, tuple)) else fent
    freq = normalize_freq(view_freq) or normalize_freq(fent) or normalize_freq(observations.get("frequency"))
    parts: List[str] = []
    if freq == "A":
        parts.append(
            "FRECUENCIA ANUAL: para la variación respecto al año anterior escribe 'en términos anuales' o 'respecto al "
            "año anterior', no 'respecto al mismo período del año anterior' (esa fórmula es para meses y trimestres)."
        )
    cuadro = str(observations.get("cuadro_name") or "")
    low = cuadro.lower()
    ind = entities_ctx.get("indicator_ent")
    ind = (ind[0] if ind else "") if isinstance(ind, (list, tuple)) else ind
    if (indicator_family(ind) or indicator_family(cuadro)) == "pib" and cuadro:
        valuation = ("volumen a precios del año anterior encadenado (PIB real)" if "volumen" in low or "encadenad" in low
                     else "precios corrientes (PIB nominal)" if "corriente" in low else None)
        if valuation:
            parts.append(f"VALORACIÓN: menciona una vez que las cifras del PIB están en {valuation}, según el cuadro consultado.")
    return " ".join(parts) or None


def _fix_chart_title(chart_payload: Dict[str, Any]) -> None:
    """Si el título nombra un indicador que no quedó graficado ("IMACEC desde 2020 con PIB" con sólo el PIB),
    se recalcula desde las series graficadas. Determinista: familia del indicador (IMACEC/PIB), sin regex."""
    from orchestrator.classifier.hybrid import indicator_family

    spec = chart_payload.get("spec") or {}
    chart = spec.get("chart") or {}
    title = str(chart.get("title") or "")
    series = [x for x in spec.get("series") or [] if isinstance(x, dict)]
    if not title or not series:
        return
    plotted = {indicator_family(x.get("name") or x.get("series_id") or "") for x in series}
    plotted |= {indicator_family(x.get("cuadro_name") or "") for x in chart_payload.get("sources") or []
                if isinstance(x, dict)}
    words = title.lower().replace(",", " ").replace(":", " ").split()
    named_in_title = {fam for fam in ("imacec", "pib") if fam in words}
    if named_in_title <= plotted:
        return
    names = [str(x.get("name") or x.get("series_id")) for x in series]
    new_title = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " y " + names[-1]
    if spec.get("period_start"):
        new_title += f" desde {str(spec['period_start'])[:4]}"
    chart["title"] = new_title[:160]
    logger.info("[DATA_RESPONSE] título del gráfico corregido: %r -> %r", title, chart["title"])


def _keep_active_series(spec: Dict[str, Any], active: List[Dict[str, Any]], searched: List[str],
                        mode: Optional[str]) -> List[str]:
    """Modo "actualizar": si el gráfico agrega una serie buscada en otro cuadro, conserva las del gráfico activo.

    Devuelve los series_id reincorporados. "Grafica solo el PIB" llega como modo "nuevo" y no se toca.
    """
    if mode != "actualizar" or not active or not searched or not isinstance(spec.get("series"), list):
        return []
    ids = [str((x or {}).get("series_id")) for x in spec["series"] if isinstance(x, dict)]
    if not any(sid in searched for sid in ids):
        return []
    missing = [x for x in active if str(x.get("series_id")) not in ids]
    if not missing:
        return []
    keep = [{k: v for k, v in x.items() if k in ("series_id", "name", "type", "axis")} for x in missing]
    spec["series"] = keep + list(spec["series"])
    return [str(x["series_id"]) for x in missing]


def _build_analysis_message(question: str, observations: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """R9: notes del análisis curado si coincide con el cuadro ya elegido (no cambia el ruteo)."""
    try:
        import config
        from orchestrator.catalog.sync import matching_analysis

        analysis = matching_analysis(
            question,
            str(observations.get("cuadro_id") or ""),
            float(getattr(config, "ANALYSES_MIN_SCORE", 0.5)),
        )
    except Exception:  # noqa: BLE001 — el catálogo nunca debe romper la respuesta
        logger.debug("[DATA_RESPONSE] catálogo de análisis no disponible", exc_info=True)
        return None
    if not analysis:
        return None
    debug_timing.note("data.analysis", analysis.get("id"))
    spec = analysis.get("default_spec") or {}
    content = f"ANÁLISIS DE REFERENCIA '{analysis.get('id')}': {analysis.get('notes', '')}"
    if spec:
        series = [{"series_id": sid, **meta} for sid, meta in (analysis.get("series") or {}).items()]
        content += "\nSpec sugerida si se pide gráfico: " + json.dumps({**spec, "series": series}, ensure_ascii=False)
    return {"role": "system", "content": content}


def _tool_event(name: str, status: str, ok: Optional[bool] = None) -> Dict[str, Any]:
    event: Dict[str, Any] = {"type": "tool", "name": name, "status": status, "title": TOOL_TITLES.get(name, name)}
    if ok is not None:
        event["ok"] = ok
    return {"ui_event": event}


# ---------------------------------------------------------------------------
# OpenAI client (importación opcional para no fallar si openai no está instalado)
# ---------------------------------------------------------------------------
try:
    from openai import OpenAI as _OpenAI
except Exception:
    _OpenAI = None  # type: ignore[assignment,misc]

try:
    from config import get_httpx_client as _get_httpx_client
except Exception:
    _get_httpx_client = None  # type: ignore[assignment]


# ===========================================================================
# Formateo de períodos y mensajes informativos (API pública)
# ===========================================================================

def format_period_labels(period_str: str, freq: str) -> Tuple[str, ...]:
    """Convierte una fecha ISO (YYYY-MM-DD) en una etiqueta de período legible.

    Args:
        period_str: Fecha en formato ISO o año (e.g. ``"2025-03-31"``, ``"2025"``).
        freq: Frecuencia — ``"m"`` (mensual), ``"q"`` (trimestral), ``"a"`` (anual).

    Returns:
        Tupla con al menos un elemento: la etiqueta formateada.
        Retorna ``("--",)`` si no se puede parsear.
    """
    text = str(period_str or "").strip()
    if not text:
        return ("--",)

    freq_lower = str(freq or "").strip().lower()

    quarter_match = re.fullmatch(r"((?:19|20)\d{2})-Q([1-4])", text, re.IGNORECASE)
    if quarter_match:
        year = int(quarter_match.group(1))
        quarter = int(quarter_match.group(2))
        return (f"{_QUARTER_LABELS.get(quarter, '--')} {year}",)

    parts = text[:10].split("-")

    if len(parts) == 1:
        match = re.match(r"^(19|20)\d{2}$", parts[0])
        if match:
            return (f"el año {parts[0]}",)
        return ("--",)

    if len(parts) < 2:
        return ("--",)

    try:
        year = int(parts[0])
        month = int(parts[1])
    except (ValueError, IndexError):
        return ("--",)

    if month < 1 or month > 12:
        return ("--",)

    if freq_lower == "m":
        return (f"{_MONTH_NAMES.get(month, '--')} {year}",)
    if freq_lower == "q":
        quarter = ((month - 1) // 3) + 1
        return (f"{_QUARTER_LABELS.get(quarter, '--')} {year}",)
    if freq_lower == "a":
        return (f"el año {year}",)

    return (f"{_MONTH_NAMES.get(month, '--')} {year}",)


def build_no_series_message(
    *,
    requested_activity: Optional[str] = None,
    indicator_label: Optional[str] = None,
    seasonality_unavailable: Optional[Dict[str, Any]] = None,
) -> str:
    """Genera un mensaje amigable cuando no se encuentra la serie solicitada.

    Args:
        requested_activity: Actividad que el usuario solicitó (puede ser None).
        indicator_label: Indicador que el usuario solicitó (puede ser None).
        seasonality_unavailable: Cuando se proporciona, indica que la combinación
            indicador + desestacionalizada no está disponible para el período
            solicitado (usualmente pre-1996). Espera claves ``{"indicator":
            str, "year": int, "floor_year": int}``.

    Returns:
        Mensaje en español listo para mostrar al usuario.
    """
    if seasonality_unavailable:
        ind = str(seasonality_unavailable.get("indicator") or "").strip().upper() or "la serie"
        year = seasonality_unavailable.get("year")
        floor = seasonality_unavailable.get("floor_year") or 1996
        parts: List[str] = []
        parts.append(
            f"La serie **{ind} desestacionalizada** solo está disponible desde {floor}. "
            f"Para el período solicitado{f' ({year})' if year else ''} no existe versión desestacionalizada."
        )
        parts.append(
            f"Puedes consultar la serie histórica de **{ind}** (sin ajuste estacional) "
            f"que está disponible desde 1960, o reformular tu pregunta a partir de {floor}."
        )
        parts.append(
            f"También puedes buscar y ver series en 🔗 [Catálogo BDE]({_BDE_SERIES_BROWSER_URL})."
        )
        return " ".join(parts)

    parts = []

    if indicator_label and requested_activity:
        parts.append(
            f"No encontré datos de **{indicator_label}** para la actividad "
            f"**{requested_activity}** en la Base de Datos Estadística del Banco Central."
        )
    elif indicator_label:
        parts.append(
            f"No encontré la serie de **{indicator_label}** solicitada "
            f"en la Base de Datos Estadística del Banco Central."
        )
    elif requested_activity:
        parts.append(
            f"No encontré datos para la actividad **{requested_activity}** "
            f"en la Base de Datos Estadística del Banco Central."
        )
    else:
        parts.append(
            "No pude identificar la serie solicitada en la Base de Datos Estadística "
            "del Banco Central de Chile."
        )

    parts.append(
        "Puedes reformular tu pregunta o consultar el catálogo de series disponibles."
    )

    parts.append(
        f"También puedes buscar y ver series en 🔗 [Catálogo BDE]({_BDE_SERIES_BROWSER_URL})."
    )

    return " ".join(parts)


def handle_no_series(
    *,
    question: str,
    entities: List[Dict[str, Any]],
    ent,
    writer: Optional[StreamWriter],
    emit_fn,
    first_non_empty_fn,
) -> Dict[str, Any]:
    """Construye la respuesta cuando no se encontró familia o serie en catálogo."""
    primary_entity = entities[0] if isinstance(entities, list) and entities else {}
    requested_activity = None
    if isinstance(primary_entity, dict):
        requested_activity = first_non_empty_fn(primary_entity.get("activity"))
        if requested_activity is not None:
            requested_activity = str(requested_activity).strip()

    if requested_activity in {None, "", "[]", "none", "null"}:
        requested_activity = None

    indicator_candidate = ent.indicator_ent
    if indicator_candidate in (None, "", [], {}, ()):
        indicator_candidate = (
            first_non_empty_fn(primary_entity.get("indicator"))
            if isinstance(primary_entity, dict)
            else None
        )
    indicator_label = str(indicator_candidate or "").strip().upper()
    if indicator_label in {"", "[]", "NONE", "NULL"}:
        indicator_label = None

    # PIB/IMACEC desestacionalizado para período previo a la disponibilidad de la serie SA (pre-1996).
    seasonality_unavailable: Optional[Dict[str, Any]] = None
    try:
        seasonality_val = str(getattr(ent, "seasonality_ent", "") or "").strip().lower()
        indicator_norm = str(getattr(ent, "indicator_ent", "") or "").strip().lower()
        if seasonality_val == "sa" and indicator_norm in {"pib", "imacec"}:
            period_list = list(getattr(ent, "period_ent", None) or [])
            ref_year: Optional[int] = None
            for p in period_list:
                m = re.search(r"((?:19|20)\d{2})", str(p or ""))
                if m:
                    ref_year = int(m.group(1))
                    break
            floor_year = 1996
            if ref_year is not None and ref_year < floor_year:
                seasonality_unavailable = {
                    "indicator": indicator_norm,
                    "year": ref_year,
                    "floor_year": floor_year,
                }
    except Exception:
        seasonality_unavailable = None

    text = build_no_series_message(
        requested_activity=requested_activity,
        indicator_label=indicator_label,
        seasonality_unavailable=seasonality_unavailable,
    )

    logger.warning("[DATA_NODE] %s", text)
    emit_fn(text, writer)
    return {
        "output": text,
        "entities": entities,
        "parsed_point": None,
        "parsed_range": None,
        "series": None,
        "data_classification": asdict(ent),
    }


# ---------------------------------------------------------------------------
# Loop principal de streaming con function calling
# ---------------------------------------------------------------------------

def stream_data_response(
    payload: Dict[str, Any],
) -> Iterable[Any]:
    """Genera la respuesta en streaming usando OpenAI function calling.

    El LLM usa herramientas (tools) para consultar los datos del payload
    data_store en lugar de recibir un contexto pre-formateado.

    Args:
        payload: Diccionario con las claves:
            - question (str): pregunta original del usuario.
            - observations (dict): payload completo del data_store JSON
              (contiene series, clasificación, metadata, etc.).

    Yields:
        Fragmentos de texto (``str``) de la respuesta del LLM. Con
        ``UI_EVENTS_ENABLED`` también dicts ``{"ui_event": {...}}`` (pasos de
        tools y gráficos) que el consumidor no debe concatenar al texto.
    """
    if _OpenAI is None:
        logger.error("[DATA_RESPONSE] openai no disponible")
        yield "El servicio de generación de respuestas no está disponible."
        return

    question = payload.get("question", "")
    observations = payload.get("observations") or {}
    entities_ctx = payload.get("entities") if isinstance(payload.get("entities"), dict) else {}
    if "question" not in entities_ctx:
        entities_ctx = {**entities_ctx, "question": question}
    timing = payload.get("_timing") if isinstance(payload.get("_timing"), dict) else None
    calc_mode_ctx = str(entities_ctx.get("calc_mode_cls") or "").strip().lower()
    if not calc_mode_ctx:
        calc_mode_ctx = str((observations.get("classification") or {}).get("calc_mode") or "").strip().lower()

    model = os.getenv("OPENAI_MODEL", "gpt-4.1")
    # Temperatura baja para maximizar reproducibilidad en respuestas factúales.
    # Con temperatura > 0 el modelo a veces violaba reglas especiales (ej. nivel vs yoy_pct)
    # entre ejecuciones idénticas del mismo prompt.
    temperature = float(os.getenv("DATA_RESPONSE_TEMPERATURE", "0.0"))
    max_tool_loops = int(os.getenv("MAX_TOOL_LOOPS", "16"))

    try:
        client = _OpenAI(http_client=_get_httpx_client()) if _get_httpx_client else _OpenAI()
    except Exception:
        logger.exception("[DATA_RESPONSE] Error inicializando OpenAI client")
        yield "Error al conectar con el modelo de lenguaje."
        return

    messages = _build_initial_messages()
    context_payload = {
        "calc_mode": calc_mode_ctx or None,
        "entities": entities_ctx,
    }
    messages.append(
        {
            "role": "system",
            "content": (
                "CONTEXTO DE CLASIFICACION (usar para priorizar metricas): "
                + json.dumps(context_payload, ensure_ascii=False)
            ),
        }
    )
    if _flag("CONTEXT_WORKSPACE_ENABLED"):
        messages.extend(_build_workspace_messages(payload))
    if _flag("ANALYSES_ENABLED"):
        analysis_msg = _build_analysis_message(question, observations)
        if analysis_msg:
            messages.append(analysis_msg)
    is_specific_contribution_query = _is_specific_contribution_query(
        question=question,
        entities_ctx=entities_ctx,
    )
    # En cuadros de participación (% del PIB) sin variación explícita → calc_mode='share'.
    effective_calc_mode = calc_mode_ctx
    if _is_participation_level_query(question, observations):
        effective_calc_mode = "share"
    # En consultas del PRIMER dato (date_direction='earliest') NO se inyecta la
    # instrucción genérica de métrica: su redacción de ejemplo ancla al "período
    # analizado" reciente y compite con la regla de dato más antiguo, provocando
    # que el LLM derive al último período (bug IMACEC desest. / PIB trimestral).
    # La instrucción earliest ya define su propia métrica (pct/yoy) y período.
    is_earliest_ctx = str(entities_ctx.get("date_direction") or "").strip().lower() == "earliest"
    strict_priority_instruction = _build_metric_priority_instruction(effective_calc_mode)
    if strict_priority_instruction and not is_specific_contribution_query and not is_earliest_ctx:
        messages.append({"role": "system", "content": strict_priority_instruction})
    seasonality_strict_instruction = _build_seasonality_strict_instruction(
        entities_ctx=entities_ctx,
        observations=observations,
    )
    if seasonality_strict_instruction:
        messages.append({"role": "system", "content": seasonality_strict_instruction})
    incomplete_period_instruction = _build_incomplete_period_instruction(
        question=question,
        entities_ctx=entities_ctx,
        observations=observations,
    )
    if incomplete_period_instruction:
        messages.append({"role": "system", "content": incomplete_period_instruction})
    relative_period_fallback_instruction = _build_relative_period_fallback_instruction(
        question=question,
        entities_ctx=entities_ctx,
        observations=observations,
    )
    if relative_period_fallback_instruction:
        messages.append({"role": "system", "content": relative_period_fallback_instruction})
    no_explicit_period_instruction = _build_no_explicit_period_latest_instruction(
        question=question,
        entities_ctx=entities_ctx,
        observations=observations,
    )
    if no_explicit_period_instruction:
        messages.append({"role": "system", "content": no_explicit_period_instruction})
    prevalidated_missing_specific_activity_instruction = _build_prevalidated_missing_specific_activity_instruction(
        entities_ctx=entities_ctx,
        observations=observations,
    )
    if prevalidated_missing_specific_activity_instruction:
        messages.append({"role": "system", "content": prevalidated_missing_specific_activity_instruction})
    missing_activity_instruction = _build_missing_activity_instruction(
        entities_ctx=entities_ctx,
        observations=observations,
    )
    if missing_activity_instruction:
        messages.append({"role": "system", "content": missing_activity_instruction})
    # Cuando alguna de las dos instrucciones de "actividad no disponible" está activa,
    # se bloquean tool calls y prefetch para evitar que el LLM mezcle la negativa con
    # un número de otra serie (producía respuestas contradictorias).
    activity_unavailable_mode = bool(
        prevalidated_missing_specific_activity_instruction
        or missing_activity_instruction
    )
    contribution_activity_focus_instruction = _build_contribution_activity_focus_instruction(
        question=question,
        entities_ctx=entities_ctx,
        observations=observations,
    )
    if contribution_activity_focus_instruction:
        messages.append({"role": "system", "content": contribution_activity_focus_instruction})
    contribution_ranking_polarity_instruction = _build_contribution_ranking_polarity_instruction(
        question=question,
        entities_ctx=entities_ctx,
        observations=observations,
    )
    if contribution_ranking_polarity_instruction:
        messages.append({"role": "system", "content": contribution_ranking_polarity_instruction})
    economy_wording_instruction = _build_economy_wording_instruction(
        question=question,
        entities_ctx=entities_ctx,
    )
    if economy_wording_instruction:
        messages.append({"role": "system", "content": economy_wording_instruction})
    special_query_mapping_instruction = _build_special_query_mapping_instruction(
        question=question,
        entities_ctx=entities_ctx,
    )
    if special_query_mapping_instruction:
        messages.append({"role": "system", "content": special_query_mapping_instruction})
    specific_contribution_directness_instruction = _build_specific_contribution_directness_instruction(
        question=question,
    )
    if specific_contribution_directness_instruction:
        messages.append({"role": "system", "content": specific_contribution_directness_instruction})
    value_no_rescale_instruction = _build_value_no_rescale_instruction(
        question=question,
        entities_ctx=entities_ctx,
    )
    if value_no_rescale_instruction:
        messages.append({"role": "system", "content": value_no_rescale_instruction})
    original_series_force_instruction = _build_original_series_force_instruction(
        question=question,
        entities_ctx=entities_ctx,
    )
    if original_series_force_instruction:
        messages.append({"role": "system", "content": original_series_force_instruction})
    messages.append({"role": "system", "content": _build_recommendation_length_instruction()})
    annual_pib_instruction = _build_annual_pib_completeness_instruction(
        question=question,
        entities_ctx=entities_ctx,
        observations=observations,
    )
    if annual_pib_instruction:
        messages.append({"role": "system", "content": annual_pib_instruction})
    historical_pib_yoy_instruction = _build_historical_pib_yoy_instruction(
        question=question,
        entities_ctx=entities_ctx,
    )
    if historical_pib_yoy_instruction:
        messages.append({"role": "system", "content": historical_pib_yoy_instruction})
    historical_imacec_instruction = _build_historical_imacec_instruction(
        question=question,
        entities_ctx=entities_ctx,
    )
    if historical_imacec_instruction:
        messages.append({"role": "system", "content": historical_imacec_instruction})
    hist_floor = entities_ctx.get("historical_floor_instruction")
    if hist_floor:
        messages.append({"role": "system", "content": hist_floor})
    # Nota de cobertura/redacción de Rule20 (sin PIB comunal, sin velocidad
    # regional, métrica del ahorro externo). Se inyecta verbatim, igual que
    # historical_floor_instruction.
    answer_note = entities_ctx.get("answer_note")
    if answer_note:
        messages.append({"role": "system", "content": answer_note})
    earliest_instruction = _build_earliest_data_instruction(
        entities_ctx, observations, calc_mode=effective_calc_mode or calc_mode_ctx
    )
    if earliest_instruction:
        messages.append({"role": "system", "content": earliest_instruction})
    region_alias_instruction = _build_region_alias_note_instruction(entities_ctx)
    if region_alias_instruction:
        messages.append({"role": "system", "content": region_alias_instruction})
    # Clasificador híbrido: contexto adicional (consulta mixta datos + metodología).
    if isinstance(payload.get("extra_system"), str) and payload["extra_system"].strip():
        messages.append({"role": "system", "content": payload["extra_system"]})
    messages.append({"role": "user", "content": question})

    fetched_series: List[Dict[str, Any]] = []  # track get_series_data results
    selected_series_ctx: Optional[Dict[str, str]] = None
    # Período que realmente consultó el modelo (R3): sirve para interpretar "¿y en septiembre?"
    selected_period_ctx: Dict[str, str] = {}
    # PLAN_GRAFICO_CONTINUIDAD: TODAS las series consultadas en el turno (get_series_data + rank_series) y la
    # métrica usada, para que "grafícame lo anterior" grafique lo mismo que se respondió.
    turn_series_ids: List[str] = []
    turn_metric: Optional[str] = None
    tool_calls_elapsed_ms = 0.0

    # --- Prefetch determinista para consultas de NIVEL / PARTICIPACIÓN ---
    # Si podemos resolver serie + período desde observations, inyectamos un par
    # assistant(tool_calls) + tool(content) sintético. La primera llamada al LLM
    # usa tool_choice="none" para que redacte directamente con ese payload.
    level_prefetch = (
        _build_share_prefetch_messages(question, entities_ctx, observations)
        or _build_level_prefetch_messages(question, entities_ctx, observations)
    )
    # Con los flags apagados build_tools() == TOOLS (mismas tools que antes).
    active_tools = build_tools()
    if _flag("CHART_TOOLS_ENABLED"):
        messages.append({"role": "system", "content": PLOT_SERIES_INSTRUCTION})
        active_ws = payload.get("workspace") if isinstance(payload.get("workspace"), dict) else {}
        chart_update = bool(active_ws.get("last_spec")) and bool(_CHART_UPDATE_RE.search(question or ""))
        force_plot = bool(payload.get("force_plot"))   # clasificador híbrido: graficar=1
        if force_plot and not chart_update:
            messages.append({"role": "system", "content": (
                ("El usuario quiere modificar el gráfico activo: DEBES llamar plot_series con la spec actualizada "
                 "(agrega, quita o cambia series, tipo o rango según lo pedido) antes de responder en texto.")
                if active_ws.get("last_spec") else
                "El usuario pidió un gráfico: DEBES llamar plot_series (con la serie activa si se refiere a ella) "
                "antes de responder en texto."
            )})
        if chart_update:
            messages.append({"role": "system", "content": (
                "El usuario está modificando el gráfico activo: DEBES llamar plot_series con la spec "
                "actualizada (agrega, quita o cambia las series, el tipo o el rango según lo pedido) antes "
                "de responder en texto."
            )})
        # El prefetch fuerza tool_choice="none": si se pide un gráfico, el LLM
        # necesita poder llamar plot_series.
        if chart_update or force_plot or _CHART_REQUEST_RE.search(question or ""):
            level_prefetch = None
    if _flag("INSPECT_VIEW_ENABLED"):
        messages.append({"role": "system", "content": INSPECT_VIEW_INSTRUCTION})

    # Vista única del turno (PLAN_AJUSTES_3 §2.3): texto y gráfico con la misma frecuencia y métrica.
    view = _turn_view.TurnView.from_dict(payload.get("turn_view")) if _turn_view.enabled() else None
    _ws_for_view = payload.get("workspace") if isinstance(payload.get("workspace"), dict) else {}
    chart_context = bool(payload.get("force_plot") or _ws_for_view.get("last_spec") or (view and view.chart_turn))
    if _flag("CHART_TOOLS_ENABLED"):
        if chart_context and callable(observations.get("_series_finder")):
            messages.append({"role": "system", "content": BUSCAR_SERIE_INSTRUCTION})
        else:
            # buscar_serie sólo con un gráfico pedido o activo (agregar series de otro cuadro).
            active_tools = [t for t in active_tools if (t.get("function") or {}).get("name") != "buscar_serie"]
    if view is not None and view.chart_turn and view.instruction():
        messages.append({"role": "system", "content": view.instruction()})
    # Redacción por frecuencia y valoración (PLAN_QA_V3 §5.6), determinista desde datos estructurados.
    _style = _wording_instruction(view.frequency if view else None, entities_ctx, observations)
    if _style:
        messages.append({"role": "system", "content": _style})
    # Series del gráfico activo: buscar_serie las devuelve como siguiente paso y, en modo "actualizar",
    # un gráfico que agrega una serie buscada no puede perder las que ya estaban (determinista, sin regex).
    _active_spec = _ws_for_view.get("last_spec") if isinstance(_ws_for_view.get("last_spec"), dict) else {}
    active_chart_series = [x for x in (_active_spec.get("series") or []) if isinstance(x, dict) and x.get("series_id")]
    if active_chart_series:
        observations["_active_chart_series"] = [str(x["series_id"]) for x in active_chart_series]
        _names = ", ".join(f"{x.get('name') or x['series_id']} ({x['series_id']})" for x in active_chart_series)
        _mode = payload.get("graficar_modo")
        if _mode == "nuevo":
            messages.append({"role": "system", "content": (
                f"GRÁFICO ACTIVO: {_names}. El usuario pidió un gráfico NUEVO: grafica sólo las series que pide ahora "
                "(no agregues las del gráfico activo).")})
        elif _mode != "actualizar" and chart_context:
            # Sin clasificador híbrido no hay señal estructurada: decide el LLM, con las series activas ya cargadas.
            messages.append({"role": "system", "content": (
                f"GRÁFICO ACTIVO: {_names} (ya cargadas en este turno, aunque sean de otro cuadro). Si el usuario pide "
                "graficar o agregar otra serie y no dice 'solo' o 'en vez de', llama plot_series con las series del "
                "gráfico activo MÁS la nueva, en una frecuencia común. Si pide reemplazarlo, grafica sólo la nueva.")})
    searched_series: List[str] = [str(x) for x in payload.get("_preloaded_series") or []]

    first_call_tool_choice: Any = None
    if payload.get("multi_series"):
        # Varias series de distintos cuadros: sin prefetch ni negativa de actividad de una sola serie.
        level_prefetch = None
        activity_unavailable_mode = False
    # En modo "actividad no disponible" descartamos cualquier prefetch para que
    # el LLM no reciba valores numéricos que pueda mezclar con la negativa.
    if activity_unavailable_mode:
        level_prefetch = None
        first_call_tool_choice = "none"
    if level_prefetch is not None:
        messages.append(level_prefetch["assistant_msg"])
        messages.append(level_prefetch["tool_msg"])
        first_call_tool_choice = "none"
        fetched_series.append(level_prefetch["fetched"])
        selected_series_ctx = level_prefetch["series_ctx"]

    try:
        for iteration_idx in range(max_tool_loops):
            loop_t0 = time.perf_counter()
            call_kwargs: Dict[str, Any] = {
                "model": model,
                "messages": messages,
                "tools": active_tools,
                "temperature": temperature,
                "stream": True,
            }
            if iteration_idx == 0 and first_call_tool_choice is not None:
                call_kwargs["tool_choice"] = first_call_tool_choice
            elif activity_unavailable_mode:
                call_kwargs["tool_choice"] = "none"
            stream = client.chat.completions.create(**call_kwargs)

            tool_calls_by_idx: Dict[int, Dict[str, str]] = {}
            content_chunks: List[str] = []

            for chunk in stream:
                choice = chunk.choices[0] if chunk.choices else None
                if not choice:
                    continue
                delta = choice.delta

                if delta and delta.content:
                    content_chunks.append(delta.content)
                    yield delta.content

                if delta and delta.tool_calls:
                    for tc_delta in delta.tool_calls:
                        idx = tc_delta.index
                        if idx not in tool_calls_by_idx:
                            tool_calls_by_idx[idx] = {
                                "id": "", "name": "", "arguments": "",
                            }
                        if tc_delta.id:
                            tool_calls_by_idx[idx]["id"] = tc_delta.id
                        if tc_delta.function:
                            if tc_delta.function.name:
                                tool_calls_by_idx[idx]["name"] = tc_delta.function.name
                            if tc_delta.function.arguments:
                                tool_calls_by_idx[idx]["arguments"] += tc_delta.function.arguments

            debug_timing.record(
                f"data.llm_call_{iteration_idx + 1}",
                (time.perf_counter() - loop_t0) * 1000.0,
            )

            if tool_calls_by_idx:
                messages.append({
                    "role": "assistant",
                    "content": "".join(content_chunks) or None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": tc["arguments"],
                            },
                        }
                        for _, tc in sorted(tool_calls_by_idx.items())
                    ],
                })
                for _, tc in sorted(tool_calls_by_idx.items()):
                    fn_args = json.loads(tc["arguments"])
                    if _ui_events_enabled():
                        yield _tool_event(tc["name"], "start")
                    view_changes: List[str] = []
                    if view is not None and isinstance(fn_args, dict):
                        if tc["name"] == "plot_series":
                            _vspec = fn_args.get("spec") if isinstance(fn_args.get("spec"), dict) else fn_args
                            _kept = _keep_active_series(_vspec, active_chart_series, searched_series,
                                                        payload.get("graficar_modo"))
                            if _kept:
                                view_changes.append(f"se mantienen las series del gráfico activo: {', '.join(_kept)}")
                            _ids = [str((x or {}).get("series_id")) for x in (_vspec.get("series") or [])
                                    if isinstance(x, dict) and x.get("series_id")]
                            view_changes += view.align_plot(
                                _vspec,
                                frequency_available=lambda f, _ids=_ids: all(
                                    ensure_frequency(observations, sid, f) for sid in _ids),
                                last_period=lambda f, _ids=_ids: last_period(observations, _ids, f),
                                metric_available=lambda f, m, _ids=_ids: metric_available(observations, _ids, f, m),
                                n_series=len(_ids),
                            )
                        else:
                            view_changes = view.align_text_tool(tc["name"], fn_args)
                        if view_changes:
                            logger.info("[DATA_RESPONSE] vista del turno: %s", "; ".join(view_changes))
                    if view is None and tc["name"] == "plot_series" and isinstance(fn_args, dict):
                        _raw_spec = fn_args.get("spec") if isinstance(fn_args.get("spec"), dict) else fn_args
                        _ws_spec = (payload.get("workspace") or {}).get("last_spec") if isinstance(payload.get("workspace"), dict) else None
                        _fixed = reconcile_chart_metric(
                            _raw_spec.get("metric") or "", question, calc_mode_ctx,
                            (_ws_spec or {}).get("metric", "") if isinstance(_ws_spec, dict) else "",
                        )
                        if _raw_spec.get("metric") and _fixed != _raw_spec.get("metric"):
                            logger.info("[DATA_RESPONSE] plot_series metric %s -> %s (coherencia con el texto)",
                                        _raw_spec.get("metric"), _fixed)
                            _raw_spec["metric"] = _fixed
                    with debug_timing.phase(f"data.tool.{tc['name']}"):
                        result = handle_tool_call(tc["name"], fn_args, observations)
                    llm_result = result
                    if tc["name"] == "buscar_serie":
                        try:
                            searched_series.extend(str(x.get("series_id")) for x in json.loads(result).get("series") or [])
                        except Exception:
                            pass
                    if view is not None:
                        if '"error"' not in result[:40]:
                            view.after_tool(tc["name"], fn_args)
                        if tc["name"] == "get_series_data":
                            llm_result = view.filter_series_result(result)
                        if view_changes:
                            try:
                                _parsed_vr = json.loads(llm_result)
                                if isinstance(_parsed_vr, dict):
                                    _parsed_vr["ajustado_a_vista"] = view_changes
                                    llm_result = json.dumps(_parsed_vr, ensure_ascii=False)
                            except Exception:
                                pass
                    if tc["name"] == "plot_series":
                        # El LLM nunca recibe los datos del gráfico: viajan al front por SSE.
                        try:
                            parsed_plot = json.loads(result)
                        except Exception:
                            parsed_plot = {}
                        chart_payload = parsed_plot.pop("_chart", None) if isinstance(parsed_plot, dict) else None
                        if isinstance(parsed_plot, dict) and parsed_plot:
                            if view_changes:
                                parsed_plot["ajustado_a_vista"] = view_changes
                            result = json.dumps(parsed_plot, ensure_ascii=False)
                            llm_result = result
                        if chart_payload:
                            _fix_chart_title(chart_payload)
                            # Mismo cuadro y enlace que el pie de la respuesta (un solo cuadro por serie).
                            _cspec = chart_payload.get("spec") or {}
                            _first = next((x.get("series_id") for x in (_cspec.get("series") or [])
                                           if isinstance(x, dict) and x.get("series_id")), None)
                            _srcs = chart_payload.get("sources") or []
                            _single = len({str(x.get("cuadro_name")) for x in _srcs}) <= 1
                            if _first and _single:
                                _plot_ctx = {"series_id": str(_first), "frequency": str(_cspec.get("frequency") or "")}
                                try:
                                    _furl = _build_filtered_source_url(observations=observations,
                                                                       entities_ctx=entities_ctx,
                                                                       selected_series_ctx=_plot_ctx)
                                except Exception:
                                    _furl = None
                                if _furl:
                                    chart_payload["source_url"] = _furl
                                if selected_series_ctx is None:
                                    selected_series_ctx = _plot_ctx
                            if not _single:
                                chart_payload["cuadro_name"] = " + ".join(
                                    dict.fromkeys(str(x.get("cuadro_name")) for x in _srcs if x.get("cuadro_name")))
                        if chart_payload and _ui_events_enabled():
                            yield {"ui_event": {"type": "chart", **chart_payload}}
                    if _ui_events_enabled():
                        yield _tool_event(tc["name"], "end", ok='"error"' not in result[:40])
                    tool_content = _sanitize_contribution_tool_result(tc["name"], fn_args, llm_result)
                    logger.debug("[DATA_RESPONSE] tool=%s args=%s result_len=%d",
                                 tc["name"], tc["arguments"][:120], len(result))
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": tool_content,
                    })
                    if tc["name"] == "get_series_data":
                        try:
                            parsed = json.loads(result)
                            if "records" in parsed:
                                fetched_series.append(parsed)
                                selected_period_ctx = _period_ctx_from_args(fn_args)
                                selected_series_ctx = {
                                    "series_id": str(parsed.get("series_id") or fn_args.get("series_id") or ""),
                                    "frequency": str(parsed.get("frequency") or fn_args.get("frequency") or "").upper(),
                                }
                                _record_turn_series(turn_series_ids, [selected_series_ctx["series_id"]])
                                turn_metric = str(fn_args.get("metric") or "") or turn_metric
                        except Exception:
                            pass
                    elif tc["name"] == "rank_series":
                        try:
                            parsed = json.loads(result)
                            if isinstance(parsed.get("ranking"), list) and parsed["ranking"]:
                                _record_turn_series(turn_series_ids, [r.get("series_id") for r in parsed["ranking"]
                                                                      if isinstance(r, dict)])
                                turn_metric = str(fn_args.get("metric") or "") or turn_metric
                                if not selected_period_ctx:
                                    selected_period_ctx = _period_ctx_from_args({"period": fn_args.get("period")})
                        except Exception:
                            pass
                tool_calls_elapsed_ms += (time.perf_counter() - loop_t0) * 1000.0
            else:
                # Sin tool calls → respuesta final ya fue yielded vía content_chunks.
                post_t0 = time.perf_counter()
                final_series_ctx = _resolve_selected_series_context(
                    observations=observations,
                    entities_ctx=entities_ctx,
                    selected_from_tools=selected_series_ctx,
                )
                filtered_source_url = _build_filtered_source_url(
                    observations=observations,
                    entities_ctx=entities_ctx,
                    selected_series_ctx=final_series_ctx,
                )
                source_footer = _build_source_footer(
                    observations,
                    source_url_override=filtered_source_url,
                )
                debug_timing.note("data.source_url", filtered_source_url or observations.get("source_url"))
                debug_timing.note("data.series_usadas", final_series_ctx)
                if _flag("CONTEXT_WORKSPACE_ENABLED") and final_series_ctx:
                    # Para el workspace de sesión (R3): qué serie terminó usando la respuesta.
                    _hint = {**final_series_ctx, **selected_period_ctx}
                    if turn_series_ids:
                        _hint["series_ids"] = _turn_series_order(final_series_ctx, turn_series_ids)
                    if turn_metric:
                        _hint["metric"] = turn_metric
                    yield {"workspace_hint": _hint}
                multi_sources = observations.get("_multi_sources") if payload.get("multi_series") else None
                if multi_sources:
                    # Multiserie consolidada: un enlace BDE por cuadro consultado.
                    links = [f"🔗 [{m.get('label') or m.get('cuadro_name')}]({m.get('source_url')})"
                             for m in multi_sources if m.get("source_url")]
                    if links:
                        source_footer = ("\n\n**Fuentes:** " + " · ".join(links)
                                         + " — Base de Datos Estadísticos (BDE) del Banco Central de Chile.")
                if source_footer:
                    yield source_footer
                csv_block = ""
                is_contribution_query = (
                    calc_mode_ctx == "contribution"
                    or str(
                        (observations.get("classification") or {}).get("calc_mode") or ""
                    ).strip().lower() == "contribution"
                )
                is_participation_query = (
                    not is_contribution_query
                    and (
                        calc_mode_ctx == "share"
                        or str(
                            (observations.get("classification") or {}).get("calc_mode") or ""
                        ).strip().lower() == "share"
                        or _is_participation_cuadro(observations)
                        or _is_participation_level_query(question, observations)
                    )
                )
                is_nominal_query = (
                    not is_contribution_query
                    and not is_participation_query
                    and str(entities_ctx.get("price_ent") or "").strip().lower() == "co"
                )
                if multi_sources and fetched_series:
                    # Multiserie: el Excel lleva todas las series consultadas (de distintos cuadros).
                    csv_block = _build_csv_markers(fetched_series, cuadro_name="Consulta de varias series")
                elif is_contribution_query:
                    csv_block = _build_fallback_csv_marker(
                        observations, is_contribution=True
                    )
                elif is_participation_query:
                    csv_block = _build_fallback_csv_marker(
                        observations, is_participation=True
                    )
                elif is_nominal_query:
                    csv_block = _build_fallback_csv_marker(
                        observations, is_nominal=True
                    )
                if not csv_block and final_series_ctx:
                    csv_block = _build_full_history_csv_marker(
                        observations,
                        selected_series_ctx=final_series_ctx,
                        cuadro_name=str(observations.get("cuadro_name") or ""),
                    )
                if not csv_block and fetched_series:
                    csv_block = _build_csv_markers(
                        fetched_series,
                        cuadro_name=str(observations.get("cuadro_name") or ""),
                    )
                if not csv_block:
                    csv_block = _build_fallback_csv_marker(observations)
                if csv_block:
                    yield "\n" + csv_block
                if timing is not None:
                    timing["openai_tool_calls_ms"] = round(tool_calls_elapsed_ms, 2)
                    timing["post_response_blocks_ms"] = round((time.perf_counter() - post_t0) * 1000.0, 2)
                debug_timing.record(
                    "data.post_response_blocks",
                    (time.perf_counter() - post_t0) * 1000.0,
                )
                return
        else:
            yield "(Se alcanzó el límite de consultas internas. Intenta reformular la pregunta.)"
    except Exception:
        logger.exception("[DATA_RESPONSE] Error durante streaming con function calling")
        yield "Ocurrió un error al generar la respuesta."
