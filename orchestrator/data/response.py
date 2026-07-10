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
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Tuple

from langgraph.types import StreamWriter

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
    _humanize_activity_label,
    _is_historical_pib_range,
    _is_level_only_query,
    _is_participation_cuadro,
    _is_participation_level_query,
    _is_specific_contribution_query,
)
from orchestrator.data._helpers import build_target_series_url
from orchestrator.data._prefetch import (
    _build_level_prefetch_messages,
    _build_share_prefetch_messages,
    _pick_level_target_series,
)
from orchestrator.data._prompt import SYSTEM_PROMPT, _build_initial_messages
from orchestrator.data._tools import (
    TOOLS,
    _sanitize_contribution_tool_result,
    handle_tool_call,
)

logger = logging.getLogger(__name__)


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
) -> Iterable[str]:
    """Genera la respuesta en streaming usando OpenAI function calling.

    El LLM usa herramientas (tools) para consultar los datos del payload
    data_store en lugar de recibir un contexto pre-formateado.

    Args:
        payload: Diccionario con las claves:
            - question (str): pregunta original del usuario.
            - observations (dict): payload completo del data_store JSON
              (contiene series, clasificación, metadata, etc.).

    Yields:
        Fragmentos de texto de la respuesta del LLM.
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
    earliest_instruction = _build_earliest_data_instruction(
        entities_ctx, observations, calc_mode=effective_calc_mode or calc_mode_ctx
    )
    if earliest_instruction:
        messages.append({"role": "system", "content": earliest_instruction})
    region_alias_instruction = _build_region_alias_note_instruction(entities_ctx)
    if region_alias_instruction:
        messages.append({"role": "system", "content": region_alias_instruction})
    messages.append({"role": "user", "content": question})

    fetched_series: List[Dict[str, Any]] = []  # track get_series_data results
    selected_series_ctx: Optional[Dict[str, str]] = None
    tool_calls_elapsed_ms = 0.0

    # --- Prefetch determinista para consultas de NIVEL / PARTICIPACIÓN ---
    # Si podemos resolver serie + período desde observations, inyectamos un par
    # assistant(tool_calls) + tool(content) sintético. La primera llamada al LLM
    # usa tool_choice="none" para que redacte directamente con ese payload.
    level_prefetch = (
        _build_share_prefetch_messages(question, entities_ctx, observations)
        or _build_level_prefetch_messages(question, entities_ctx, observations)
    )
    first_call_tool_choice: Any = None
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
                "tools": TOOLS,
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
                    result = handle_tool_call(tc["name"], fn_args, observations)
                    tool_content = _sanitize_contribution_tool_result(tc["name"], fn_args, result)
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
                                selected_series_ctx = {
                                    "series_id": str(parsed.get("series_id") or fn_args.get("series_id") or ""),
                                    "frequency": str(parsed.get("frequency") or fn_args.get("frequency") or "").upper(),
                                }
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
                if is_contribution_query:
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
                return
        else:
            yield "(Se alcanzó el límite de consultas internas. Intenta reformular la pregunta.)"
    except Exception:
        logger.exception("[DATA_RESPONSE] Error durante streaming con function calling")
        yield "Ocurrió un error al generar la respuesta."
