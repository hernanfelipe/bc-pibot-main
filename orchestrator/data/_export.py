"""Exportación de series a XLSX y construcción de marcadores CSV/descarga.

El flujo de exportación al final de cada respuesta:
  1. _resolve_selected_series_context — identifica qué serie respondió la pregunta
  2. _build_filtered_source_url       — construye URL BDE con parámetros del período
  3. _build_source_footer             — texto del pie de fuente (link BDE)
  4. _build_full_history_csv_marker   — marcador de descarga XLSX con historial completo
     (fallback: _build_csv_markers → _build_fallback_csv_marker)

Los marcadores CSV tienen el formato ##CSV_DOWNLOAD_START ... ##CSV_DOWNLOAD_END
que el frontend interpreta para renderizar el botón de descarga.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from orchestrator.data._helpers import build_target_series_url
from orchestrator.data._instructions import (
    _is_participation_level_query,
    _resolve_requested_frequency,
)
from orchestrator.data._tools import _add_display_fields

logger = logging.getLogger(__name__)

# Columnas internas que no se exportan al XLSX (variaciones derivadas redundantes).
_CSV_EXCLUDE_COLS = {"delta_abs", "yoy_delta_abs", "acceleration_pct", "acceleration_yoy"}

_XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


# ---------------------------------------------------------------------------
# Escritura del workbook XLSX
# ---------------------------------------------------------------------------

def _write_xlsx_workbook(
    meta_rows: List[Tuple[str, Any]],
    fieldnames: List[str],
    data_rows: List[Dict[str, Any]],
    filename_prefix: str,
) -> Optional[str]:
    """Escribe un workbook XLSX de 2 hojas (Metadatos + Datos) y retorna la ruta temporal."""
    try:
        from openpyxl import Workbook  # type: ignore
    except Exception:
        logger.exception("[DATA_RESPONSE] openpyxl no disponible para exportar XLSX")
        return None
    try:
        wb = Workbook()
        meta_ws = wb.active
        meta_ws.title = "Metadatos"
        meta_ws.append(["Campo", "Valor"])
        for campo, valor in meta_rows:
            meta_ws.append([str(campo), "" if valor is None else str(valor)])
        meta_ws.column_dimensions["A"].width = 18
        meta_ws.column_dimensions["B"].width = 80

        data_ws = wb.create_sheet("Datos")
        data_ws.append(list(fieldnames))
        for row in data_rows:
            data_ws.append([row.get(col) for col in fieldnames])
        for idx, col in enumerate(fieldnames, start=1):
            letter = data_ws.cell(row=1, column=idx).column_letter
            data_ws.column_dimensions[letter].width = max(12, min(32, len(str(col)) + 4))

        tmp = tempfile.NamedTemporaryFile(
            suffix=".xlsx", prefix=filename_prefix, delete=False
        )
        tmp.close()
        wb.save(tmp.name)
        return tmp.name
    except Exception:
        logger.exception("[DATA_RESPONSE] Error escribiendo XLSX")
        return None


# ---------------------------------------------------------------------------
# Exportación por serie
# ---------------------------------------------------------------------------

def _export_series_csv(
    series_id: str,
    records: List[Dict[str, Any]],
    short_title: str = "",
    cuadro_name: str = "",
) -> Optional[str]:
    """Serializa *records* a un XLSX temporal (Metadatos + Datos) y retorna la ruta.

    El nombre histórico *_csv* se mantiene para no cambiar la firma pública;
    el archivo real es .xlsx con dos hojas.

    Args:
        series_id: Identificador de la serie.
        records: Lista de registros a exportar.
        short_title: Nombre corto de la serie para la hoja Metadatos.
        cuadro_name: Nombre del cuadro BDE para la hoja Metadatos.

    Returns:
        Ruta al archivo XLSX temporal, o None si no hay datos.
    """
    if not records:
        return None
    try:
        normalized_records: List[Dict[str, Any]] = []
        for row in records:
            if not isinstance(row, dict):
                continue
            clean_row = dict(row)
            if "YTYPCT" not in clean_row and "yoy_pct" in clean_row:
                clean_row["YTYPCT"] = clean_row.get("yoy_pct")
            clean_row.pop("yoy_pct", None)
            normalized_records.append(clean_row)

        if not normalized_records:
            return None

        fieldnames: List[str] = []
        seen = set()
        for row in normalized_records:
            for key in row.keys():
                if key in _CSV_EXCLUDE_COLS or key in seen:
                    continue
                seen.add(key)
                fieldnames.append(key)
        if not fieldnames:
            return None

        meta_rows: List[Tuple[str, Any]] = [
            ("Nombre", cuadro_name),
            ("Serie", short_title),
            ("Serie ID", series_id),
            ("YTYPCT", "alias BDE de variación porcentual interanual"),
            ("pct", "variación porcentual respecto al periodo anterior"),
        ]
        return _write_xlsx_workbook(meta_rows, fieldnames, normalized_records, "serie_")
    except Exception:
        logger.exception("[DATA_RESPONSE] Error exportando XLSX para %s", series_id)
        return None


def _build_csv_markers(fetched_series: List[Dict[str, Any]], cuadro_name: str = "") -> str:
    """Construye un marcador ``##CSV_DOWNLOAD_START/END`` usando la primera serie obtenida."""
    for entry in fetched_series:
        series_id = entry.get("series_id", "")
        short_title = entry.get("short_title", "")
        records = entry.get("records", [])
        path = _export_series_csv(series_id, records, short_title=short_title, cuadro_name=cuadro_name)
        if not path:
            continue
        filename = f"serie_{series_id}.xlsx" if series_id else os.path.basename(path)
        return (
            f"##CSV_DOWNLOAD_START\n"
            f"path={path}\n"
            f"filename={filename}\n"
            f"title={short_title}\n"
            f"label=Descargar Excel\n"
            f"mimetype={_XLSX_MIMETYPE}\n"
            f"##CSV_DOWNLOAD_END"
        )
    return ""


