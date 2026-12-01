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
import logging
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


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
                    "nivel": {
                        "type": "string",
                        "enum": ["principal", "detalle", "todos"],
                        "description": "Nivel de desglose: principal (actividades principales, default), detalle (subactividades) o todos.",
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
# Tools opcionales (patrón eStudio). Se agregan a TOOLS sólo con sus flags
# (build_tools); con los flags apagados el LLM recibe exactamente TOOLS.
# ---------------------------------------------------------------------------
PLOT_SERIES_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "plot_series",
        "description": (
            "Dibuja un gráfico en el panel lateral de la interfaz con series del cuadro actual o cargadas con buscar_serie. "
            "Úsala cuando el usuario pida un gráfico, una comparación visual o la evolución de una o "
            "varias series. No devuelve los datos: sólo confirma qué se graficó. Usa series_id exactos "
            "de list_series. metric: 'value' (nivel, por defecto), 'yoy_pct' (variación anual) o "
            "'pct' (variación respecto del período anterior, sólo si el usuario la pide: 'en el margen'). "
            "Si no especifica, usa 'yoy_pct' para PIB/IMACEC, igual que las cifras del texto. Para comentar cifras usa get_series_data "
            "o inspect_view."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "spec": {
                    "type": "object",
                    "properties": {
                        "chart": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "enum": ["line", "column", "area"]},
                                "position": {"type": "string", "enum": ["overlay", "panels"]},
                                "title": {"type": "string"},
                                "subtitle": {"type": "string"},
                            },
                            "required": ["title"],
                        },
                        "frequency": {"type": "string", "enum": ["M", "T", "A"]},
                        "metric": {"type": "string", "enum": ["value", "yoy_pct", "pct"]},
                        "period_start": {"type": "string", "description": "Inicio (YYYY, YYYY-MM o YYYY-QN)."},
                        "period_end": {"type": "string", "description": "Fin (YYYY, YYYY-MM o YYYY-QN)."},
                        "series": {
                            "type": "array",
                            "maxItems": 16,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "series_id": {"type": "string"},
                                    "name": {"type": "string"},
                                    "type": {"type": "string", "enum": ["line", "column", "area"]},
                                    "axis": {"type": "integer", "enum": [0, 1]},
                                },
                                "required": ["series_id"],
                            },
                        },
                    },
                    "required": ["chart", "frequency", "series"],
                }
            },
            "required": ["spec"],
        },
    },
}

INSPECT_VIEW_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "inspect_view",
        "description": (
            "Estadísticas deterministas de una o varias series del cuadro actual en un rango: último y "
            "penúltimo registro (con variaciones ya formateadas), promedio, mínimo y máximo del nivel, "
            "número de observaciones y primer/último período. Úsala antes de redactar comparaciones "
            "(último vs anterior, promedios, máximos o mínimos) para no calcular cifras por tu cuenta."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "series_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
                "frequency": {"type": "string", "enum": ["M", "T", "A"]},
                "period_start": {"type": "string", "description": "Inicio opcional (YYYY, YYYY-MM o YYYY-QN)."},
                "period_end": {"type": "string", "description": "Fin opcional (YYYY, YYYY-MM o YYYY-QN)."},
            },
            "required": ["series_ids", "frequency"],
        },
    },
}

INSPECT_VIEW_INSTRUCTION = (
    "Antes de redactar cifras comparativas (último vs anterior, promedios, máximos o mínimos de un "
    "rango), llama `inspect_view` con las series involucradas. Toda cifra del texto debe provenir de "
    "`inspect_view` o de `get_series_data`; no hagas cálculos propios."
)

PLOT_SERIES_INSTRUCTION = (
    "Si el usuario pide un gráfico, una comparación visual o la evolución de series, llama "
    "`plot_series` con series del cuadro actual (series_id exactos de list_series) y luego responde "
    "en texto breve con las cifras clave obtenidas con get_series_data o inspect_view. Un gráfico "
    "muestra evolución: si el usuario no indica período, usa al menos los últimos 5 años (o el mismo "
    "rango del gráfico anterior); un solo período sólo en columnas para comparar series entre sí (p. ej. las 16 "
    "regiones en un trimestre, hasta 16 series). No describas el gráfico punto por "
    "punto ni digas que no puedes graficar. La métrica del gráfico debe coincidir con las cifras del texto: "
    "yoy_pct (variación anual) salvo que el usuario pida 'en el margen' o respecto del período anterior (pct)."
)

_PLOT_METRICS = {"value", "yoy_pct", "pct"}

# Pedido explícito de variación respecto del período inmediatamente anterior ("en el margen").
_MARGIN_CUE_RE = re.compile(
    r"en\s+el\s+margen|respecto\s+(?:al?|del?)\s+(?:trimestre|mes|per[ií]odo)\s+anterior"
    r"|(?:trimestre|mes|per[ií]odo)\s+(?:inmediatamente\s+)?anterior|variaci[oó]n\s+(?:mensual|trimestral)"
    r"|trimestre\s+a\s+trimestre|mes\s+a\s+mes",
    re.IGNORECASE,
)


