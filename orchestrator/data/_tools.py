"""Definiciones de herramientas OpenAI (TOOLS) y backend de ejecución (handle_tool_call).

=== HERRAMIENTAS DISPONIBLES ===

  list_series      — catálogo de series del cuadro con IDs, títulos y clasificación.
  get_series_data  — recupera registros de UNA serie filtrando por período exacto,
                     rango o últimos N períodos.
  search_periods   — busca períodos de una serie por umbral o ranking temporal.
                     Úsalo cuando la pregunta pide encontrar cuándo/dónde ocurrió
                     algo (máximo histórico, períodos sobre X%, los N peores trimestres).
  rank_series      — ordena TODAS las series por una métrica dentro de UN período dado.
                     Úsalo para "¿qué componente aportó más en el Q3 2024?".
  get_extrema      — resumen compacto del máximo y mínimo histórico (un solo registro
                     por extremo, sin traer toda la serie).
  get_metadata     — nombre, clasificación, latest_available y URL fuente del cuadro.

=== GUÍA DE SELECCIÓN DE HERRAMIENTA ===

  Pregunta                                   → Herramienta correcta
  ─────────────────────────────────────────────────────────────────
  "¿Cuándo creció más la economía?"          → search_periods(mode=top_n, limit=1)
  "¿Cuándo creció más de 10%?"               → search_periods(mode=filter, op=gt, threshold=10)
  "Los 5 trimestres de mayor caída"          → search_periods(mode=top_n, order=asc, limit=5)
  "¿Cuántos meses la inflación superó 5%?"   → search_periods(mode=filter, op=gte, threshold=5)
  "Datos del Q3 2023"                        → get_series_data(period="2023-Q3")
  "Datos de 2020 a 2022"                     → get_series_data(period_start/end)
  "Últimos 4 trimestres"                     → get_series_data(last_n=4)
  "¿Qué actividad aportó más en 2024?"       → rank_series(period="2024", metric="value")
  "¿Cuál fue el máximo histórico del PIB?"   → get_extrema(metric="yoy_pct")

=== CONVENCIÓN DE PORCENTAJES ===

Los campos pct, yoy_pct, acceleration_pct, acceleration_yoy se devuelven como
STRINGS con el símbolo "%" ya incluido (ej: "5.12%"). El LLM debe copiarlos
textualmente. Nunca multiplicar por 100.

handle_tool_call siempre retorna un JSON string, nunca levanta excepciones.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Constantes internas
# ---------------------------------------------------------------------------

_PCT_FIELDS = ("pct", "yoy_pct", "acceleration_pct", "acceleration_yoy")

_MONTH_NAME_TO_NUM = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "setiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}

# Nota que se adjunta a cada resultado para evitar que el LLM multiplique por 100.
_UNITS_NOTE = (
    "pct, yoy_pct, acceleration_pct, acceleration_yoy YA son strings con %. "
    "Cópialos tal cual. NO multipliques por 100."
)

# Operadores de comparación para search_periods(mode=filter).
# Clave: string que el LLM pasa como 'op'. Valor: función (observed, threshold) → bool.
_FILTER_OPS: Dict[str, Any] = {
    "gt":  lambda v, t: v > t,
    "gte": lambda v, t: v >= t,
    "lt":  lambda v, t: v < t,
    "lte": lambda v, t: v <= t,
    "eq":  lambda v, t: abs(v - t) < 1e-9,
}


# ---------------------------------------------------------------------------
# Definiciones de herramientas (TOOLS)
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_series",
            "description": (
                "Lista las series disponibles en el cuadro con su ID, título corto, "
                "clasificación y frecuencias disponibles. "
                "Llama a esta herramienta PRIMERO si aún no conoces el series_id exacto "
                "que necesitas para get_series_data, search_periods o get_extrema."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_series_data",
            "description": (
                "Recupera registros de datos de UNA serie. "
                "Úsalo cuando ya sabes QUÉ período te interesa (exacto, rango o últimos N). "
                "NO uses esta herramienta para buscar cuándo ocurrió algo o para filtrar por "
                "umbral: en ese caso usa search_periods. "
                "\n\nFiltros disponibles (mutuamente excluyentes):\n"
                "  • period            → período exacto (ej: '2020', '2020-Q1', '2020-01').\n"
                "  • period_start/end  → rango inclusivo (ej: '2020-Q1' a '2024-Q4').\n"
                "  • last_n            → últimos N registros (ej: last_n=4 para últimos 4 trimestres).\n"
                "Sin filtro devuelve la historia completa (puede ser muy larga; prefiere last_n).\n"
                "\nCada registro contiene: period, value (número), pct, yoy_pct, "
                "acceleration_pct, acceleration_yoy (STRINGS con %, ej: '5.16%'), "
                "delta_abs, yoy_delta_abs (números). NO multipliques los campos % por 100."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "series_id": {
                        "type": "string",
                        "description": (
                            "ID exacto de la serie (de list_series). "
                            "No derives IDs cambiando sufijos .M/.T/.A ni usando cuadro_id."
                        ),
                    },
                    "frequency": {
                        "type": "string",
                        "enum": ["M", "T", "A"],
                        "description": "Frecuencia de datos: M=mensual, T=trimestral, A=anual.",
                    },
                    "period": {
                        "type": "string",
                        "description": "Período exacto (ej: '2020', '2020-Q1', '2020-01'). Omitir si se usa rango o last_n.",
                    },
                    "period_start": {
                        "type": "string",
                        "description": "Inicio del rango inclusivo (opcional). Ej: '2015-Q1'.",
                    },
                    "period_end": {
                        "type": "string",
                        "description": "Fin del rango inclusivo (opcional). Ej: '2024-Q4'.",
                    },
                    "last_n": {
                        "type": "integer",
                        "description": (
                            "Devuelve solo los últimos N registros ordenados por período. "
                            "Úsalo para preguntas tipo 'últimos 3 meses' o 'últimos 2 años'. "
                            "Si se combina con period_start/end, aplica last_n al subconjunto filtrado."
                        ),
                    },
                },
                "required": ["series_id", "frequency"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_periods",
            "description": (
                "Busca y filtra períodos de UNA serie según un criterio temporal. "
                "Úsalo cuando la pregunta pide:\n"
                "  • Encontrar cuándo ocurrió algo → mode=top_n (máximo/mínimo histórico, "
                "    'cuándo más creció', 'los 5 peores trimestres').\n"
                "  • Filtrar por umbral → mode=filter ('períodos en que creció más de 10%', "
                "    'años donde cayó', '¿cuántos meses superó el 5%?').\n"
                "Devuelve SOLO los registros que cumplen el criterio con limit aplicado, "
                "reduciendo el contexto al mínimo necesario. "
                "NO uses get_series_data para estas búsquedas: genera contexto innecesario."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "series_id": {
                        "type": "string",
                        "description": "ID exacto de la serie (de list_series).",
                    },
                    "frequency": {
                        "type": "string",
                        "enum": ["M", "T", "A"],
                    },
                    "metric": {
                        "type": "string",
                        "enum": ["value", "pct", "yoy_pct"],
                        "description": (
                            "Métrica a filtrar/ordenar. "
                            "yoy_pct=variación interanual (más habitual para crecimiento), "
                            "pct=variación respecto al período anterior, "
                            "value=valor absoluto de la serie."
                        ),
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["filter", "top_n"],
                        "description": (
                            "filter: devuelve registros donde metric [op] threshold. "
                            "Requiere op y threshold. "
                            "top_n: devuelve los N registros con mayor/menor valor de metric. "
                            "Requiere order y limit."
                        ),
                    },
                    "op": {
                        "type": "string",
                        "enum": ["gt", "gte", "lt", "lte", "eq"],
                        "description": (
                            "Operador de comparación para mode=filter. "
                            "gt(>), gte(>=), lt(<), lte(<=), eq(=). "
                            "Para 'cayó' usa lt con threshold=0. "
                            "Para 'más de 10%' usa gt con threshold=10."
                        ),
                    },
                    "threshold": {
                        "type": "number",
                        "description": (
                            "Valor de referencia para mode=filter. "
                            "Para porcentajes, usar el valor numérico directo "
                            "(10 para 10%, -5 para −5%). Requerido con mode=filter."
                        ),
                    },
                    "order": {
                        "type": "string",
                        "enum": ["desc", "asc"],
                        "description": (
                            "Orden del resultado. desc=mayor primero (máximos), "
                            "asc=menor primero (mínimos / caídas). Default: desc."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": (
                            "Máximo de registros a devolver. "
                            "Default: 10 para filter, 5 para top_n. "
                            "Ajusta según la pregunta (ej: 1 para 'cuándo más creció')."
                        ),
                    },
                    "period_start": {
                        "type": "string",
                        "description": "Restringe la búsqueda a partir de este período (opcional).",
                    },
                    "period_end": {
                        "type": "string",
                        "description": "Restringe la búsqueda hasta este período (opcional).",
                    },
                },
                "required": ["series_id", "frequency", "metric", "mode"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rank_series",
            "description": (
                "Rankea TODAS las series del cuadro por una métrica en UN período dado. "
                "Úsalo para preguntas del tipo '¿qué componente/actividad aportó más en X?'. "
                "No confundir con search_periods (que rankea períodos de una sola serie). "
                "Devuelve la lista ordenada con series_id, short_title y el valor de la métrica."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "frequency": {"type": "string", "enum": ["M", "T", "A"]},
                    "period": {
                        "type": "string",
                        "description": "Período a rankear (ej: '2024', '2024-Q3', '2025-01').",
                    },
                    "metric": {
                        "type": "string",
                        "enum": ["value", "pct", "yoy_pct"],
                        "description": "Métrica de ordenamiento.",
                    },
                    "order": {
                        "type": "string",
                        "enum": ["desc", "asc"],
                        "description": "desc=mayor primero, asc=menor primero. Default: desc.",
                    },
                },
                "required": ["frequency", "period", "metric"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_extrema",
            "description": (
                "Obtiene el máximo y mínimo histórico de una métrica de forma compacta "
                "(un registro por extremo, sin traer la serie completa). "
                "Úsalo para respuestas rápidas del tipo '¿cuál fue el máximo histórico?' "
                "cuando no necesitas los N-mejores ni context adicional. "
                "Para 'los 5 mejores trimestres' usa search_periods(mode=top_n, limit=5). "
                "Si se pasa series_id, devuelve extrema de esa serie; si no, del cuadro completo."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "frequency": {"type": "string", "enum": ["M", "T", "A"]},
                    "metric": {
                        "type": "string",
                        "enum": ["value", "pct", "yoy_pct"],
                    },
                    "series_id": {
                        "type": "string",
                        "description": "ID de serie (omitir para extrema del cuadro completo).",
                    },
                },
                "required": ["frequency", "metric"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_metadata",
            "description": (
                "Obtiene metadatos del cuadro: nombre, clasificación, unidad de medida "
                "(en cuadro_name), frecuencia nativa, último período disponible por frecuencia, "
                "URL fuente BDE y fecha de generación del dataset."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]


# ---------------------------------------------------------------------------
# Helpers internos de series
# ---------------------------------------------------------------------------

def _find_series(series_list: list, series_id: str) -> Optional[Dict[str, Any]]:
    """Busca una serie por ID exacto en la lista del payload."""
    for s in series_list:
        if s["series_id"] == series_id:
            return s
    return None


def _ordered_available_frequencies(series: Dict[str, Any]) -> List[str]:
    """Retorna las frecuencias disponibles de una serie ordenadas M → T → A."""
    data = series.get("data") or {}
    order = {"M": 0, "T": 1, "A": 2}
    return sorted(
        [str(freq).upper() for freq in data.keys() if str(freq).upper() in order],
        key=lambda freq: order.get(freq, 99),
    )


def _compact_series_catalog(series_list: List[Dict[str, Any]], limit: int = 8) -> List[Dict[str, Any]]:
    """Versión compacta del catálogo de series para incluir en mensajes de error al LLM."""
    out: List[Dict[str, Any]] = []
    for series in series_list[:limit]:
        out.append(
            {
                "series_id": series.get("series_id", ""),
                "short_title": series.get("short_title", ""),
                "series_freq": series.get("series_freq"),
                "available_frequencies": _ordered_available_frequencies(series),
            }
        )
    return out


def _add_display_fields(record: dict) -> dict:
    """Reemplaza los campos numéricos de porcentaje por strings formateados.

    Los campos pct, yoy_pct, acceleration_pct, acceleration_yoy YA están
    en puntos porcentuales (la fórmula de ingesta ya aplicó ×100).
    Se reemplazan por strings "X%" para que el LLM los copie textualmente
    y no pueda multiplicar por 100 (bug documentado en producción).
    """
    out = dict(record)

    # Normaliza aliases de cálculo para asegurar columnas estables en CSV.
    if "yoy_pct" not in out and "yoy" in out:
        out["yoy_pct"] = out.get("yoy")
    if "pct" not in out and "prev_period" in out:
        out["pct"] = out.get("prev_period")

    for field in _PCT_FIELDS:
        if field in out and out[field] is not None:
            out[field] = f"{out[field]}%"

    # Alias explícito para compatibilidad con nomenclatura BDE.
    if "yoy_pct" in out and "YTYPCT" not in out:
        out["YTYPCT"] = out.get("yoy_pct")

    out.pop("_display", None)
    return out


def _safe_float(value: Any) -> Optional[float]:
    """Parsea valores numéricos o strings tipo 'X%' a float."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    text = text.replace("%", "").replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def _get_record_metric(record: Dict[str, Any], metric: str) -> Optional[float]:
    """Extrae el valor numérico de una métrica de un registro.

    Maneja la conversión desde strings '5.12%' y aliases de campo.
    Retorna None si el campo no existe o no es parseable.
    """
    raw = record.get(metric)
    if raw is None:
        # Intentar aliases: yoy/yoy_pct, prev_period/pct
        alias_map = {"yoy_pct": "yoy", "pct": "prev_period"}
        alias = alias_map.get(metric)
        if alias:
            raw = record.get(alias)
    return _safe_float(raw)