# ---------------------------------------------------------------------------
# Resolución de contexto de serie seleccionada
# ---------------------------------------------------------------------------

def _pick_series_frequency(series: Dict[str, Any], preferred_frequency: str = "") -> Optional[str]:
    """Selecciona la frecuencia disponible en *series*, priorizando *preferred_frequency*."""
    data = series.get("data") or {}
    if not isinstance(data, dict) or not data:
        return None

    preferred = str(preferred_frequency or "").strip().upper()
    if preferred and preferred in data:
        return preferred

    for candidate in ("M", "T", "A"):
        if candidate in data:
            return candidate

    try:
        return str(next(iter(data.keys()))).upper()
    except Exception:
        return None


def _resolve_selected_series_context(
    observations: Dict[str, Any],
    entities_ctx: Dict[str, Any],
    selected_from_tools: Optional[Dict[str, str]],
) -> Optional[Dict[str, str]]:
    """Determina la serie y frecuencia que respondió la pregunta.

    Prioriza lo que las tools reportaron; si no hay nada, infiere desde la
    primera serie del payload usando la frecuencia solicitada.

    Args:
        observations: Payload completo del data_store.
        entities_ctx: Entidades extraídas por el clasificador.
        selected_from_tools: ``{series_id, frequency}`` reportado por handle_tool_call.

    Returns:
        ``{series_id, frequency}`` o None si no se puede determinar.
    """
    if selected_from_tools:
        sid = str(selected_from_tools.get("series_id") or "").strip()
        freq = str(selected_from_tools.get("frequency") or "").strip().upper()
        if sid and freq:
            return {"series_id": sid, "frequency": freq}

    series_list = observations.get("series") or []
    if not isinstance(series_list, list) or not series_list:
        return None

    first_series = series_list[0] if isinstance(series_list[0], dict) else {}
    series_id = str(first_series.get("series_id") or "").strip()
    if not series_id:
        return None

    preferred_freq = _resolve_requested_frequency(entities_ctx, observations)
    frequency = _pick_series_frequency(first_series, preferred_freq)
    if not frequency:
        return None

    return {"series_id": series_id, "frequency": frequency}


# ---------------------------------------------------------------------------
# Búsqueda y enriquecimiento de registros para exportación
# ---------------------------------------------------------------------------