def reconcile_chart_metric(metric: str, question: str, calc_mode: str = "", prev_metric: str = "") -> str:
    """Alinea la métrica del gráfico con la convención del texto de la respuesta.

    El texto reporta ``yoy_pct`` (variación anual) salvo que el usuario pida "en el margen" (``pct``),
    pero la métrica del gráfico la elige el LLM y a veces toma ``pct``: el gráfico mostraba -3,8 %
    (trimestre contra trimestre) mientras el texto decía -1,1 % (anual) para el mismo período.
    Sólo se corrige la pareja yoy_pct/pct; ``value`` (nivel) se respeta. Si el gráfico anterior de
    la sesión ya usaba esa métrica (seguimientos como "ahora en columnas") también se respeta.
    """
    m = str(metric or "").strip().lower()
    prev = str(prev_metric or "").strip().lower()
    if m not in ("yoy_pct", "pct") or m == prev:
        return m if m in _PLOT_METRICS else metric
    margin_cue = bool(_MARGIN_CUE_RE.search(question or ""))
    # Seguimiento sobre un gráfico activo ("vuelve a trimestral"): se conserva su métrica salvo pedido explícito.
    if prev in ("yoy_pct", "pct") and not margin_cue and prev != "pct":
        return prev
    wants_margin = margin_cue or str(calc_mode or "").strip().lower() == "prev_period"
    return "pct" if wants_margin else "yoy_pct"


def build_tools() -> List[Dict[str, Any]]:
    """TOOLS + tools opcionales según flags (leídos en tiempo de llamada)."""
    import config

    tools = list(TOOLS)
    if getattr(config, "CHART_TOOLS_ENABLED", False):
        tools.append(PLOT_SERIES_TOOL)
        tools.append(BUSCAR_SERIE_TOOL)
    if getattr(config, "INSPECT_VIEW_ENABLED", False):
        tools.append(INSPECT_VIEW_TOOL)
    return tools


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
    levels = _cached_levels(payload)
    if "agregado" not in levels.values():
        levels = {}
    result = [
        {
            "series_id": s["series_id"],
            "short_title": s["short_title"],
            "long_title": s.get("long_title", ""),
            "classification": s.get("classification_series", {}),
            "series_freq": s.get("series_freq"),
            "available_frequencies": _ordered_available_frequencies(s),
            # Total / agregado / principal (cuadros sin subactividades en el código, p. ej. IMACEC contribución):
            # los agregados se solapan con las actividades y no se listan junto a ellas.
            **({"nivel": levels[s["series_id"]]} if s["series_id"] in levels else {}),
        }
        for s in series_list
    ]
    return json.dumps(result, ensure_ascii=False)


def _cached_levels(payload: dict) -> Dict[str, str]:
    return series_levels(payload.get("series", []) or [])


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
    if not block and ensure_frequency(payload, series["series_id"], freq_code):
        series = _find_series(payload.get("series", []), series["series_id"]) or series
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


def series_levels(series_list: List[Dict[str, Any]]) -> Dict[str, str]:
    """Nivel de desglose desde el código de la serie: total / principal / detalle (sin regex sobre texto).

    En los cuadros por actividad el código trae grupo y subgrupo (``…EP18.03.Z…`` = Minería,
    ``…EP18.03.05…`` = Minería del cobre). Un grupo con entrada ``Z`` es principal y sus otros miembros son
    detalle; un grupo sin ``Z`` (p. ej. Transporte ``08.19``) es principal. Si el patrón no aplica, {}.
    """
    # Payload con series de varios cuadros (gráfico activo + cuadro del turno): cada cuadro por separado.
    by_cuadro: Dict[str, List[Dict[str, Any]]] = {}
    for s in series_list:
        by_cuadro.setdefault(str(s.get("_cuadro_file") or s.get("cuadro_name") or ""), []).append(s)
    if len(by_cuadro) > 1:
        merged: Dict[str, str] = {}
        for group in by_cuadro.values():
            merged.update(series_levels(group))
        return merged
    parsed: Dict[str, Tuple[str, str]] = {}
    for s in series_list:
        parts = str(s.get("series_id") or "").split(".")
        if len(parts) >= 9:
            parsed[str(s.get("series_id"))] = (parts[6], parts[7])
    if not series_list or len(parsed) < 0.8 * len(series_list):
        return {}
    groups_with_z = {g for g, sub in parsed.values() if sub == "Z" and g != "Z"}
    out: Dict[str, str] = {}
    for sid, (g, sub) in parsed.items():
        if g == "Z":
            out[sid] = "total"
        elif g in groups_with_z:
            out[sid] = "principal" if sub == "Z" else "detalle"
        else:
            out[sid] = "principal"
    # Sólo tiene sentido si hay al menos un grupo con detalle.
    if "detalle" in out.values():
        return out
    return _levels_from_data(series_list, out)