def _apply_period_range_filter(
    records: List[Dict[str, Any]],
    freq_code: str,
    period_start: Optional[str],
    period_end: Optional[str],
) -> List[Dict[str, Any]]:
    """Aplica filtro de rango de período a una lista de registros."""
    start = _canonicalize_period_token(freq_code, period_start or "")
    end = _canonicalize_period_token(freq_code, period_end or "") or "9999"
    result = records
    if start:
        result = [r for r in result if r.get("period", "") >= start]
    if end != "9999":
        result = [r for r in result if r.get("period", "") <= end]
    return result


def _contribution_direction(value: float) -> str:
    if value > 0:
        return "alza"
    if value < 0:
        return "baja"
    return "neutral"


def _sanitize_contribution_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Entrega un registro de contribución con magnitud absoluta y referencia de signo.

    El cuadro de contribuciones usa valores negativos para componentes que
    restan al crecimiento. Se separa el signo en contribution_direction para
    que el LLM lo use semánticamente en lugar de numéricamente.
    """
    out = dict(record)
    raw_value = _safe_float(out.get("value"))
    if raw_value is None:
        return out

    out["value_signed"] = out.get("value")
    out["value"] = abs(raw_value)
    out["value_abs"] = abs(raw_value)
    out["contribution_direction"] = _contribution_direction(raw_value)
    out["contribution_sign"] = "positive" if raw_value > 0 else "negative" if raw_value < 0 else "neutral"
    return out


def _sanitize_contribution_tool_result(name: str, args: Dict[str, Any], result: str) -> str:
    """Sanitiza payload de contribuciones antes de pasarlo al LLM.

    Para rank_series y get_series_data con calc_mode='contribution', convierte
    los valores a magnitud absoluta e inyecta campos de signo para que el LLM
    no infiera dirección desde el signo numérico (que puede variar por la
    metodología de encadenamiento de volumen).
    """
    try:
        parsed = json.loads(result)
    except Exception:
        return result

    is_contribution = str(args.get("calc_mode") or "").lower() == "contribution"
    if name == "rank_series":
        metric = str(parsed.get("metric") or args.get("metric") or "").lower()
        is_contribution = is_contribution or metric == "value"
        if is_contribution and isinstance(parsed.get("ranking"), list):
            parsed["ranking"] = [
                _sanitize_contribution_record(row) if isinstance(row, dict) else row
                for row in parsed["ranking"]
            ]
    elif name == "get_series_data":
        if is_contribution and isinstance(parsed.get("records"), list):
            sanitized_records: List[Any] = []
            for row in parsed["records"]:
                if not isinstance(row, dict):
                    sanitized_records.append(row)
                    continue
                out = dict(row)
                raw_value = _safe_float(out.get("value"))
                if raw_value is not None:
                    out["value_signed"] = raw_value
                    out["value_pp_signed"] = raw_value
                    out["value_pp_abs"] = abs(raw_value)
                    out["contribution_direction"] = _contribution_direction(raw_value)
                    out["contribution_sign"] = (
                        "positive" if raw_value > 0 else "negative" if raw_value < 0 else "neutral"
                    )
                sanitized_records.append(out)
            parsed["records"] = sanitized_records

    try:
        return json.dumps(parsed, ensure_ascii=False)
    except Exception:
        return result


def _canonicalize_period_token(freq: str, raw_period: Any) -> str:
    """Normaliza períodos al formato canónico esperado por frecuencia.

    Convierte cualquier representación de período al token que usa el payload
    internamente para comparaciones exactas en filtros.

    Ejemplos:
      - M: "2024-02-01" → "2024-02"  |  "febrero 2024" → "2024-02"
      - T: "2024-02-01" → "2024-Q1"  |  "2024-Q1"      → "2024-Q1"
      - A: "2024-02-01" → "2024"     |  "2024"          → "2024"
    """
    text = str(raw_period or "").strip()
    if not text:
        return ""

    freq_code = str(freq or "").strip().upper()

    normalized_text = unicodedata.normalize("NFKD", text.lower())
    normalized_text = "".join(ch for ch in normalized_text if not unicodedata.combining(ch))
    normalized_text = re.sub(r"\s+", " ", normalized_text).strip()

    quarter_match = re.fullmatch(r"((?:19|20)\d{2})-Q([1-4])", text, re.IGNORECASE)
    if quarter_match:
        year = quarter_match.group(1)
        quarter = quarter_match.group(2)
        if freq_code == "A":
            return year
        return f"{year}-Q{quarter}"

    month_match = re.fullmatch(r"((?:19|20)\d{2})[-/]([0-1]\d)(?:[-/]([0-3]\d))?", text)
    if month_match:
        year = int(month_match.group(1))
        month = int(month_match.group(2))
        if month < 1 or month > 12:
            return text
        if freq_code == "M":
            return f"{year:04d}-{month:02d}"
        if freq_code == "T":
            quarter = ((month - 1) // 3) + 1
            return f"{year:04d}-Q{quarter}"
        if freq_code == "A":
            return f"{year:04d}"
        return text

    month_name_match = re.fullmatch(
        r"(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre)\s+(?:de\s+)?((?:19|20)\d{2})",
        normalized_text,
    )
    if month_name_match:
        month_name = month_name_match.group(1)
        year = int(month_name_match.group(2))
        month = _MONTH_NAME_TO_NUM.get(month_name)
        if month is None:
            return text
        if freq_code == "M":
            return f"{year:04d}-{month:02d}"
        if freq_code == "T":
            quarter = ((month - 1) // 3) + 1
            return f"{year:04d}-Q{quarter}"
        if freq_code == "A":
            return f"{year:04d}"
        return text

    year_match = re.fullmatch(r"((?:19|20)\d{2})", text)
    if year_match and freq_code == "A":
        return year_match.group(1)

    return text


# ---------------------------------------------------------------------------
# Handlers de herramientas individuales (usados por handle_tool_call)
# ---------------------------------------------------------------------------

def _handle_list_series(_args: dict, payload: dict) -> str:
    """Devuelve el catálogo completo de series con IDs, títulos y clasificación."""
    series_list = payload.get("series", [])
    result = [
        {
            "series_id": s["series_id"],
            "short_title": s["short_title"],
            "long_title": s.get("long_title", ""),
            "classification": s.get("classification_series", {}),
            "series_freq": s.get("series_freq"),
            "available_frequencies": _ordered_available_frequencies(s),
        }
        for s in series_list
    ]
    return json.dumps(result, ensure_ascii=False)


def _handle_get_metadata(_args: dict, payload: dict) -> str:
    """Devuelve metadatos del cuadro: nombre, clasificación, latest_available y URL."""
    series_list = payload.get("series", [])
    return json.dumps(
        {
            "cuadro_name": payload.get("cuadro_name"),
            "cuadro_id": payload.get("cuadro_id"),
            "classification": payload.get("classification", {}),
            "frequency": payload.get("frequency"),
            "latest_available": payload.get("latest_available", {}),
            "series_count": len(series_list),
            "source_url": payload.get("source_url", ""),
            "generated_at_utc": payload.get("dataset_meta", {}).get("generated_at_utc", ""),
        },
        ensure_ascii=False,
    )


def _handle_get_series_data(args: dict, payload: dict) -> str:
    """Recupera registros de una serie filtrados por período, rango o últimos N.

    Filtros (mutuamente excluyentes, por prioridad):
      1. period      → período exacto canonicalizado.
      2. period_start / period_end → rango inclusivo.
      3. last_n      → cola de N registros (más recientes).
      Sin filtro → historia completa.

    Siempre aplica _add_display_fields para convertir % a strings.
    """
    series_list = payload.get("series", [])
    series = _find_series(series_list, args.get("series_id", ""))
    if not series:
        return json.dumps(
            {
                "error": f"Serie '{args.get('series_id')}' no encontrada en este cuadro",
                "hint": (
                    "Usa list_series y copia exactamente uno de sus series_id. "
                    "No derives IDs desde cuadro_id ni cambies sufijos .M/.T/.A."
                ),
                "available_series": _compact_series_catalog(series_list),
            },
            ensure_ascii=False,
        )

    freq_code = str(args.get("frequency") or "").upper()
    block = series["data"].get(freq_code)
    if not block:
        avail = _ordered_available_frequencies(series)
        return json.dumps(
            {
                "error": f"Frecuencia '{freq_code}' no disponible para la serie '{series['series_id']}'",
                "available_frequencies": avail,
                "hint": (
                    "Mantén el mismo series_id y cambia solo el parámetro frequency "
                    "a una frecuencia disponible."
                ),
            },
            ensure_ascii=False,
        )

    records: List[Dict[str, Any]] = list(block.get("records", []))

    # --- Aplicar filtros de período ---
    if args.get("period"):
        canon = _canonicalize_period_token(freq_code, args["period"])
        records = [r for r in records if r["period"] == canon]
    elif args.get("period_start") or args.get("period_end"):
        start = _canonicalize_period_token(freq_code, args.get("period_start") or "")
        end = _canonicalize_period_token(freq_code, args.get("period_end") or "") or "9999"
        records = [r for r in records if start <= r["period"] <= end]

    # --- Aplicar last_n (después del filtro de rango si existe) ---
    last_n = args.get("last_n")
    if last_n is not None:
        try:
            n = int(last_n)
            records = records[-n:] if n > 0 else []
        except (TypeError, ValueError):
            pass

    if not records:
        # Mensaje de error detallado para que el LLM pueda corregir la llamada.
        all_records = block.get("records", [])
        debug_params: Dict[str, Any] = {}
        if args.get("period"):
            debug_params["period"] = _canonicalize_period_token(freq_code, args["period"])
        if args.get("period_start"):
            debug_params["period_start"] = _canonicalize_period_token(freq_code, args["period_start"])
        if args.get("period_end"):
            debug_params["period_end"] = _canonicalize_period_token(freq_code, args["period_end"])
        if last_n is not None:
            debug_params["last_n"] = last_n
        no_data: Dict[str, Any] = {"error": "Sin datos para los parámetros dados", "params": debug_params}
        if all_records:
            no_data["available_range"] = {
                "from": all_records[0]["period"],
                "to": all_records[-1]["period"],
            }
            no_data["latest_record"] = _add_display_fields(all_records[-1])
        return json.dumps(no_data, ensure_ascii=False)

    return json.dumps(
        {
            "series_id": series["series_id"],
            "short_title": series["short_title"],
            "frequency": freq_code,
            "records": [_add_display_fields(r) for r in records],
            "_units_note": _UNITS_NOTE,
        },
        ensure_ascii=False,
    )


def _handle_search_periods(args: dict, payload: dict) -> str:
    """Busca períodos de una serie que cumplen un criterio de filtro o ranking.

    Dos modos de operación:

    mode='filter':
        Retorna los registros donde metric [op] threshold.
        Ej: yoy_pct > 10  →  todos los períodos con crecimiento interanual > 10%.
        Resultado ordenado por metric (desc por defecto) y acotado a limit.

    mode='top_n':
        Retorna los N registros con el mayor (order=desc) o menor (order=asc)
        valor de metric en toda la historia (o en el rango period_start/end).
        Ej: top 5 trimestres por yoy_pct → los 5 períodos de mayor crecimiento.

    Ambos modos aplican _add_display_fields antes de devolver los registros,
    y pueden acotarse a un rango temporal opcional (period_start / period_end).
    """
    series_list = payload.get("series", [])
    series = _find_series(series_list, args.get("series_id", ""))
    if not series:
        return json.dumps(
            {
                "error": f"Serie '{args.get('series_id')}' no encontrada",
                "available_series": _compact_series_catalog(series_list),
            },
            ensure_ascii=False,
        )

    freq_code = str(args.get("frequency") or "").upper()
    block = series["data"].get(freq_code)
    if not block:
        return json.dumps(
            {
                "error": f"Frecuencia '{freq_code}' no disponible",
                "available_frequencies": _ordered_available_frequencies(series),
            },
            ensure_ascii=False,
        )

    records: List[Dict[str, Any]] = list(block.get("records", []))
    metric = str(args.get("metric") or "yoy_pct")
    mode = str(args.get("mode") or "top_n")
    order = str(args.get("order") or "desc")

    # Acotar a rango temporal si se especificó.
    records = _apply_period_range_filter(
        records, freq_code,
        args.get("period_start"), args.get("period_end"),
    )

    # Precalcular valor numérico de la métrica para cada registro.
    # Se excluyen registros donde la métrica no está disponible (ej: primer año sin yoy).
    scored: List[Tuple[Dict[str, Any], float]] = [
        (r, v)
        for r in records
        if (v := _get_record_metric(r, metric)) is not None
    ]

    base_meta = {
        "series_id": series["series_id"],
        "short_title": series["short_title"],
        "frequency": freq_code,
        "metric": metric,
        "_units_note": _UNITS_NOTE,
    }

    if mode == "filter":
        op_str = str(args.get("op") or "gt")
        threshold = _safe_float(args.get("threshold"))
        if threshold is None:
            return json.dumps(
                {"error": "mode=filter requiere threshold numérico (ej: 10 para 10%)"},
                ensure_ascii=False,
            )
        op_fn = _FILTER_OPS.get(op_str)
        if op_fn is None:
            return json.dumps(
                {"error": f"op '{op_str}' no reconocido. Usar: gt, gte, lt, lte, eq"},
                ensure_ascii=False,
            )

        matching = [(r, v) for r, v in scored if op_fn(v, threshold)]
        matching.sort(key=lambda x: x[1], reverse=(order == "desc"))
        limit = int(args.get("limit") or 10)
        matching = matching[:limit]

        return json.dumps(
            {
                **base_meta,
                "mode": "filter",
                "filter": {"op": op_str, "threshold": threshold},
                "order": order,
                "total_matching": len(matching),  # conteo ANTES del limit si limit < total
                "records": [_add_display_fields(r) for r, _ in matching],
            },
            ensure_ascii=False,
        )

    if mode == "top_n":
        limit = int(args.get("limit") or 5)
        scored.sort(key=lambda x: x[1], reverse=(order == "desc"))
        top = scored[:limit]

        return json.dumps(
            {
                **base_meta,
                "mode": "top_n",
                "order": order,
                "limit": limit,
                "records": [_add_display_fields(r) for r, _ in top],
            },
            ensure_ascii=False,
        )

    return json.dumps({"error": f"mode='{mode}' desconocido. Usar: filter, top_n"}, ensure_ascii=False)


def _handle_rank_series(args: dict, payload: dict) -> str:
    """Rankea todas las series del cuadro por una métrica en un período dado.

    Usa cuadro_summaries.rankings (pre-calculado en ingesta) para evitar
    iterar sobre todos los registros. Si no hay ranking pre-calculado para
    ese período, devuelve error con hint para el LLM.
    """
    series_list = payload.get("series", [])
    freq = args["frequency"]
    period = args["period"]
    metric = args["metric"]
    order = args.get("order", "desc")

    entries = (
        payload.get("cuadro_summaries", {})
        .get("rankings", {})
        .get(freq, {})
        .get(period)
    )
    if not entries:
        return json.dumps(
            {"error": f"Sin datos de ranking para frecuencia '{freq}' período '{period}'"},
            ensure_ascii=False,
        )

    ranked = sorted(
        [e for e in entries if e.get(metric) is not None],
        key=lambda x: x[metric],
        reverse=(order == "desc"),
    )
    titles = {s["series_id"]: s["short_title"] for s in series_list}
    ranked = [
        _add_display_fields({**e, "short_title": titles.get(e["series_id"], "")})
        for e in ranked
    ]
    return json.dumps(
        {
            "frequency": freq,
            "period": period,
            "metric": metric,
            "order": order,
            "ranking": ranked,
            "_units_note": _UNITS_NOTE,
        },
        ensure_ascii=False,
    )


def _handle_get_extrema(args: dict, payload: dict) -> str:
    """Devuelve el máximo y mínimo histórico de una métrica de forma compacta.

    Si se pasa series_id, opera sobre extrema pre-calculados de esa serie.
    Si no, opera sobre cuadro_extrema (extrema del cuadro completo).
    Los extrema son pre-calculados en ingesta; no itera sobre registros.
    """
    series_list = payload.get("series", [])
    freq = args["frequency"]
    metric = args["metric"]
    sid = args.get("series_id")

    if sid:
        series = _find_series(series_list, sid)
        if not series:
            return json.dumps({"error": f"Serie '{sid}' no encontrada"}, ensure_ascii=False)
        ext = series.get("extrema", {}).get(freq, {})
        result = {
            "series_id": sid,
            "short_title": series["short_title"],
            f"{metric}_max": ext.get(f"{metric}_max"),
            f"{metric}_min": ext.get(f"{metric}_min"),
        }
    else:
        fex = payload.get("cuadro_summaries", {}).get("cuadro_extrema", {}).get(freq, {})
        result = {
            "scope": "cuadro",
            f"{metric}_max": fex.get(f"{metric}_max"),
            f"{metric}_min": fex.get(f"{metric}_min"),
        }
    return json.dumps(result, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Dispatcher principal
# ---------------------------------------------------------------------------

def handle_tool_call(name: str, args: dict, payload: dict) -> str:
    """Ejecuta una herramienta y devuelve el resultado como JSON string.

    Dispatcher central que delega a los handlers individuales según *name*.
    Nunca levanta excepciones: cualquier error interno se captura y se devuelve
    como JSON ``{"error": "..."}`` para que el LLM pueda manejarlos.

    Args:
        name:    Nombre de la herramienta (debe coincidir con una entrada en TOOLS).
        args:    Argumentos parseados de la llamada del LLM (dict con los parámetros).
        payload: Payload completo del data_store (observations).

    Returns:
        JSON string con el resultado o con clave "error" si algo falla.

    Herramientas disponibles:
        list_series, get_series_data, search_periods, rank_series,
        get_extrema, get_metadata.
    """
    _HANDLERS = {
        "list_series":    _handle_list_series,
        "get_metadata":   _handle_get_metadata,
        "get_series_data": _handle_get_series_data,
        "search_periods": _handle_search_periods,
        "rank_series":    _handle_rank_series,
        "get_extrema":    _handle_get_extrema,
    }

    handler = _HANDLERS.get(name)
    if handler is None:
        return json.dumps({"error": f"Herramienta desconocida: {name}"}, ensure_ascii=False)

    try:
        return handler(args, payload)
    except Exception as exc:
        return json.dumps(
            {"error": f"Error interno en {name}: {exc}"},
            ensure_ascii=False,
        )
