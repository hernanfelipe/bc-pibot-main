"""Prefetch determinista para consultas de nivel y participación.

En lugar de dejar que el LLM invoque herramientas para estos casos predecibles,
se inyectan mensajes sintéticos assistant(tool_calls) + tool(result) antes de la
primera llamada. El LLM recibe los datos directamente y se fuerza
``tool_choice="none"`` para que redacte sin pedir más llamadas.

Funciones de entrada:
  - _build_level_prefetch_messages: activa para consultas de nivel/nominal/per cápita.
  - _build_share_prefetch_messages: activa para consultas de participación (% del PIB).
  Ambas retornan None si el prefetch no aplica al contexto.

Estructura de retorno (cuando aplica):
  {
      "assistant_msg": dict,      # role=assistant con tool_calls sintético
      "tool_msg":      dict,      # role=tool con result JSON
      "series_ctx":    dict,      # {series_id, frequency}
      "fetched":       dict,      # payload completo (para tracking CSV)
  }
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from orchestrator.data._instructions import (
    _is_historical_imacec_range,
    _is_historical_pib_range,
    _is_level_only_query,
    _natural_period_label,
    _resolve_requested_frequency,
    _VARIATION_REQUEST_RE,
)
from orchestrator.data._tools import _canonicalize_period_token, _safe_float

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers de nivel
# ---------------------------------------------------------------------------

def _format_level_value(value: float) -> str:
    """Formatea valor numérico a formato español (miles con '.', sin decimales)."""
    rounded = int(round(float(value)))
    return f"{rounded:,}".replace(",", ".")


def _unit_from_cuadro_name(cuadro_name: str) -> str:
    """Extrae la unidad monetaria/de medida desde el nombre del cuadro BDE."""
    lower = str(cuadro_name or "").lower()
    if "miles de millones de pesos encadenados" in lower:
        return "miles de millones de pesos encadenados"
    if "miles de millones de pesos" in lower:
        return "miles de millones de pesos"
    if "millones de dolares" in lower or "millones de dólares" in lower:
        return "millones de dólares"
    if "usd" in lower:
        return "USD"
    if "millones de pesos" in lower:
        return "millones de pesos"
    if "porcentaje del pib" in lower or "% del pib" in lower:
        return "% del PIB"
    return ""


# ---------------------------------------------------------------------------
# Selección de serie para consultas de nivel
# ---------------------------------------------------------------------------

def _pick_level_target_series(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Selecciona la serie objetivo para una consulta de nivel.

    Estrategia en capas (data-driven para no depender de hard-codes por serie):
      1. PIB per cápita (cuadro dedicado).
      2. Match específico por short_title: todos los tokens significativos del
         short_title aparecen como substring de la pregunta. Cubre series del
         cuadro con ``classification`` vacía (cobre, bienes durables, variación
         de existencias, etc.).
      3. Overrides semánticos para términos genéricos ("consumo" → consumo total,
         "inversión" → FBCF).
      4. Match data-driven por classification.investment igual a investment_ent.
      5. Totales hard-coded (exportaciones/importaciones) como red de seguridad.
      6. Fallback a PIB solo cuando la pregunta lo menciona explícitamente.
    """
    series_list = observations.get("series") or []
    if not series_list:
        return None

    def _norm(value: Any) -> str:
        txt = unicodedata.normalize("NFKD", str(value or "").lower())
        return "".join(ch for ch in txt if not unicodedata.combining(ch)).strip()

    text_norm = _norm(question)
    indicator_ent = _norm(entities_ctx.get("indicator_ent"))
    activity_ent = _norm(entities_ctx.get("activity_ent"))
    investment_ent = _norm(entities_ctx.get("investment_ent"))

    # 1. PIB per cápita
    if (
        "per capita" in text_norm
        or indicator_ent == "pib_per_capita"
        or activity_ent == "per_capita"
    ):
        for s in series_list:
            if "per capita" in _norm(s.get("short_title")):
                return s

    # 1.b Consumo de hogares explícito (evita captura por "PIB a precios corrientes").
    has_households_hint = any(tok in text_norm for tok in ("hogares", "hogar", "ipsfl", "ipfsl"))
    has_consumption_hint = any(tok in text_norm for tok in ("consumo", "cosnumo"))
    if has_households_hint and has_consumption_hint:
        for s in series_list:
            st_norm = _norm(s.get("short_title"))
            if "consumo de hogares" in st_norm:
                return s

    # 2. Match por tokens del short_title (excluye la fila "PIB" para preguntas genéricas).
    _LEVEL_TITLE_STOPWORDS = {
        "de", "del", "la", "el", "y", "en", "los", "las",
        "un", "una", "a", "al", "e", "o", "u",
    }
    best_title_match: Optional[Dict[str, Any]] = None
    best_title_score = 0
    for s in series_list:
        if not isinstance(s, dict):
            continue
        short_title_norm = _norm(s.get("short_title"))
        if not short_title_norm:
            continue
        cls = s.get("classification") if isinstance(s.get("classification"), dict) else {}
        if _norm(cls.get("indicator")) == "pib":
            continue
        tokens = [
            t for t in re.findall(r"[a-z0-9]+", short_title_norm)
            if t not in _LEVEL_TITLE_STOPWORDS and len(t) > 2
        ]
        if not tokens:
            continue
        if not all(t in text_norm for t in tokens):
            continue
        score = len(tokens) * 100 + sum(len(t) for t in tokens)
        if score > best_title_score:
            best_title_match = s
            best_title_score = score
    if best_title_match is not None:
        return best_title_match

    # 3. Overrides semánticos para términos genéricos del cuadro de gasto.
    _GENERIC_INVESTMENT_OVERRIDES = {
        "consumo": {
            "target_title": "consumo total",
            "trigger_tokens": ("consumo",),
            "exclude_tokens": ("hogares", "ipsfl", "gobierno"),
        },
        "inversion": {
            "target_title": "formacion bruta de capital fijo",
            "trigger_tokens": ("inversion", "inversiones"),
            "exclude_tokens": ("variacion", "existencias"),
        },
    }
    override_keys: List[str] = []
    if investment_ent in _GENERIC_INVESTMENT_OVERRIDES:
        override_keys.append(investment_ent)
    for key, cfg in _GENERIC_INVESTMENT_OVERRIDES.items():
        if key in override_keys:
            continue
        if any(tok in text_norm for tok in cfg["trigger_tokens"]):
            override_keys.append(key)
    for key in override_keys:
        cfg = _GENERIC_INVESTMENT_OVERRIDES[key]
        if any(tok in text_norm for tok in cfg["exclude_tokens"]):
            continue
        target_title = cfg["target_title"]
        for s in series_list:
            if not isinstance(s, dict):
                continue
            if _norm(s.get("short_title")) == target_title:
                return s

    # 4. Match data-driven por classification.investment.
    if investment_ent:
        for s in series_list:
            if not isinstance(s, dict):
                continue
            cls = s.get("classification") if isinstance(s.get("classification"), dict) else {}
            if _norm(cls.get("investment")) == investment_ent:
                return s

    # 5. Totales hard-coded (red de seguridad si investment_ent no se normalizó).
    if "exportac" in text_norm:
        for s in series_list:
            st = _norm(s.get("short_title"))
            if st.startswith("exportaciones de bienes y servicios"):
                return s
    if "importac" in text_norm:
        for s in series_list:
            st = _norm(s.get("short_title"))
            if st.startswith("importaciones de bienes y servicios"):
                return s

    # 6. PIB total (nominal / "a cuánto asciende").
    #    Reconoce el agregado, incluyendo la serie de precios corrientes
    #    ("PIB a precios corrientes") y el volumen encadenado ("PIB volumen…").
    #    _filter_series_by_entities ya dejó solo la serie del price/seasonality
    #    pedido, por lo que "pib …" no es ambiguo entre co/enc.
    if "pib" in text_norm or indicator_ent == "pib":
        for s in series_list:
            st = _norm(s.get("short_title"))
            if st == "pib" or st.startswith("producto interno bruto") or st.startswith("pib "):
                return s

    # 7. Agregado por descarte: en un cuadro NO desglosado por actividad
    #    (has_activity=0), si el filtrado dejó exactamente UNA serie y la
    #    consulta es de PIB, esa serie ES el nivel objetivo. Cubre cuadros
    #    regionales cuya serie se titula por región (p.ej. "Región de Atacama").
    classification = observations.get("classification")
    has_activity = (classification or {}).get("has_activity") if isinstance(classification, dict) else None
    if (
        len(series_list) == 1
        and has_activity == 0
        and ("pib" in text_norm or indicator_ent == "pib")
    ):
        return series_list[0]

    return None