_AGG_TOL = 0.051          # redondeo de los valores publicados (1 decimal en contribuciones)
_AGG_PERIODS = 12
_AGG_MAX_SERIES = 14      # 2^13 combinaciones como máximo


def _recent_values(series: Dict[str, Any]) -> Dict[str, float]:
    data = series.get("data") or {}
    for block in data.values() if isinstance(data, dict) else []:
        recs = (block or {}).get("records") or []
        vals = {r["period"]: float(r["value"]) for r in recs
                if isinstance(r, dict) and r.get("period") and isinstance(r.get("value"), (int, float))}
        if vals:
            keep = sorted(vals)[-_AGG_PERIODS:]
            return {p: vals[p] for p in keep}
    return {}


def _levels_from_data(series_list: List[Dict[str, Any]], code_levels: Dict[str, str]) -> Dict[str, str]:
    """Cuadros cuyo código no trae subgrupos (IMACEC contribución: ``…PB.Z…``, ``…N03.Z…``): una serie es
    **agregado** si en los últimos períodos vale la suma de 2+ series no totales (Producción de bienes =
    Minería + Industria + Resto de bienes; No minero = total − Minería). Sin agregados → {} (sin cambio)."""
    from itertools import combinations

    totals = {sid for sid, lv in code_levels.items() if lv == "total"}
    vals = {str(s.get("series_id")): _recent_values(s) for s in series_list}
    cands = [sid for sid in vals if sid not in totals and len(vals[sid]) >= 3]
    if not totals or len(cands) < 3 or len(cands) > _AGG_MAX_SERIES:
        return {}
    periods = sorted(set.intersection(*(set(vals[c]) for c in cands)))
    if len(periods) < 3:
        return {}

    def is_sum(target: str) -> bool:
        others = [c for c in cands if c != target]
        for k in range(2, len(others) + 1):
            for combo in combinations(others, k):
                if all(abs(sum(vals[c][p] for c in combo) - vals[target][p]) <= _AGG_TOL * min(k, 3) for p in periods):
                    # Una serie toda en cero suma cualquier cosa: se exige variación real.
                    if any(abs(vals[target][p]) > _AGG_TOL for p in periods):
                        return True
        return False

    aggregates = {c for c in cands if is_sum(c)}
    if not aggregates or len(aggregates) >= len(cands) - 1:
        return {}
    out = {sid: "total" for sid in totals}
    for c in cands:
        out[c] = "agregado" if c in aggregates else "principal"
    for sid in vals:
        out.setdefault(sid, "principal")
    return out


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

    by_period = payload.get("cuadro_summaries", {}).get("rankings", {}).get(freq, {}) or {}
    scope = set(answer_series_ids(series_list))
    nota_periodo = None

    def _scoped(items: Any) -> List[Dict[str, Any]]:
        return [e for e in items or [] if e.get("series_id") in scope] if scope else list(items or [])

    entries = by_period.get(period)
    if len(_scoped(entries)) < 2 and by_period:
        # El período pedido no tiene datos para las series del ranking (p. ej. 3T del PIB nacional en el cuadro
        # regional, cuyas regiones llegan al 2T): se usa el último período con datos completos, sin que el LLM elija.
        candidates = [p for p, items in by_period.items() if len(_scoped(items)) >= 2 and str(p) <= str(period)]
        if not candidates:
            candidates = [p for p, items in by_period.items() if len(_scoped(items)) >= 2]
        if candidates:
            used = max(candidates, key=str)
            nota_periodo = (f"El período {period} no está publicado para estas series; el último período publicado "
                            f"es {used}. Responde con {used} y dilo en la primera frase.")
            logger.info("[RANK] período %s sin datos para el ranking → %s", period, used)
            period, entries = used, by_period.get(used)
    if not entries:
        return json.dumps(
            {"error": f"Sin datos de ranking para frecuencia '{freq}' período '{period}'"},
            ensure_ascii=False,
        )
    if scope and len(scope) < len(series_list):
        entries = _scoped(entries) or entries

    nivel = str(args.get("nivel") or "principal").lower()
    levels = series_levels(series_list)
    if nivel in ("principal", "detalle") and levels:
        wanted = {sid for sid, lv in levels.items() if lv == nivel}
        if not wanted and "agregado" in levels.values():
            # Cuadro sin subactividades (IMACEC contribución): "detalle" = las actividades principales.
            nivel = "principal"
            wanted = {sid for sid, lv in levels.items() if lv == nivel}
        filtered = [e for e in entries if e.get("series_id") in wanted]
        entries = filtered or entries
    else:
        nivel = "todos"
    if "agregado" in levels.values():
        # El total y los agregados (Producción de bienes, No minero) se solapan con las actividades: nunca
        # se rankean junto a ellas (PLAN_GRAFICO_INDICADOR_NUEVO §2.3).
        entries = [e for e in entries if levels.get(e.get("series_id")) not in ("total", "agregado")] or entries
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
            "nivel": nivel,
            "nota_nivel": ("Ranking de actividades de un mismo nivel de desglose (principales). Para el detalle de "
                           "subactividades usa nivel='detalle'. No mezcles niveles en la respuesta.") if nivel != "todos" else None,
            **({"periodo_usado": period, "nota_periodo": nota_periodo} if nota_periodo else {}),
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