def _find_series_records(
    observations: Dict[str, Any],
    series_id: str,
    frequency: str,
) -> Optional[Dict[str, Any]]:
    """Localiza los registros de *series_id*/*frequency* en el payload y los enriquece.

    Si los registros vienen solo con ``value`` (sin variaciones), se calculan
    ``pct`` (variación periodo anterior) y ``yoy_pct`` (variación interanual)
    para que el XLSX sea completo.

    Returns:
        Dict con ``series_id``, ``short_title``, ``frequency``, ``records``, o None.
    """
    sid = str(series_id or "").strip()
    freq = str(frequency or "").strip().upper()
    if not sid or not freq:
        return None

    for series in observations.get("series") or []:
        if not isinstance(series, dict):
            continue
        if str(series.get("series_id") or "").strip() != sid:
            continue

        block = (series.get("data") or {}).get(freq) or {}
        raw_records = block.get("records") or []
        if not raw_records:
            return None

        lag = {"M": 12, "T": 4, "A": 1}.get(freq)
        enriched_records: List[Dict[str, Any]] = []
        value_series: List[Optional[float]] = []

        for raw in raw_records:
            if not isinstance(raw, dict):
                continue
            row = dict(raw)
            val_num: Optional[float]
            try:
                val = row.get("value")
                val_num = float(val) if val is not None else None
            except Exception:
                val_num = None
            value_series.append(val_num)
            enriched_records.append(row)

        for idx, row in enumerate(enriched_records):
            curr_val = value_series[idx]

            if "pct" not in row and "prev_period" not in row:
                pct_val: Optional[float] = None
                if idx > 0:
                    prev_val = value_series[idx - 1]
                    if curr_val is not None and prev_val not in (None, 0):
                        pct_val = (curr_val / prev_val - 1.0) * 100.0
                row["pct"] = pct_val

            if "yoy_pct" not in row and "yoy" not in row:
                yoy_val: Optional[float] = None
                if lag is not None and idx >= lag:
                    prev_yoy_val = value_series[idx - lag]
                    if curr_val is not None and prev_yoy_val not in (None, 0):
                        yoy_val = (curr_val / prev_yoy_val - 1.0) * 100.0
                row["yoy_pct"] = yoy_val

        formatted_records = [
            _add_display_fields(record)
            for record in enriched_records
            if isinstance(record, dict)
        ]
        if not formatted_records:
            return None

        return {
            "series_id": sid,
            "short_title": str(series.get("short_title") or ""),
            "frequency": freq,
            "records": formatted_records,
        }
    return None


# ---------------------------------------------------------------------------
# Marcadores de descarga por serie con historial completo
# ---------------------------------------------------------------------------

def _build_full_history_csv_marker(
    observations: Dict[str, Any],
    selected_series_ctx: Optional[Dict[str, str]],
    cuadro_name: str = "",
) -> str:
    """Construye el marcador XLSX con el historial completo de la serie seleccionada.

    Args:
        observations: Payload del data_store.
        selected_series_ctx: ``{series_id, frequency}`` de la serie a exportar.
        cuadro_name: Nombre del cuadro para la hoja Metadatos.

    Returns:
        Bloque ``##CSV_DOWNLOAD_START...##CSV_DOWNLOAD_END`` o cadena vacía.
    """
    if not selected_series_ctx:
        return ""

    selected = _find_series_records(
        observations,
        selected_series_ctx.get("series_id", ""),
        selected_series_ctx.get("frequency", ""),
    )
    if not selected:
        return ""

    series_id = selected.get("series_id", "")
    short_title = selected.get("short_title", "")
    frequency = selected.get("frequency", "")
    records = selected.get("records", [])
    path = _export_series_csv(series_id, records, short_title=short_title, cuadro_name=cuadro_name)
    if not path:
        return ""

    safe_series_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(series_id)).strip("_") or "serie"
    filename = f"serie_{safe_series_id}_{frequency}.xlsx"
    return (
        f"##CSV_DOWNLOAD_START\n"
        f"path={path}\n"
        f"filename={filename}\n"
        f"title={short_title}\n"
        f"label=Descargar Excel\n"
        f"mimetype={_XLSX_MIMETYPE}\n"
        f"##CSV_DOWNLOAD_END"
    )


# ---------------------------------------------------------------------------
# URL BDE filtrada por período/serie
# ---------------------------------------------------------------------------

