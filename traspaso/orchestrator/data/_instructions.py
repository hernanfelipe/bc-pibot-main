"""Instrucciones dinámicas inyectadas como mensajes 'system' adicionales según el contexto.

Cada función _build_*_instruction devuelve un string (la instrucción a inyectar)
o None si no aplica al contexto de la consulta actual. stream_data_response itera
estas funciones en orden y agrega solo las instrucciones no-None al listado de mensajes.

ORDEN DE INYECCIÓN en stream_data_response:
  1.  _build_metric_priority_instruction              — métrica por defecto (yoy/pct/value/share)
  2.  _build_seasonality_strict_instruction           — mención obligatoria de ajuste estacional
  3.  _build_incomplete_period_instruction            — períodos incompletos (año/semestre parcial)
  4.  _build_relative_period_fallback_instruction     — referencias relativas sin dato publicado
  5.  _build_no_explicit_period_latest_instruction    — sin período → usar latest_available
  6.  _build_prevalidated_missing_specific_activity_instruction — activity_cls=specific vacío
  7.  _build_missing_activity_instruction             — actividad pedida no existe en el cuadro
  8.  _build_contribution_activity_focus_instruction  — desglose por actividades (contribution)
  9.  _build_contribution_ranking_polarity_instruction — apertura literal + orden por polaridad
  10. _build_economy_wording_instruction              — frase de continuidad para "economía"
  11. _build_special_query_mapping_instruction        — reglas per cápita, PIB en pesos, etc.
  12. _build_specific_contribution_directness_instruction — directness en contribución específica
  13. _build_value_no_rescale_instruction             — prohibir multiplicar/rescalar values
  14. _build_original_series_force_instruction        — forzar serie original (share/nominal)
  15. _build_recommendation_length_instruction        — largo mínimo del bloque recomendación
  16. _build_annual_pib_completeness_instruction      — validar 4 trimestres antes PIB anual
  17. _build_historical_pib_yoy_instruction           — rangos históricos PIB plurianuales
  18. _build_historical_imacec_instruction            — rangos históricos IMACEC mensual
  19. hist_floor (desde entities_ctx)                 — piso histórico inyectado por upstream
  20. _build_earliest_data_instruction                — primer dato disponible (date_direction=earliest)
  21. _build_region_alias_note_instruction            — Antártica → Magallanes aclaración

Helpers auxiliares (no retornan instrucciones, sino valores de soporte):
  - _normalize_freq_code, _normalize_token, _humanize_activity_label
  - _is_req_form_latest, _format_suggested_activities
  - _is_specific_contribution_query, _is_participation_cuadro, _is_participation_level_query
  - _resolve_requested_frequency, _natural_period_label
  - _extract_requested_year, _extract_requested_semester
  - _question_has_explicit_period
  - _compute_first_available_from_observations
"""

from __future__ import annotations

import os
import re
import unicodedata
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from orchestrator.data._helpers import (
    build_target_series_url,
    format_money_amount,
    unit_from_cuadro_name,
)
from orchestrator.data._tools import _canonicalize_period_token, _safe_float


# ---------------------------------------------------------------------------
# Constantes de dominio
# ---------------------------------------------------------------------------

_BDE_SERIES_BROWSER_URL = (
    "https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN2018_IMACEC_01_A"
)

_SEASONALITY_LABELS = {
    "sa": "desestacionalizado",
    "nsa": "empalmado (no desestacionalizado)",
}

_FREQ_CODE_MAP = {
    "m": "M",
    "q": "T",
    "t": "T",
    "a": "A",
}

# Meses en español para format_period_labels (duplicado local para evitar import circular)
_MONTH_NAMES = {
    1: "enero", 2: "febrero", 3: "marzo", 4: "abril",
    5: "mayo", 6: "junio", 7: "julio", 8: "agosto",
    9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
}

_QUARTER_LABELS = {1: "1er trimestre", 2: "2do trimestre", 3: "3er trimestre", 4: "4to trimestre"}

# Orden de prioridad de actividades para sugerencias cuando la solicitada no existe.
_PREFERRED_ACTIVITY_KEYWORDS: Tuple[Tuple[str, ...], ...] = (
    ("servicios personales", "servicios empresariales", "servicios financieros",
     "servicios de vivienda", "servicios"),
    ("industria",),
    ("mineria del cobre", "mineria"),
    ("comercio",),
    ("construccion",),
)