# ---------------------------------------------------------------------------
# Gráficos con series de varios cuadros (PLAN_AJUSTES_3 §2.4)
# ---------------------------------------------------------------------------
_FREQ_ORDER = ("M", "T", "A")

BUSCAR_SERIE_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "buscar_serie",
        "description": (
            "Busca en la Base de Datos Estadísticos una serie que NO está en el cuadro actual (por ejemplo, "
            "el PIB cuando el gráfico activo es del IMACEC) y la deja disponible para plot_series y "
            "get_series_data. Devuelve los series_id encontrados, su cuadro y las frecuencias disponibles. "
            "Úsala sólo para agregar al gráfico o comparar una serie de otro indicador."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "indicador": {"type": "string", "description": "pib, imacec, pib regional… tal como lo nombra el usuario."},
                "actividad": {"type": ["string", "null"], "description": "Actividad o sector (minería, no minero…) o null."},
                "region": {"type": ["string", "null"], "description": "Región de Chile o null."},
                "componente": {"type": ["string", "null"], "description": "Componente del gasto o null."},
                "desestacionalizada": {"type": "boolean", "description": "true si se pide la serie desestacionalizada."},
            },
            "required": ["indicador"],
        },
    },
}

BUSCAR_SERIE_INSTRUCTION = (
    "Si el usuario pide graficar o agregar una serie que no está en el cuadro actual (otro indicador), llama "
    "`buscar_serie` y luego `plot_series` con TODAS las series del gráfico activo más la nueva, salvo que diga "
    "'solo' o 'en vez de' (entonces reemplaza el gráfico). Si las series no comparten frecuencia, usa la "
    "frecuencia común que indique plot_series y menciónalo en el texto."
)


def _store_dir():
    from pathlib import Path

    try:
        from orchestrator.graph.nodes.data import _DATA_STORE_DIR

        return Path(_DATA_STORE_DIR)
    except Exception:  # pragma: no cover - fallback de ruta
        return Path(__file__).resolve().parent.parent / "memory" / "data_store"


_SIBLING_CACHE: Dict[Tuple[str, float], Dict[str, Any]] = {}


def _load_store_file(name: str) -> Optional[Dict[str, Any]]:
    from pathlib import Path

    safe = Path(str(name or "")).name
    if not safe.endswith(".json"):
        return None
    path = _store_dir() / safe
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        return None
    if key not in _SIBLING_CACHE:
        try:
            _SIBLING_CACHE.clear() if len(_SIBLING_CACHE) > 32 else None
            _SIBLING_CACHE[key] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    return _SIBLING_CACHE[key]


def _sibling_block(series: Dict[str, Any], freq: str) -> Optional[Dict[str, Any]]:
    """Bloque de datos de la misma serie en el archivo hermano de otra frecuencia (…_T.json → …_A.json)."""
    name = str(series.get("_cuadro_file") or "")
    if not re.search(r"_[MTA]\.json$", name):
        return None
    sibling = _load_store_file(re.sub(r"_[MTA]\.json$", f"_{freq}.json", name))
    if not isinstance(sibling, dict):
        return None
    for item in sibling.get("series") or []:
        if isinstance(item, dict) and item.get("series_id") == series.get("series_id"):
            block = (item.get("data") or {}).get(freq)
            return block if block else None
    return None


def ensure_frequency(payload: Dict[str, Any], series_id: str, freq: str) -> bool:
    """True si la serie tiene (o puede cargar desde su archivo hermano) esa frecuencia.

    No muta los dicts del data_store: la serie se reemplaza por una copia con el bloque agregado.
    """
    freq = str(freq or "").upper()
    series_list = payload.get("series") or []
    for i, item in enumerate(series_list):
        if not isinstance(item, dict) or item.get("series_id") != series_id:
            continue
        if (item.get("data") or {}).get(freq):
            return True
        block = _sibling_block(item, freq)
        if not block:
            return False
        copy = dict(item)
        copy["data"] = {**(item.get("data") or {}), freq: block}
        new_list = list(series_list)
        new_list[i] = copy
        payload["series"] = new_list
        return True
    return False


def available_frequencies(payload: Dict[str, Any], series_id: str) -> List[str]:
    """Frecuencias de la serie: las del cuadro cargado + las de sus archivos hermanos."""
    series = _find_series(payload.get("series") or [], series_id)
    if not series:
        return []
    out = set(_ordered_available_frequencies(series))
    for freq in _FREQ_ORDER:
        if freq not in out and _sibling_block(series, freq):
            out.add(freq)
    return [f for f in _FREQ_ORDER if f in out]