def _build_filtered_source_url(
    observations: Dict[str, Any],
    entities_ctx: Dict[str, Any],
    selected_series_ctx: Optional[Dict[str, str]],
) -> Optional[str]:
    """Construye la URL BDE parametrizada con la serie y el período de la consulta.

    Aplica overrides de calc_mode para consultas de nivel (precios corrientes,
    per cápita) y participación (porcentaje sobre el PIB) donde YTYPCT da la
    variación del ratio en lugar del nivel, que es lo que el usuario pidió.

    Args:
        observations: Payload del data_store (requiere ``source_url``).
        entities_ctx: Entidades de la consulta (period_ent, calc_mode_cls, etc.).
        selected_series_ctx: ``{series_id, frequency}`` de la serie respondida.

    Returns:
        URL BDE con parámetros, o None si no hay datos suficientes.
    """
    if not selected_series_ctx:
        return None

    source_url = str(observations.get("source_url") or "").strip()
    if not source_url:
        return None

    series_id = selected_series_ctx.get("series_id", "")
    frequency = selected_series_ctx.get("frequency", "")
    series_data = _find_series_records(observations, series_id, frequency)
    if not series_data:
        return None

    period_values = entities_ctx.get("period_ent")
    period: Optional[List[Any]] = period_values if isinstance(period_values, list) else None
    req_form = entities_ctx.get("req_form_cls")
    calc_mode = (
        entities_ctx.get("calc_mode_cls")
        or (observations.get("classification") or {}).get("calc_mode")
    )
    calc_mode_for_url = str(calc_mode or "").strip().lower()

    indicator_ent = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    activity_ent = str(entities_ctx.get("activity_ent") or "").strip().lower()
    price_ent = str(entities_ctx.get("price_ent") or entities_ctx.get("price") or "").strip().lower()
    question_text = str(entities_ctx.get("question") or "").strip().lower()

    region_ent = str(entities_ctx.get("region_ent") or "").strip().lower()

    is_per_capita_query = indicator_ent == "pib_per_capita" or activity_ent == "per_capita"
    is_current_prices_query = price_ent == "co" or (
        "precios corrientes" in question_text
        or "pib en pesos" in question_text
        or "a cuanto asciende el pib" in question_text
        or bool(re.search(r"\bnominal(?:es)?\b", question_text))
    )
    # PIB regional de nivel: el cuadro regional es encadenado (no nominal), por lo
    # que no cae en is_current_prices; pero calc_mode='original' lo fija Rule09
    # solo para consultas de nivel explícitas (las variacionales pasan a yoy vía
    # Rule14), así que 'original' + PIB + región ⇒ serie original (NONE).
    is_regional_pib_level = (
        calc_mode_for_url == "original" and indicator_ent == "pib" and bool(region_ent)
    )
    # Ahorro externo (nivel en pesos o % del PIB) es un indicador propio cuyo
    # valor pedido es la serie original: default de cálculo NONE (Opción A).
    is_ahorro_externo = indicator_ent in ("ahorro_externo", "ahorro_externo_pib")

    # Nivel nominal, per cápita, PIB regional o ahorro externo → serie original.
    if calc_mode_for_url == "original" and (
        is_per_capita_query or is_current_prices_query or is_regional_pib_level or is_ahorro_externo
    ):
        calc_mode_for_url = "none"

    # Cuadro de participación con consulta de nivel → serie original (sin variación del ratio).
    if (
        calc_mode_for_url in {"original", "share", ""}
        and _is_participation_level_query(question_text, observations)
    ):
        calc_mode_for_url = "none"

    frequency_for_url = {
        "M": "m",
        "T": "q",
        "A": "a",
    }.get(str(frequency).upper(), str(frequency or "").strip().lower())

    filtered = build_target_series_url(
        source_url=source_url,
        series_id=series_id,
        period=period,
        req_form=req_form,
        observations=series_data.get("records") or [],
        frequency=frequency_for_url,
        calc_mode=calc_mode_for_url,
        date_direction=entities_ctx.get("date_direction"),
    )
    return str(filtered or "").strip() or None


# ---------------------------------------------------------------------------
# Exportación del cuadro completo (fallback)
# ---------------------------------------------------------------------------