# Regex para detectar solicitudes de variación (bloquea prefetch de nivel).
_VARIATION_REQUEST_RE = re.compile(
    r"\bvariaci[oó]n|crecimient|cayo|ca[ií]da|aceleraci|"
    r"respecto\s+al\s+a[nñ]o\s+anterior|en\s+el\s+margen\b|"
    r"\b(?:cuanto|cu[aá]nto)\s+crec|\b(?:cuanto|cu[aá]nto)\s+(?:cay|bajo|subi)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Helpers de normalización y formato
# ---------------------------------------------------------------------------

def _normalize_freq_code(freq: Any) -> str:
    """Convierte código de frecuencia a mayúscula canónica (m→M, q/t→T, a→A)."""
    return _FREQ_CODE_MAP.get(str(freq or "").strip().lower(), "")


def _normalize_token(value: Any) -> str:
    """Normaliza un string a token minúscula sin tildes ni caracteres especiales."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return text


def _humanize_activity_label(label: str) -> str:
    """Convierte etiquetas técnicas de actividad a texto más natural.

    Restaura tildes/capitalización habituales para tokens comunes del
    cuadro PIB/IMACEC por actividad económica.
    """
    raw = str(label or "").strip()
    if not raw:
        return ""
    humanized = re.sub(r"[_\-]+", " ", raw)
    humanized = re.sub(r"\s+", " ", humanized).strip()
    alias = {
        "admin publica": "Administración pública",
        "administracion publica": "Administración pública",
        "agropecuario": "Agropecuario-silvícola",
        "agropecuario silvicola": "Agropecuario-silvícola",
        "agropecuario silvicola pesca": "Agropecuario-silvícola-pesca",
        "comercio": "Comercio",
        "comunicaciones": "Comunicaciones y servicios de información",
        "construccion": "Construcción",
        "electricidad": "Electricidad, gas y agua",
        "impuestos": "Impuestos sobre los productos",
        "industria": "Industria manufacturera",
        "mineria": "Minería",
        "cobre": "Minería del cobre",
        "transporte": "Transporte",
        "restaurantes y hoteles": "Restaurantes y hoteles",
        "servicios personales": "Servicios personales",
        "servicios empresariales": "Servicios empresariales",
        "servicios financieros": "Servicios financieros",
        "servicios de vivienda": "Servicios de vivienda e inmobiliarios",
        "pesca": "Pesca",
    }
    key = humanized.lower()
    if key in alias:
        return alias[key]
    return humanized[:1].upper() + humanized[1:]


def _is_req_form_latest(entities_ctx: Dict[str, Any]) -> bool:
    req_form = str(entities_ctx.get("req_form_cls") or "").strip().lower()
    return req_form == "latest"


def _format_suggested_activities(labels_by_token: Dict[str, str], max_items: int = 5) -> str:
    """Retorna una lista corta de actividades sugeridas, priorizando las macro-relevantes."""
    if not labels_by_token:
        return "(sin actividades disponibles en este cuadro)"

    available_labels = list(labels_by_token.values())

    def _norm(value: str) -> str:
        norm = unicodedata.normalize("NFKD", value.lower())
        return "".join(ch for ch in norm if not unicodedata.combining(ch))

    def _matches(label_norm: str, keyword: str) -> bool:
        if keyword == "servicios":
            return label_norm.startswith("servicios")
        if " " not in keyword:
            return bool(re.search(rf"\b{re.escape(keyword)}\b", label_norm))
        return keyword in label_norm

    chosen: List[str] = []
    chosen_norm: set = set()
    for keyword_group in _PREFERRED_ACTIVITY_KEYWORDS:
        if len(chosen) >= max_items:
            break
        for keyword in keyword_group:
            match = next(
                (lbl for lbl in available_labels
                 if _matches(_norm(lbl), keyword) and _norm(lbl) not in chosen_norm),
                None,
            )
            if match:
                chosen.append(match)
                chosen_norm.add(_norm(match))
                break

    if len(chosen) < max_items:
        for lbl in sorted(available_labels):
            if len(chosen) >= max_items:
                break
            if _norm(lbl) not in chosen_norm:
                chosen.append(lbl)
                chosen_norm.add(_norm(lbl))

    remaining = [lbl for lbl in available_labels if _norm(lbl) not in chosen_norm]
    suffix = ", entre otras" if remaining else ""
    return ", ".join(chosen) + suffix


def _resolve_requested_frequency(
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> str:
    """Resuelve la frecuencia solicitada: desde entidades, o desde metadatos del cuadro."""
    for key in ("frequency_ent", "frequency"):
        freq_code = _normalize_freq_code(entities_ctx.get(key))
        if freq_code:
            return freq_code
    return _normalize_freq_code(
        (observations.get("classification") or {}).get("frequency")
        or observations.get("frequency")
    )


def _natural_period_label(period_str: str, freq_code: str) -> str:
    """Convierte período canónico (2024-Q3, 2024-02) a etiqueta legible en español."""
    from orchestrator.data.response import format_period_labels  # evitar circular en nivel top
    label = format_period_labels(period_str, "m" if freq_code == "M" else "q" if freq_code == "T" else "a")[0]
    if freq_code == "T":
        return re.sub(r" trimestre (\d{4})$", r" trimestre de \1", label)
    if freq_code == "M":
        return re.sub(r" ([12]\d{3})$", r" de \1", label)
    return label


def _extract_requested_year(entities_ctx: Dict[str, Any], question: str) -> Optional[str]:
    """Extrae el año solicitado desde entities o del texto de la pregunta."""
    period_values = entities_ctx.get("period_ent")
    if isinstance(period_values, list):
        for value in period_values:
            text = str(value or "").strip()
            if re.fullmatch(r"(19|20)\d{2}", text):
                return text
    match = re.search(r"\b((?:19|20)\d{2})\b", str(question or ""))
    if match:
        return match.group(1)
    return None


def _extract_requested_semester(question: str) -> Tuple[Optional[int], Optional[str]]:
    """Detecta si la pregunta menciona primer o segundo semestre de un año."""
    text = str(question or "")
    patterns = [
        r"\b(primer|1er|1ro)\s+semestre(?:\s+de)?\s+((?:19|20)\d{2})\b",
        r"\b(segundo|2do)\s+semestre(?:\s+de)?\s+((?:19|20)\d{2})\b",
    ]
    for idx, pattern in enumerate(patterns, start=1):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return idx, match.group(2)
    return None, None


def _question_has_explicit_period(question: str, entities_ctx: Dict[str, Any]) -> bool:
    """True si la pregunta especifica un período explícito (año, trimestre, mes o referencia relativa)."""
    period_values = entities_ctx.get("period_ent")
    if isinstance(period_values, list):
        for value in period_values:
            text = str(value or "").strip()
            if re.fullmatch(r"(?:19|20)\d{2}", text):
                return True
            if re.fullmatch(r"(?:19|20)\d{2}-Q[1-4]", text, re.IGNORECASE):
                return True
            if re.fullmatch(r"(?:19|20)\d{2}-(?:0[1-9]|1[0-2])", text):
                return True

    text = str(question or "").lower()
    if re.search(r"\b(?:19|20)\d{2}\b", text):
        return True
    if re.search(r"\b(?:19|20)\d{2}-q[1-4]\b", text):
        return True
    if re.search(r"\b(?:19|20)\d{2}-(?:0[1-9]|1[0-2])\b", text):
        return True
    if re.search(
        r"\b(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre)\s+(?:de\s+)?(?:19|20)\d{2}\b",
        text,
    ):
        return True
    if re.search(r"\b(primer|1er|1ro|segundo|2do)\s+semestre\b", text):
        return True
    relative_tokens = (
        "año pasado", "este año", "hace dos años",
        "trimestre pasado", "este trimestre",
        "mes pasado", "este mes", "hoy", "ayer",
        "ultimo trimestre", "último trimestre",
        "ultimo mes", "último mes",
    )
    return any(token in text for token in relative_tokens)


def _is_specific_contribution_query(question: str, entities_ctx: Dict[str, Any]) -> bool:
    """True si la consulta pide la contribución de una actividad específica al PIB/IMACEC."""
    calc_mode = str(
        entities_ctx.get("calc_mode_cls") or entities_ctx.get("calc_mode") or ""
    ).strip().lower()
    if calc_mode != "contribution":
        return False
    activity_cls = str(
        entities_ctx.get("activity_cls_resolved") or entities_ctx.get("activity_cls") or ""
    ).strip().lower()
    if activity_cls == "specific":
        return True
    text = str(question or "").lower()
    text_norm = unicodedata.normalize("NFKD", text)
    text_norm = "".join(ch for ch in text_norm if not unicodedata.combining(ch))
    mentions_direct_contribution = "contribuy" in text_norm or "contribuyo" in text_norm
    mentions_indicator = "imacec" in text_norm or "pib" in text_norm
    return mentions_direct_contribution and mentions_indicator


def _is_participation_cuadro(observations: Dict[str, Any]) -> bool:
    """True si el cuadro corresponde a participación/porcentaje sobre el PIB."""
    if not isinstance(observations, dict):
        return False
    calc_mode_obs = str(
        (observations.get("classification") or {}).get("calc_mode") or ""
    ).strip().lower()
    if calc_mode_obs == "share":
        return True
    name_norm = unicodedata.normalize(
        "NFKD", str(observations.get("cuadro_name") or "").lower()
    )
    name_norm = "".join(c for c in name_norm if not unicodedata.combining(c))
    return "porcentaje sobre el pib" in name_norm or "participacion" in name_norm


def _is_participation_level_query(question: str, observations: Dict[str, Any]) -> bool:
    """True si la consulta pide el nivel de participación (no variación) en cuadro share."""
    if not _is_participation_cuadro(observations):
        return False
    q_norm = unicodedata.normalize("NFKD", str(question or "").lower())
    q_norm = "".join(c for c in q_norm if not unicodedata.combining(c))
    if _VARIATION_REQUEST_RE.search(q_norm):
        return False
    return True


def _is_level_only_query(question: str, entities_ctx: Dict[str, Any],
                         observations: Optional[Dict[str, Any]] = None) -> bool:
    """True si el usuario pregunta por el NIVEL (no variación) de una serie.

    Con el clasificador híbrido activo decide ``measure.resolve_measure`` (PLAN_MEDIDA_PAUTA): nivel sólo si se
    pide ("nivel", "cuánto fue/es"), precios corrientes, per cápita o el cuadro no tiene variación. Sin regex.
    Con el híbrido apagado se mantiene la jerarquía anterior:

    Jerarquía de decisión:
      1. Override léxico de variación → False.
      2. Override semántico del clasificador (intent=variation, calc_mode=contribution/share/prev_period) → False.
      3. Señales estructurales fuertes (price_ent=co, per cápita, nominal, precios corrientes) → True.
      4. Señal semántica del clasificador (intent_cls=value con calc_mode neutro) → True.
      5. Fallback léxico estricto ("nivel de/del X") → True.
    """
    if entities_ctx.get("hybrid_active"):
        from types import SimpleNamespace

        from orchestrator.data.view import resolve_measure

        series = [{"tipo_calculo": entities_ctx.get("tipo_calculo")}] if entities_ctx.get("tipo_calculo") else []
        ent = SimpleNamespace(**{k: entities_ctx.get(k) for k in ("price_ent", "price", "indicator_ent",
                                                                  "activity_ent", "calc_mode_cls")})
        metric_exists = None
        if isinstance(observations, dict):
            from orchestrator.data.view import metric_exists_fn

            metric_exists = metric_exists_fn(observations)
        return resolve_measure(ent, series, metric_exists).is_level

    text = str(question or "")
    text_norm = unicodedata.normalize("NFKD", text.lower())
    text_norm = "".join(ch for ch in text_norm if not unicodedata.combining(ch))

    if _VARIATION_REQUEST_RE.search(text_norm):
        return False

    intent_cls = str(entities_ctx.get("intent_cls") or "").strip().lower()
    calc_mode = str(
        entities_ctx.get("calc_mode_cls") or entities_ctx.get("calc_mode") or ""
    ).strip().lower()
    if intent_cls == "variation":
        return False
    if calc_mode in {"contribution", "share", "prev_period"}:
        return False

    price_ent = str(entities_ctx.get("price_ent") or entities_ctx.get("price") or "").strip().lower()
    indicator_ent = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    activity_ent = str(entities_ctx.get("activity_ent") or "").strip().lower()

    if price_ent == "co":
        return True
    if indicator_ent == "pib_per_capita" or activity_ent == "per_capita":
        return True
    if re.search(r"\bnominal(?:es)?\b", text_norm):
        return True
    if any(tok in text_norm for tok in (
        "precios corrientes", "precio corriente", "per capita",
        "a cuanto asciende", "a cuanto ascendio",
    )):
        return True

    if intent_cls == "value" and calc_mode in {"", "original"}:
        if indicator_ent != "imacec":
            return True

    if re.search(r"\bnivel(?:es)?\s+de[l]?\s+(?!variaci|crecimient|ca[ií]da|aceleraci|alza|subid|bajad)\w+", text_norm):
        return True
    return False


def _compute_first_available_from_observations(
    observations: Dict[str, Any],
) -> Dict[str, Any]:
    """Calcula el primer registro disponible por frecuencia desde los records del payload.

    Retorna dict {freq_code: {period, value, yoy_pct, pct, first_yoy_period,
    first_yoy_value, first_pct_period, first_pct_value, series_id, short_title}}.

    Usado por _build_earliest_data_instruction cuando observations no expone
    'first_available' directamente.
    """
    result: Dict[str, Any] = {}
    series_list = observations.get("series") or []
    if not isinstance(series_list, list):
        return result
    for series in series_list:
        if not isinstance(series, dict):
            continue
        data = series.get("data") or {}
        if not isinstance(data, dict):
            continue
        for freq_code, block in data.items():
            if not isinstance(block, dict):
                continue
            records = block.get("records") or []
            if not records or not isinstance(records, list):
                continue
            first_rec = records[0]
            if not isinstance(first_rec, dict):
                continue
            period = str(first_rec.get("period") or "").strip()
            if not period:
                continue

            first_yoy_period: Optional[str] = None
            first_yoy_value: Any = None
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                yv = rec.get("yoy_pct")
                if yv is None:
                    continue
                first_yoy_period = str(rec.get("period") or "").strip() or None
                first_yoy_value = yv
                break

            first_pct_period: Optional[str] = None
            first_pct_value: Any = None
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                pv = rec.get("pct")
                if pv is None:
                    continue
                first_pct_period = str(rec.get("period") or "").strip() or None
                first_pct_value = pv
                break

            cur = result.get(freq_code)
            if cur is None or period < cur.get("period", "~"):
                result[freq_code] = {
                    "period": period,
                    "value": first_rec.get("value"),
                    "yoy_pct": first_rec.get("yoy_pct"),
                    "pct": first_rec.get("pct"),
                    "first_yoy_period": first_yoy_period,
                    "first_yoy_value": first_yoy_value,
                    "first_pct_period": first_pct_period,
                    "first_pct_value": first_pct_value,
                    "series_id": str(series.get("series_id") or ""),
                    "short_title": str(series.get("short_title") or ""),
                }
    return result


# ---------------------------------------------------------------------------
# Funciones _build_*_instruction (retornan str | None)
# ---------------------------------------------------------------------------

def _build_metric_priority_instruction(calc_mode: str) -> Optional[str]:
    """Instrucción estricta de priorización de métrica según el calc_mode del cuadro.

    contribution → reglas de contribuciones en pp con signo explícito.
    prev_period  → reportar solo pct (variación respecto al período anterior).
    share        → reportar value como nivel de participación en pp.
    otros        → reportar yoy_pct por defecto.
    """
    mode = str(calc_mode or "").strip().lower()
    if mode == "contribution":
        return (
            "REGLA ESTRICTA DE REDACCION PARA CONTRIBUCIONES (MODO RANKING):\n"
            "0. Estas reglas aplican SOLO cuando la respuesta requiera ranking/comparación entre actividades.\n"
            "1. En el PRIMER PARRAFO (apertura del agregado) comienza mencionando el PERIODO analizado "
            "(ej: 'En el 3er trimestre de 2025, ...') y reporta el agregado del indicador (PIB/IMACEC) "
            "como variación porcentual con la frase completa 'creció/disminuyó **X,X%** respecto al "
            "mismo período del año anterior'. La apertura SÍ usa '%' y SÍ usa verbos.\n"
            "2. En el LISTADO POR ACTIVIDAD (ranking) los datos son CONTRIBUCIONES expresadas en "
            "PUNTOS PORCENTUALES con signo explícito. La unidad obligatoria es 'pp' pegada al "
            "número, NO '%'. Cada actividad se reporta como pareja compacta '[Actividad] **±X,Xpp**'.\n"
            "3. Redondea SIEMPRE a 1 decimal: 0,54 → '+0,5pp'; -0,67 → '-0,7pp'; 0 → '0,0pp'.\n"
            "4. Ordena por VALOR ABSOLUTO de la contribución (mayor primero).\n"
            "5. Separa claramente contribuciones positivas de negativas en grupos distintos.\n"
            "6. REGLA DE SIGNO Y UNIDAD POR ACTIVIDAD (OBLIGATORIA): cada actividad listada "
            "debe escribirse con signo explícito y sufijo 'pp', sin verbo intermedio:\n"
            "   - si contribución < 0: escribe '**-X,Xpp**' (con signo menos pegado).\n"
            "   - si contribución > 0: escribe '**+X,Xpp**' (con signo más pegado).\n"
            "   - si contribución = 0: escribe '**0,0pp**'.\n"
            "7. SINÓNIMOS PERMITIDOS SOLO EN LA APERTURA DEL AGREGADO (no por actividad): "
            "para el agregado del indicador puedes usar 'creció/aumentó' (signo +) o "
            "'disminuyó/cayó' (signo -). El agregado se reporta en '%' (variación), NO en 'pp'. "
            "El listado por actividad NO usa estos verbos.\n"
            "8. PROHIBIDO usar '%' al lado del valor de una actividad listada en el ranking; "
            "debe ir 'pp' siempre.\n"
            "8.b. PROHIBIDO usar verbos ('disminuyó', 'creció', 'aumentó', 'cayó', 'subió', 'bajó') "
            "junto al valor de una actividad listada. La actividad se reporta como pareja "
            "compacta '[Actividad] [valor firmado]pp', sin verbo intermedio.\n"
            "8.c. PROHIBIDO añadir 'respecto al mismo período del año anterior' al lado del "
            "valor por actividad: el listado es compacto y NO repite la referencia temporal "
            "(esa frase pertenece SOLO a la apertura del agregado).\n"
            "8.d. CHEQUEO FINAL OBLIGATORIO ANTES DE RESPONDER: si en el listado por actividad "
            "aparece un porcentaje terminado en '%' (ej. '0,5%') o un verbo de variación junto "
            "a una actividad, debes reescribir esa línea con el formato '[Actividad] **±X,Xpp**'.\n"
            "8.e. RESPUESTA INVÁLIDA si en el listado por actividad aparece el patrón "
            "'X,X%' o frases como 'disminuyó X,X%' / 'creció X,X%' al describir una actividad.\n"
            "8.f. RESPUESTA INVÁLIDA si usa frases como 'contribuciones negativas de ...' o "
            "'incidencias negativas ... con -X,X%'. Reescribe con la plantilla compacta "
            "'[Actividad] **-X,Xpp**'.\n"
            "8.f.1. RESPUESTA INVÁLIDA si usa la frase 'a la baja' en el cuerpo del listado "
            "por actividad. La señalización viene del SIGNO numérico, no de adjetivos.\n"
            "8.g. PLANTILLA OBLIGATORIA POR ACTIVIDAD EN CONTRIBUCIÓN: "
            "'[Actividad] **±X,Xpp**'. Ejemplos válidos: "
            "'Servicios personales **-1,1pp**'; 'Construcción **+0,5pp**'; "
            "'Comercio **0,0pp**'.\n"
            "8.g.1. REGLA OBLIGATORIA POR CADA VALOR DE ACTIVIDAD: toda cifra de contribución "
            "(positiva, negativa o cero) debe ir con signo explícito y sufijo 'pp' pegado al "
            "número, dentro de los asteriscos de negrita. Si una actividad aparece como "
            "'**0,3pp**' sin signo, debe corregirse a '**+0,3pp**'.\n"
            "9. Respuesta objetiva: describe cifras y relaciones de compensación, sin juicios de valor.\n"
            "10. Mantén longitud habitual de respuesta: no imites un informe extenso; solo ajusta vocabulario y estilo.\n"
            "7. FLUJO OBLIGATORIO EN RANKING: primero llama list_series y luego llama rank_series "
            "con metric='value' y order='desc' para obtener el ranking de contribuciones.\n"
            "7.b. TOOLING MÍNIMO OBLIGATORIO EN RANKING: antes de redactar debes haber ejecutado "
            "get_metadata y rank_series para el periodo objetivo.\n"
            "8. Si calc_mode='contribution' y estás en modo ranking, está PROHIBIDO responder solo con la serie "
            "agregada del PIB total. Debes reportar actividades/componentes.\n"
            "8.b. En preguntas del tipo 'qué actividad impulsó', está PROHIBIDO redactar "
            "el bloque DATOS como 'el PIB registró X%'. Debes listar actividades con su aporte en %.\n"
            "9. Debes reportar al menos 5 actividades (si existen) con mayor aporte y, "
            "si hay aportes negativos, mencionar explícitamente la principal caída.\n"
            "10. Si rank_series no devuelve ranking para el periodo solicitado, debes "
            "decir explícitamente que no hay contribuciones disponibles para ese periodo. "
            "NO reemplaces esa situación con 'PIB creció X%'.\n"
            "11. CHEQUEO FINAL OBLIGATORIO: si no hay salida de rank_series en el contexto "
            "de herramientas, no redactes la respuesta final y vuelve a llamar rank_series.\n"
            "12. Si existe ranking, usa SOLO esos resultados para el bloque DATOS; no cambies "
            "a una métrica de variación agregada del PIB."
        )
    if mode == "prev_period":
        return (
            "REGLA ESTRICTA DE REDACCION (variación período anterior):\n"
            "1. En el PRIMER PARRAFO comienza mencionando el PERIODO analizado "
            "(ej: 'En el 3er trimestre de 2025, ...') y reporta PRIMERO el valor "
            "de 'pct' (variación respecto al período anterior). "
            "No comiences con 'value' ni con 'yoy_pct'.\n"
            "2. PROHIBIDO mencionar la variación interanual o anual en cualquier "
            "parte de la respuesta. NO uses las frases: 'respecto al mismo período "
            "del año anterior', 'variación interanual', 'variación anual', "
            "'respecto al año anterior', 'mismo mes/trimestre del año anterior', "
            "ni el valor 'yoy_pct'. Reporta SOLO la variación respecto al período "
            "anterior (pct).\n"
            "3. PROHIBIDO frases redundantes sobre la frecuencia de publicación "
            "como 'se reporta/publica con frecuencia mensual/trimestral' o "
            "'la serie se reporta con frecuencia X'. La frecuencia se infiere del "
            "período (ej: '4to trimestre de 2025' ya implica trimestral). "
            "Solo menciona la frecuencia si el usuario la pide explícitamente.\n"
            "4. PROHIBIDO mencionar el nivel del índice / valor absoluto / "
            "monto de la serie ('value'). Cuando el usuario pregunta por una "
            "VARIACIÓN, la respuesta debe contener únicamente la variación. "
            "NO escribas frases como 'el nivel fue de ...', 'su nivel fue ...', "
            "'el índice se ubicó en ...', '... miles de millones de pesos', "
            "'puntos del índice', ni cifras de nivel del IMACEC/PIB.\n"
            "5. Estructura recomendada en máximo 2 oraciones cortas:\n"
            "   - Oración 1: 'En <período>, el <indicador> desestacionalizado "
            "varió **X,X%** respecto al período anterior.'\n"
            "   - Oración 2 (opcional): una línea sugiriendo profundizar en la "
            "trayectoria reciente de la misma variación. NO menciones niveles."
        )
    if mode == "share":
        return (
            "REGLA ESTRICTA DE REDACCION PARA PARTICIPACIONES (% SOBRE EL PIB):\n"
            "1. En el PRIMER PARRAFO comienza mencionando el PERIODO analizado "
            "(ej: 'En 2024, ...').\n"
            "2. Los datos representan el NIVEL DE PARTICIPACIÓN del componente "
            "sobre el PIB total. La métrica principal es 'value' "
            "(puntos porcentuales del PIB, ej: 24,1 pp).\n"
            "3. Reporta SIEMPRE 'value' como dato principal usando la unidad 'pp' "
            "(puntos porcentuales) y redacción de nivel: 'representó **X,X pp** del PIB', "
            "'pesó **X,X pp** del PIB' o 'su participación fue de **X,X pp** del PIB'. "
            "PROHIBIDO usar '%' o 'por ciento' para la métrica principal; usa SIEMPRE 'pp'. "
            "PROHIBIDO hablar de 'variación' o 'variación de X puntos porcentuales'.\n"
            "4. Redondea a 1 decimal y usa formato con coma decimal: ej. '**24,1 pp**'.\n"
            "5. NO uses 'yoy_pct' ni 'pct' como métrica principal salvo que el "
            "usuario pida explícitamente 'variación', 'cuanto varió', 'cuanto subió/bajó'.\n"
            "6. Si el usuario pregunta por un componente específico, destaca ese componente "
            "y compáralo con otros componentes relevantes.\n"
            "7. Respuesta objetiva: describe cifras y composición, sin juicios de valor."
        )
    return (
        "REGLA ESTRICTA DE REDACCION:\n"
        "1. En el PRIMER PARRAFO comienza mencionando el PERIODO analizado "
        "(ej: 'En el 3er trimestre de 2025, ...').\n"
        "2. Reporta SOLO la variación respecto al mismo período del año anterior (yoy_pct) como dato principal.\n"
        "3. PROHIBIDO incluir niveles (value) o cifras de índice en la respuesta. "
        "NO uses get_series_data con metric='value' ni menciones niveles de índice.\n"
        "4. La única excepción para reportar 'value' es si el usuario pide explícitamente "
        "'PIB en pesos', 'PIB en dólares', 'PIB per cápita' o 'a precios corrientes'.\n"
        "5. Expresiones como 'el valor', 'la cifra', 'cuánto fue', 'el dato' "
        "NO son solicitud de nivel; en esos casos reporta yoy_pct.\n"
        "6. No comiences con 'value' ni con 'pct' salvo que la pregunta lo requiera explícitamente."
    )


def _build_seasonality_strict_instruction(
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[str]:
    """Instrucción de estacionalidad según la serie resuelta.

    sa  → forzar mención explícita de "desestacionalizado" en la primera oración.
    nsa → prohibir mencionar desestacionalización.
    """
    seasonality = str(entities_ctx.get("seasonality_ent") or entities_ctx.get("seasonality") or "").strip().lower()
    if not seasonality:
        seasonality = str((observations.get("classification") or {}).get("seasonality") or "").strip().lower()

    if seasonality == "sa":
        return (
            "REGLA ESTRICTA DE ESTACIONALIDAD: la serie consultada es desestacionalizada. "
            "Debes escribir explícitamente 'desestacionalizado' o 'desestacionalizada' "
            "en la primera oración donde reportas el dato principal."
        )
    if seasonality == "nsa":
        return (
            "REGLA ESTRICTA DE ESTACIONALIDAD: la serie consultada es no desestacionalizada. "
            "No menciones desestacionalización salvo que el usuario lo pida explícitamente."
        )
    return None


def _build_incomplete_period_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[str]:
    """Instrucción cuando el año o semestre pedido está incompleto (faltan sub-períodos)."""
    freq_code = _resolve_requested_frequency(entities_ctx, observations)
    if freq_code not in {"M", "T"}:
        return None

    latest_available = observations.get("latest_available") or {}
    latest_period = str(latest_available.get(freq_code) or "").strip()
    if not latest_period:
        return None

    requested_semester, semester_year = _extract_requested_semester(question)
    if requested_semester and semester_year:
        expected_final = (
            f"{semester_year}-06" if freq_code == "M" and requested_semester == 1 else
            f"{semester_year}-12" if freq_code == "M" else
            f"{semester_year}-Q2" if requested_semester == 1 else
            f"{semester_year}-Q4"
        )
        same_year = latest_period.startswith(f"{semester_year}-")
        if same_year and latest_period < expected_final:
            latest_label = _natural_period_label(latest_period, freq_code)
            semester_label = "primer semestre" if requested_semester == 1 else "segundo semestre"
            return (
                "REGLA ESTRICTA DE COBERTURA TEMPORAL: el semestre solicitado NO está completo. "
                f"Debes indicar: 'Los datos del {semester_label} de {semester_year} aún no han sido "
                f"publicados en su totalidad según los datos de la Base de Datos Estadísticos. "
                f"El último dato disponible corresponde a {latest_label}.' "
                f"Luego USA get_series_data para obtener la cifra de {latest_label} y entrégala."
            )

    # Si el usuario pidió un SUB-PERÍODO puntual (un trimestre/mes concreto, p.ej.
    # "primer trimestre 2026") y ese período SÍ está disponible, NO corresponde el
    # aviso de "año no cerrado": se pidió el trimestre, no el año completo. El token
    # de un sub-período tiene granularidad fina (len>4: '2026-Q1'/'2026-01'),
    # mientras que un año es 'YYYY' (len 4). Un rango que abarca el año completo
    # produce start≠end (Q1..Q4) y no entra aquí.
    period_values = entities_ctx.get("period_ent") or []
    if isinstance(period_values, list) and period_values:
        start_tok = _canonicalize_period_token(freq_code, period_values[0]) or ""
        end_tok = _canonicalize_period_token(freq_code, period_values[-1]) or ""
        is_specific_subperiod = bool(start_tok) and start_tok == end_tok and len(start_tok) > 4
        if is_specific_subperiod and start_tok <= latest_period:
            return None

    requested_year = _extract_requested_year(entities_ctx, question)
    if requested_year:
        expected_final = f"{requested_year}-12" if freq_code == "M" else f"{requested_year}-Q4"
        if latest_period.startswith(f"{requested_year}-") and latest_period != expected_final:
            latest_label = _natural_period_label(latest_period, freq_code)
            return (
                "REGLA ESTRICTA DE COBERTURA TEMPORAL: el año solicitado NO está cerrado. "
                f"Debes indicar: 'Los datos de {requested_year} aún no han sido publicados "
                f"en su totalidad según los datos de la Base de Datos Estadísticos. El último dato disponible "
                f"corresponde a {latest_label}.' "
                f"Luego USA get_series_data para obtener la cifra de {latest_label} y entrégala."
            )

    return None


def _build_relative_period_fallback_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[str]:
    """Instrucción de fallback cuando la referencia relativa (mes/trimestre/año pasado) no tiene datos."""
    if _is_req_form_latest(entities_ctx):
        return None

    text = str(question or "").lower()
    today = date.today()

    relative_expr = None
    freq_code = ""
    target_period = ""

    if "año pasado" in text:
        relative_expr, freq_code, target_period = "año pasado", "A", str(today.year - 1)
    elif "este año" in text:
        relative_expr, freq_code, target_period = "este año", "A", str(today.year)
    elif "hace dos años" in text:
        relative_expr, freq_code, target_period = "hace dos años", "A", str(today.year - 2)
    elif "trimestre pasado" in text:
        relative_expr = "trimestre pasado"
        q = (today.month - 1) // 3 + 1
        target_period = f"{today.year - 1}-Q4" if q == 1 else f"{today.year}-Q{q - 1}"
        freq_code = "T"
    elif "este trimestre" in text:
        relative_expr = "este trimestre"
        q = (today.month - 1) // 3 + 1
        target_period, freq_code = f"{today.year}-Q{q}", "T"
    elif "mes pasado" in text:
        relative_expr = "mes pasado"
        target_period = f"{today.year - 1}-12" if today.month == 1 else f"{today.year}-{today.month - 1:02d}"
        freq_code = "M"
    elif "este mes" in text:
        relative_expr = "este mes"
        target_period, freq_code = f"{today.year}-{today.month:02d}", "M"
    elif re.search(r"\b[uú]ltimo\s+trimestre\b", text):
        relative_expr = "último trimestre"
        q = (today.month - 1) // 3 + 1
        target_period = f"{today.year - 1}-Q4" if q == 1 else f"{today.year}-Q{q - 1}"
        freq_code = "T"
    elif re.search(r"\b[uú]ltimo\s+mes\b", text):
        relative_expr = "último mes"
        target_period = f"{today.year - 1}-12" if today.month == 1 else f"{today.year}-{today.month - 1:02d}"
        freq_code = "M"

    if not (relative_expr and freq_code and target_period):
        return None

    requested_freq = _resolve_requested_frequency(entities_ctx, observations)
    if requested_freq and requested_freq != freq_code:
        freq_code = requested_freq

    latest_available = observations.get("latest_available") or {}
    latest_period = str(latest_available.get(freq_code) or "").strip()
    if not latest_period or target_period <= latest_period:
        return None

    latest_label = _natural_period_label(latest_period, freq_code)
    target_label = target_period if freq_code == "A" else _natural_period_label(target_period, freq_code)
    return (
        "REGLA ESTRICTA DE FALLBACK PARA FECHA RELATIVA: la pregunta pide un período explícito "
        f"('{relative_expr}' = {target_label}) sin datos disponibles. "
        f"Debes indicar: 'Los datos de {target_label} aún no han sido publicados según los datos de la Base de Datos Estadísticos. "
        f"El último dato disponible corresponde a {latest_label}.' "
        f"Luego USA get_series_data para obtener la cifra de {latest_label} y entrégala con su variación anual."
    )


def _build_no_explicit_period_latest_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[str]:
    """Instrucción de 'usar último período disponible' cuando no hay período explícito."""
    if str(entities_ctx.get("date_direction") or "").strip().lower() == "earliest":
        return None
    calc_mode = str(
        entities_ctx.get("calc_mode_cls") or entities_ctx.get("calc_mode") or ""
    ).strip().lower()
    if calc_mode == "contribution":
        return None
    if _question_has_explicit_period(question, entities_ctx):
        return None

    text = str(question or "").lower()
    text_norm = unicodedata.normalize("NFKD", text)
    text_norm = "".join(ch for ch in text_norm if not unicodedata.combining(ch))
    price_ent = str(entities_ctx.get("price_ent") or entities_ctx.get("price") or "").strip().lower()
    indicator_ent = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    activity_ent = str(entities_ctx.get("activity_ent") or "").strip().lower()
    is_original_value_query = (
        "pib en pesos" in text_norm or "precios corrientes" in text_norm
        or "precio corriente" in text_norm or "pib nominal" in text_norm
        or "pib per capita" in text_norm or "pib per cápita" in text
        or "a cuanto asciende el pib" in text_norm
        or price_ent == "co" or indicator_ent == "pib_per_capita" or activity_ent == "per_capita"
    )
    if is_original_value_query:
        return None

    freq_code = _resolve_requested_frequency(entities_ctx, observations)
    latest_available = observations.get("latest_available") or {}
    latest_period = str(latest_available.get(freq_code) or "").strip() if freq_code else ""
    if not latest_period:
        return None

    latest_label = latest_period if freq_code == "A" else _natural_period_label(latest_period, freq_code)
    freq_label = "mensual" if freq_code == "M" else "trimestral" if freq_code == "T" else "anual"
    return (
        "REGLA ESTRICTA DE PERIODO POR DEFECTO: "
        "si req_form_cls='latest', o si la pregunta no especifica fecha, "
        f"usa el ultimo periodo disponible ({latest_label}). "
        f"USA get_series_data para obtener la cifra de {latest_label} antes de responder. "
        f"En la INTRODUCCION incluye literalmente esta oración: 'La serie se reporta con frecuencia {freq_label}.' "
        "Cuando reportes yoy_pct, exprésalo como 'variación respecto al mismo período del año "
        "anterior' o directamente con el verbo ('creció/disminuyó **X,X%** respecto al mismo "
        "período del año anterior'). EVITA 'variación anual' e 'interanual' cuando la frase ya "
        "incluya 'respecto al mismo período del año anterior' (redundancia prohibida). "
        "NO menciones falta de datos para meses/trimestres/años no solicitados y NO infieras "
        "automaticamente el mes/trimestre actual como periodo pedido. "
        "Mantén la estructura de 3 bloques: INTRODUCCIÓN (ancla indicador y período), DATOS, RECOMENDACIÓN."
    )


def _build_prevalidated_missing_specific_activity_instruction(
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[str]:
    """Instrucción cuando activity_cls='specific' pero el token de actividad quedó vacío.

    Activa antes de que el LLM vea datos, para evitar que infiera una actividad proxy.
    """
    activity_cls = str(
        entities_ctx.get("activity_cls_resolved") or entities_ctx.get("activity_cls") or ""
    ).strip().lower()
    if activity_cls != "specific":
        return None

    requested_activity_raw = str(entities_ctx.get("activity_ent") or "").strip()
    if requested_activity_raw:
        return None

    labels_by_token: Dict[str, str] = {}
    for series in observations.get("series", []) or []:
        cls = series.get("classification_series", {})
        if not isinstance(cls, dict):
            continue
        raw_label = str(cls.get("activity") or "").strip()
        token = _normalize_token(raw_label)
        if token and raw_label and token not in labels_by_token:
            labels_by_token[token] = _humanize_activity_label(raw_label)

    options = _format_suggested_activities(labels_by_token, max_items=5)
    indicator = str(
        entities_ctx.get("indicator_ent")
        or (observations.get("classification") or {}).get("indicator")
        or ""
    ).strip().upper()
    if indicator not in {"PIB", "IMACEC"}:
        indicator = "PIB o IMACEC"

    return (
        "VALIDACIÓN PREVIA DEL SISTEMA: activity_cls='specific' pero activity normalizada vacía. "
        "No debes inferir ni decidir una actividad alternativa. "
        f"Debes responder literalmente: 'Esta actividad no se encuentra disponible en la Base de datos estadísticos para el indicador {indicator}'. "
        "PRIMER PÁRRAFO OBLIGATORIO: inicia con la estructura exacta "
        "'En [PERIODO], esta actividad no se encuentra disponible en la Base de datos estadísticos para el indicador "
        f"{indicator}'. "
        "PROHIBIDO agregar en ese primer párrafo frases como 'no corresponde a la actividad solicitada' "
        "o mencionar una actividad proxy/cercana por nombre. "
        "NO escribas una introducción que afirme contribución de la actividad solicitada en el período, "
        "porque contradice la no disponibilidad. "
        "SEGUNDO PÁRRAFO OBLIGATORIO: debe iniciar EXACTAMENTE con la frase "
        "'Las actividades disponibles en este cuadro son: ' seguida de la lista, y luego un cierre breve. "
        "PROHIBIDO repetir en este segundo párrafo la oración del primer párrafo "
        "('esta actividad no se encuentra disponible ...') ni volver a mencionar el indicador. "
        "PROHIBIDO escribir la lista sin encabezado (la lista no puede aparecer como texto suelto). "
        f"Usa literalmente esta lista (en el mismo idioma y sin reinterpretar), separada por comas: {options}. "
        "PROHIBIDO usar expresiones como 'actividad similar', 'más cercana', 'proxy' o "
        "'como referencia usar ...'. "
        "PROHIBIDO ABSOLUTO mencionar cualquier valor numérico, porcentaje, variación (yoy/qoq/anual), "
        "frase 'el último dato disponible', 'dato más reciente', 'para la actividad consultada "
        "el último dato', 'la actividad consultada muestra', ni atribuir cifras de OTRA actividad a la "
        "actividad solicitada. Si el contexto contiene números, IGNÓRALOS por completo. "
        "Usa nombres naturales de actividades (sin guiones bajos, sin códigos técnicos). "
        "NO reemplaces por PIB total, NO uses actividades proxy y NO inventes cifras. "
        "Esta regla alternativa reemplaza el flujo de contribución específica para este turno."
    )


def _build_missing_activity_instruction(
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[str]:
    """Instrucción cuando la actividad solicitada no existe en el cuadro cargado."""
    from orchestrator.normalizer._text import best_vocab_key
    from orchestrator.normalizer._vocab import ACTIVITY_TERMS_PIB

    activity_cls = str(
        entities_ctx.get("activity_cls_resolved") or entities_ctx.get("activity_cls") or ""
    ).strip().lower()
    if activity_cls != "specific":
        return None

    requested_activity_raw = str(entities_ctx.get("activity_ent") or "").strip()
    requested_activity = _normalize_token(requested_activity_raw)
    if requested_activity in {"", "none", "null"}:
        return None
    if requested_activity in {"imacec", "pib"}:
        return None

    available_activities: List[Tuple[str, str]] = []
    available_vocab_keys: set = set()
    for series in observations.get("series", []) or []:
        cls = series.get("classification_series", {})
        if not isinstance(cls, dict):
            continue
        raw_label = str(cls.get("activity") or "").strip()
        activity = _normalize_token(raw_label)
        if activity and raw_label:
            available_activities.append((activity, raw_label))
        else:
            short_title = str(series.get("short_title") or "").strip()
            if short_title:
                vocab_key = best_vocab_key(short_title.lower(), ACTIVITY_TERMS_PIB, threshold=0.6)
                if vocab_key:
                    available_vocab_keys.add(vocab_key)

    if not available_activities and not available_vocab_keys:
        return None

    available_set = {token for token, _ in available_activities}
    if requested_activity in available_set or requested_activity in available_vocab_keys:
        return None

    labels_by_token: Dict[str, str] = {}
    for token, label in available_activities:
        if token not in labels_by_token:
            labels_by_token[token] = _humanize_activity_label(label)
    options = _format_suggested_activities(labels_by_token, max_items=5)

    indicator = str(
        entities_ctx.get("indicator_ent")
        or (observations.get("classification") or {}).get("indicator")
        or ""
    ).strip().upper()
    if indicator not in {"PIB", "IMACEC"}:
        indicator = "PIB o IMACEC"

    return (
        "REGLA ESTRICTA DE ACTIVIDAD FALTANTE: la actividad solicitada no está disponible para este indicador en la Base de datos estadísticos. "
        f"Debes responder literalmente: 'Esta actividad no se encuentra disponible en la Base de datos estadísticos para el indicador {indicator}'. "
        "PRIMER PÁRRAFO OBLIGATORIO: inicia con la estructura exacta "
        "'En [PERIODO], esta actividad no se encuentra disponible en la Base de datos estadísticos para el indicador "
        f"{indicator}'. "
        "PROHIBIDO agregar en ese primer párrafo frases como 'no corresponde a la actividad solicitada' "
        "o mencionar una actividad proxy/cercana por nombre. "
        f"Actividad pedida: '{requested_activity_raw or requested_activity}'. "
        "NO escribas una introducción que afirme contribución de la actividad solicitada en el período, "
        "porque contradice la no disponibilidad. "
        "SEGUNDO PÁRRAFO OBLIGATORIO: debe iniciar EXACTAMENTE con la frase "
        "'Las actividades disponibles en este cuadro son: ' seguida de la lista, y luego un cierre breve. "
        "PROHIBIDO repetir en este segundo párrafo la oración del primer párrafo "
        "('esta actividad no se encuentra disponible ...') ni volver a mencionar el indicador. "
        "PROHIBIDO escribir la lista sin encabezado (la lista no puede aparecer como texto suelto). "
        f"Usa literalmente esta lista (en el mismo idioma y sin reinterpretar), separada por comas: {options}. "
        "PROHIBIDO usar expresiones como 'actividad similar', 'más cercana', 'proxy' o "
        "'como referencia usar ...'. "
        "PROHIBIDO ABSOLUTO mencionar cualquier valor numérico, porcentaje, variación (yoy/qoq/anual), "
        "frase 'el último dato disponible', 'dato más reciente', 'para la actividad consultada "
        "el último dato', 'la actividad consultada muestra', ni atribuir cifras de OTRA actividad a la "
        "actividad solicitada. Si el contexto contiene números, IGNÓRALOS por completo. "
        "Usa nombres naturales de actividades (sin guiones bajos, sin códigos técnicos). "
        "NO reemplaces por la serie agregada (PIB total) ni por otra actividad, y NO inventes valores."
    )


def _build_contribution_activity_focus_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[str]:
    """Instrucción de desglose por actividades para preguntas de contribución."""
    calc_mode = str(
        entities_ctx.get("calc_mode_cls") or entities_ctx.get("calc_mode") or ""
    ).strip().lower()
    if calc_mode != "contribution":
        return None

    text = str(question or "").lower()
    if not any(token in text for token in ("actividad", "impuls", "aporte", "contribu")):
        return None

    indicator = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    indicator_label = "IMACEC" if indicator == "imacec" else "PIB"

    latest_avail = observations.get("latest_available") or {}
    if indicator == "imacec":
        latest_period_raw = str(latest_avail.get("M") or "").strip()
        latest_label = _natural_period_label(latest_period_raw, "M") if latest_period_raw else "el último mes disponible"
        period_word = "mes"
    else:
        latest_period_raw = str(latest_avail.get("T") or "").strip()
        latest_label = _natural_period_label(latest_period_raw, "T") if latest_period_raw else "el último trimestre disponible"
        period_word = "trimestre"

    try:
        top_n = max(1, int(os.getenv("RULE_CONTRIBUTION_TOP_N", "3")))
    except ValueError:
        top_n = 3

    return (
        "REGLA ESTRICTA PARA PREGUNTAS DE ACTIVIDAD-CONTRIBUCIÓN: "
        f"esta pregunta exige DESGLOSE POR ACTIVIDADES del {indicator_label}, además de la apertura "
        f"literal con la variación agregada del {indicator_label} (definida en la REGLA DE APERTURA LITERAL). "
        f"Si el período pedido no existe para {indicator_label}, usa directamente {latest_label}. "
        f"NO escribas 'período no publicado' para este tipo de pregunta; ancla la respuesta al {period_word} disponible. "
        f"OBLIGATORIO: llama rank_series (metric='value') para ese {period_word} y construye el bloque DATOS "
        f"con EXACTAMENTE {top_n} actividades por grupo (si existen) en formato de lista, cada una con su contribución en %. "
        f"PROHIBIDO listar más de {top_n} actividades en un mismo grupo; no uses 'entre otras' ni 'además'. "
        "Para valores negativos, usa verbo negativo ('disminuyó') y valor absoluto sin signo. "
        "PROHIBIDO resumir como 'contribuciones negativas de varias actividades'. "
        "PROHIBIDO usar la frase 'a la baja'. En contribuciones negativas usa solo 'disminuyó' o 'disminución'. "
        "Debes explicitar cada actividad con plantilla obligatoria: "
        "'[Actividad]: disminuyó/creció/aumentó **X,X%** respecto al mismo período del año anterior'. "
        "REGLA OBLIGATORIA: cada actividad listada debe incluir explícitamente 'respecto al mismo período del año anterior'; "
        "no dejes porcentajes sueltos (por ejemplo, 'Servicios financieros, 0,3%'). "
        "CHEQUEO FINAL OBLIGATORIO: ninguna actividad puede quedar con porcentaje firmado con '-'. "
        "Esta validación aplica a todas las actividades reportadas, sin excepciones. "
        "Si aparece '-X,X%', debes convertirlo a 'disminuyó **X,X%** respecto al mismo período del año anterior'. "
        "La respuesta es inválida si no incluye lista de actividades con %. "
        f"Está PROHIBIDO responder solo con 'el {indicator_label} registró X%' (omitir el desglose); "
        f"también está PROHIBIDO omitir la apertura con la variación agregada del {indicator_label}."
    )


def _build_contribution_ranking_polarity_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[str]:
    """Instrucción de ranking condicionada por la polaridad del agregado.

    Construye apertura literal obligatoria y regla de orden del cuerpo
    condicionada por: polaridad del agregado × polaridad de la pregunta.
    """
    calc_mode = str(
        entities_ctx.get("calc_mode_cls") or entities_ctx.get("calc_mode") or ""
    ).strip().lower()
    if calc_mode != "contribution":
        return None

    def _norm_text(value: Any) -> str:
        norm = unicodedata.normalize("NFKD", str(value or "").lower())
        norm = "".join(ch for ch in norm if not unicodedata.combining(ch))
        return re.sub(r"\s+", " ", norm).strip()

    indicator = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    region_ent_raw = str(entities_ctx.get("region_ent") or "").strip()
    cuadro_name_norm = _norm_text(observations.get("cuadro_name"))
    is_regional = bool(region_ent_raw) or "region" in cuadro_name_norm

    if not is_regional and indicator not in {"pib", "imacec"}:
        return None

    activity_cls = str(
        entities_ctx.get("activity_cls_resolved") or entities_ctx.get("activity_cls") or ""
    ).strip().lower()
    if activity_cls == "specific":
        return None

    text_norm = _norm_text(question)
    if not any(token in text_norm for token in ("actividad", "afect", "impuls", "aporte", "contribu")):
        return None

    asks_increase = any(token in text_norm for token in ("aumento", "aument", "alza", "subi", "impuls"))
    asks_decrease = any(token in text_norm for token in ("dismin", "caida", "cayo", "baja", "retroces"))

    freq_code = _resolve_requested_frequency(entities_ctx, observations)
    if not freq_code:
        return None

    target_period = ""
    period_values = entities_ctx.get("period_ent")
    if isinstance(period_values, list) and period_values:
        for candidate in period_values:
            period_token = _canonicalize_period_token(freq_code, candidate)
            if period_token:
                target_period = period_token
                break
    if not target_period:
        target_period = str((observations.get("latest_available") or {}).get(freq_code) or "").strip()
    if not target_period:
        return None

    aggregate_series: Optional[Dict[str, Any]] = None
    for series in observations.get("series", []) or []:
        short_title = _norm_text(series.get("short_title"))
        if indicator and (short_title == indicator or short_title.startswith(f"{indicator} ")):
            aggregate_series = series
            break
        if is_regional and (
            short_title == "pib"
            or short_title.startswith("pib ")
            or "producto interno bruto" in short_title
        ):
            aggregate_series = series
            break
    if aggregate_series is None:
        for series in observations.get("series", []) or []:
            cls = series.get("classification_series", {})
            activity = _normalize_token((cls or {}).get("activity")) if isinstance(cls, dict) else ""
            if indicator and activity == indicator:
                aggregate_series = series
                break
    if aggregate_series is None:
        return None

    block = (aggregate_series.get("data") or {}).get(freq_code)
    records = (block or {}).get("records") or []
    if not isinstance(records, list) or not records:
        return None

    aggregate_value: Optional[float] = None
    for row in records:
        if not isinstance(row, dict):
            continue
        row_period = _canonicalize_period_token(freq_code, row.get("period"))
        if row_period == target_period:
            aggregate_value = _safe_float(row.get("value"))
            if aggregate_value is not None:
                break
    if aggregate_value is None:
        for row in reversed(records):
            if isinstance(row, dict):
                aggregate_value = _safe_float(row.get("value"))
                if aggregate_value is not None:
                    fallback_period = _canonicalize_period_token(freq_code, row.get("period"))
                    if fallback_period:
                        target_period = fallback_period
                    break
    if aggregate_value is None:
        return None

    if is_regional:
        agg_short = str((aggregate_series or {}).get("short_title") or "").strip()
        if region_ent_raw and _norm_text(region_ent_raw) not in _norm_text(agg_short):
            indicator_label = f"PIB de la {region_ent_raw}".replace("  ", " ").strip()
        else:
            indicator_label = agg_short or "PIB regional"
    else:
        indicator_label = "PIB" if indicator == "pib" else "IMACEC"

    period_label = target_period if freq_code == "A" else _natural_period_label(target_period, freq_code)
    aggregate_abs = round(abs(float(aggregate_value)), 1)
    aggregate_abs_text = f"{aggregate_abs:.1f}".replace(".", ",")

    if aggregate_value > 0:
        polarity = "positive"
    elif aggregate_value < 0:
        polarity = "negative"
    else:
        polarity = "neutral"

    language_rule = (
        "VARIACIÓN DE LENGUAJE PERMITIDA: en contribuciones al alza puedes usar indistintamente "
        "'creció' o 'aumentó'; en contribuciones a la baja puedes usar 'disminuyó' o 'cayó'. "
        "Mantén el mismo formato numérico y referencia temporal."
    )

    forbidden_phrases = (
        "PROHIBIDAS EN LA APERTURA Y CUERPO estas frases ambiguas o por negación: "
        "'resultado mixto', 'comportamiento mixto', 'aportes mixtos', "
        "'hubo actividades al alza y a la baja', 'algunas aportaron al alza y otras restaron', "
        "'no aumentó', 'no creció', 'no cayó', 'no disminuyó', "
        "'no registró aumento', 'no registró caída', 'no subió', 'no bajó'. "
        "Siempre declara el signo y magnitud del agregado en la primera oración."
    )

    if polarity == "positive":
        apertura = (
            f"En {period_label}, el {indicator_label} aumentó "
            f"**{aggregate_abs_text}%** respecto al mismo período del año anterior."
        )
        sinonimo = "Se permite como única variación el sinónimo verbal 'creció'."
    elif polarity == "negative":
        apertura = (
            f"En {period_label}, el {indicator_label} disminuyó "
            f"**{aggregate_abs_text}%** respecto al mismo período del año anterior."
        )
        sinonimo = "Se permite como única variación el sinónimo verbal 'cayó'."
    else:
        apertura = (
            f"En {period_label}, el {indicator_label} registró una variación de "
            f"**0,0%** respecto al mismo período del año anterior."
        )
        sinonimo = ""

    intro_rule = (
        "APERTURA LITERAL OBLIGATORIA (copia textual; única variación permitida: sinónimo verbal): "
        f"\"{apertura}\" {sinonimo} "
        "RESPUESTA INVÁLIDA si la primera oración de la respuesta no corresponde a esta apertura literal. "
        f"{forbidden_phrases}"
    )

    sign_purity_rule = (
        "REGLA DE PUREZA DE SIGNO POR GRUPO (OBLIGATORIA): "
        "el grupo etiquetado como 'que más aportaron al alza', 'que más impulsaron el aumento', "
        "'principales incidencias positivas' debe contener EXCLUSIVAMENTE actividades con "
        "contribución > 0 (verbo 'creció'/'aumentó'). El grupo etiquetado como "
        "'principales incidencias a la baja', 'que más restaron al crecimiento', "
        "'que más incidieron en la caída' debe contener EXCLUSIVAMENTE actividades con "
        "contribución < 0 (verbo 'disminuyó'/'cayó'). "
        "RESPUESTA INVÁLIDA si dentro del grupo de alza aparece una actividad con verbo "
        "'disminuyó' o 'cayó', o si dentro del grupo a la baja aparece una actividad con "
        "verbo 'creció' o 'aumentó'. PROHIBIDO listar una actividad negativa bajo la etiqueta "
        "'que más impulsaron' aunque tenga mayor magnitud absoluta. "
        "ORDEN INTRA-GRUPO: dentro de cada grupo, las actividades se ordenan por valor "
        "absoluto descendente, pero la pertenencia al grupo la determina el SIGNO, no la magnitud."
    )

    try:
        top_n = max(1, int(os.getenv("RULE_CONTRIBUTION_TOP_N", "3")))
    except ValueError:
        top_n = 3
    top_n_rule = (
        f"REGLA DE TOP-{top_n} POR GRUPO (OBLIGATORIA): en CADA grupo lista las {top_n} actividades de "
        f"mayor valor absoluto CON EL SIGNO DEL GRUPO. Si el ranking tiene menos de {top_n} con ese signo, "
        "lista SOLO las que existan (puede ser una sola, p. ej. 'La actividad que más incidió en la caída fue "
        "Minería **-1,9pp**.'); NUNCA completes un grupo con actividades del signo contrario. "
        f"PROHIBIDO listar más de {top_n} actividades en cualquier grupo. "
        "No uses 'entre otras', 'además', ni enumeraciones extensas."
    )

    if polarity == "positive" and asks_decrease:
        order_rule = (
            "ORDEN DEL CUERPO (polaridad cruzada: pregunta sugiere caída pero el agregado es positivo). "
            "Tras la apertura, añade una oración de rebate explícita: "
            f"'Aunque la pregunta sugiere una caída, el {indicator_label} aumentó en el período.'. "
            "REGLA DE ORDEN DICTADA POR EL AGREGADO (prioriza sobre la pregunta): como el agregado "
            "es POSITIVO, lista PRIMERO las actividades con contribución POSITIVA (verbo 'creció'/'aumentó'), "
            "bajo la etiqueta 'Las actividades que más aportaron al crecimiento fueron:', "
            "ordenadas por valor absoluto descendente, en el formato obligatorio por actividad. "
            "Al final, bajo etiqueta separada 'En sentido contrario, las principales incidencias "
            "a la baja fueron...', menciona las principales actividades NEGATIVAS si existen. "
            f"{sign_purity_rule} {top_n_rule}"
        )
    elif polarity == "negative" and asks_increase:
        order_rule = (
            "ORDEN DEL CUERPO (polaridad cruzada: pregunta sugiere alza pero el agregado es negativo). "
            "Tras la apertura, añade una oración de rebate explícita: "
            f"'Aunque la pregunta sugiere un aumento, el {indicator_label} disminuyó en el período.'. "
            "REGLA DE ORDEN DICTADA POR EL AGREGADO (prioriza sobre la pregunta): como el agregado "
            "es NEGATIVO, lista PRIMERO las actividades con contribución NEGATIVA (verbo "
            "'disminuyó'/'cayó'), bajo la etiqueta 'Las actividades que más incidieron en la caída fueron:', "
            "ordenadas por valor absoluto descendente, en el formato obligatorio por actividad. "
            "Al final, bajo etiqueta separada 'En sentido contrario, aportaron al alza...', menciona "
            "las actividades POSITIVAS destacadas. "
            f"{sign_purity_rule} {top_n_rule}"
        )
    elif polarity == "negative":
        order_rule = (
            "ORDEN DEL CUERPO (agregado negativo, pregunta por caída o neutra). "
            "Usa la etiqueta literal 'Las actividades que más incidieron en la caída fueron:' "
            "(o equivalente 'que más restaron al crecimiento') y bajo esa etiqueta lista SOLO "
            "actividades con contribución NEGATIVA (verbo 'disminuyó'/'cayó'), ordenadas por "
            "valor absoluto descendente, en el formato obligatorio por actividad. "
            "Está PROHIBIDO incluir bajo esta etiqueta actividades con verbo 'creció'/'aumentó'. "
            "Al final, bajo etiqueta separada 'En sentido contrario, aportaron al alza...', "
            "menciona las principales actividades POSITIVAS si existen. "
            f"{sign_purity_rule} {top_n_rule}"
        )
    else:
        order_rule = (
            "ORDEN DEL CUERPO (agregado 0,0%). "
            "Separa explícitamente actividades positivas y negativas en dos grupos con etiquetas "
            "distintas ('aportaron al alza' vs 'incidieron a la baja'); cada grupo ordenado por "
            "valor absoluto descendente, en el formato obligatorio por actividad. "
            f"{sign_purity_rule} {top_n_rule}"
        )

    return (
        "REGLA DE RANKING CONDICIONADA POR EL AGREGADO: "
        f"{language_rule} {intro_rule} {order_rule}"
    )


def _build_economy_wording_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
) -> Optional[str]:
    """Instrucción de continuidad cuando el usuario pregunta genéricamente por 'la economía'."""
    text = str(question or "").lower()
    if "econom" not in text:
        return None
    indicator = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    if indicator == "pib":
        return (
            "REGLA DE CONTINUIDAD PARA CONSULTAS DE ECONOMÍA: en la INTRODUCCIÓN "
            "incluye literalmente la frase 'El último dato disponible para el crecimiento "
            "de la economía, medida por el PIB,'."
        )
    if indicator == "imacec":
        return (
            "REGLA DE CONTINUIDAD PARA CONSULTAS DE ECONOMÍA: en la INTRODUCCIÓN "
            "incluye literalmente la frase 'El último dato disponible para el crecimiento "
            "de la economía, medida por el IMACEC,'."
        )
    return None


def _build_recommendation_length_instruction() -> str:
    """Instrucción de largo mínimo para el bloque de recomendación final."""
    return (
        "REGLA DE RECOMENDACIÓN: el bloque final de recomendación debe tener una sola oración, "
        "pero más desarrollada (mínimo 16 palabras), conectada con la consulta del usuario, "
        "sin opiniones ni proyecciones."
    )


def _build_special_query_mapping_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
) -> Optional[str]:
    """Instrucciones especiales para casos particulares: nivel, per cápita, precios corrientes, etc."""
    text = str(question or "").lower()
    text_norm = unicodedata.normalize("NFKD", text)
    text_norm = "".join(ch for ch in text_norm if not unicodedata.combining(ch))

    rules: List[str] = []
    price_ent = str(entities_ctx.get("price_ent") or entities_ctx.get("price") or "").strip().lower()

    _level_request_re = re.compile(
        r"\bnivel(?:es)?\s+de[l]?\s+(?!variaci|crecimient|ca[ií]da|aceleraci|alza|subid|bajad)\w+|"
        r"\ba\s+cu[aá]nto\s+asciend|"
        r"\bvalor\s+en\s+pesos\b|"
        r"\bvalor\s+en\s+d[oó]lares\b|"
        r"\bcifra\s+en\s+pesos\b",
        re.IGNORECASE,
    )
    if _level_request_re.search(text_norm):
        rules.append(
            "CASO SOLICITUD DE NIVEL: el usuario pidió explícitamente el NIVEL / MONTO de la serie "
            "(no una variación). Reporta SIEMPRE 'value' con su unidad correspondiente. "
            "PROHIBIDO reportar yoy_pct o pct como métrica principal salvo que el usuario pida "
            "explícitamente una variación. Incluye siempre la unidad (p. ej. 'millones de dólares', "
            "'miles de millones de pesos', 'miles de millones de pesos encadenados'). "
            "REGLA DE UN SOLO VALOR: entrega una única cifra principal para el período solicitado "
            "(o el último disponible si no hay período explícito); NO listes múltiples períodos "
            "a menos que el usuario pida explícitamente un rango."
        )

    if "imacec" in text_norm and "ultimo trimestre" in text_norm:
        rules.append(
            "CASO IMACEC TRIMESTRAL: cuando pregunten por 'IMACEC del último trimestre', "
            "debes usar frecuencia trimestral (T), no mensual. "
            "Usa el último trimestre disponible del IMACEC y reporta una sola variación anual "
            "del trimestre (no desgloses por meses dentro del trimestre)."
        )

    if "demanda interna" in text_norm:
        rules.append(
            "CASO DEMANDA INTERNA: interpreta 'demanda interna' como gasto interno. "
            "Responde con la serie de demanda interna en frecuencia trimestral y su variación anual."
        )

    if "inversion" in text_norm or "inversión" in text:
        rules.append(
            "CASO INVERSIÓN: cuando la pregunta sea 'inversión en Chile', usa como referencia "
            "la serie 'Formación Bruta de Capital Fijo' del cuadro de demanda interna/gasto del PIB. "
            "No reemplaces por PIB total salvo que no exista esa serie en el cuadro."
        )

    if "pib per capita" in text_norm or "pib per cápita" in text:
        rules.append(
            "CASO PIB PER CÁPITA: reporta SIEMPRE valor original (value), nunca yoy_pct ni pct, "
            "salvo que el usuario pida explícitamente variación. "
            "REGLA DE UN SOLO VALOR: entrega una única cifra principal para el período solicitado "
            "(o el último disponible si no hay período explícito); NO listes múltiples años/trimestres/meses "
            "a menos que el usuario pida explícitamente un rango. "
            "Redondea a entero sin decimales y con separador de miles '.'."
            " (ej: 16.586). Para rangos anuales, lista cada año con su valor aproximado. "
            "No reemplaces PIB per cápita por PIB total ni por otra serie agregada. "
            "Si no hay serie de PIB per cápita en los resultados, indica esa falta y sugiere reformular."
        )

    if (
        "pib en pesos" in text_norm
        or "precios corrientes" in text_norm
        or "precio corriente" in text_norm
        or re.search(r"\bnominal(?:es)?\b", text_norm)
        or "a cuanto asciende el pib" in text_norm
        or price_ent == "co"
    ):
        rules.append(
            "CASO PIB EN PESOS / PRECIOS CORRIENTES / NOMINAL: reporta SIEMPRE valor original (value) en pesos, "
            "aplica también cuando el usuario mencione 'nominal'/'nominales' para cualquier indicador "
            "(exportaciones nominales, importaciones nominales, consumo nominal, etc.). "
            "nunca yoy_pct ni pct salvo solicitud explícita de variación. "
            "REGLA DE UN SOLO VALOR: entrega una única cifra principal para el período solicitado "
            "(o el último disponible si no hay período explícito); NO listes múltiples períodos "
            "a menos que el usuario pida explícitamente un rango. "
            "redondeado a entero sin decimales y con separador de miles '.'. "
            "NO multipliques ni reescales el valor; úsalo tal como lo entrega get_series_data. "
            "Si la unidad es 'miles de millones de pesos', NO agregues ceros adicionales."
        )

    calc_mode = str(
        entities_ctx.get("calc_mode_cls") or entities_ctx.get("calc_mode") or ""
    ).strip().lower()
    activity_cls = str(
        entities_ctx.get("activity_cls_resolved") or entities_ctx.get("activity_cls") or ""
    ).strip().lower()
    if calc_mode == "contribution" and activity_cls == "specific":
        rules.append(
            "CASO CONTRIBUCIÓN ESPECÍFICA: cuando consulten cuánto contribuyó una actividad específica, "
            "entrega primero una respuesta directa de ESA actividad para el período objetivo. "
            "No incluyas ranking de otras actividades salvo que el usuario lo solicite explícitamente."
        )

    if not rules:
        return None

    return "REGLAS ESPECIALES DE INTERPRETACIÓN:\n- " + "\n- ".join(rules)


def _build_specific_contribution_directness_instruction(question: str) -> Optional[str]:
    """Instrucción de directness cuando se pregunta por la contribución de una actividad específica."""
    text = str(question or "").lower()
    text_norm = unicodedata.normalize("NFKD", text)
    text_norm = "".join(ch for ch in text_norm if not unicodedata.combining(ch))

    if ("contribuy" in text_norm or "contribuyo" in text_norm) and ("imacec" in text_norm or "pib" in text_norm):
        return (
            "REGLA DE CONTRIBUCIÓN DIRECTA: si la pregunta es 'cuánto contribuyó [actividad] ...', "
            "responde de forma directa con ESA actividad y su valor para el período objetivo. "
            "No agregues ranking de otras actividades salvo que el usuario lo pida explícitamente. "
            "FORMATO OBLIGATORIO PARA CONTRIBUCIÓN INDIVIDUAL: reporta en puntos porcentuales (pp) "
            "y conserva el signo del dato. "
            "Ejemplos válidos: '**0,6 pp**', '**-0,7 pp**'. "
            "No conviertas contribución individual a porcentaje '%'. "
            "En el bloque DATOS usa solo una oración con la contribución de esa actividad."
        )
    return None


def _build_value_no_rescale_instruction(
    question: str, entities_ctx: Optional[Dict[str, Any]] = None
) -> Optional[str]:
    """Instrucción de escala para valores originales: prohibir multiplicar/dividir."""
    text = str(question or "").lower()
    text_norm = unicodedata.normalize("NFKD", text)
    text_norm = "".join(ch for ch in text_norm if not unicodedata.combining(ch))
    ctx = entities_ctx or {}
    price_ent = str(ctx.get("price_ent") or ctx.get("price") or "").strip().lower()
    indicator_ent = str(ctx.get("indicator_ent") or "").strip().lower()
    activity_ent = str(ctx.get("activity_ent") or "").strip().lower()

    is_original_value_query = any(
        token in text_norm
        for token in (
            "pib en pesos", "precios corrientes", "precio corriente",
            "pib nominal", "pib per capita", "pib per cápita", "a cuanto asciende",
        )
    ) or price_ent == "co" or indicator_ent == "pib_per_capita" or activity_ent == "per_capita"

    if is_original_value_query:
        return (
            "REGLA DE ESCALA PARA VALORES ORIGINALES: cuando entregues value, conserva exactamente "
            "la escala entregada por get_series_data (no multiplicar, no dividir, no convertir unidades). "
            "Solo redondea y formatea separadores de miles. "
            "Ejemplo: si get_series_data entrega 57246,76 (miles de millones), reporta 57.247 y nunca 57.247.000. "
            "OBLIGATORIO: para PIB a precios corrientes o PIB per cápita, el bloque DATOS debe usar "
            "solo value (serie original) como cifra principal; no uses yoy_pct ni pct salvo solicitud explícita de variación. "
            "OBLIGATORIO: entrega una sola cifra principal para el período solicitado (o último disponible si no se especifica período)."
        )
    return None


def _build_original_series_force_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
) -> Optional[str]:
    """Fuerza respuesta de serie original para PIB precios corrientes, PIB per cápita y niveles."""
    text = str(question or "").lower()
    text_norm = unicodedata.normalize("NFKD", text)
    text_norm = "".join(ch for ch in text_norm if not unicodedata.combining(ch))

    price_ent = str(entities_ctx.get("price_ent") or entities_ctx.get("price") or "").strip().lower()
    indicator_ent = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    activity_ent = str(entities_ctx.get("activity_ent") or "").strip().lower()

    is_per_capita = (
        "pib per capita" in text_norm or "pib per cápita" in text
        or indicator_ent == "pib_per_capita" or activity_ent == "per_capita"
    )
    is_current_prices = (
        "precios corrientes" in text_norm or "precio corriente" in text_norm
        or "pib en pesos" in text_norm
        or bool(re.search(r"\bnominal(?:es)?\b", text_norm))
        or "a cuanto asciende el pib" in text_norm
        or price_ent == "co"
    )

    _level_request_re = re.compile(
        r"\bnivel(?:es)?\s+de[l]?\s+(?!variaci|crecimient|ca[ií]da|aceleraci|alza|subid|bajad)\w+|"
        r"\ba\s+cu[aá]nto\s+asciend|"
        r"\bvalor\s+en\s+pesos\b|"
        r"\bvalor\s+en\s+d[oó]lares\b|"
        r"\bcifra\s+en\s+pesos\b",
        re.IGNORECASE,
    )
    is_level_request = bool(_level_request_re.search(text_norm))

    if not (is_per_capita or is_current_prices or is_level_request):
        return None

    if is_level_request and not (is_per_capita or is_current_prices):
        return (
            "REGLA DE MAXIMA PRIORIDAD — SERIE ORIGINAL OBLIGATORIA (NIVEL): el usuario pidió "
            "explícitamente el NIVEL / MONTO de la serie. La cifra principal debe salir SIEMPRE "
            "del campo value (serie original) con su unidad correspondiente (p. ej. 'millones de "
            "dólares', 'miles de millones de pesos', 'miles de millones de pesos encadenados'). "
            "PROHIBIDO usar yoy_pct o pct como dato principal, salvo que el usuario pida "
            "explícitamente una variación. "
            "OBLIGATORIO: llama get_series_data y usa value del período solicitado (o del último "
            "disponible). "
            "OBLIGATORIO: entrega una sola cifra principal en el bloque DATOS. "
            "OBLIGATORIO: NO redactes la oración en términos de variación anual; redáctala como "
            "nivel absoluto del período (ej: 'En el 4to trimestre de 2025, las exportaciones "
            "alcanzaron un nivel de X millones de dólares'). "
            "Si respondes con yoy_pct/pct en estos casos, la respuesta es inválida y debes "
            "rehacerla con value."
        )

    return (
        "REGLA DE MAXIMA PRIORIDAD — SERIE ORIGINAL OBLIGATORIA: para PIB per cápita o PIB a precios corrientes, "
        "la cifra principal debe salir SIEMPRE del campo value (serie original). "
        "PROHIBIDO usar yoy_pct o pct como dato principal, salvo que el usuario pida explícitamente variación. "
        "OBLIGATORIO: llama get_series_data y usa value del período solicitado (o del último disponible). "
        "OBLIGATORIO: entrega una sola cifra principal en el bloque DATOS. "
        "Si respondes con yoy_pct/pct en estos casos, la respuesta es inválida y debes rehacerla con value."
    )


def _build_annual_pib_completeness_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[str]:
    """Instrucción de validación: solo reportar PIB anual si los 4 trimestres están publicados."""
    indicator = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    if indicator != "pib":
        return None

    requested_year = _extract_requested_year(entities_ctx, question)
    if not requested_year:
        return None

    freq_code = _resolve_requested_frequency(entities_ctx, observations)

    if freq_code == "A":
        latest_available = observations.get("latest_available") or {}
        latest_a = str(latest_available.get("A") or "").strip()
        if latest_a and requested_year > latest_a:
            return (
                f"REGLA ESTRICTA DE PIB ANUAL: aún no se han publicado datos del PIB {requested_year}. "
                f"Debes indicar: 'Aún no se han publicado datos del PIB {requested_year}.' "
                f"OBLIGATORIO: llama list_series para obtener el series_id, luego llama "
                f"get_series_data con frequency='A' y period='{latest_a}' para obtener la cifra real. "
                "NO reportes niveles absolutos en pesos en la respuesta final; "
                "reporta solo la variación anual (yoy_pct). "
                f"NO respondas con ninguna cifra sin haber llamado get_series_data."
            )
        if latest_a and requested_year == latest_a:
            return None

    if freq_code not in {"T", ""}:
        if freq_code != "T":
            return None

    latest_available = observations.get("latest_available") or {}
    latest_t = str(latest_available.get("T") or "").strip()
    if not latest_t:
        return None

    q_match = re.fullmatch(r"(\d{4})-Q([1-4])", latest_t)
    if not q_match:
        return None

    latest_year = q_match.group(1)
    latest_q = int(q_match.group(2))

    if requested_year > latest_year:
        return (
            f"REGLA ESTRICTA DE PIB ANUAL: aún no se han publicado datos del PIB {requested_year}. "
            f"Debes indicar: 'Aún no se han publicado datos del PIB {requested_year}.' "
            "Luego USA get_series_data para obtener el último dato anual completo disponible "
            "y reporta solo la variación anual (yoy_pct), sin niveles absolutos."
        )
    elif requested_year == latest_year and latest_q < 4:
        return (
            f"REGLA ESTRICTA DE PIB ANUAL: el año {requested_year} NO está completo. "
            f"Solo se dispone de {latest_q}/4 trimestres publicados. "
            f"Debes indicar: 'Aún no se han publicado todos los datos del PIB {requested_year}. "
            f"Solo se dispone de {latest_q}/4 trimestres publicados.' "
            "Luego USA get_series_data para obtener el último dato anual completo disponible "
            "y reporta solo la variación anual (yoy_pct), sin niveles absolutos."
        )
    return None


def _is_historical_pib_range(question: str, entities_ctx: Dict[str, Any]) -> bool:
    """True para PIB anual con rango histórico amplio (≥2 años) o marcadores de historicidad."""
    indicator = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    if indicator != "pib":
        return False
    frequency = str(entities_ctx.get("frequency_ent") or "").strip().lower()
    if frequency != "a":
        return False
    if entities_ctx.get("hist") in (1, "1", True):
        return True
    if entities_ctx.get("historical_floor_instruction"):
        return True
    req_form = str(entities_ctx.get("req_form_cls") or "").strip().lower()
    text_norm = unicodedata.normalize("NFKD", str(question or "").lower())
    text_norm = "".join(c for c in text_norm if not unicodedata.combining(c))
    if req_form == "range":
        if re.search(r"\b(desde|en\s+adelante|hist[oó]ric|evoluci[oó]n)\b", text_norm):
            return True
        period = entities_ctx.get("period_ent") or []
        years: List[int] = []
        for value in period:
            match = re.search(r"(\d{4})", str(value or ""))
            if match:
                years.append(int(match.group(1)))
        if len(years) >= 2 and (max(years) - min(years)) >= 2:
            return True
    return False


def _build_historical_pib_yoy_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
) -> Optional[str]:
    """Instrucción para PIB anual histórico/rango amplio: reportar yoy_pct año por año."""
    if not _is_historical_pib_range(question, entities_ctx):
        return None
    return (
        "REGLA HISTÓRICA PIB ANUAL (RANGO): esta consulta cubre un rango "
        "amplio de años del PIB anual. OBLIGATORIO:\n"
        "1. Llama get_series_data con frequency='A' para obtener TODOS los "
        "registros del rango solicitado.\n"
        "2. Reporta la VARIACIÓN INTERANUAL (yoy_pct) de cada año del rango. "
        "Si el rango supera ~10 años, resume con promedio, máximo y mínimo "
        "de yoy_pct más los años con valores extremos; NUNCA omitas la variación.\n"
        "3. NO reportes niveles absolutos en miles de millones de pesos "
        "encadenados como cifra principal: el usuario no pidió un monto, "
        "pidió la trayectoria del PIB.\n"
        "4. ESTÁ PROHIBIDO afirmar 'no dispongo de los valores', 'no tengo "
        "cargados los datos' o frases similares: la serie histórica está "
        "completa en get_series_data para todo el rango.\n"
        "5. Si la serie empalmada parte después del año solicitado (p. ej. "
        "PIB desde 1960 cuando se pidió desde 1900), aclara la cobertura "
        "real una sola vez y luego reporta yoy_pct desde el primer año "
        "disponible."
    )


def _is_historical_imacec_range(question: str, entities_ctx: Dict[str, Any]) -> bool:
    """True para IMACEC mensual con rango histórico amplio (≥2 años)."""
    indicator = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    if indicator != "imacec":
        return False
    frequency = str(entities_ctx.get("frequency_ent") or "").strip().lower()
    if frequency != "m":
        return False
    req_form = str(entities_ctx.get("req_form_cls") or "").strip().lower()
    if req_form != "range":
        return False
    text_norm = unicodedata.normalize("NFKD", str(question or "").lower())
    text_norm = "".join(c for c in text_norm if not unicodedata.combining(c))
    if re.search(r"\b(desde|en\s+adelante|a\s+partir\s+de|hist[oó]ric|evoluci[oó]n)\b", text_norm):
        return True
    period = entities_ctx.get("period_ent") or []
    years: List[int] = []
    for value in period:
        match = re.search(r"(\d{4})", str(value or ""))
        if match:
            years.append(int(match.group(1)))
    return len(years) >= 2 and (max(years) - min(years)) >= 2


def _build_historical_imacec_instruction(
    question: str,
    entities_ctx: Dict[str, Any],
) -> Optional[str]:
    """Instrucción para IMACEC mensual con rango amplio: resumen con extremos y cobertura real."""
    if not _is_historical_imacec_range(question, entities_ctx):
        return None
    return (
        "REGLA HISTÓRICA IMACEC MENSUAL (RANGO): esta consulta cubre un "
        "rango amplio del IMACEC mensual. OBLIGATORIO:\n"
        "1. Llama get_series_data con frequency='M' para obtener TODOS los "
        "registros del rango solicitado.\n"
        "2. Estructura la respuesta como resumen, no enumeración mes a mes:\n"
        "   - PÁRRAFO 1: cobertura real (la serie empalmada del IMACEC parte "
        "en enero de 1996) y último mes disponible.\n"
        "   - PÁRRAFO 2: extremos del período en yoy_pct (mínimo y máximo con "
        "su mes), y la variación más reciente vs la del mismo mes del año "
        "previo.\n"
        "3. Reporta variaciones INTERANUALES (yoy_pct) redondeadas a 1 decimal. "
        "Si yoy_pct no existe para el primer mes (enero de 1996 no tiene "
        "base de comparación), NO escribas 'n.d.': simplemente omite esa "
        "mención y empieza desde el primer mes con yoy_pct disponible.\n"
        "4. ESTÁ PROHIBIDO afirmar 'no dispongo de los valores', 'no tengo "
        "cargados los datos' o frases similares: la serie histórica del "
        "IMACEC está completa en get_series_data desde 1996-01.\n"
        "5. ESTÁ PROHIBIDO escribir 'n.d.', 'no disponible' o similares "
        "para una variación que sí existe en la serie."
    )


def _build_earliest_data_instruction(
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
    calc_mode: Optional[str] = None,
) -> Optional[str]:
    """Instrucción para consultas que piden el primer dato histórico disponible (date_direction=earliest)."""
    if str(entities_ctx.get("date_direction") or "").strip().lower() != "earliest":
        return None
    indicator = str(entities_ctx.get("indicator_ent") or "").strip().lower()
    cm = str(calc_mode or "").strip().lower()
    is_variation_cuadro = cm in {"prev_period", "yoy"}

    first_available = observations.get("first_available") or {}
    if not first_available:
        first_available = _compute_first_available_from_observations(observations)

    if first_available:
        lines = []
        for k, v in first_available.items():
            if not isinstance(v, dict):
                lines.append(f"- {k}: {v}")
                continue
            period = v.get("period") or ""
            value = v.get("value")
            yoy = v.get("yoy_pct")
            pct = v.get("pct")
            first_yoy_period = v.get("first_yoy_period")
            first_yoy_value = v.get("first_yoy_value")
            first_pct_period = v.get("first_pct_period")
            first_pct_value = v.get("first_pct_value")
            sid = v.get("series_id") or ""
            extras = []
            if value is not None:
                extras.append(f"value={value}")
                # Monto ya formateado en la unidad del cuadro: sin esto el LLM
                # copia el crudo y produce cifras ilegibles como
                # "0,00463221 miles de millones de pesos" para el PIB de 1960.
                money_unit = unit_from_cuadro_name(observations.get("cuadro_name") or "")
                if money_unit:
                    money_text = format_money_amount(value, money_unit)
                    if money_text:
                        extras.append(f'value_formateado="{money_text} {money_unit}"')
            if yoy is not None:
                extras.append(f"yoy_pct={yoy}")
            if pct is not None:
                extras.append(f"pct={pct}")
            if first_yoy_period and first_yoy_value is not None and yoy is None:
                try:
                    rounded_yoy = round(float(first_yoy_value), 1)
                except (TypeError, ValueError):
                    rounded_yoy = first_yoy_value
                extras.append(f"first_yoy_period={first_yoy_period}, first_yoy_pct={rounded_yoy}")
            if first_pct_period and first_pct_value is not None and pct is None:
                try:
                    rounded_pct = round(float(first_pct_value), 1)
                except (TypeError, ValueError):
                    rounded_pct = first_pct_value
                extras.append(f"first_pct_period={first_pct_period}, first_pct_value={rounded_pct}")
            extras_str = (" (" + ", ".join(extras) + ")") if extras else ""
            lines.append(f"- frecuencia {k}: primer período = {period}{extras_str} [series_id={sid}]")
        anchor = "PRIMER PERÍODO DISPONIBLE POR FRECUENCIA:\n" + "\n".join(lines)
    else:
        anchor = (
            "No hay first_available explícito en los metadatos. Llama get_metadata "
            "y/o get_series_data con frequency='M'|'T'|'A' y toma el PRIMER record "
            "de la lista (el más antiguo cronológicamente)."
        )

    if is_variation_cuadro and cm == "prev_period":
        return (
            f"REGLA DE DATO MÁS ANTIGUO ({indicator.upper() or 'SERIE'}) — PRIORIDAD MÁXIMA:\n"
            "El usuario solicitó el PRIMER dato disponible, y el cuadro cargado "
            "corresponde a VARIACIÓN RESPECTO AL PERÍODO ANTERIOR (calc_mode='prev_period').\n"
            f"{anchor}\n"
            "ESTRUCTURA OBLIGATORIA DE LA RESPUESTA (UN SOLO PÁRRAFO):\n"
            " · Reporta la PRIMERA VARIACIÓN disponible respecto al período anterior "
            "usando los campos 'first_pct_period' y 'first_pct_value' del anchor. "
            "Formato: 'En {first_pct_period}, el {indicador} varió **X,X%** respecto "
            "al período anterior.' (redondea a 1 decimal, usa coma decimal española).\n"
            " · PROHIBIDO reportar el campo 'value' (level/nivel del índice) como "
            "respuesta principal. PROHIBIDO mencionar variación interanual (yoy_pct) "
            "o 'respecto al mismo período del año anterior'. Reporta SOLO la variación "
            "respecto al período anterior (pct).\n"
            " · Si la serie es desestacionalizada (seasonality='sa'), menciónalo "
            "explícitamente ('el IMACEC desestacionalizado varió...').\n"
            "REGLA DE ANULACIÓN: ESTA REGLA ANULA TODAS LAS REGLAS DE 'usar último "
            "período disponible' o 'latest_available'.\n"
            "RECOMENDACIÓN FINAL: Sugerir profundizar en la evolución reciente o "
            "comportamiento de los meses siguientes."
        )

    return (
        f"REGLA DE DATO MÁS ANTIGUO ({indicator.upper() or 'SERIE'}) — PRIORIDAD MÁXIMA:\n"
        "El usuario solicitó explícitamente el PRIMER dato histórico disponible "
        "(expresiones: 'primer', 'más antiguo', 'más viejo', 'primero disponible').\n"
        f"{anchor}\n"
        "ESTRUCTURA OBLIGATORIA DE LA RESPUESTA (DOS PÁRRAFOS — NO OMITAS NINGUNO):\n"
        " · PÁRRAFO 1 (valor original del PRIMER período): Reporta el campo 'value' "
        "del PRIMER record, anclado al primer período indicado arriba. Ej.: 'En 1996-01, "
        "el primer IMACEC disponible fue 42,49.' / 'En 1960, el primer PIB anual fue de "
        "19.142 miles de millones de pesos encadenados.'\n"
        " · PÁRRAFO 2 (variación del PERÍODO SIGUIENTE comparable): Si el primer record "
        "NO trae yoy_pct, USA OBLIGATORIAMENTE los campos 'first_yoy_period' y "
        "'first_yoy_pct' indicados arriba para describir la variación interanual del "
        "PERÍODO SIGUIENTE de la serie. Formato literal: 'La primera variación interanual "
        "disponible corresponde a {first_yoy_period}, cuando el {indicador} registró una "
        "variación de {first_yoy_pct}% respecto al mismo período del año anterior.'\n"
        "PROHIBIDO EXPLÍCITAMENTE EN EL PÁRRAFO 2:\n"
        " · Frases como 'no tiene base de comparación', 'no existe una base comparable "
        "previa', 'ese primer registro no incluye una variación', 'no hay variación "
        "disponible'. NO uses esas frases: en su lugar EMITE la variación del período "
        "siguiente usando first_yoy_period/first_yoy_pct.\n"
        " · Omitir el párrafo 2 cuando first_yoy_period y first_yoy_pct están presentes "
        "en el anchor (siempre que existan, DEBES emitirlos).\n"
        "CASO EXCEPCIÓN: Si el primer record YA trae yoy_pct (no es None), entonces el "
        "párrafo 2 reporta esa yoy_pct del MISMO período (no del siguiente).\n"
        "REGLA DE ANULACIÓN: ESTA REGLA ANULA TODAS LAS REGLAS DE 'usar último período "
        "disponible', 'latest_available', 'req_form_cls=latest'. NO menciones marzo 2026, "
        "ni 2025, ni el último trimestre disponible.\n"
        "RECOMENDACIÓN FINAL: Sugerir profundizar en la evolución desde ese primer "
        "período hacia los siguientes, no en el dato reciente."
    )


def _build_region_alias_note_instruction(
    entities_ctx: Dict[str, Any],
) -> Optional[str]:
    """Aclaración geográfica cuando el usuario dijo 'antártica' sin 'magallanes' (ambigüedad regional)."""
    note = str(entities_ctx.get("region_alias_note") or "").strip().lower()
    if note != "antartica_standalone":
        return None
    return (
        "NOTA GEOGRÁFICA OBLIGATORIA:\n"
        "'La Antártica Chilena' no existe como región independiente en el PIB Regional. "
        "Es parte de la Región XII: 'Magallanes y de la Antártica Chilena'.\n"
        "Debes aclarar esto al inicio de tu respuesta (primera o segunda oración), "
        "luego presenta los datos de la Región de Magallanes como corresponde."
    )