def answer_series_ids(series_list: List[Dict[str, Any]]) -> List[str]:
    """Series que se responden/rankean en un cuadro (PLAN_CORRECCIONES_QA_DIC A7), sin mirar el texto.

    - Cuadro regional (2+ series con ``classification_series.region``): sólo las regiones; el PIB nacional,
      el subtotal regionalizado y el extrarregional no son regiones y tienen otro calendario.
    - Cuadro con niveles detectados: sin el total ni los agregados.
    - Si no: todas.
    """
    items = [x for x in series_list or [] if isinstance(x, dict) and x.get("series_id")]
    regional = [x for x in items if (x.get("classification_series") or {}).get("region")]
    if len(regional) >= 2:
        return [str(x["series_id"]) for x in regional]
    levels = series_levels(items) if len(items) > 1 else {}
    if levels:
        keep = [str(x["series_id"]) for x in items if levels.get(x["series_id"]) not in ("total", "agregado")]
        if keep:
            return keep
    return [str(x["series_id"]) for x in items]


def published_last_period(payload: Dict[str, Any], freq: Optional[str]) -> Optional[str]:
    """Último período publicado de las series que se responden (el más frecuente entre sus últimos registros).

    "Último mes/trimestre" se resuelve contra este dato y no contra el calendario: el PIB regional llega a
    2026-Q2 aunque el nacional ya tenga 2026-Q3, y el IMACEC de octubre aún no está cuando hoy es noviembre.
    """
    from collections import Counter

    if not freq:
        return None
    series_list = payload.get("series") or []
    lasts: List[str] = []
    for sid in answer_series_ids(series_list):
        found = _find_series(series_list, sid)
        records = _series_records(found or {}, freq)
        if records and records[-1].get("period"):
            lasts.append(str(records[-1]["period"]))
    if not lasts:
        return None
    counts = Counter(lasts).most_common()
    top = counts[0][1]
    return min(p for p, c in counts if c == top)


def common_frequency(payload: Dict[str, Any], series_ids: List[str]) -> Optional[str]:
    """La frecuencia más detallada que tienen TODAS las series (IMACEC M/T/A + PIB T/A → T)."""
    sets = [set(available_frequencies(payload, sid)) for sid in series_ids]
    if not sets:
        return None
    common = set.intersection(*sets)
    return next((f for f in _FREQ_ORDER if f in common), None)


def last_period(payload: Dict[str, Any], series_ids: List[str], freq: str) -> Optional[str]:
    """Último período común (el menor de los últimos) de las series en esa frecuencia."""
    lasts = []
    for sid in series_ids:
        if not ensure_frequency(payload, sid, freq):
            continue
        series = _find_series(payload.get("series") or [], sid)
        records = _series_records(series or {}, freq)
        if records:
            lasts.append(str(records[-1].get("period")))
    return min(lasts) if lasts else None


_METRIC_ALIASES = {"yoy_pct": ("yoy_pct", "yoy"), "pct": ("pct", "prev_period"), "value": ("value",)}


def metric_available(payload: Dict[str, Any], series_ids: List[str], freq: str, metric: str) -> bool:
    """True si alguna de las series trae esa métrica en sus registros (PLAN_GRAFICO_CONTINUIDAD).

    Los cuadros de contribución (``derived_rates_enabled=False``) sólo traen ``value``: pedirles ``yoy_pct``
    deja el gráfico y el texto sin datos aunque el dato exista. Sin series o sin registros → True (no se decide).
    """
    fields = _METRIC_ALIASES.get(str(metric or "").lower(), (metric,))
    seen = False
    for sid in series_ids or []:
        if not ensure_frequency(payload, sid, freq):
            continue
        records = _series_records(_find_series(payload.get("series") or [], sid) or {}, freq)
        for rec in records[-24:]:
            seen = True
            if any(rec.get(f) is not None for f in fields):
                return True
    return not seen