def _export_cuadro_csv(observations: Dict[str, Any]) -> Optional[str]:
    """Exporta todas las series del cuadro a un XLSX temporal (fallback de descarga)."""
    series_list = observations.get("series") or []
    rows: List[Dict[str, Any]] = []
    dynamic_fields: List[str] = []
    dynamic_seen = set()

    for series in series_list:
        series_id = series.get("series_id", "")
        short_title = series.get("short_title", "")
        data_blocks = series.get("data") or {}
        for frequency, block in data_blocks.items():
            records = (block or {}).get("records") or []
            for record in records:
                row = {
                    "series_id": series_id,
                    "short_title": short_title,
                    "frequency": frequency,
                }
                for key, value in record.items():
                    if key in _CSV_EXCLUDE_COLS:
                        continue
                    if key == "yoy_pct":
                        row["YTYPCT"] = value
                        if "YTYPCT" not in dynamic_seen:
                            dynamic_seen.add("YTYPCT")
                            dynamic_fields.append("YTYPCT")
                        continue
                    row[key] = value
                    if key not in dynamic_seen:
                        dynamic_seen.add(key)
                        dynamic_fields.append(key)
                rows.append(row)

    if not rows:
        return None

    try:
        cuadro_name = str(observations.get("cuadro_name") or "")
        cuadro_id = str(observations.get("cuadro_id") or "")
        fieldnames = ["series_id", "short_title", "frequency", *dynamic_fields]
        meta_rows: List[Tuple[str, Any]] = [
            ("Nombre", cuadro_name),
            ("Cuadro ID", cuadro_id),
            ("Export", "cuadro completo"),
            ("YTYPCT", "alias BDE de variación porcentual interanual"),
            ("pct", "variación porcentual respecto al periodo anterior"),
        ]
        return _write_xlsx_workbook(meta_rows, fieldnames, rows, "cuadro_")
    except Exception:
        logger.exception("[DATA_RESPONSE] Error exportando XLSX fallback del cuadro")
        return None


def _build_fallback_csv_marker(
    observations: Dict[str, Any],
    is_contribution: bool = False,
    is_participation: bool = False,
    is_nominal: bool = False,
) -> str:
    """Construye el marcador XLSX de fallback con el cuadro completo.

    Para consultas de contribución o participación el nombre del archivo refleja
    que contiene todas las series del cuadro (no solo el componente preguntado).

    Args:
        observations: Payload del data_store.
        is_contribution: True si la consulta es de contribuciones.
        is_participation: True si la consulta es de participación.
        is_nominal: True si la consulta es de nivel nominal (precios corrientes).

    Returns:
        Bloque ``##CSV_DOWNLOAD_START...##CSV_DOWNLOAD_END`` o cadena vacía.
    """
    path = _export_cuadro_csv(observations)
    if not path:
        return ""

    cuadro_id = str(observations.get("cuadro_id") or "cuadro")
    cuadro_name = str(observations.get("cuadro_name") or "")
    safe_cuadro_id = re.sub(r"[^A-Za-z0-9._-]+", "_", cuadro_id).strip("_") or "cuadro"
    if is_contribution:
        filename = f"cuadro_{safe_cuadro_id}_contribuciones.xlsx"
    elif is_participation:
        filename = f"cuadro_{safe_cuadro_id}_participaciones.xlsx"
    elif is_nominal:
        filename = f"cuadro_{safe_cuadro_id}_nominales.xlsx"
    else:
        filename = f"cuadro_{safe_cuadro_id}.xlsx"
    return (
        "##CSV_DOWNLOAD_START\n"
        f"path={path}\n"
        f"filename={filename}\n"
        f"title={cuadro_name}\n"
        f"label=Descargar Excel\n"
        f"mimetype={_XLSX_MIMETYPE}\n"
        "##CSV_DOWNLOAD_END"
    )


# ---------------------------------------------------------------------------
# Footer de fuente
# ---------------------------------------------------------------------------

def _build_source_footer(
    observations: Dict[str, Any],
    source_url_override: Optional[str] = None,
) -> Optional[str]:
    """Construye el footer con el link a la fuente BDE.

    Args:
        observations: Payload del data_store (se usa ``source_url`` si no hay override).
        source_url_override: URL ya parametrizada (de ``_build_filtered_source_url``).

    Returns:
        Cadena Markdown con el link, o None si no hay URL disponible.
    """
    source_url = str(source_url_override or observations.get("source_url") or "").strip()
    if not source_url:
        return None
    return (
        f"\n\n**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)]({source_url}) "
        "del Banco Central de Chile."
    )