# ---------------------------------------------------------------------------
# Precómputo determinista de la respuesta de nivel
# ---------------------------------------------------------------------------

def _precompute_level_answer(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[Tuple[str, Dict[str, str]]]:
    """Calcula la respuesta de nivel deterministamente y retorna (texto, series_ctx).

    Args:
        question: Pregunta original del usuario.
        entities_ctx: Entidades extraídas por el clasificador.
        observations: Payload completo del data_store.

    Returns:
        Tupla (texto_respuesta, {series_id, frequency}), o None si no aplica.
    """
    if not _is_level_only_query(question, entities_ctx):
        return None
    series = _pick_level_target_series(question, entities_ctx, observations)
    if not series:
        return None
    freq = _resolve_requested_frequency(entities_ctx, observations)
    if not freq:
        return None
    block = (series.get("data") or {}).get(freq) or {}
    records = block.get("records") or []
    if not records:
        return None

    # Resolver período: period_ent explícito → latest_available como fallback.
    target_period = ""
    period_values = entities_ctx.get("period_ent")
    if isinstance(period_values, list):
        for candidate in period_values:
            tok = _canonicalize_period_token(freq, candidate)
            if tok:
                target_period = tok
                break
    if not target_period:
        target_period = str((observations.get("latest_available") or {}).get(freq) or "").strip()
    if not target_period:
        return None

    record = None
    for r in records:
        if not isinstance(r, dict):
            continue
        if _canonicalize_period_token(freq, r.get("period")) == target_period:
            record = r
            break
    if record is None:
        return None

    value = _safe_float(record.get("value"))
    if value is None:
        return None

    value_text = _format_level_value(value)
    unit = _unit_from_cuadro_name(observations.get("cuadro_name") or "")
    period_label = target_period if freq == "A" else _natural_period_label(target_period, freq)

    def _norm(v: Any) -> str:
        txt = unicodedata.normalize("NFKD", str(v or "").lower())
        return "".join(ch for ch in txt if not unicodedata.combining(ch)).strip()

    short_title = str(series.get("short_title") or "").strip()
    st_norm = _norm(short_title)
    cuadro_norm = _norm(observations.get("cuadro_name"))

    is_per_capita = "per capita" in st_norm or "per capita" in cuadro_norm
    is_current_prices = (
        "precios corrientes" in cuadro_norm
        or "a precios corrientes" in cuadro_norm
        or "corriente" in cuadro_norm
    )

    qualifier = ""
    if is_per_capita:
        qualifier = ""  # short_title ya incluye "per cápita"
    elif is_current_prices:
        qualifier = " a precios corrientes"

    q_norm = _norm(question)

    def _lower_first(s: str) -> str:
        # Respeta siglas en mayúsculas (PIB, IMACEC).
        if not s:
            return s
        first_word = s.split(" ", 1)[0]
        if first_word.isupper() and len(first_word) > 1:
            return s
        return s[0].lower() + s[1:]

    if "nominal" in q_norm and not is_per_capita:
        subject_lower = _lower_first(short_title)
        if any(subject_lower.startswith(p) for p in ("exportaciones", "importaciones")):
            parts = subject_lower.split(" de ", 1)
            if len(parts) == 2:
                subject_rendered = f"las {parts[0]} nominales de {parts[1]}"
            else:
                subject_rendered = f"las {subject_lower} nominales"
        else:
            subject_rendered = f"el {subject_lower} nominal"
    else:
        subject_lower = _lower_first(short_title)
        if subject_lower.startswith(("exportaciones", "importaciones")):
            subject_rendered = f"las {subject_lower}"
        else:
            subject_rendered = f"el {subject_lower}"

    verb = "alcanzó" if subject_rendered.startswith("el ") else "alcanzaron"
    intro_prefix = "En" if freq == "A" else "En el"

    first_line = (
        f"{intro_prefix} {period_label}, {subject_rendered} {verb} {value_text}"
        + (f" {unit}" if unit else "")
        + f"{qualifier}."
    )

    suggestion = ""
    if st_norm.startswith("exportaciones de bienes y servicios"):
        period_ref = "el mismo trimestre" if freq == "T" else ("ese mismo año" if freq == "A" else "el mismo período")
        suggestion = (
            f"Puedes profundizar revisando el desglose entre exportaciones de bienes y de servicios en {period_ref}."
        )
    elif st_norm.startswith("importaciones de bienes y servicios"):
        period_ref = "el mismo trimestre" if freq == "T" else ("ese mismo año" if freq == "A" else "el mismo período")
        suggestion = (
            f"Puedes profundizar revisando el desglose entre importaciones de bienes y de servicios en {period_ref}."
        )
    elif is_per_capita:
        suggestion = "Puedes profundizar revisando la evolución histórica del indicador."

    text = first_line + ("\n\n" + suggestion if suggestion else "")

    logger.info(
        "[DATA_RESPONSE] level_precompute series_id=%s freq=%s period=%s value=%s",
        series.get("series_id"), freq, target_period, value_text,
    )

    ctx = {
        "series_id": str(series.get("series_id") or ""),
        "frequency": freq,
    }
    return text, ctx


# ---------------------------------------------------------------------------
# Prefetch de nivel
# ---------------------------------------------------------------------------

def _build_level_prefetch_messages(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Construye el par assistant(tool_calls) + tool(content) sintético para consultas de NIVEL.

    Args:
        question: Pregunta original del usuario.
        entities_ctx: Entidades extraídas por el clasificador.
        observations: Payload completo del data_store.

    Returns:
        Dict con ``assistant_msg``, ``tool_msg``, ``series_ctx``, ``fetched``, o None.
    """
    # BUG-A: consultas de primer dato histórico no deben anclar al último record.
    if str(entities_ctx.get("date_direction") or "").strip().lower() == "earliest":
        logger.info("[DATA_RESPONSE] level_prefetch skipped (date_direction=earliest)")
        return None
    if not _is_level_only_query(question, entities_ctx):
        return None
    # Rangos históricos requieren trayectoria yoy año por año, no un nivel puntual.
    if _is_historical_pib_range(question, entities_ctx):
        logger.info("[DATA_RESPONSE] level_prefetch skipped (historical pib annual range)")
        return None
    if _is_historical_imacec_range(question, entities_ctx):
        logger.info("[DATA_RESPONSE] level_prefetch skipped (historical imacec monthly range)")
        return None
    # Cuadros de participación: las series expresan % del PIB; el LLM selecciona el componente.
    calc_mode_obs = str(
        (observations.get("classification") or {}).get("calc_mode") or ""
    ).strip().lower()
    cuadro_name_norm = unicodedata.normalize(
        "NFKD", str(observations.get("cuadro_name") or "").lower()
    )
    cuadro_name_norm = "".join(c for c in cuadro_name_norm if not unicodedata.combining(c))
    if (
        calc_mode_obs == "share"
        or "porcentaje sobre el pib" in cuadro_name_norm
        or "participacion" in cuadro_name_norm
    ):
        logger.info(
            "[DATA_RESPONSE] level_prefetch skipped (share cuadro) calc_mode=%s",
            calc_mode_obs,
        )
        return None

    series = _pick_level_target_series(question, entities_ctx, observations)
    if not series:
        return None
    freq = _resolve_requested_frequency(entities_ctx, observations)
    if not freq:
        return None
    block = (series.get("data") or {}).get(freq) or {}
    records = block.get("records") or []
    if not records:
        return None

    q_norm = unicodedata.normalize("NFKD", str(question or "").lower())
    q_norm = "".join(c for c in q_norm if not unicodedata.combining(c))
    prefer_latest = bool(re.search(r"\bultim[oa]s?\b", q_norm))

    target_period = ""
    if not prefer_latest:
        period_values = entities_ctx.get("period_ent")
        if isinstance(period_values, list):
            for candidate in period_values:
                tok = _canonicalize_period_token(freq, candidate)
                if tok:
                    target_period = tok
                    break
    if not target_period:
        target_period = str((observations.get("latest_available") or {}).get(freq) or "").strip()
    if not target_period:
        return None

    strip_keys = (
        "pct", "yoy_pct", "delta_abs", "yoy_delta_abs",
        "acceleration_pct", "acceleration_yoy",
    )
    target_record: Optional[Dict[str, Any]] = None
    clean_records: List[Dict[str, Any]] = []
    last_clean: Optional[Dict[str, Any]] = None
    for r in records:
        if not isinstance(r, dict):
            continue
        clean = {k: v for k, v in r.items() if k not in strip_keys}
        display = clean.get("display")
        if isinstance(display, dict):
            clean["display"] = {k: v for k, v in display.items() if k not in strip_keys}
        clean_records.append(clean)
        last_clean = clean
        if _canonicalize_period_token(freq, r.get("period")) == target_period:
            target_record = clean

    # Período calendario actual aún no publicado → último record disponible.
    if target_record is None and last_clean is not None:
        fallback_period = (
            _canonicalize_period_token(freq, last_clean.get("period"))
            or str(last_clean.get("period") or "")
        )
        logger.info(
            "[DATA_RESPONSE] level_prefetch period_fallback requested=%s -> using=%s",
            target_period, fallback_period,
        )
        target_record = last_clean
        target_period = fallback_period

    if target_record is None:
        return None

    series_id = str(series.get("series_id") or "")
    short_title = str(series.get("short_title") or "")
    unit = _unit_from_cuadro_name(observations.get("cuadro_name") or "")

    fetched_payload = {
        "series_id": series_id,
        "short_title": short_title,
        "frequency": freq,
        "unit": unit,
        "period_requested": target_period,
        "latest_record": target_record,
        "records": clean_records[-8:],
        "_level_only_prefetch": True,
    }

    call_id = f"call_level_prefetch_{series_id or 'series'}"
    args = {"series_id": series_id, "frequency": freq}
    assistant_msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": "get_series_data",
                    "arguments": json.dumps(args, ensure_ascii=False),
                },
            }
        ],
    }
    tool_msg = {
        "role": "tool",
        "tool_call_id": call_id,
        "content": json.dumps(fetched_payload, ensure_ascii=False),
    }

    logger.info(
        "[DATA_RESPONSE] level_prefetch_injected series_id=%s freq=%s period=%s",
        series_id, freq, target_period,
    )

    return {
        "assistant_msg": assistant_msg,
        "tool_msg": tool_msg,
        "series_ctx": {"series_id": series_id, "frequency": freq},
        "fetched": fetched_payload,
    }


# ---------------------------------------------------------------------------
# Mapeo de componentes para cuadros de participación
# ---------------------------------------------------------------------------

# Tupla de (q_tokens, inv_vals, act_vals, substring_short_title).
# La primera coincidencia gana; los más específicos van primero.
_SHARE_COMPONENT_MAPPINGS: Tuple[Tuple[frozenset, frozenset, frozenset, str], ...] = (
    (frozenset({"consumo de hogares", "consumo hogares", "hogares"}),
     frozenset({"consumo_hogares", "hogares"}), frozenset(), "consumo de hogares"),
    (frozenset({"consumo gobierno", "consumo de gobierno", "consumo publico", "gasto gobierno"}),
     frozenset({"consumo_gobierno", "gobierno"}), frozenset(), "consumo gobierno"),
    (frozenset({"consumo total", "consumo"}),
     frozenset({"consumo"}), frozenset(), "consumo total"),
    (frozenset({"formacion bruta de capital", "fbcf", "inversion"}),
     frozenset({"inversion", "fbcf", "formacion_bruta"}), frozenset(), "formacion bruta de capital fijo"),
    (frozenset({"construccion y otras obras", "construccion"}),
     frozenset({"construccion"}), frozenset(), "construccion y otras obras"),
    (frozenset({"maquinaria y equipo", "maquinaria"}),
     frozenset({"maquinaria"}), frozenset(), "maquinaria y equipo"),
    (frozenset({"exportacion bienes", "exportaciones bienes"}),
     frozenset(), frozenset(), "exportacion bienes"),
    (frozenset({"exportacion servicios", "exportaciones servicios"}),
     frozenset(), frozenset(), "exportacion servicios"),
    (frozenset({"exportaciones de bienes y servicios", "exportaciones", "exportacion"}),
     frozenset({"exportacion", "exportaciones"}), frozenset(), "exportaciones de bienes y servicios"),
    (frozenset({"importacion bienes", "importaciones bienes"}),
     frozenset(), frozenset(), "importacion bienes"),
    (frozenset({"importacion servicios", "importaciones servicios"}),
     frozenset(), frozenset(), "importacion servicios"),
    (frozenset({"importaciones de bienes y servicios", "importaciones", "importacion"}),
     frozenset({"importacion", "importaciones"}), frozenset(), "importaciones de bienes y servicios"),
    (frozenset({"demanda interna"}),
     frozenset({"demanda_interna", "demanda"}), frozenset(), "demanda interna"),
    (frozenset({"bienes durables"}), frozenset(), frozenset(), "bienes durables"),
    (frozenset({"bienes no durables"}), frozenset(), frozenset(), "bienes no durables"),
    (frozenset({"mineria", "cobre"}), frozenset(),
     frozenset({"mineria"}), "mineria"),
    (frozenset({"industria", "industrial"}), frozenset(),
     frozenset({"industria"}), "industria"),
    (frozenset({"agropecuario", "silvicola", "pesca"}), frozenset(),
     frozenset({"agropecuario", "silvicola_pesca", "agropecuario_silvicola_pesca"}),
     "agropecuario"),
)


# ---------------------------------------------------------------------------
# Selección de serie para cuadros de participación
# ---------------------------------------------------------------------------

def _pick_share_target_series(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Selecciona la serie componente para un cuadro de participación/share."""
    series_list = observations.get("series") or []
    if not series_list:
        return None

    def _norm(value: Any) -> str:
        txt = unicodedata.normalize("NFKD", str(value or "").lower())
        return "".join(ch for ch in txt if not unicodedata.combining(ch)).strip()

    text_norm = _norm(question)
    investment_ent = _norm(entities_ctx.get("investment_ent"))
    activity_ent = _norm(entities_ctx.get("activity_ent"))

    for q_tokens, inv_vals, act_vals, st_sub in _SHARE_COMPONENT_MAPPINGS:
        matched = (
            any(tok in text_norm for tok in q_tokens)
            or (investment_ent and investment_ent in inv_vals)
            or (activity_ent and activity_ent in act_vals)
        )
        if not matched:
            continue
        for s in series_list:
            st_norm = _norm(s.get("short_title"))
            if st_sub in st_norm:
                return s
    return None


# ---------------------------------------------------------------------------
# Prefetch de participación
# ---------------------------------------------------------------------------

def _build_share_prefetch_messages(
    question: str,
    entities_ctx: Dict[str, Any],
    observations: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Prefetch determinista para cuadros de participación/share.

    Para preguntas de nivel ("cuanto pesa X en el PIB", "qué porcentaje del
    PIB son las exportaciones") se inyecta el campo ``value`` (nivel de
    participación como % del PIB, ej: 24,1 pp). Si la pregunta pide variación
    explícita, se deja que el LLM resuelva con las tools reales.

    Args:
        question: Pregunta original del usuario.
        entities_ctx: Entidades extraídas por el clasificador.
        observations: Payload completo del data_store.

    Returns:
        Dict con ``assistant_msg``, ``tool_msg``, ``series_ctx``, ``fetched``, o None.
    """
    # Pregunta de variación → herramientas reales (el cuadro share también tiene pct/yoy_pct).
    q_norm = unicodedata.normalize("NFKD", str(question or "").lower())
    q_norm = "".join(c for c in q_norm if not unicodedata.combining(c))
    if _VARIATION_REQUEST_RE.search(q_norm):
        return None

    calc_mode_obs = str(
        (observations.get("classification") or {}).get("calc_mode") or ""
    ).strip().lower()
    cuadro_name_norm = unicodedata.normalize(
        "NFKD", str(observations.get("cuadro_name") or "").lower()
    )
    cuadro_name_norm = "".join(c for c in cuadro_name_norm if not unicodedata.combining(c))
    is_share = (
        calc_mode_obs == "share"
        or "porcentaje sobre el pib" in cuadro_name_norm
        or "participacion" in cuadro_name_norm
    )
    if not is_share:
        return None

    series = _pick_share_target_series(question, entities_ctx, observations)
    if not series:
        return None

    freq = _resolve_requested_frequency(entities_ctx, observations) or "A"
    block = (series.get("data") or {}).get(freq) or {}
    records = block.get("records") or []
    if not records:
        return None

    prefer_latest = bool(re.search(r"\bultim[oa]s?\b", q_norm))

    target_period = ""
    if not prefer_latest:
        period_values = entities_ctx.get("period_ent")
        if isinstance(period_values, list):
            for candidate in period_values:
                tok = _canonicalize_period_token(freq, candidate)
                if tok:
                    target_period = tok
                    break
    if not target_period:
        target_period = str((observations.get("latest_available") or {}).get(freq) or "").strip()
    if not target_period:
        return None

    clean_records: List[Dict[str, Any]] = []
    target_record: Optional[Dict[str, Any]] = None
    last_clean: Optional[Dict[str, Any]] = None
    for r in records:
        if not isinstance(r, dict):
            continue
        level = r.get("value")
        if level is None:
            continue
        clean = {"period": r.get("period"), "value": level}
        clean_records.append(clean)
        last_clean = clean
        if _canonicalize_period_token(freq, r.get("period")) == target_period:
            target_record = clean

    # Período futuro o no publicado → fallback al último disponible.
    if target_record is None and last_clean is not None:
        fallback_period = (
            _canonicalize_period_token(freq, last_clean.get("period"))
            or str(last_clean.get("period") or "")
        )
        logger.info(
            "[DATA_RESPONSE] share_prefetch period_fallback requested=%s -> using=%s",
            target_period, fallback_period,
        )
        target_record = last_clean
        target_period = fallback_period

    if target_record is None:
        return None

    series_id = str(series.get("series_id") or "")
    short_title = str(series.get("short_title") or "")
    fetched_payload = {
        "series_id": series_id,
        "short_title": short_title,
        "frequency": freq,
        "unit": "pp",
        "metric_description": (
            f"Participación de '{short_title}' sobre el PIB, "
            "expresada en puntos porcentuales del PIB (nivel, ej: 24,1 pp). "
            "Corresponde al valor que muestra el cuadro BDE 'Participación "
            "de los componentes del gasto en el PIB (porcentaje sobre el "
            "PIB)' con Cálculo 'Serie original' (sin variación YoY)."
        ),
        "period_requested": target_period,
        "latest_record": target_record,
        "records": clean_records[-8:],
        "_share_prefetch": True,
    }
    call_id = f"call_share_prefetch_{series_id or 'series'}"
    args = {"series_id": series_id, "frequency": freq}
    assistant_msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": "get_series_data",
                    "arguments": json.dumps(args, ensure_ascii=False),
                },
            }
        ],
    }
    tool_msg = {
        "role": "tool",
        "tool_call_id": call_id,
        "content": json.dumps(fetched_payload, ensure_ascii=False),
    }
    logger.info(
        "[DATA_RESPONSE] share_prefetch_injected series_id=%s freq=%s period=%s value=%s",
        series_id, freq, target_period, target_record.get("value"),
    )
    return {
        "assistant_msg": assistant_msg,
        "tool_msg": tool_msg,
        "series_ctx": {"series_id": series_id, "frequency": freq},
        "fetched": fetched_payload,
    }