def _handle_buscar_serie(args: dict, payload: dict) -> str:
    finder = payload.get("_series_finder")
    if not callable(finder):
        return json.dumps({"error": "buscar_serie no está disponible en este turno"}, ensure_ascii=False)
    indicador = str(args.get("indicador") or "").strip()
    if not indicador:
        return json.dumps({"error": "falta indicador"}, ensure_ascii=False)
    if args.get("desestacionalizada") and "desestacional" not in indicador.lower():
        indicador = f"{indicador} desestacionalizado"
    prepared = finder({
        "indicador": indicador, "actividad": args.get("actividad"), "region": args.get("region"),
        "componente": args.get("componente"), "frecuencia": None, "periodo": None, "medida": None,
        "referencia_sesion": False,
    })
    if not prepared:
        return json.dumps({"error": f"No encontré una serie para '{indicador}' en la BDE"}, ensure_ascii=False)
    obs = prepared.get("obs") or {}
    cuadro_file = str((prepared.get("match") or {}).get("file_path") or "")
    from pathlib import Path

    existing = {s.get("series_id") for s in payload.get("series") or [] if isinstance(s, dict)}
    added: List[Dict[str, Any]] = []
    new_list = list(payload.get("series") or [])
    for item in (obs.get("series") or [])[:6]:
        if not isinstance(item, dict) or not item.get("series_id"):
            continue
        tagged = dict(item)
        tagged.setdefault("cuadro_name", obs.get("cuadro_name"))
        tagged.setdefault("source_url", obs.get("source_url"))
        tagged.setdefault("_cuadro_file", Path(cuadro_file).name)
        if tagged["series_id"] not in existing:
            new_list.append(tagged)
            existing.add(tagged["series_id"])
        added.append(tagged)
    payload["series"] = new_list
    found = []
    for item in added[:4]:
        found.append({
            "series_id": item["series_id"],
            "short_title": item.get("short_title") or item.get("title"),
            "cuadro": item.get("cuadro_name"),
            "frecuencias_disponibles": available_frequencies(payload, item["series_id"]),
        })
    active = [str(x) for x in payload.get("_active_chart_series") or []]
    response: Dict[str, Any] = {
        "ok": True,
        "series": found,
        "nota": "Series cargadas: úsalas con plot_series (junto a las del gráfico activo) o get_series_data.",
    }
    if active and found:
        ids = active + [x["series_id"] for x in found[:1] if x["series_id"] not in active]
        response["series_grafico_activo"] = active
        response["siguiente_paso"] = (
            f"Llama plot_series con series={ids} (las del gráfico activo más la nueva) y una frecuencia común: "
            f"{common_frequency(payload, ids) or 'la que indique plot_series'}."
        )
    return json.dumps(response, ensure_ascii=False)


def _series_records(series: Dict[str, Any], freq: str) -> List[Dict[str, Any]]:
    """Registros de una serie para una frecuencia (misma fuente que get_series_data)."""
    block = (series.get("data") or {}).get(str(freq or "").upper()) or {}
    return list(block.get("records") or [])


def _norm_title(text: str) -> str:
    """Título comparable: minúsculas, sin tildes ni espacios repetidos."""
    import unicodedata

    plain = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return " ".join(plain.lower().split())


def _convert_period(period: Any, freq: str) -> Optional[str]:
    """'2021-09' / '2021-Q3' / '2021' a la frecuencia pedida (formato fijo, sin regex)."""
    text = str(period or "").strip()
    if len(text) < 4 or not text[:4].isdigit():
        return None
    year = text[:4]
    if freq == "A":
        return year
    if freq == "T":
        if "-Q" in text:
            return text[:7]
        if len(text) >= 7 and text[5:7].isdigit():
            return f"{year}-Q{(int(text[5:7]) - 1) // 3 + 1}"
        return f"{year}-Q1"
    return text if len(text) >= 7 and text[4] == "-" and "Q" not in text else None


def _mark_coincident_series(spec: Any, data: Dict[str, List[List[Any]]], tol: float = 1e-4) -> Optional[str]:
    """Series con los mismos valores en todos sus períodos comunes (p. ej. IMACEC trimestral = PIB trimestral,
    porque el IMACEC se cuadra con las cuentas nacionales): la segunda va punteada y se devuelve una nota para
    el texto. Comparación numérica, sin mirar nombres (QA dic-2 C4)."""
    pairs: List[str] = []
    seen: List[Any] = []
    for s in spec.series:
        mine = {p: v for p, v in data.get(s.series_id) or []}
        for prev in seen:
            other = {p: v for p, v in data.get(prev.series_id) or []}
            common = set(mine) & set(other)
            if len(common) >= 2 and all(abs(float(mine[p]) - float(other[p])) <= tol for p in common):
                s.estilo = "punteada"
                pairs.append(f"{s.name} coincide con {prev.name}")
                break
        seen.append(s)
    if not pairs:
        return None
    return ("En el gráfico " + "; ".join(pairs) + " en todos los períodos (las líneas se superponen; la repetida va "
            "punteada). Dilo en una frase: es esperable cuando una serie se cuadra con la otra (el IMACEC trimestral "
            "se ajusta al PIB trimestral de cuentas nacionales).")


