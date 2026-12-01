"""Nodo DATA del grafo PIBot — orquesta la obtención de datos económicos.

Flujo principal (``data_node``):
    1. Extrae entidades y clasificación del estado del grafo.
    2. Aplica las reglas de negocio (``_business_rules``).
    3. Busca el payload en data_store con ``search_output_payloads``.
    4. Envía question + observations (payload completo) al response.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from langgraph.types import StreamWriter

from orchestrator import runtime as debug_timing
from orchestrator.data.response import handle_no_series, stream_data_response
from ..state import AgentState, _clone_entities, _emit_stream_chunk, _emit_ui_event
from orchestrator.data._helpers import coerce_period, first_non_empty
from orchestrator.data._business_rules import ResolvedEntities, apply_business_rules
from orchestrator.data.catalog_data_search import search_output_payloads
from orchestrator.normalizer.routing_utils import INTENT_CONFIDENCE_THRESHOLD
from orchestrator.utils.component_normalizer import drop_non_activity_words, is_non_activity_word, normalize_component

logger = logging.getLogger(__name__)

# Re-exportar para compatibilidad con tests que hacen monkeypatch.
from orchestrator.data._helpers import build_target_series_url as _build_target_series_url  # noqa: F401

# ---------------------------------------------------------------------------
# Rutas
# ---------------------------------------------------------------------------
_DATA_STORE_DIR = Path(__file__).resolve().parent.parent.parent / "memory" / "data_store"


# ---------------------------------------------------------------------------
# Extracción de entidades desde el estado del grafo
# ---------------------------------------------------------------------------

_FREQ_WORDS = (
    ("q", re.compile(r"\btrimestr\w*", re.IGNORECASE)),
    ("m", re.compile(r"\bmensual\w*", re.IGNORECASE)),
)


def _pick_frequency(values: Any, question: str) -> Any:
    """Frecuencia a usar cuando el clasificador devuelve varias (p. ej. ['a', 'q']).

    "Variación anual del PIB trimestral" produce ['a', 'q']: 'a' viene de "anual" (el tipo de
    variación) y 'q' del cuadro pedido. Tomar la primera elegía el PIB anual. Si el texto nombra
    una frecuencia ("trimestral", "mensual") que está entre las candidatas, esa manda.
    """
    if not isinstance(values, list) or len(values) < 2:
        return first_non_empty(values)
    candidates = [str(v).lower() for v in values if v]
    for code, rx in _FREQ_WORDS:
        if code in candidates and rx.search(question or ""):
            return code
    return first_non_empty(values)


def raw_activity_was_request_word(interpretation_root: Any, classification_entities: Any, entities_state: Any) -> bool:
    """True si la actividad cruda del clasificador es sólo una palabra de pedido ("Grafica")."""
    sources = [
        interpretation_root.get("entities") if isinstance(interpretation_root, dict) else None,
        classification_entities,
        *(entities_state if isinstance(entities_state, list) else []),
    ]
    for source in sources:
        if not isinstance(source, dict):
            continue
        raw = source.get("activity")
        while isinstance(raw, list):
            raw = raw[0] if raw else None
        if isinstance(raw, str) and raw.strip():
            return is_non_activity_word(raw)
    return False


def _extract_entities_from_state(
    state: AgentState,
) -> tuple[
    str,                         # question
    List[Dict[str, Any]],       # entities
    ResolvedEntities,            # ent (mutable, pre-reglas)
]:
    """Extrae y normaliza las entidades desde el estado del grafo."""

    def _unwrap_first_value(value: Any) -> Any:
        current = value
        while isinstance(current, list):
            current = first_non_empty(current)
        if current in (None, "", [], {}, ()):  # pragma: no branch
            return None
        return current

    def _get_activity_from_dict(source: Any) -> Optional[str]:
        if not isinstance(source, dict):
            return None
        raw = _unwrap_first_value(source.get("activity"))
        if raw is None:
            return None
        text = str(raw).strip()
        if is_non_activity_word(text):
            return None  # verbo del pedido ("Grafica"), no una actividad
        return text or None

    def _coerce_class_label(value: Any, *, apply_threshold: bool = True) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, dict):
            if apply_threshold:
                conf_raw = value.get("confidence")
                if conf_raw is not None:
                    try:
                        if float(conf_raw) < INTENT_CONFIDENCE_THRESHOLD:
                            return "none"
                    except (TypeError, ValueError):
                        pass
            lbl = value.get("label")
            return str(lbl).strip().lower() if lbl is not None else None
        text = str(value).strip().lower()
        return text or None

    question = state.get("question", "")
    entities_state = _clone_entities(state.get("entities"))

    classification = state.get("classification")
    predict_raw = getattr(classification, "predict_raw", None) if classification else None
    predict_raw = predict_raw if isinstance(predict_raw, dict) else {}

    calc_mode_cls = _coerce_class_label(getattr(classification, "calc_mode", None), apply_threshold=False)
    activity_cls = _coerce_class_label(getattr(classification, "activity", None), apply_threshold=True)
    region_cls = _coerce_class_label(getattr(classification, "region", None), apply_threshold=True)
    investment_cls = _coerce_class_label(getattr(classification, "investment", None), apply_threshold=True)
    req_form_cls = _coerce_class_label(getattr(classification, "req_form", None), apply_threshold=False)
    # ``intent`` head del clasificador: campo plano (str), no dict. Se usa en
    # response.py para detectar consultas de NIVEL ("value") de forma semántica
    # en lugar de depender solo de regex sobre el texto crudo.
    intent_cls_raw = getattr(classification, "intent", None) if classification else None
    intent_cls = str(intent_cls_raw).strip().lower() if intent_cls_raw else None

    classification_entities = getattr(classification, "entities", None) or {}
    normalized_from_classification = getattr(classification, "normalized", None) or {}

    entities: List[Dict[str, Any]]
    if isinstance(classification_entities, dict):
        entities = [dict(classification_entities)]
    else:
        entities = entities_state

    # Priorizar entities_normalized del predict_raw (follow-up)
    interpretation_root = predict_raw.get("interpretation")
    if not isinstance(interpretation_root, dict):
        interpretation_root = predict_raw
    interpretation_root = interpretation_root if isinstance(interpretation_root, dict) else {}

    normalized_from_predict = interpretation_root.get("entities_normalized")
    normalized_from_predict = (
        normalized_from_predict if isinstance(normalized_from_predict, dict) else {}
    )

    normalized = normalized_from_predict or (
        normalized_from_classification
        if isinstance(normalized_from_classification, dict)
        else {}
    )

    normalized_source = (
        "predict_raw.interpretation.entities_normalized"
        if normalized_from_predict
        else "classification.normalized"
    )
    logger.info("[DATA_NODE] normalized_entities source=%s data=%s", normalized_source, normalized)

    # El clasificador a veces etiqueta el verbo del pedido ("Grafica…") como actividad.
    # No es una actividad económica: se descarta para no activar "actividad no disponible".
    activity_clean, dropped_request_word = drop_non_activity_words(normalized.get("activity"))
    if dropped_request_word:
        normalized = {**normalized, "activity": activity_clean}

    # Extraer valores de entidades
    period_ent = coerce_period(normalized.get("period"))

    ent = ResolvedEntities(
        indicator_ent=first_non_empty(normalized.get("indicator")),
        seasonality_ent=first_non_empty(normalized.get("seasonality")),
        frequency_ent=_pick_frequency(normalized.get("frequency"), question),
        activity_ent=first_non_empty(normalized.get("activity")),
        region_ent=first_non_empty(normalized.get("region")),
        investment_ent=first_non_empty(normalized.get("investment")),
        price_ent=first_non_empty(normalized.get("price")),
        period_ent=period_ent,
        calc_mode_cls=calc_mode_cls,
        activity_cls=activity_cls,
        activity_cls_resolved=activity_cls,
        region_cls=region_cls,
        investment_cls=investment_cls,
        req_form_cls=req_form_cls,
        intent_cls=intent_cls,
        question=question,
    )

    # Fallback conservador: si activity_cls es specific y no hubo actividad
    # normalizada, intentar derivarla desde entidades crudas.
    if str(activity_cls or "").strip().lower() == "specific" and not ent.activity_ent:
        raw_activity = (
            _get_activity_from_dict(interpretation_root.get("entities"))
            or _get_activity_from_dict(classification_entities)
        )
        if raw_activity is None:
            for item in entities_state:
                raw_activity = _get_activity_from_dict(item)
                if raw_activity:
                    break

        if raw_activity:
            ent.activity_ent = normalize_component(raw_activity)
            logger.info(
                "[DATA_NODE] activity fallback from raw entities: raw=%s normalized=%s",
                raw_activity,
                ent.activity_ent,
            )

    # Si la "actividad específica" era sólo el verbo del pedido, la clase tampoco aplica.
    if (dropped_request_word or raw_activity_was_request_word(interpretation_root, classification_entities, entities_state)) \
            and not ent.activity_ent and str(activity_cls or "").strip().lower() == "specific":
        ent.activity_cls = "none"
        ent.activity_cls_resolved = "none"
        logger.info("[DATA_NODE] actividad 'specific' descartada: era sólo una palabra de pedido de gráfico")

    logger.info("[DATA_NODE] resolved entities (pre-rules)=%s", asdict(ent))

    return question, entities, ent


# ---------------------------------------------------------------------------
# Helpers para búsqueda en data_store
# ---------------------------------------------------------------------------

def _build_search_kwargs(ent: ResolvedEntities) -> Dict[str, Any]:
    """Construye los kwargs para ``search_output_payloads`` a partir de las entidades resueltas."""
    kwargs: Dict[str, Any] = {}

    if ent.indicator_ent:
        kwargs["indicator"] = ent.indicator_ent

    calc = str(ent.calc_mode_cls or "").strip().lower()
    if calc:
        kwargs["calc_mode"] = calc

    if ent.seasonality_ent:
        kwargs["seasonality"] = ent.seasonality_ent

    if ent.frequency_ent:
        kwargs["frequency"] = ent.frequency_ent

    if ent.price:
        kwargs["price"] = ent.price

    # has_activity / has_region / has_investment: 1 si cls es "general" o "specific", 0 si "none"
    act = str(ent.activity_cls or "").strip().lower()
    if act in ("general", "specific"):
        kwargs["has_activity"] = 1
    elif act == "none":
        kwargs["has_activity"] = 0

    # per cápita es un modificador del indicador, NO una actividad: los cuadros
    # de PIB per cápita (nacional y regional) no están desglosados por actividad
    # (has_activity=0). El clasificador puede etiquetar "per cápita" como span de
    # actividad (activity_cls=specific → has_activity=1), lo que impediría hacer
    # match con el cuadro regional per cápita (has_activity=0). Forzamos 0.
    if str(ent.indicator_ent or "").strip().lower() == "pib_per_capita":
        kwargs["has_activity"] = 0

    reg = str(ent.region_cls or "").strip().lower()
    if reg in ("general", "specific"):
        kwargs["has_region"] = 1
    elif reg == "none":
        kwargs["has_region"] = 0

    if ent.region_ent:
        kwargs["region"] = ent.region_ent

    inv = str(ent.investment_cls or "").strip().lower()
    if inv in ("general", "specific"):
        kwargs["has_investment"] = 1
    elif inv == "none":
        kwargs["has_investment"] = 0

    # Ahorro externo es un indicador propio (cuadro CCNN2018_M3), NO un componente
    # del Gasto del PIB. El clasificador lo tagea como investment (investment_cls=
    # specific → has_investment=1), lo que impediría el match con su cuadro
    # (has_investment=0). Forzamos 0, análogo al caso per cápita.
    # Además el indicador identifica unívocamente el cuadro y la serie solo existe
    # a precios corrientes; NO restringimos por price, porque Rule09 fija price=enc
    # por defecto en consultas bare ("ahorro externo del 1T2026") y dejaría la
    # búsqueda sin match contra el cuadro (price=co). Con price=co explícito ("a
    # precios corrientes") también matchea al no estar la clave en los kwargs.
    if str(ent.indicator_ent or "").strip().lower() in ("ahorro_externo", "ahorro_externo_pib"):
        kwargs["has_investment"] = 0
        kwargs.pop("price", None)

    if ent.hist is not None:
        kwargs["hist"] = ent.hist

    return kwargs


def _filter_series_by_entities(
    observations: Dict[str, Any],
    ent: ResolvedEntities,
) -> Dict[str, Any]:
    """Filtra series por restricciones resueltas (price/seasonality/calc_mode) cuando existan.

    Esto evita que el LLM seleccione una serie incompatible cuando un payload
    contiene múltiples variantes (por ejemplo, enc y co).
    """
    series = observations.get("series") or []
    if not isinstance(series, list) or not series:
        return observations

    # Filtro por región (selector fuerte, declarativo). Cuando un mismo payload
    # agrupa una serie por región (cuadro multi-región, p.ej. "PIB per cápita por
    # región"), nos quedamos solo con la serie de la región solicitada usando el
    # `classification_series.region` ya presente en el data_store — así el
    # target_series y la URL/idSerie apuntan a la región correcta. En cuadros de
    # una sola región (region a nivel de cuadro) las series no declaran region y
    # este filtro no aplica, por lo que no se pierde nada.
    region = str(ent.region_ent or "").strip().lower()
    if region:
        region_series = [
            s for s in series
            if str((s.get("classification_series") or {}).get("region") or "").strip().lower() == region
        ]
        if region_series and len(region_series) != len(series):
            observations = dict(observations)
            observations["series"] = region_series
            series = region_series
            logger.info(
                "[DATA_NODE] series filtered by region=%s kept=%d total=%d",
                region, len(region_series), len(observations.get("series", [])),
            )

    constraints: Dict[str, str] = {}
    price = str(ent.price or "").strip().lower()
    seasonality = str(ent.seasonality_ent or "").strip().lower()
    calc_mode = str(ent.calc_mode_cls or "").strip().lower()
    if price:
        constraints["price"] = price
    if seasonality:
        constraints["seasonality"] = seasonality
    if calc_mode:
        constraints["calc_mode"] = calc_mode

    if not constraints:
        return observations

    def _matches(series_item: Dict[str, Any]) -> bool:
        cls = series_item.get("classification_series") or {}
        if not isinstance(cls, dict):
            return True
        for key, expected in constraints.items():
            current = cls.get(key)
            # Regla estricta: si se pidió estacionalidad, la serie debe declararla
            # explícitamente para evitar mezclar SA/NsA por omisión de metadata.
            if key == "seasonality" and current is None:
                return False
            if current is None:
                continue
            if isinstance(current, list):
                normalized = {str(v).strip().lower() for v in current}
                if expected not in normalized:
                    return False
                continue
            if str(current).strip().lower() != expected:
                return False
        return True

    filtered = [s for s in series if _matches(s)]
    if not filtered:
        logger.info(
            "[DATA_NODE] series filter skipped (0 matches) constraints=%s total=%d",
            constraints,
            len(series),
        )
        return observations

    if len(filtered) == len(series):
        return observations

    cloned = dict(observations)
    cloned["series"] = filtered
    logger.info(
        "[DATA_NODE] series filtered by constraints=%s kept=%d total=%d",
        constraints,
        len(filtered),
        len(series),
    )
    return cloned


# ---------------------------------------------------------------------------
# Nodo principal
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Workspace de sesión (R3, CONTEXT_WORKSPACE_ENABLED)
# ---------------------------------------------------------------------------
_HISTORY_MARKERS_RE = re.compile(
    r"##(FOLLOWUP|CSV_DOWNLOAD|CHART)_START.*?(##(FOLLOWUP|CSV_DOWNLOAD|CHART)_END|$)", re.DOTALL
)


def _flag(name: str) -> bool:
    try:
        import config

        return bool(getattr(config, name, False))
    except Exception:  # pragma: no cover
        return False


def _context_workspace_enabled() -> bool:
    try:
        import config

        return bool(getattr(config, "CONTEXT_WORKSPACE_ENABLED", False))
    except Exception:  # pragma: no cover
        return False


_FREQ_FROM_WORKSPACE = {"M": "m", "T": "q", "A": "a"}


def _route_names_other_indicator(state: AgentState, workspace: Dict[str, Any]) -> bool:
    """La ruta híbrida sólo nombra series de un indicador distinto al del workspace (sin serie de la sesión)."""
    from orchestrator.classifier.hybrid import other_indicator_only

    series = ((state.get("hybrid") or {}).get("route") or {}).get("series") or []
    return other_indicator_only([s for s in series if isinstance(s, dict)], (workspace or {}).get("indicator"))


_MEASURE_TEXT = {
    "variacion_anual": "la VARIACIÓN respecto al mismo período del año anterior (%)",
    "variacion_periodo": "la VARIACIÓN respecto al período anterior (%)",
    "contribucion": "la CONTRIBUCIÓN en puntos porcentuales (pp)",
    "participacion": "la PARTICIPACIÓN en el PIB (% del PIB)",
}


def _workspace_measure_metric(ent: ResolvedEntities, observations: Any) -> Optional[str]:
    """Métrica respondida en el turno (resolve_measure) para que "grafícalo" grafique lo mismo (nivel → value)."""
    if not getattr(ent, "hybrid_active", False):
        return None
    try:
        from orchestrator.data.view import metric_exists_fn, resolve_measure

        return resolve_measure(ent, [{"tipo_calculo": ent.tipo_calculo}] if ent.tipo_calculo else [],
                               metric_exists_fn(observations)).metric
    except Exception:  # noqa: BLE001
        return None


def _measure_note(ent: ResolvedEntities, route_series: Any, observations: Any,
                  chart_turn: bool = False) -> Optional[str]:
    """Instrucción fija con la medida del turno (híbrido activo). El nivel sólo se informa si se pidió.

    En turnos de gráfico no se agrega: la métrica la fija la vista del turno y una orden de "responde con…" hacía
    que el modelo contestara en texto sin llamar a plot_series.
    """
    if not getattr(ent, "hybrid_active", False) or chart_turn:
        return None
    from orchestrator.data.view import metric_exists_fn, resolve_measure

    m = resolve_measure(ent, route_series or [], metric_exists_fn(observations))
    if m.is_level:
        return None
    return (f"MEDIDA DEL TURNO (obligatoria): responde con {_MEASURE_TEXT[m.tipo]}. NO informes el nivel "
            "(miles de millones de pesos) porque el usuario no lo pidió; puedes nombrar la valoración del cuadro "
            "sin dar la cifra de nivel.")


def _turn_level(ent: ResolvedEntities, route: Dict[str, Any], observations: Any) -> bool:
    """Con el híbrido activo, ¿la respuesta es un nivel? (resolve_measure, PLAN_MEDIDA_PAUTA)."""
    if not getattr(ent, "hybrid_active", False):
        return False
    from orchestrator.data.view import resolve_measure

    from orchestrator.data.view import metric_exists_fn

    # 'value' para nivel y para participación (el cuadro de % del PIB ya trae el porcentaje en value).
    m = resolve_measure(ent, route.get("series") or [], metric_exists_fn(observations))
    return m.is_level or m.tipo == "participacion"


def _graficar_modo(state: AgentState) -> Optional[str]:
    return ((state.get("hybrid") or {}).get("result") or {}).get("graficar_modo")


def _agregar_base_chart(state: AgentState) -> AgentState:
    """'Agrega el PIB al gráfico' sin gráfico activo (el turno anterior fue sólo texto): la base del gráfico son
    las series que se respondieron (PLAN_CORRECCIONES_QA_DIC A1). Se arma una spec mínima con ellas para que
    la precarga de la serie nueva y la conservación de las series activas funcionen igual que con gráfico."""
    if _graficar_modo(state) != "agregar" or not (state.get("context") or {}).get("reuse_workspace"):
        return state
    ws = state.get("workspace") or {}
    if not isinstance(ws, dict) or isinstance(ws.get("last_spec"), dict) or not ws.get("series_ids"):
        return state
    view = ws.get("view") if isinstance(ws.get("view"), dict) else {}
    from orchestrator.data.view import default_period_start

    freq = str(ws.get("frequency") or "").upper()[:1] or None
    from orchestrator.data._tools import _convert_period

    end = _convert_period(str(ws.get("period_end") or "")[:7], freq) if (freq and ws.get("period_end")) else None
    base = {"series": [{"series_id": str(x)} for x in (ws.get("series_ids") or [])[:4]],
            "frequency": freq, "metric": view.get("metric"), "_base_texto": True,
            "period_start": default_period_start(freq, end) if (freq and end) else None}
    logger.info("[DATA_NODE] agregar al gráfico sin gráfico activo: base=%s", [x["series_id"] for x in base["series"]])
    return {**state, "workspace": {**ws, "last_spec": base}}


def _drop_reuse_for_other_indicator(state: AgentState) -> AgentState:
    """Segunda barrera (PLAN_GRAFICO_INDICADOR_NUEVO): no reutilizar el cuadro activo si la ruta híbrida
    sólo trae series nombradas de OTRO indicador (p. ej. IMACEC con el PIB en el workspace). Si no, la
    alineación reemplazaba el indicador pedido por el del workspace y se respondía con el PIB."""
    ctx = state.get("context") or {}
    if not ctx.get("reuse_workspace"):
        return state
    if _graficar_modo(state) == "agregar":
        return state   # "agrega el PIB al gráfico": la serie nueva se suma a la de la sesión
    ws_ind = (state.get("workspace") or {}).get("indicator")
    if not _route_names_other_indicator(state, state.get("workspace") or {}):
        return state
    series = ((state.get("hybrid") or {}).get("route") or {}).get("series") or []
    logger.info("[DATA_NODE] workspace (%s) no se reutiliza: la consulta nombra otro indicador (%s)",
                ws_ind, ", ".join(str(s.get("indicador")) for s in series if isinstance(s, dict)))
    return {**state, "context": {**ctx, "reuse_workspace": False}}


def _align_entities_with_workspace(ent: ResolvedEntities, workspace: Dict[str, Any]) -> None:
    """Con workspace reutilizado, las entidades salen del workspace, no del clasificador.

    Para "graficame la serie anterior" el pipeline rellena indicador, período y estacionalidad por
    defecto (p. ej. imacec, último mes, serie original). Esos valores falsos llegaban al modelo como
    "CONTEXTO DE CLASIFICACION" y contradecían la serie activa.
    """
    if workspace.get("indicator"):
        ent.indicator_ent = str(workspace["indicator"]).lower()
    freq = _FREQ_FROM_WORKSPACE.get(str(workspace.get("frequency") or "").upper())
    if freq:
        ent.frequency_ent = freq
    ent.period_ent = []          # el rango lo decide la pregunta ("desde 2015"), no un default
    # PLAN_GRAFICO_CONTINUIDAD: el modo de cálculo del turno anterior (p. ej. contribución) manda sobre el
    # 'original' que rellena el normalizador; las reglas de default (CAT21 → yoy) no lo pisan.
    # Sólo si la pregunta no pidió un cálculo propio ("grafica la variación trimestral" manda).
    asked_calc = str(first_non_empty(ent.calc_mode_cls) or "").strip().lower()
    if workspace.get("calc_mode") and asked_calc in ("", "original", "none"):
        ent.calc_mode_cls = str(workspace["calc_mode"]).lower()
        ent.calc_mode_origin = "workspace"
    ent.seasonality_ent = None   # el cuadro ya está elegido
    ent.activity_ent = None
    ent.activity_cls = "none"
    ent.activity_cls_resolved = "none"


def _requested_frequency(state: AgentState) -> Optional[str]:
    """Frecuencia que PIDIÓ el usuario (M/T/A/D/S) o None.

    Híbrido: la frecuencia de la serie del clasificador. Sin híbrido: sólo el span ``frequency`` que BERT
    extrajo del texto (no la frecuencia que el normalizador rellena por defecto).
    """
    from orchestrator.classifier.hybrid import normalize_freq

    route = ((state.get("hybrid") or {}).get("route") or {})
    question = state.get("question")
    for item in route.get("series") or []:
        code = normalize_freq(item.get("frecuencia"))
        # QA dic-2: el clasificador a veces repite la frecuencia de la sesión o inventa una ("desde 2020" → A).
        # Sólo cuenta si la pregunta nombra esa frecuencia; si no, deciden las reglas del indicador.
        if code and (question is None or _names_frequency(question, code)):
            return code
    entities = getattr(state.get("classification"), "entities", None) or {}
    spans = entities.get("frequency") if isinstance(entities, dict) else None
    for span in spans or []:
        code = normalize_freq(span)
        if code and (question is None or _names_frequency(question, code)):
            return code
    return None


def _convert_period_range(start: Any, end: Any, freq: str) -> tuple:
    """Convierte el rango del gráfico activo a otra frecuencia ('2023-Q1' → '2023'; '2023' → '2023-Q1')."""
    def conv(value: Any, is_end: bool) -> Optional[str]:
        text = str(value or "").strip()
        if not text:
            return None
        year = text[:4]
        if not year.isdigit():
            return None
        if freq == "A":
            return year
        if freq == "T":
            return text if "-Q" in text else f"{year}-Q{4 if is_end else 1}"
        if freq == "M":
            return text if re.match(r"^\d{4}-\d{2}$", text) else f"{year}-{'12' if is_end else '01'}"
        return text
    return conv(start, False), conv(end, True)


def _sibling_cuadro_path(name: str, freq: str) -> Optional[Path]:
    """Mismo cuadro en otra frecuencia: el data_store guarda un archivo por frecuencia (…_T.json / …_A.json)."""
    if not re.search(r"_[MTA]\.json$", name):
        return None
    candidate = _DATA_STORE_DIR / re.sub(r"_[MTA]\.json$", f"_{freq}.json", name)
    return candidate if candidate.exists() else None


def _load_workspace_cuadro(state: AgentState) -> Optional[Dict[str, Any]]:
    """Si el intent node pidió reutilizar el workspace, carga ese cuadro del data_store.

    Retorna un ``match`` con la misma forma que ``search_output_payloads`` o None.
    Sólo acepta un nombre de archivo dentro de ``_DATA_STORE_DIR`` (sin rutas).
    """
    if not (state.get("context") or {}).get("reuse_workspace"):
        return None
    ws = state.get("workspace") or {}
    name = Path(str(ws.get("cuadro_file") or "")).name
    if not name.endswith(".json"):
        return None
    path = _DATA_STORE_DIR / name
    # Cambio de frecuencia en un seguimiento ("lo mismo pero anual"): mismo cuadro, archivo hermano.
    freq_switch = None
    freq_unavailable = None
    try:
        from orchestrator.classifier.hybrid import frequency_allowed, normalize_freq

        requested = _requested_frequency(state)
        current = normalize_freq(ws.get("frequency")) or normalize_freq(name.rsplit("_", 1)[-1].split(".")[0])
        reason = None
        if not requested and _yoy_chart_to_annual(state, ws, current):
            requested, reason = "A", "variacion_anual"
        if requested and current and requested != current and frequency_allowed(ws.get("indicator"), requested):
            sibling = _sibling_cuadro_path(name, requested)
            if sibling is not None:
                logger.info("[DATA_NODE] workspace: frecuencia %s -> %s (%s)", current, requested, sibling.name)
                path, freq_switch = sibling, (current, requested)
                if reason:
                    freq_switch = (current, requested, reason)
            else:
                freq_unavailable = (requested, current)
    except Exception:
        logger.debug("[DATA_NODE] no se pudo evaluar el cambio de frecuencia", exc_info=True)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("[DATA_NODE] workspace: no se pudo leer %s; se usa la búsqueda normal", path.name)
        return None
    if not isinstance(payload, dict) or not payload.get("series"):
        return None
    return {
        "payload": payload,
        "file_path": str(path),
        "cuadro_name": payload.get("cuadro_name"),
        "frequency": payload.get("frequency"),
        "_freq_switch": freq_switch,
        "_freq_unavailable": freq_unavailable,
    }


# Palabras que nombran la frecuencia del gráfico activo (tabla cerrada, comparación por palabra completa).
_ACTIVE_FREQ_WORDS = {"T": frozenset({"trimestral", "trimestrales", "trimestre", "trimestres", "trimestralmente"}),
                      "M": frozenset({"mensual", "mensuales", "mes", "meses", "mensualmente"}),
                      "A": frozenset({"anual", "anuales", "anualmente"}),
                      "D": frozenset({"diario", "diaria", "diarios", "diarias"}),
                      "S": frozenset({"semanal", "semanales"})}
# "variación anual" / "crecimiento anual" nombran la MEDIDA (respecto al mismo período del año anterior), no la
# frecuencia: la palabra que sigue a estas no cuenta como frecuencia.
_MEASURE_HEADS = frozenset({"variacion", "variaciones", "crecimiento", "tasa", "cambio"})


def _names_frequency(question: Any, freq: Optional[str]) -> bool:
    """True si la pregunta nombra la frecuencia ``freq`` (el clasificador repite la frecuencia de la serie de la
    sesión aunque el usuario no la diga: "grafícalo con variación anual" sobre un gráfico trimestral)."""
    import unicodedata

    plain = unicodedata.normalize("NFKD", str(question or "")).encode("ascii", "ignore").decode().lower()
    tokens = ["".join(ch for ch in w if ch.isalnum()) for w in plain.split()]
    wanted = _ACTIVE_FREQ_WORDS.get(str(freq or ""), frozenset())
    return any(tok in wanted and not (i and tokens[i - 1] in _MEASURE_HEADS) for i, tok in enumerate(tokens))


def _yoy_chart_to_annual(state: AgentState, ws: Dict[str, Any], current: Optional[str]) -> bool:
    """"Grafícalo con variación anual" sobre un gráfico que YA está en variación anual (trimestral o mensual):
    el usuario quiere el dato anual (PLAN_CORRECCIONES_QA_DIC2 C3, decisión de QA). Sólo con el tipo de cálculo
    verificado del clasificador, la métrica del gráfico activo y su frecuencia; sin frecuencia pedida."""
    if current not in ("T", "M") or not (state.get("hybrid") or {}).get("force_plot"):
        return False
    route_series = ((state.get("hybrid") or {}).get("route") or {}).get("series") or []
    if not any(isinstance(x, dict) and x.get("tipo_calculo") == "variacion_anual" for x in route_series):
        return False
    spec = ws.get("last_spec") if isinstance(ws.get("last_spec"), dict) else {}
    view = ws.get("view") if isinstance(ws.get("view"), dict) else {}
    return (spec.get("metric") or view.get("metric")) == "yoy_pct"


def _workspace_mismatch(reused: Optional[Dict[str, Any]], ent: ResolvedEntities,
                        inherited_calc: Optional[str]) -> Optional[str]:
    """Motivo por el que el cuadro del workspace NO sirve para lo que este turno resolvió, o None si sirve.

    PLAN_CORRECCIONES_QA_DIC2 C1. Cada cuadro declara en ``classification`` qué entrega (calc_mode, hist,
    price). Sólo se comparan las claves que fijó ESTE turno (el cálculo heredado del workspace no cuenta), con
    el mismo criterio que ``search_output_payloads``. Ej.: "qué actividad afectó al IMACEC" (contribución) sobre
    el cuadro del índice, o "el primer PIB" (histórico 1960, precios corrientes) sobre el PIB trimestral.
    """
    from orchestrator.data.catalog_data_search import _match_value

    if not isinstance(reused, dict):
        return None
    cls = reused.get("classification") or (reused.get("payload") or {}).get("classification") or {}
    if not isinstance(cls, dict) or not cls:
        return None
    wanted: Dict[str, Any] = {}
    calc = str(first_non_empty(ent.calc_mode_cls) or "").strip().lower()
    if calc and calc != str(inherited_calc or "").strip().lower():
        wanted["calc_mode"] = calc
    if ent.hist == 1:                       # sólo una regla lo fija (primer dato, serie histórica)
        wanted["hist"] = 1
        if ent.price:
            wanted["price"] = ent.price
    elif ent.price_ent and ent.price:       # precios pedidos explícitamente
        wanted["price"] = ent.price
    for key, value in wanted.items():
        have = cls.get(key)
        if key == "hist" and have is None:
            have = 0
        if have is None or not _match_value(have, value):
            return f"{key}={value} ∉ {have}"
    return None


def _restore_turn_entities(ent: ResolvedEntities, before: Optional[ResolvedEntities]) -> None:
    """Al descartar el workspace, devuelve lo que la alineación con él borró (estacionalidad, actividad,
    período) para que la búsqueda normal use las entidades de la pregunta."""
    if before is None:
        return
    if not ent.seasonality_ent and before.seasonality_ent:
        ent.seasonality_ent = before.seasonality_ent
    if not ent.activity_ent and before.activity_ent:
        ent.activity_ent = before.activity_ent
    if str(ent.activity_cls or "none") == "none" and str(before.activity_cls or "none") != "none":
        ent.activity_cls = before.activity_cls
        ent.activity_cls_resolved = before.activity_cls_resolved
    if not ent.period_ent and before.period_ent and ent.req_form_cls in ("point", "range"):
        ent.period_ent = before.period_ent


def _compact_history(history: Any, max_turns: int = 4, max_chars: int = 600) -> List[Dict[str, str]]:
    """Últimos turnos sin marcadores (CSV/FOLLOWUP/CHART) y truncados, para el LLM."""
    out: List[Dict[str, str]] = []
    if not isinstance(history, list):
        return out
    for item in history[-max_turns:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "")
        content = _HISTORY_MARKERS_RE.sub("", str(item.get("content") or "")).strip()
        if role in ("user", "assistant") and content:
            out.append({"role": role, "content": content[:max_chars]})
    return out


_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
          "noviembre", "diciembre"]


def _period_end(period: str) -> Optional["date"]:
    """'2026-09' / '2026-Q3' / '2025' → último día del período."""
    import calendar as _cal
    from datetime import date

    text = str(period or "")
    try:
        year = int(text[:4])
        if "-Q" in text:
            q = int(text.split("-Q")[1])
            month = q * 3
            return date(year, month, _cal.monthrange(year, month)[1])
        if len(text) >= 7 and text[4] == "-":
            month = int(text[5:7])
            return date(year, month, _cal.monthrange(year, month)[1])
        return date(year, 12, 31)
    except (ValueError, IndexError):
        return None


def _unpublished_note(ent: ResolvedEntities, observations: Dict[str, Any], indicator: Any) -> Optional[str]:
    """Si se pide un período posterior al último publicado: decirlo primero, la fecha del calendario y el último dato."""
    from datetime import date

    periods = [p for p in (ent.period_ent or []) if p]
    if not periods:
        return None
    try:
        start = date.fromisoformat(str(periods[0])[:10])
    except ValueError:
        return None
    from orchestrator.classifier.hybrid import indicator_family, normalize_freq

    freq = normalize_freq(first_non_empty(ent.frequency_ent)) or normalize_freq(observations.get("frequency")) or "M"
    from orchestrator.data._tools import answer_series_ids

    _answer = set(answer_series_ids(observations.get("series") or []))
    series = next((x for x in observations.get("series") or [] if isinstance(x, dict)
                   and (not _answer or str(x.get("series_id")) in _answer)), None)
    block = ((series or {}).get("data") or {}).get(freq) or {}
    records = block.get("records") or []
    if not records:
        return None
    last = str(records[-1].get("period") or "")
    last_end = _period_end(last)
    if not last_end or start <= last_end:
        return None
    family = indicator_family(indicator) or indicator_family(observations.get("cuadro_name"))
    label = f"{_MESES[start.month - 1]} de {start.year}" if freq == "M" else (
        f"{(start.month - 1) // 3 + 1}° trimestre de {start.year}" if freq == "T" else str(start.year))
    fecha = None
    try:
        from orchestrator.calendar import load

        pubs = {"imacec": ("imacec",), "pib": ("pib_trimestral", "cuentas_nacionales")}.get(family or "", ())
        if family == "pib" and (ent.region_ent or str(getattr(ent, "region_cls", "") or "") in ("general", "specific")):
            pubs = ("pib_regional",)   # el PIB regional tiene su propio calendario
        key_m = _MESES[start.month - 1]
        for e in load()["entradas"]:
            if e.get("publicacion") not in pubs:
                continue
            ref = f"{e.get('periodo_referencia', '')} {e.get('titulo', '')}".lower()
            if (freq == "M" and key_m in ref and str(start.year) in ref) or \
                    (freq != "M" and str(start.year) in ref and f"{(start.month - 1) // 3 + 1}" in ref):
                fecha = e.get("fecha_publicacion")
                break
    except Exception:  # noqa: BLE001
        logger.debug("[DATA_NODE] calendario no disponible para período no publicado", exc_info=True)
    fecha_txt = ""
    if fecha:
        try:
            _f = date.fromisoformat(fecha)
            # Una fecha ya pasada no es "se publicará" (calendario desactualizado): no se cita.
            fecha_txt = _f.strftime("%d-%m-%Y") if _f >= date.today() else ""
        except ValueError:
            fecha_txt = fecha
    name = {"imacec": "El IMACEC", "pib": "El PIB"}.get(family or "", "El dato")
    first = f"{name} de {label} aún no se publica" + (
        f"; según el calendario de publicaciones, se publicará el {fecha_txt}." if fecha_txt else ".")
    return (
        f"PERÍODO NO PUBLICADO: el usuario pidió {label}, pero el último dato publicado es {last}. Tu PRIMERA frase debe "
        f"ser exactamente: «{first}» Esta frase REEMPLAZA a la frase estándar 'Los datos de … aún no han sido "
        f"publicados…': no la escribas además. Luego entrega el último dato disponible ({last}) con la métrica habitual. "
        f"No presentes {last} como si fuera {label}."
    )


def _period_label(period: str) -> str:
    text = str(period or "")
    try:
        if "-Q" in text:
            return f"{text.split('-Q')[1]}° trimestre de {text[:4]}"
        if len(text) >= 7 and text[4] == "-":
            return f"{_MESES[int(text[5:7]) - 1]} de {text[:4]}"
    except (ValueError, IndexError):
        pass
    return text


def _period_start(period: str) -> Optional[str]:
    text = str(period or "")
    try:
        if "-Q" in text:
            return f"{text[:4]}-{(int(text.split('-Q')[1]) - 1) * 3 + 1:02d}-01"
        if len(text) >= 7 and text[4] == "-":
            return f"{text[:7]}-01"
        return f"{text[:4]}-01-01"
    except (ValueError, IndexError):
        return None


def _snap_latest_period(ent: ResolvedEntities, observations: Dict[str, Any]) -> Optional[str]:
    """``periodo_tipo=ultimo`` (clasificador): el período es el último PUBLICADO del cuadro, no el del calendario.

    PLAN_CORRECCIONES_QA_DIC A3/A7: "IMACEC del último mes" con hoy en noviembre resolvía octubre (no publicado)
    y "la región que menos creció el último trimestre" el 3T nacional, con las regiones en el 2T. Devuelve la nota
    para el redactor o None si no aplica.
    """
    if getattr(ent, "periodo_tipo", None) != "ultimo" or not isinstance(observations, dict):
        return None
    try:
        from orchestrator.classifier.hybrid import normalize_freq
        from orchestrator.data._tools import published_last_period

        freq = normalize_freq(first_non_empty(ent.frequency_ent)) or normalize_freq(observations.get("frequency"))
        last = published_last_period(observations, freq)
        end = _period_end(last) if last else None
        start = _period_start(last) if last else None
        if not (last and end and start):
            return None
        ent.period_ent = [start, end.isoformat()]
        ent.req_form_cls = "latest"
        logger.info("[DATA_NODE] último período publicado del cuadro: %s (freq=%s)", last, freq)
        return (f"ÚLTIMO DATO PUBLICADO: el usuario pidió el último período; el último dato publicado de las series "
                f"consultadas es {_period_label(last)} ({last}). Responde con ese período, en la primera frase. No "
                f"digas que otro período 'aún no se publica' ni uses un período posterior.")
    except Exception:  # noqa: BLE001
        logger.debug("[DATA_NODE] último período publicado no resuelto", exc_info=True)
        return None


def _premise_note(route_series: Any, observations: Dict[str, Any], ent: ResolvedEntities) -> Optional[str]:
    """La pregunta supone un alza/caída (``direccion_supuesta`` verificada) y el dato dice lo contrario.

    PLAN_CORRECCIONES_QA_DIC2 C2: "qué actividad afectó al aumento del IMACEC" con el IMACEC cayendo 1,7%. El
    signo sale de la serie total del cuadro (nivel 'total' por código), en el período respondido; en un cuadro
    de contribuciones el total ya es la variación anual, en otro se usa ``yoy_pct``. Sin regex.
    """
    direccion = next((x.get("direccion_supuesta") for x in route_series or []
                      if isinstance(x, dict) and x.get("direccion_supuesta")), None)
    if direccion not in ("alza", "baja") or not isinstance(observations, dict):
        return None
    from orchestrator.classifier.hybrid import normalize_freq
    from orchestrator.data._tools import _convert_period, _series_records, series_levels

    series_list = [x for x in observations.get("series") or [] if isinstance(x, dict)]
    # Total del cuadro por código (…EP18.Z.Z… / …2018.Z.Z…: sin grupo ni subgrupo); si no, por niveles.
    total = next((x for x in series_list if str(x.get("series_id") or "").split(".")[6:8] == ["Z", "Z"]), None)
    if total is None:
        levels = series_levels(series_list)
        total = next((x for x in series_list if levels.get(x.get("series_id")) == "total"), None)
    freq = normalize_freq(first_non_empty(ent.frequency_ent)) or normalize_freq(observations.get("frequency"))
    if total is None or not freq:
        return None
    contrib = bool(total.get("is_contribution")) or (observations.get("classification") or {}).get("calc_mode") == "contribution"
    key = "value" if contrib else "yoy_pct"
    records = [r for r in _series_records(total, freq) if r.get(key) is not None and r.get("period")]
    if not records:
        return None
    wanted = _convert_period(ent.period_ent[0], freq) if ent.period_ent and ent.req_form_cls == "point" else None
    rec = next((r for r in records if r.get("period") == wanted), None) if wanted else records[-1]
    if rec is None:
        return None
    value = float(rec[key])
    if (direccion == "alza" and value >= 0) or (direccion == "baja" and value <= 0):
        return None
    name = str(total.get("short_title") or first_non_empty(ent.indicator_ent) or "el indicador")
    cambio = "cayó" if value < 0 else "creció"
    supuesto = "un aumento" if direccion == "alza" else "una caída"
    real = "caída" if value < 0 else "alza"
    pct = f"{abs(value):.1f}".replace(".", ",")
    logger.info("[DATA_NODE] premisa contradicha: supone %s y %s %s %s%% (%s)", direccion, name, cambio, pct, rec["period"])
    return (f"PREMISA DE LA PREGUNTA: el usuario supone {supuesto}, pero en {_period_label(str(rec['period']))} el "
            f"{name} {cambio} {pct}% respecto al mismo período del año anterior. Dilo en la primera frase (sin "
            f"repetir la premisa como cierta) y explica qué actividades incidieron en la {real}.")


def _tag_series_cuadro(observations: Dict[str, Any], file_path: Any) -> Dict[str, Any]:
    """Copia superficial del payload con cada serie etiquetada con su archivo de cuadro.

    No muta el payload del data_store (puede venir de caché). La etiqueta ``_cuadro_file`` permite cargar
    la misma serie en otra frecuencia (archivo hermano) y recordar de qué cuadro viene cada serie del gráfico.
    """
    name = Path(str(file_path or "")).name
    obs = dict(observations)
    obs["series"] = [
        ({**x, "_cuadro_file": x.get("_cuadro_file") or name} if isinstance(x, dict) else x)
        for x in observations.get("series") or []
    ]
    return obs


def _extra_view_series(previous_ws: Dict[str, Any], present_ids: Any, freq_switch: Any) -> List[Dict[str, Any]]:
    """Series del gráfico activo que NO están en el payload del turno (PLAN_AJUSTES_3 §2.4 / AJUSTES_4 §2.1).

    Fuente: ``workspace.view.series`` (cuadro por serie). En sesiones anteriores a la vista, ``cuadro_file`` +
    ``series_ids`` del workspace. Con cambio de frecuencia se lee el archivo hermano.
    """
    present = {str(x) for x in present_ids or []}
    view = previous_ws.get("view") if isinstance(previous_ws.get("view"), dict) else {}
    items = [x for x in view.get("series") or [] if isinstance(x, dict)]
    if not items and previous_ws.get("cuadro_file"):
        items = [{"series_id": sid, "cuadro_file": previous_ws.get("cuadro_file")} for sid in previous_ws.get("series_ids") or []]
    wanted: Dict[str, List[str]] = {}
    for item in items:
        sid = str(item.get("series_id") or "")
        name = Path(str(item.get("cuadro_file") or "")).name
        if sid and sid not in present and name.endswith(".json"):
            wanted.setdefault(name, []).append(sid)
    out: List[Dict[str, Any]] = []
    for name, ids in wanted.items():
        path = _DATA_STORE_DIR / name
        if freq_switch:
            sibling = _sibling_cuadro_path(name, freq_switch[1])
            path = sibling or path
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("[DATA_NODE] vista: no se pudo leer %s", path.name)
            continue
        for x in payload.get("series") or []:
            if isinstance(x, dict) and str(x.get("series_id")) in ids:
                out.append({**x, "_cuadro_file": path.name, "_active_chart": True,
                            "cuadro_name": x.get("cuadro_name") or payload.get("cuadro_name"),
                            "source_url": x.get("source_url") or payload.get("source_url")})
    return out


def _chart_turn_requested(state: AgentState, question: str) -> bool:
    """¿El turno pide graficar? Híbrido: ``graficar``. Sin híbrido: el mismo respaldo que ya usa response.py."""
    hybrid = state.get("hybrid") or {}
    if hybrid.get("route"):
        return bool(hybrid.get("force_plot") or (hybrid.get("result") or {}).get("graficar"))
    try:
        from orchestrator.data.response import _CHART_REQUEST_RE, _CHART_UPDATE_RE

        return bool(_CHART_REQUEST_RE.search(question or "") or _CHART_UPDATE_RE.search(question or ""))
    except Exception:  # pragma: no cover
        return False


def _preload_other_cuadro_series(state: AgentState, previous_ws: Dict[str, Any], reused: Any,
                                 observations: Dict[str, Any], finder: Callable[[Dict[str, Any]], Any]) -> List[Dict[str, Any]]:
    """Modo "actualizar" del clasificador con una serie de OTRO indicador (p. ej. PIB sobre un gráfico del IMACEC).

    Se precarga en paralelo antes del LLM (búsqueda normal, sin LLM ni regex): el gráfico no depende de que
    el modelo decida llamar ``buscar_serie``. Series del mismo indicador (IMACEC no minero) ya están en el
    cuadro activo y no se precargan.
    """
    from orchestrator.classifier.hybrid import indicator_family

    hybrid = state.get("hybrid") or {}
    if reused is None or (hybrid.get("result") or {}).get("graficar_modo") not in ("actualizar", "agregar"):
        return []
    if not isinstance(previous_ws.get("last_spec"), dict):
        return []
    ws_family = indicator_family(previous_ws.get("indicator"))
    present = {indicator_family(x.get("short_title") or x.get("title") or "") for x in observations.get("series") or []
               if isinstance(x, dict)}
    wanted = []
    for item in (hybrid.get("route") or {}).get("series") or []:
        if not isinstance(item, dict) or item.get("referencia_sesion"):
            continue
        fam = indicator_family(item.get("indicador"))
        if fam and fam != ws_family and fam not in present:
            wanted.append(item)
    if not wanted:
        return []
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=min(4, len(wanted))) as pool:
        prepared = list(pool.map(lambda it: finder(dict(it)), wanted))
    out: List[Dict[str, Any]] = []
    have = {str(x.get("series_id")) for x in observations.get("series") or [] if isinstance(x, dict)}
    new_list = list(observations.get("series") or [])
    for item, prep in zip(wanted, prepared):
        if not prep:
            continue
        obs = prep.get("obs") or {}
        first = next((x for x in obs.get("series") or [] if isinstance(x, dict) and x.get("series_id")), None)
        if not first:
            continue
        name = Path(str((prep.get("match") or {}).get("file_path") or "")).name
        tagged = {**first, "_cuadro_file": first.get("_cuadro_file") or name,
                  "cuadro_name": first.get("cuadro_name") or obs.get("cuadro_name"),
                  "source_url": first.get("source_url") or obs.get("source_url")}
        if tagged["series_id"] not in have:
            new_list.append(tagged)
            have.add(tagged["series_id"])
        out.append({"series_id": tagged["series_id"], "label": prep.get("label") or item.get("indicador")})
    observations["series"] = new_list
    if out:
        logger.info("[DATA_NODE] gráfico: series precargadas de otro cuadro %s", [x["series_id"] for x in out])
    return out


def _build_workspace(
    *,
    match: Dict[str, Any],
    observations: Dict[str, Any],
    ent: ResolvedEntities,
    previous: Dict[str, Any],
    last_chart: Optional[Dict[str, Any]],
    series_hint: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    spec = (last_chart or {}).get("spec") if isinstance(last_chart, dict) else None
    spec = spec if isinstance(spec, dict) else None
    series_ids: List[str] = []
    if spec:
        series_ids = [str(s.get("series_id")) for s in spec.get("series") or [] if isinstance(s, dict) and s.get("series_id")]
    if not series_ids and series_hint and series_hint.get("series_ids"):
        # Todas las series que respondieron el turno (p. ej. el ranking de actividades), no sólo la última.
        series_ids = [str(x) for x in series_hint["series_ids"] if x][:16]
    if not series_ids and series_hint and series_hint.get("series_id"):
        series_ids = [str(series_hint["series_id"])]
    if not series_ids and previous.get("series_ids"):
        series_ids = list(previous["series_ids"])
    if not series_ids:
        first = next((s for s in observations.get("series") or [] if isinstance(s, dict)), None)
        if first and first.get("series_id"):
            series_ids = [str(first["series_id"])]
    frequency = (spec or {}).get("frequency") or (series_hint or {}).get("frequency") or observations.get("frequency")
    indicator = first_non_empty(ent.indicator_ent) or previous.get("indicator")
    calc_mode = str(first_non_empty(ent.calc_mode_cls) or "").lower() or None
    # Métrica realmente usada en el turno: gráfico > herramientas del modelo > cuadro de contribución/participación.
    metric = (spec or {}).get("metric") or (series_hint or {}).get("metric") \
        or ("value" if calc_mode in ("contribution", "share") else None) \
        or _workspace_measure_metric(ent, observations)
    return {
        "cuadro_file": Path(str(match.get("file_path") or "")).name,
        "calc_mode": calc_mode or previous.get("calc_mode"),
        "cuadro_name": observations.get("cuadro_name"),
        "frequency": str(frequency or "").upper() or None,
        "indicator": str(indicator).lower() if indicator else None,
        "series_ids": series_ids,
        # Período: el del gráfico > el que realmente consultó el modelo > el turno anterior
        "period_start": (spec or {}).get("period_start") or (series_hint or {}).get("period_start") or previous.get("period_start"),
        "period_end": (spec or {}).get("period_end") or (series_hint or {}).get("period_end") or previous.get("period_end"),
        "source_url": observations.get("source_url", ""),
        "last_spec": spec or previous.get("last_spec"),
        "view": _workspace_view(spec, last_chart, observations, match, series_ids, frequency, previous, metric),
    }


def _workspace_view(spec, last_chart, observations, match, series_ids, frequency, previous,
                    metric: Optional[str] = None) -> Dict[str, Any]:
    """Vista guardada en el workspace: métrica, frecuencia y el cuadro de CADA serie del gráfico."""
    if not spec:
        prev_view = previous.get("view") if isinstance(previous.get("view"), dict) else None
        if prev_view and set(map(str, prev_view.get("series_ids") or [])) == set(series_ids) \
                and (not metric or prev_view.get("metric") == metric):
            return prev_view
    by_id = {str(x.get("series_id")): x for x in observations.get("series") or [] if isinstance(x, dict)}
    sources = {str(x.get("series_id")): x for x in ((last_chart or {}).get("sources") or []) if isinstance(x, dict)}
    primary = Path(str(match.get("file_path") or "")).name
    series = []
    for sid in series_ids:
        found = by_id.get(sid) or {}
        src = sources.get(sid) or {}
        series.append({
            "series_id": sid,
            "cuadro_file": found.get("_cuadro_file") or primary,
            "cuadro_name": src.get("cuadro_name") or found.get("cuadro_name") or observations.get("cuadro_name"),
            "source_url": src.get("source_url") or found.get("source_url") or observations.get("source_url", ""),
        })
    return {
        "metric": (spec or {}).get("metric") or metric or (previous.get("view") or {}).get("metric"),
        "frequency": str(frequency or "").upper() or None,
        "series_ids": list(series_ids),
        "series": series,
    }


def make_data_node(memory_adapter: Any):
    """Fábrica del nodo DATA. Retorna la función ``data_node`` que se registra
    en el grafo de LangGraph.

    Args:
        memory_adapter: adaptador de memoria (reservado para uso futuro).
    """
    def data_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
        state = _drop_reuse_for_other_indicator(state)
        state = _agregar_base_chart(state)
        # 1. Extraer entidades
        with debug_timing.phase("data.extract_entities"):
            question, entities, ent = _extract_entities_from_state(state)

        # Frecuencia que no existe para el indicador ("PIB mensual", "PIB diario"): respuesta fija, sin buscar
        # otro cuadro ni tocar el gráfico activo.
        requested_freq: Optional[str] = None
        try:
            from orchestrator.classifier.hybrid import frequency_allowed, unsupported_message

            asked = requested_freq = _requested_frequency(state)
            ws_ind = (state.get("workspace") or {}).get("indicator") if (state.get("context") or {}).get("reuse_workspace") else None
            # Cada serie se valida contra SU indicador: "agrégale el IMACEC no minero" (mensual) sobre un gráfico
            # del PIB no es "PIB mensual". Las series de la sesión usan el indicador del workspace.
            checks = []
            for item in ((state.get("hybrid") or {}).get("route") or {}).get("series") or []:
                if isinstance(item, dict) and item.get("frecuencia"):
                    ind = (ws_ind or item.get("indicador")) if item.get("referencia_sesion") else item.get("indicador")
                    checks.append((ind or ent.indicator_ent, item.get("frecuencia")))
            if not checks and asked:
                checks.append((ws_ind or ent.indicator_ent, asked))
            for indicator_for_check, freq_for_check in checks:
                if not frequency_allowed(indicator_for_check, freq_for_check):
                    text = unsupported_message(indicator_for_check, freq_for_check)
                    _emit_stream_chunk(text, writer)
                    return {"output": text, "entities": entities}
            # Frecuencia pedida y válida ("IMACEC trimestral"): manda sobre la que el normalizador rellenó.
            if asked in _FREQ_FROM_WORKSPACE and not (state.get("context") or {}).get("reuse_workspace"):
                ent.frequency_ent = _FREQ_FROM_WORKSPACE[asked]
        except Exception:
            logger.debug("[DATA_NODE] validación de frecuencia omitida", exc_info=True)
        # QA dic-2: gráfico NUEVO del PIB sin frecuencia nombrada → trimestral (llega al último trimestre publicado;
        # A6). El normalizador ponía anual a un rango de años ("desde 2020") y el clasificador alternaba T/A.
        if requested_freq is None and (state.get("hybrid") or {}).get("force_plot") \
                and not (state.get("context") or {}).get("reuse_workspace") \
                and str(first_non_empty(ent.indicator_ent) or "").lower() == "pib" \
                and getattr(ent, "periodo_tipo", None) != "primero":
            ent.frequency_ent = "q"

        # R3: con el workspace reutilizado las entidades se alinean con él antes de las reglas
        _ent_before_ws: Optional[ResolvedEntities] = None
        if _context_workspace_enabled() and (state.get("context") or {}).get("reuse_workspace"):
            _ent_before_ws = replace(ent)
            _align_entities_with_workspace(ent, state.get("workspace") or {})

        # PLAN_MEDIDA_PAUTA: el tipo de cálculo pedido (verificado contra la pregunta) fija calc_mode ANTES de las
        # reglas, para que elija el cuadro; las reglas de default (yoy) no lo reemplazan.
        _route_series = ((state.get("hybrid") or {}).get("route") or {}).get("series") or []
        ent.hybrid_active = bool((state.get("hybrid") or {}).get("route"))
        try:
            from orchestrator.data.view import apply_hybrid_calc, hybrid_tipo

            from orchestrator.data.view import apply_hybrid_period

            if apply_hybrid_period(ent, _route_series):
                logger.info("[DATA_NODE] periodo_tipo=%s (clasificador) → req_form=%s", ent.periodo_tipo, ent.req_form_cls)
            ent.tipo_calculo = hybrid_tipo(_route_series)
            if apply_hybrid_calc(ent, _route_series):
                logger.info("[DATA_NODE] tipo_calculo=%s (clasificador, evidencia=%r) → calc_mode=%s", ent.tipo_calculo,
                            next((x.get("tipo_calculo_evidencia") for x in _route_series
                                  if isinstance(x, dict) and x.get("tipo_calculo")), None), ent.calc_mode_cls)
        except Exception:
            logger.warning("[DATA_NODE] tipo de cálculo del clasificador no aplicado", exc_info=True)

        # 2. Aplicar reglas de negocio
        _inherited_calc = ent.calc_mode_cls if getattr(ent, "calc_mode_origin", None) == "workspace" else None
        with debug_timing.phase("data.business_rules"):
            apply_business_rules(ent)
        if _inherited_calc and ent.calc_mode_cls != _inherited_calc:
            # Las reglas de default no reemplazan el modo de cálculo heredado del turno anterior.
            logger.info("[DATA_NODE] calc_mode heredado del workspace (%s) se mantiene sobre %s",
                        _inherited_calc, ent.calc_mode_cls)
            ent.calc_mode_cls = _inherited_calc
        # "Medido en pesos / monto / nivel" (clasificador: medida=value) manda sobre contribución o participación
        # que BERT infiere de "aportó" (PLAN_QA_V3, pregunta 25).
        _hseries = ((state.get("hybrid") or {}).get("route") or {}).get("series") or []
        if any(isinstance(x, dict) and x.get("medida") == "value" for x in _hseries) \
                and str(first_non_empty(ent.calc_mode_cls) or "").lower() in ("contribution", "share"):
            ent.calc_mode_cls = "original"
            logger.info("[DATA_NODE] medida=value del clasificador: calc_mode contribución/participación -> original")
        # Rule03 fuerza el IMACEC a mensual; si el usuario PIDIÓ trimestral o anual (frecuencia explícita y válida:
        # el data_store tiene IMACEC _T y _A), se respeta lo pedido. Sin pedido explícito, Rule03 sigue igual.
        if requested_freq in ("T", "A") and str(ent.indicator_ent or "").lower() == "imacec" \
                and not (state.get("context") or {}).get("reuse_workspace"):
            ent.frequency_ent = _FREQ_FROM_WORKSPACE[requested_freq]
        logger.info("[DATA_NODE] resolved entities (post-rules)=%s", asdict(ent))
        logger.info("[DATA_NODE] indicator=%s freq=%s activity=%s req_form=%s",
                    ent.indicator_ent, ent.frequency_ent, ent.activity_ent, ent.req_form_cls)

        # 3. Buscar payload en data_store con search_output_payloads
        #    (R3: o reutilizar el cuadro del turno anterior si el intent node lo pidió).
        workspace_enabled = _context_workspace_enabled()
        previous_ws: Dict[str, Any] = dict(state.get("workspace") or {}) if workspace_enabled else {}
        reused = _load_workspace_cuadro(state) if workspace_enabled else None
        # C1 (QA dic-2): el cuadro de la sesión se reutiliza sólo si sirve para lo que este turno resolvió.
        # Al agregar series a un gráfico la base se mantiene: la serie nueva se carga de su propio cuadro.
        if reused is not None and _graficar_modo(state) != "agregar":
            why = _workspace_mismatch(reused, ent, _inherited_calc)
            if why:
                logger.info("[DATA_NODE] workspace no sirve (%s): cuadro=%s; se busca el cuadro del turno",
                            why, reused.get("cuadro_name"))
                reused = None
                previous_ws = {}
                _restore_turn_entities(ent, _ent_before_ws)
                state = {**state, "context": {**(state.get("context") or {}), "reuse_workspace": False}}
        # Multiserie consolidada (clasificador híbrido): cuadros ya fusionados por el nodo hybrid.
        merged_obs = state.get("_hybrid_observations")
        if isinstance(merged_obs, dict) and merged_obs.get("series"):
            reused = {"payload": merged_obs, "file_path": merged_obs.get("_primary_file") or "multi.json",
                      "cuadro_name": merged_obs.get("cuadro_name"), "frequency": merged_obs.get("frequency"),
                      "classification": merged_obs.get("classification") or {}}
        search_kwargs = _build_search_kwargs(ent)
        freq_note = None
        if reused is not None and reused.get("_freq_switch"):
            old_f, new_f = reused["_freq_switch"][:2]
            _yoy_annual = len(reused["_freq_switch"]) > 2
            if _yoy_annual:
                requested_freq = new_f   # la vista del turno usa la frecuencia nueva, como si se hubiera pedido
            try:
                from orchestrator.runtime import emit_substage
            except ImportError:  # progreso opcional (PLAN_AJUSTES_3 §2.1)
                def emit_substage(*_a, **_k):
                    return None

            _fname = {"M": "mensual", "T": "trimestral", "A": "anual"}.get(new_f, new_f)
            emit_substage("data.freq", f"Cargando el cuadro {_fname}", "start", writer, icon="freq")
            emit_substage("data.freq", f"Cargando el cuadro {_fname}", "end", writer, icon="freq", ok=True)
            ent.frequency_ent = _FREQ_FROM_WORKSPACE.get(new_f, ent.frequency_ent)
            names = {"M": "mensual", "T": "trimestral", "A": "anual"}
            keep = [str(x) for x in (previous_ws.get("series_ids") or [])]
            # Determinista: el cuadro hermano se acota a las MISMAS series del workspace (mismo ajuste estacional
            # y precios). Sin esto el LLM podía tomar otra serie con el mismo título (original vs desestacionalizada).
            sib_series = reused["payload"].get("series") or []
            kept = [x for x in sib_series if str(x.get("series_id")) in keep]
            if kept:
                reused = dict(reused)
                reused["payload"] = {**reused["payload"], "series": kept}
            spec = previous_ws.get("last_spec") or {}
            rango = _convert_period_range(spec.get("period_start"), spec.get("period_end"), new_f)
            freq_note = (
                (f"El gráfico activo ya estaba en variación anual ({names.get(old_f, old_f)}, respecto al mismo período "
                 "del año anterior); al pedir 'variación anual' se muestra la serie ANUAL (variación del año "
                 "completo, sólo años con todos sus datos). Dilo en una frase. " if _yoy_annual else "")
                + f"El usuario pidió la misma serie en frecuencia {names.get(new_f, new_f)}: el cuadro cargado ahora es el "
                f"{names.get(new_f, new_f)} y contiene sólo las series del gráfico activo. Usa frequency='{new_f}' en "
                "get_series_data y plot_series, la misma métrica del gráfico activo"
                + (f" y el rango period_start='{rango[0]}'" + (f", period_end='{rango[1]}'" if rango[1] else "") if rango[0] else "")
                + "."
            )
        elif reused is not None and reused.get("_freq_unavailable"):
            asked_f, cur_f = reused["_freq_unavailable"]
            names = {"M": "mensual", "T": "trimestral", "A": "anual"}
            freq_note = (
                f"El usuario pidió frecuencia {names.get(asked_f, asked_f)}, pero esta serie sólo está disponible en "
                f"frecuencia {names.get(cur_f, cur_f)}. Dilo claramente y ofrece la frecuencia disponible."
            )
        if reused is not None:
            logger.info("[DATA_NODE] workspace reutilizado: cuadro=%s series=%s",
                        reused.get("cuadro_name"), previous_ws.get("series_ids"))
            matches = [reused]
        else:
            logger.info("[DATA_NODE] search_output_payloads kwargs=%s", search_kwargs)
            try:
                with debug_timing.phase("data.search_data_store"):
                    matches = search_output_payloads(
                        str(_DATA_STORE_DIR), **search_kwargs
                    )
            except FileNotFoundError:
                logger.warning("[DATA_NODE] data_store directory not found: %s", _DATA_STORE_DIR)
                matches = []

        logger.info("[DATA_NODE] search_output_payloads found %d matches", len(matches))
        if debug_timing.active() is not None:
            debug_timing.note("data.search_kwargs", search_kwargs)
            debug_timing.note("data.cuadro", {
                "cuadro_name": matches[0].get("cuadro_name") if matches else None,
                "file": Path(matches[0]["file_path"]).name if matches else None,
                "frequency": matches[0].get("frequency") if matches else None,
                "total_matches": len(matches),
                "matches": [
                    {"cuadro_name": m.get("cuadro_name"), "file": Path(m["file_path"]).name,
                     "frequency": m.get("frequency")}
                    for m in matches[:15]
                ],
            })

        if not matches:
            return handle_no_series(
                question=question,
                entities=entities,
                ent=ent,
                writer=writer,
                emit_fn=_emit_stream_chunk,
                first_non_empty_fn=first_non_empty,
            )

        # El payload completo del data_store ES las observations
        observations = matches[0]["payload"]
        with debug_timing.phase("data.filter_series"):
            # Al reutilizar el workspace se pasa el cuadro completo: el LLM recibe la
            # serie activa por instrucción y puede comparar con otras del mismo cuadro.
            if reused is None:
                observations = _filter_series_by_entities(observations, ent)
        # Copia con cada serie etiquetada con su cuadro (no se muta el payload del data_store).
        observations = _tag_series_cuadro(observations, matches[0].get("file_path"))
        # Gráfico activo: sus series quedan disponibles en el turno aunque el cuadro nuevo sea otro
        # (p. ej. "grafica el PIB" con un gráfico del IMACEC), con el híbrido activo o apagado.
        active_loaded = False
        if workspace_enabled and isinstance(previous_ws.get("last_spec"), dict) \
                and not (isinstance(merged_obs, dict) and merged_obs.get("series")) \
                and (reused is not None or _chart_turn_requested(state, question)) \
                and not _route_names_other_indicator(state, previous_ws):
            present = [x.get("series_id") for x in observations.get("series") or [] if isinstance(x, dict)]
            extra = _extra_view_series(previous_ws, present, (reused or {}).get("_freq_switch"))
            if extra:
                observations["series"] = list(observations.get("series") or []) + extra
                active_loaded = True
                logger.info("[DATA_NODE] gráfico activo: +%d series cargadas %s", len(extra),
                            [x.get("series_id") for x in extra])
        source_url = observations.get("source_url", "")
        if debug_timing.active() is not None:
            debug_timing.note("data.series_candidatas",
                              [x.get("series_id") for x in observations.get("series", [])])

        logger.info("[DATA_NODE] cuadro=%s freq=%s series_count=%d",
                    observations.get("cuadro_name"),
                    observations.get("frequency"),
                    len(observations.get("series", [])))

        # PLAN_MEDIDA_PAUTA: con el híbrido activo y sin tipo pedido ("cuál es / valor"), la respuesta es la
        # variación anual si el cuadro la tiene (resolve_measure). Antes quedaba 'original' cuando ninguna regla
        # de default aplicaba (actividades pasadas, regiones anuales) y el modelo respondía el nivel.
        if ent.hybrid_active and str(ent.calc_mode_cls or "").strip().lower() in ("", "original"):
            try:
                from orchestrator.data.view import metric_exists_fn, resolve_measure

                _m = resolve_measure(ent, _route_series, metric_exists_fn(observations))
                if _m.tipo == "variacion_anual":
                    ent.calc_mode_cls = "yoy"
                    logger.info("[DATA_NODE] medida por defecto: variación anual (origen=%s)", _m.origen)
            except Exception:
                logger.debug("[DATA_NODE] resolución de medida omitida", exc_info=True)

        _latest_note = _snap_latest_period(ent, observations)

        ent_dict = asdict(ent)

        # 4. Construir payload: question + observations (payload data_store)
        payload = {
            "question": question,
            "observations": observations,
            "entities": ent_dict,
        }
        if workspace_enabled:
            # R3: historial corto y serie activa para que el LLM resuelva "la serie anterior".
            payload["conversation_history"] = _compact_history(state.get("conversation_history"))
            # Con el clasificador híbrido, la serie activa sólo se inyecta si se reutiliza el workspace:
            # si la pregunta nombra otras series, "SERIE ACTIVA" anclaba la respuesta a la serie anterior.
            hybrid_active = bool((state.get("hybrid") or {}).get("route"))
            is_merged = isinstance(merged_obs, dict) and bool(merged_obs.get("series"))
            if previous_ws and ((reused is not None and not is_merged) or not hybrid_active or active_loaded):
                payload["workspace"] = previous_ws

        # PLAN_MEDIDA_PAUTA: la medida del turno (resolve_measure) se dice al redactor; el nivel sólo si se pidió.
        try:
            _note = _measure_note(ent, _route_series, observations,
                                  chart_turn=bool((state.get("hybrid") or {}).get("force_plot")))
            if _note:
                payload["extra_system"] = (payload.get("extra_system", "") + "\n\n" + _note).strip()
        except Exception:
            logger.debug("[DATA_NODE] nota de medida omitida", exc_info=True)

        if _latest_note:
            payload["extra_system"] = (payload.get("extra_system", "") + "\n\n" + _latest_note).strip()
        try:
            _premise = _premise_note(_route_series, observations, ent)
            if _premise:
                payload["extra_system"] = (payload.get("extra_system", "") + "\n\n" + _premise).strip()
        except Exception:
            logger.debug("[DATA_NODE] verificación de la premisa omitida", exc_info=True)
        # Período pedido posterior al último publicado (PLAN_QA_V3 §5.7): decirlo y dar la fecha del calendario.
        # "Último mes/trimestre" ya quedó en el último dato publicado: no es un período no publicado.
        try:
            # Con el híbrido, sólo si el usuario pidió un período concreto: sin período ("dame los datos del IMACEC")
            # el normalizador rellena el mes en curso y se avisaba "noviembre aún no se publica" sin que se pidiera.
            _asked_period = (not ent.hybrid_active) \
                or getattr(ent, "periodo_tipo", None) in ("puntual", "rango_explicito") \
                or (getattr(ent, "periodo_tipo", None) is None
                    and any(isinstance(x, dict) and x.get("periodo") for x in _route_series))
            _unpub = None if (_latest_note or not _asked_period) else _unpublished_note(
                ent, observations, first_non_empty(ent.indicator_ent))
            if _unpub:
                payload["extra_system"] = (payload.get("extra_system", "") + "\n\n" + _unpub).strip()
                logger.info("[DATA_NODE] período no publicado: %s", _unpub[:120])
        except Exception:
            logger.debug("[DATA_NODE] verificación de período no publicado omitida", exc_info=True)
        # Vista única del turno (PLAN_AJUSTES_3 §2.3): frecuencia/métrica deterministas desde datos estructurados.
        try:
            from orchestrator.data.view import build_turn_view, enabled as turn_view_enabled

            if turn_view_enabled():
                _route = ((state.get("hybrid") or {}).get("route") or {})
                payload["turn_view"] = build_turn_view(
                    hybrid_series=list(_route.get("series") or []),
                    requested_frequency=requested_freq,
                    workspace=previous_ws,
                    reuse_workspace=reused is not None and not (isinstance(merged_obs, dict) and merged_obs.get("series")),
                    calc_mode=first_non_empty(ent.calc_mode_cls),
                    force_plot=bool((state.get("hybrid") or {}).get("force_plot")),
                    level=_turn_level(ent, _route, observations),
                ).to_dict()
                if _graficar_modo(state) == "agregar":
                    _base_spec = (previous_ws or {}).get("last_spec") if isinstance(previous_ws, dict) else None
                    if isinstance(_base_spec, dict):
                        # Sin rango en la base (turno de texto): el rango por defecto contado desde el último dato.
                        payload["turn_view"]["min_start"] = str(_base_spec.get("period_start") or "default")
        except Exception:
            logger.warning("[DATA_NODE] vista del turno no disponible", exc_info=True)
        # Gráficos de varios cuadros (§2.4): el LLM puede cargar una serie de otro cuadro con buscar_serie.
        if _flag("CHART_TOOLS_ENABLED"):
            _route_series = [x for x in ((state.get("hybrid") or {}).get("route") or {}).get("series") or []
                             if isinstance(x, dict) and not x.get("referencia_sesion")]

            def _series_finder(item: Dict[str, Any], _state=state) -> Optional[Dict[str, Any]]:
                from orchestrator.classifier.hybrid import indicator_family
                from .hybrid import prepare_series

                # Los campos estructurados del clasificador completan lo que la tool no trae (actividad, región…).
                fam = indicator_family(item.get("indicador"))
                for cand in _route_series:
                    if fam and indicator_family(cand.get("indicador")) == fam:
                        for key in ("actividad", "region", "componente"):
                            if not item.get(key) and cand.get(key):
                                item[key] = cand[key]
                        break
                return prepare_series(_state, item)

            observations["_series_finder"] = _series_finder
            preloaded = _preload_other_cuadro_series(state, previous_ws, reused, observations, _series_finder)
            if preloaded:
                payload["_preloaded_series"] = [x["series_id"] for x in preloaded]
                active_ids = [str(x.get("series_id")) for x in ((previous_ws.get("last_spec") or {}).get("series") or [])
                              if isinstance(x, dict) and x.get("series_id")]
                from orchestrator.data._tools import common_frequency

                ids = active_ids + [x["series_id"] for x in preloaded if x["series_id"] not in active_ids]
                common = common_frequency(observations, ids)
                note = (
                    "SERIES DE OTRO CUADRO YA CARGADAS para el gráfico: "
                    + "; ".join(f"{x['label']} → series_id {x['series_id']}" for x in preloaded)
                    + f". Llama plot_series con series={ids} (las del gráfico activo más las nuevas)"
                    + (f" en frecuencia común '{common}'" if common else "")
                    + ". Si la frecuencia cambia respecto del gráfico activo, menciónalo en una frase."
                )
                payload["extra_system"] = (payload.get("extra_system", "") + "\n\n" + note).strip()

        # Clasificador híbrido (sólo si el estado lo trae): gráfico forzado y contexto extra
        # (p. ej. metodología RAG recuperada en paralelo mientras se buscaba el cuadro).
        if (state.get("hybrid") or {}).get("force_plot"):
            payload["force_plot"] = True
        _gmode = ((state.get("hybrid") or {}).get("result") or {}).get("graficar_modo")
        if _gmode in ("nuevo", "actualizar", "agregar"):
            payload["graficar_modo"] = "actualizar" if _gmode == "agregar" else _gmode
        if isinstance(merged_obs, dict) and merged_obs.get("series"):
            payload["multi_series"] = True
        # Seguimiento con el workspace (híbrido): la pregunta completada por el clasificador evita
        # ambigüedades ("¿y el mes anterior?" = el dato de ese mes, no la variación mensual).
        hybrid_state = state.get("hybrid") or {}
        reformulated = str(((hybrid_state.get("result") or {}).get("pregunta_reformulada")) or "").strip()
        if reformulated and (hybrid_state.get("route") or {}).get("reuse_workspace") \
                and reformulated.lower() != str(question or "").strip().lower():
            payload["extra_system"] = (
                f"La pregunta del usuario, completada con el contexto de la conversación, es: «{reformulated}». "
                "Respóndela en ese sentido.\n\n" + payload.get("extra_system", "")
            ).strip()
        if freq_note:
            payload["extra_system"] = (payload.get("extra_system", "") + "\n\n" + freq_note).strip()
        hybrid_extra = state.get("_hybrid_extra")
        if hybrid_extra is not None:
            try:
                with debug_timing.phase("data.hybrid_extra_wait"):
                    extra_text = hybrid_extra() if callable(hybrid_extra) else str(hybrid_extra)
                    payload["extra_system"] = (payload.get("extra_system", "") + "\n\n" + extra_text).strip()
            except Exception:
                logger.warning("[DATA_NODE] contexto extra híbrido no disponible", exc_info=True)

        collected: List[str] = []
        last_chart: Optional[Dict[str, Any]] = None
        series_hint: Optional[Dict[str, Any]] = None
        stream_t0 = time.perf_counter()
        try:
            for chunk in stream_data_response(payload):
                # Eventos UI (pasos de tools, gráficos): canal lateral, no son texto.
                if isinstance(chunk, dict):
                    if isinstance(chunk.get("workspace_hint"), dict):
                        series_hint = chunk["workspace_hint"]
                        continue
                    ui_event = chunk.get("ui_event")
                    if ui_event:
                        _emit_ui_event(ui_event, writer)
                        if ui_event.get("type") == "chart":
                            last_chart = ui_event
                    continue
                if chunk:
                    if not collected:
                        debug_timing.record(
                            "data.llm_first_chunk",
                            (time.perf_counter() - stream_t0) * 1000.0,
                        )
                    collected.append(chunk)
                    _emit_stream_chunk(chunk, writer)
        except Exception:
            logger.exception("[DATA_NODE] Error en streaming de respuesta LLM")
            if not collected:
                fallback = "Ocurrió un problema al generar la respuesta."
                collected.append(fallback)
                _emit_stream_chunk(fallback, writer)
        debug_timing.record("data.stream_response", (time.perf_counter() - stream_t0) * 1000.0)

        pv = ent.period_ent or []
        rf = str(ent.req_form_cls or "").strip().lower()

        # Extraer serie objetivo del payload para el retorno
        store_series = observations.get("series") or []
        target_id = store_series[0].get("series_id") if store_series else None

        data_classification = dict(ent_dict)
        url_debug = payload.get("_url_debug")
        if isinstance(url_debug, dict):
            data_classification["__url_debug"] = url_debug

        result: Dict[str, Any] = {
            "output": "".join(collected),
            "entities": entities,
            "parsed_point": str(pv[-1]) if (rf != "range" and pv) else None,
            "parsed_range": (str(pv[0]), str(pv[-1])) if pv else None,
            "series": target_id,
            "data_classification": data_classification,
            "url_debug": payload.get("_url_debug"),
        }
        if workspace_enabled:
            result["workspace"] = _build_workspace(
                match=matches[0],
                observations=observations,
                ent=ent,
                previous=previous_ws,
                last_chart=last_chart,
                series_hint=series_hint,
            )
        return result

    return data_node


__all__ = ["make_data_node"]