def _handle_plot_series(args: dict, payload: dict) -> str:
    """Valida la spec y arma los datos del gráfico.

    Al LLM sólo vuelve el resumen (``plotted``); ``_chart`` (spec + datos) lo
    extrae ``response.py`` y lo envía al front como evento SSE ``chart``.
    """
    from orchestrator.data.view import PALETTE, PlotSpec

    raw = args.get("spec", args) if isinstance(args, dict) else {}
    metric = str((raw or {}).get("metric") or "value").strip().lower() if isinstance(raw, dict) else "value"
    if metric not in _PLOT_METRICS:
        metric = "value"
    try:
        spec = PlotSpec.model_validate({k: v for k, v in (raw or {}).items() if k != "metric"})
    except Exception as exc:
        return json.dumps({"error": f"spec inválida: {exc}"[:600]}, ensure_ascii=False)

    series_list = payload.get("series", []) or []
    levels = _cached_levels(payload)
    dropped: List[str] = []
    if "agregado" in levels.values():
        kinds = {levels.get(x.series_id) for x in spec.series}
        if "principal" in kinds and "agregado" in kinds:
            # Gráfico de actividades: los agregados (Producción de bienes, No minero) duplican a sus componentes.
            dropped = [x.series_id for x in spec.series if levels.get(x.series_id) == "agregado"]
            spec.series = [x for x in spec.series if levels.get(x.series_id) != "agregado"]
            logger.info("[PLOT] agregados quitados de un gráfico de actividades: %s", dropped)
    # Series de distinta frecuencia (IMACEC M + PIB T): se grafica en la frecuencia común más detallada, de forma
    # determinista (PLAN_CORRECCIONES_QA_DIC A1). Antes la tool devolvía error y el LLM terminaba sin gráfico.
    freq_note = None
    ids_all = [x.series_id for x in spec.series]
    if len(ids_all) > 1 and any(_find_series(series_list, sid) for sid in ids_all) \
            and not all(ensure_frequency(payload, sid, spec.frequency) for sid in ids_all):
        common = common_frequency(payload, ids_all)
        if common and common != spec.frequency:
            names = {"M": "mensual", "T": "trimestral", "A": "anual"}
            freq_note = (f"Las series tienen frecuencias distintas: el gráfico se muestra en frecuencia "
                         f"{names.get(common, common)}, la común a todas. Menciónalo en una frase.")
            logger.info("[PLOT] frecuencia %s → %s (común a %s)", spec.frequency, common, ids_all)
            spec.frequency = common
            spec.period_start = _convert_period(spec.period_start, common) if spec.period_start else None
            spec.period_end = _convert_period(spec.period_end, common) if spec.period_end else None
    data: Dict[str, List[List[Any]]] = {}
    summary: List[Dict[str, Any]] = []
    for i, s in enumerate(spec.series):
        found = _find_series(payload.get("series", []) or [], s.series_id)
        if not found:
            return json.dumps({
                "error": f"series_id no existe en el cuadro: {s.series_id}",
                "available_series": _compact_series_catalog(series_list),
            }, ensure_ascii=False)
        if ensure_frequency(payload, s.series_id, spec.frequency):
            found = _find_series(payload.get("series", []) or [], s.series_id) or found
        records = _series_records(found, spec.frequency)
        if not records:
            ids = [x.series_id for x in spec.series]
            return json.dumps({
                "error": f"Frecuencia '{spec.frequency}' no disponible para {s.series_id}",
                "available_frequencies": available_frequencies(payload, s.series_id)
                or _ordered_available_frequencies(found),
                "frecuencia_comun": common_frequency(payload, ids),
                "hint": "Vuelve a llamar plot_series con frecuencia_comun para todas las series y menciónalo en el texto.",
            }, ensure_ascii=False)
        records = _apply_period_range_filter(records, spec.frequency, spec.period_start, spec.period_end)
        points = [
            [r.get("period"), round(v, 6)]
            for r in records
            if (v := _get_record_metric(r, metric)) is not None and r.get("period")
        ]
        if not points:
            return json.dumps({"error": f"sin datos para {s.series_id} ({metric}) en el rango pedido"},
                              ensure_ascii=False)
        data[s.series_id] = points
        # La leyenda sale del dato, no del modelo: si el nombre que escribió no contiene el título real de la
        # serie (p. ej. "Servicios personales" sobre la serie de Construcción), se usa el título real.
        real_title = str(found.get("short_title") or "").strip()
        if not s.name or (real_title and _norm_title(real_title) not in _norm_title(s.name)):
            s.name = real_title or s.series_id
        if not s.color:
            s.color = PALETTE[i % len(PALETTE)]
        # Valores graficados (últimos 8) para que el texto comente cifras reales y no invente las de
        # períodos intermedios. Porcentajes como texto con '%' (convención: nunca % numéricos al LLM).
        def _fmt(v: float) -> str:
            return f"{v:.2f}%" if metric in ("yoy_pct", "pct") else f"{v:,.1f}"

        summary.append({
            "series_id": s.series_id,
            "name": s.name,
            "titulo_serie": real_title or s.name,
            **({"nivel": levels[s.series_id]} if s.series_id in levels and "agregado" in levels.values() else {}),
            "points": len(points),
            "first_period": points[0][0],
            "last_period": points[-1][0],
            "valores_graficados": [{"period": p, "valor": _fmt(v)} for p, v in points[-8:]],
        })

    # Un solo período se permite en columnas (comparación entre series, p. ej. las 16 regiones en un trimestre).
    if all(item["points"] < 2 for item in summary) and spec.chart.type != "column":
        return json.dumps({
            "error": "rango demasiado corto: un gráfico necesita al menos 2 períodos por serie",
            "hint": ("Amplía period_start (por ejemplo, 5 años antes de period_end) u omite el rango. Para comparar "
                     "muchas series en un solo período (p. ej. todas las regiones en un trimestre) usa chart.type='column'."),
        }, ensure_ascii=False)

    # Rango del panel = rango GRAFICADO (QA dic-2 C4): "desde 2020" dejaba period_end en el fin del año en curso
    # (2026-Q4) aunque el último dato es 2026-Q3. Formato de período fijo: el orden de texto es cronológico.
    all_periods = sorted({str(p[0]) for pts in data.values() for p in pts})
    if all_periods:
        spec.period_start, spec.period_end = all_periods[0], all_periods[-1]
    coincide_note = _mark_coincident_series(spec, data)

    spec_dump = spec.model_dump()
    spec_dump["metric"] = metric
    # Fuente por serie: en gráficos de varios cuadros cada serie conserva su cuadro y enlace BDE.
    sources = []
    for item in spec.series:
        found = _find_series(payload.get("series") or [], item.series_id) or {}
        sources.append({
            "series_id": item.series_id,
            "name": item.name,
            "cuadro_name": found.get("cuadro_name") or payload.get("cuadro_name", ""),
            "source_url": found.get("source_url") or payload.get("source_url", ""),
        })
    return json.dumps({
        "ok": True,
        "plotted": summary,
        "metric": metric,
        "note": ("Gráfico enviado al panel lateral. Para comentar cifras usa sólo valores_graficados, "
                 "get_series_data o inspect_view; no menciones períodos ni cifras que no aparezcan ahí."),
        **({"nota_niveles": ("Se quitaron agregados que duplican a sus actividades: "
                             + ", ".join(str((_find_series(series_list, d) or {}).get("short_title") or d) for d in dropped)
                             + ". Al nombrar actividades usa sólo las de nivel 'principal'; la serie 'total' es el "
                             "indicador, no una actividad.")} if dropped else {}),
        **({"nota_frecuencia": freq_note} if freq_note else {}),
        **({"nota_coincidencia": coincide_note} if coincide_note else {}),
        "_chart": {
            "spec": spec_dump,
            "data": data,
            "source_url": payload.get("source_url", ""),
            "cuadro_name": payload.get("cuadro_name", ""),
            "sources": sources,
        },
    }, ensure_ascii=False)


def _handle_inspect_view(args: dict, payload: dict) -> str:
    """Estadísticas deterministas por serie (patrón eStudio inspect_view).

    Los porcentajes de ``last``/``previous`` pasan por _add_display_fields
    (strings con %): ningún porcentaje numérico llega al LLM.
    """
    series_ids = args.get("series_ids") or []
    if isinstance(series_ids, str):
        series_ids = [series_ids]
    freq = str(args.get("frequency") or "").upper()
    if not series_ids or freq not in {"M", "T", "A"}:
        return json.dumps({"error": "requiere series_ids (lista) y frequency M/T/A"}, ensure_ascii=False)
    series_list = payload.get("series", []) or []
    out: List[Dict[str, Any]] = []
    for sid in [str(s) for s in series_ids][:8]:
        ensure_frequency(payload, sid, freq)
        found = _find_series(payload.get("series", []) or [], sid)
        if not found:
            out.append({"series_id": sid, "error": "no existe en el cuadro"})
            continue
        recs = _series_records(found, freq)
        if not recs:
            out.append({"series_id": sid, "error": f"frecuencia {freq} no disponible",
                        "available_frequencies": _ordered_available_frequencies(found)})
            continue
        recs = _apply_period_range_filter(recs, freq, args.get("period_start"), args.get("period_end"))
        vals = [(r.get("period"), _safe_float(r.get("value"))) for r in recs]
        vals = [(p, v) for p, v in vals if p and v is not None]
        if not vals:
            out.append({"series_id": sid, "error": "sin datos en el rango"})
            continue
        last = recs[-1]
        prev = recs[-2] if len(recs) > 1 else None
        vmin = min(vals, key=lambda x: x[1])
        vmax = max(vals, key=lambda x: x[1])
        out.append({
            "series_id": sid,
            "title": found.get("short_title") or found.get("long_title"),
            "frequency": freq,
            "observations": len(vals),
            "first_period": vals[0][0],
            "last_period": vals[-1][0],
            "last": _add_display_fields(dict(last)),
            "previous": _add_display_fields(dict(prev)) if prev else None,
            "mean_value": round(sum(v for _, v in vals) / len(vals), 4),
            "min_value": {"period": vmin[0], "value": round(vmin[1], 4)},
            "max_value": {"period": vmax[0], "value": round(vmax[1], 4)},
        })
    return json.dumps({"series": out, "source_url": payload.get("source_url", ""), "_units_note": _UNITS_NOTE},
                      ensure_ascii=False)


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
        "plot_series":    _handle_plot_series,
        "inspect_view":   _handle_inspect_view,
        "buscar_serie":   _handle_buscar_serie,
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
