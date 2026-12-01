"""Spec declarativa de gráficos (patrón eStudio).

El LLM no escribe código de gráficos: llama ``plot_series`` con un JSON que se
valida aquí. Los datos viajan al front por el evento SSE ``chart`` y nunca al LLM.
El front (``ChartPanel.tsx``) traduce la spec a opciones de ECharts.
"""
from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

ChartType = Literal["line", "column", "area"]

# Paleta institucional sobria (azul BCCh primero); el front puede re-tematizar.
PALETTE = ["#003B5C", "#67B7D1", "#E07A1F", "#5B8C5A", "#A23B72", "#7A7A7A", "#C9A227", "#2E4057",
           "#1F7A8C", "#B5651D", "#8E9AAF", "#4F772D", "#9D4EDD", "#D1495B", "#00798C", "#6D597A"]
# Hasta 16 series: comparar las 16 regiones en un mismo gráfico (columnas, un período).
MAX_SERIES = 16


class SeriesSpec(BaseModel):
    series_id: str = Field(..., min_length=1, max_length=80)
    name: Optional[str] = Field(None, max_length=120)
    type: Optional[ChartType] = None
    axis: int = Field(0, ge=0, le=1)
    color: Optional[str] = Field(None, max_length=20)
    # Lo fija plot_series (no el LLM): una serie idéntica a otra del gráfico va punteada para que se vean ambas.
    estilo: Optional[Literal["punteada"]] = None


class ChartMeta(BaseModel):
    type: ChartType = "line"
    position: Literal["overlay", "panels"] = "overlay"
    title: str = Field(..., min_length=1, max_length=160)
    subtitle: Optional[str] = Field(None, max_length=200)


class PlotSpec(BaseModel):
    chart: ChartMeta
    frequency: Literal["M", "T", "A"]
    period_start: Optional[str] = Field(None, max_length=20)  # mismo formato que get_series_data
    period_end: Optional[str] = Field(None, max_length=20)
    series: List[SeriesSpec] = Field(..., min_length=1, max_length=16)

    @field_validator("frequency", mode="before")
    @classmethod
    def _upper_freq(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v

    @field_validator("series")
    @classmethod
    def _unique_ids(cls, v: List[SeriesSpec]) -> List[SeriesSpec]:
        ids = [s.series_id for s in v]
        if len(ids) != len(set(ids)):
            raise ValueError("series_id duplicados en la spec")
        return v


# ====================================================================================================
# Antes: orchestrator/data/measure.py
# ====================================================================================================
# """Resolución única del tipo de cálculo de la respuesta (PLAN_MEDIDA_PAUTA).
#
# Regla de negocio (pauta QA V3):
# - nivel sólo si se pide: "nivel", "cuánto fue/es X" (sin verbo de cálculo), nominal/precios corrientes, per cápita;
# - "cuánto creció" → variación anual; "cuánto contribuyó / qué actividad afectó" → contribución;
# - "cuánto pesa" → participación; desestacionalizado / variación trimestral o mensual → período anterior;
# - "valor / cuál es" sin lo anterior → variación anual (por defecto).
#
# Sin regex: la interpretación del lenguaje la hace el clasificador híbrido en un campo cerrado
# (``tipo_calculo``) con evidencia verificada contra la pregunta (``hybrid_classifier._verified_tipo``).
# Aquí sólo se traduce con una tabla fija y señales estructurales que ya existen.
# """

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Optional

# tipo_calculo → (calc_mode del pipeline, métrica de los registros)
TIPO_A_CALCULO: Dict[str, tuple] = {
    "nivel": ("original", "value"),
    "variacion_anual": ("yoy", "yoy_pct"),
    "variacion_periodo": ("prev_period", "pct"),
    "contribucion": ("contribution", "value"),
    "participacion": ("share", "value"),
}
_CALC_A_TIPO = {"yoy": "variacion_anual", "prev_period": "variacion_periodo", "contribution": "contribucion",
                "share": "participacion"}


@dataclass
class Measure:
    tipo: str            # nivel | variacion_anual | variacion_periodo | contribucion | participacion
    calc_mode: str
    metric: str
    origen: str          # clasificador | estructural | bert | cuadro | defecto

    @property
    def is_level(self) -> bool:
        return self.tipo == "nivel"


def hybrid_tipo(series: Optional[Iterable[Dict[str, Any]]]) -> Optional[str]:
    """``tipo_calculo`` verificado de la primera serie nombrada (o de la sesión) que lo traiga."""
    items = [s for s in (series or []) if isinstance(s, dict)]
    for s in sorted(items, key=lambda x: bool(x.get("referencia_sesion"))):
        tipo = s.get("tipo_calculo")
        if tipo in TIPO_A_CALCULO:
            return tipo
    return None


def _structural_level(ent: Any) -> bool:
    price = str(getattr(ent, "price_ent", None) or getattr(ent, "price", None) or "").strip().lower()
    if isinstance(getattr(ent, "price_ent", None), list):
        price = str((ent.price_ent or [""])[0]).strip().lower()
    indicator = str(getattr(ent, "indicator_ent", None) or "").strip().lower()
    activity = str(getattr(ent, "activity_ent", None) or "").strip().lower()
    return price == "co" or indicator == "pib_per_capita" or activity == "per_capita"


def resolve_measure(ent: Any, hybrid_series: Optional[Iterable[Dict[str, Any]]] = None,
                    metric_exists: Optional[Any] = None) -> Measure:
    """Tipo de cálculo de la respuesta, con prioridad fija.

    1. ``tipo_calculo`` verificado del clasificador híbrido;
    2. señales estructurales: precios corrientes (``price_ent=co``) o per cápita → nivel;
    3. ``calc_mode`` de BERT/reglas distinto de original (contribución, participación, período, yoy);
    4. la serie no tiene variación (``metric_exists("yoy_pct")`` False, p. ej. ahorro externo) → nivel;
    5. por defecto → variación anual.
    """
    tipo = hybrid_tipo(hybrid_series)
    if tipo:
        calc, metric = TIPO_A_CALCULO[tipo]
        return Measure(tipo, calc, metric, "clasificador")
    if _structural_level(ent):
        return Measure("nivel", "original", "value", "estructural")
    calc = str(getattr(ent, "calc_mode_cls", None) or "").strip().lower()
    if calc in _CALC_A_TIPO:
        t = _CALC_A_TIPO[calc]
        return Measure(t, calc, TIPO_A_CALCULO[t][1], "bert")
    if callable(metric_exists):
        try:
            if not metric_exists("yoy_pct"):
                return Measure("nivel", "original", "value", "cuadro")
        except Exception:  # noqa: BLE001 - sin datos no decide
            pass
    return Measure("variacion_anual", "yoy", "yoy_pct", "defecto")


def apply_hybrid_calc(ent: Any, hybrid_series: Optional[Iterable[Dict[str, Any]]]) -> Optional[str]:
    """Antes de las reglas de negocio: fija ``calc_mode`` desde el ``tipo_calculo`` verificado.

    Marca ``calc_mode_origin='clasificador'`` para que las reglas de default (yoy) no lo reemplacen. No pisa
    un modo heredado del turno anterior si la pregunta no trae tipo propio. Devuelve el tipo aplicado o None.
    """
    tipo = hybrid_tipo([s for s in (hybrid_series or []) if isinstance(s, dict) and not s.get("referencia_sesion")])
    if not tipo:
        return None
    ent.calc_mode_cls = TIPO_A_CALCULO[tipo][0]
    ent.calc_mode_origin = "clasificador"
    if tipo == "variacion_periodo":
        # Respecto al período anterior se publica sobre la serie desestacionalizada (lo que hacía Rule02).
        ent.seasonality_ent = "sa"
    return tipo


def hybrid_periodo(series: Optional[Iterable[Dict[str, Any]]]) -> Optional[str]:
    """``periodo_tipo`` verificado de la primera serie nombrada (o de la sesión) que lo traiga."""
    items = [s for s in (series or []) if isinstance(s, dict)]
    for s in sorted(items, key=lambda x: bool(x.get("referencia_sesion"))):
        tipo = s.get("periodo_tipo")
        if tipo in ("ultimo", "puntual", "rango_relativo", "rango_explicito", "primero"):
            return tipo
    return None


def apply_hybrid_period(ent: Any, hybrid_series: Optional[Iterable[Dict[str, Any]]]) -> Optional[str]:
    """Antes de las reglas: ``primero`` → primer dato (Rule13 earliest); ``ultimo`` → último dato publicado.

    Sin regex: el tipo de período viene del clasificador con evidencia verificada. Devuelve el tipo aplicado.
    """
    tipo = hybrid_periodo(hybrid_series)
    ent.periodo_tipo = tipo
    if tipo == "primero":
        ent.req_form_cls = "earliest"
        ent.period_ent = []
        # La frecuencia sólo si el usuario la pidió ("primer PIB trimestral"); si no, Rule13 aplica la del mapa
        # (PIB → anual 1960, desestacionalizado → trimestral, IMACEC → mensual). El normalizador rellenaba "q".
        item = next((s for s in sorted([x for x in (hybrid_series or []) if isinstance(x, dict)],
                                       key=lambda x: bool(x.get("referencia_sesion")))
                     if s.get("periodo_tipo") == "primero"), {})
        ent.frequency_ent = {"A": "a", "T": "q", "M": "m"}.get(str(item.get("frecuencia") or "").upper())
    elif tipo == "ultimo":
        ent.req_form_cls = "latest"
    return tipo


def metric_exists_fn(observations: Any):
    """f(metric) → True si algún registro reciente del cuadro trae esa métrica (sin datos: True, no decide)."""
    if not isinstance(observations, dict):
        return None
    from orchestrator.data._tools import metric_available

    ids = [str(s.get("series_id")) for s in observations.get("series") or [] if isinstance(s, dict)]
    freq = str(observations.get("frequency") or "").upper()[:1] or None
    return (lambda metric: metric_available(observations, ids, freq, metric)) if freq else None


# ====================================================================================================
# Antes: orchestrator/data/turn_view.py
# ====================================================================================================
# """Vista única del turno: texto, gráfico, pie de fuente y workspace usan la MISMA frecuencia y métrica.
#
# Problema que resuelve: el LLM elegía por separado la métrica/frecuencia de ``plot_series`` y de
# ``get_series_data`` (gráfico anual en variación anual, texto mensual con niveles). Antes se corregía la
# métrica del gráfico con regex sobre la pregunta (``reconcile_chart_metric``); ahora la vista se arma de
# forma determinista con datos estructurados, sin leer el texto:
#
# Métrica (prioridad):
# 1. lo que pidió el usuario según el clasificador (``series[].medida``);
# 2. el gráfico activo en un seguimiento (``workspace.last_spec.metric``);
# 3. las reglas de negocio (``calc_mode``: prev_period → pct, yoy → yoy_pct);
# 4. default ``yoy_pct`` (un gráfico de nivel requiere medida=value del clasificador).
# ``share`` / ``contribution`` no fijan métrica (cuadros especiales).
#
# Frecuencia (prioridad):
# 1. la pedida explícitamente (clasificador o span de BERT);
# 2. la del gráfico activo en un seguimiento;
# 3. la primera que use una tool en el turno (bloqueo por primer uso).
#
# Aplicación:
# - ``plot_series`` siempre se alinea a la vista (métrica, frecuencia y, si falta, rango por defecto);
# si la frecuencia de la vista no existe para alguna serie del gráfico se acepta la que pidió el LLM
# (frecuencia común en gráficos de varios cuadros).
# - En turnos con gráfico (pedido, activo o ya dibujado en el turno), las tools de texto también se
# alinean: misma frecuencia y los registros de ``get_series_data`` traen sólo la métrica de la vista.
# - Fuera de turnos con gráfico, las tools de texto no se tocan (sin regresiones en preguntas simples).
#
# Flag ``TURN_VIEW_ENABLED`` (default 1): con 0 se vuelve a la reconciliación anterior.
# """

import json
import os
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional

METRICS = ("yoy_pct", "pct", "value")
METRIC_NAMES = {"yoy_pct": "variación anual (%)", "pct": "variación respecto al período anterior (%)",
                "value": "nivel de la serie"}
FREQ_NAMES = {"M": "mensual", "T": "trimestral", "A": "anual"}
# Rango por defecto de un gráfico sin período pedido ("evolución reciente").
DEFAULT_RANGE = {"M": 12, "T": 8, "A": 5}
# "original" no se traduce a nivel: BERT lo marca por defecto en pedidos sin variación ("grafica el IMACEC") y el
# texto igual reporta variación anual. El nivel sólo con medida=value del clasificador.
CALC_TO_METRIC = {"prev_period": "pct", "yoy": "yoy_pct"}
_NO_METRIC_CALC = {"share", "contribution"}
# Campos de un registro según la métrica que se reporta (get_series_data en turnos con gráfico).
_KEEP_FIELDS = {
    "yoy_pct": ("period", "yoy_pct", "yoy_delta_abs", "acceleration_yoy"),
    "pct": ("period", "pct", "delta_abs", "acceleration_pct"),
    "value": ("period", "value", "delta_abs", "yoy_delta_abs"),
}


def enabled() -> bool:
    return os.getenv("TURN_VIEW_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}


def _freq(value: Any) -> Optional[str]:
    code = str(value or "").strip().upper()[:1]
    return code if code in FREQ_NAMES else None


def _metric(value: Any) -> Optional[str]:
    m = str(value or "").strip().lower()
    return m if m in METRICS else None


@dataclass
class TurnView:
    metric: Optional[str] = None
    metric_origin: Optional[str] = None
    frequency: Optional[str] = None
    frequency_origin: Optional[str] = None
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    # "workspace": rango heredado del turno anterior ("grafícame lo anterior"); se aplica si la spec no trae uno.
    period_origin: Optional[str] = None
    chart_turn: bool = False
    # PLAN_CORRECCIONES_QA_DIC A5/A6: el fin del gráfico es el último dato salvo que el usuario haya pedido, en
    # ESTE turno, un período concreto (puntual, rango con fin o primer dato). Sólo con el clasificador híbrido.
    extend_to_last: bool = False
    # "Agrega X al gráfico": el gráfico resultante conserva el inicio del gráfico base (no el que elija el LLM).
    min_start: Optional[str] = None
    adjustments: List[str] = field(default_factory=list)

    # ── construcción ──────────────────────────────────────────────────────
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> Optional["TurnView"]:
        if not isinstance(data, dict):
            return None
        known = {k: data.get(k) for k in cls.__dataclass_fields__ if k in data}
        known["adjustments"] = list(known.get("adjustments") or [])
        return cls(**known)

    # ── bloqueos ──────────────────────────────────────────────────────────
    def lock_frequency(self, freq: Any, origin: str) -> None:
        code = _freq(freq)
        if code and not self.frequency:
            self.frequency, self.frequency_origin = code, origin

    def lock_metric(self, metric: Any, origin: str) -> None:
        m = _metric(metric)
        if m and not self.metric:
            self.metric, self.metric_origin = m, origin

    # ── alineación de tools ───────────────────────────────────────────────
    def align_plot(self, spec: Dict[str, Any], *, frequency_available: Optional[Callable[[str], bool]] = None,
                   last_period: Optional[Callable[[str], Optional[str]]] = None,
                   metric_available: Optional[Callable[[str, str], bool]] = None,
                   n_series: int = 0) -> List[str]:
        """Alinea in place la spec de ``plot_series``. Devuelve los ajustes hechos (para log y para el LLM)."""
        changes: List[str] = []
        self.chart_turn = True
        asked_metric = _metric(spec.get("metric"))
        if self.metric and asked_metric != self.metric:
            changes.append(f"métrica {asked_metric or '—'}→{self.metric}")
            spec["metric"] = self.metric
        elif not self.metric and asked_metric:
            self.lock_metric(asked_metric, "grafico")
        # Métrica que el cuadro no tiene (contribuciones sólo traen value): se grafica el dato que sí existe.
        cur_metric = _metric(spec.get("metric"))
        cur_freq = _freq(spec.get("frequency")) or self.frequency
        if metric_available and cur_metric and cur_metric != "value" and cur_freq \
                and not metric_available(cur_freq, cur_metric):
            changes.append(f"métrica {cur_metric}→value (el cuadro no tiene {METRIC_NAMES.get(cur_metric, cur_metric)})")
            spec["metric"] = "value"
            self.metric, self.metric_origin = "value", "datos_disponibles"
        asked_freq = _freq(spec.get("frequency"))
        if self.frequency and asked_freq and asked_freq != self.frequency:
            if frequency_available is None or frequency_available(self.frequency):
                changes.append(f"frecuencia {asked_freq}→{self.frequency}")
                spec["frequency"] = self.frequency
            else:
                # La frecuencia de la vista no existe para todas las series (p. ej. IMACEC M + PIB T):
                # manda la frecuencia común que pidió el LLM y la vista pasa a ella.
                self.frequency, self.frequency_origin = asked_freq, "frecuencia_comun"
        elif not self.frequency and asked_freq:
            self.lock_frequency(asked_freq, "grafico")
        if not spec.get("period_start") and not spec.get("period_end") and self.period_origin == "workspace" \
                and (self.period_start or self.period_end):
            # "Grafícame lo anterior": el mismo período que se respondió.
            start, end = self.period_start, self.period_end
            freq = _freq(spec.get("frequency"))
            if start and start == end and n_series <= 1 and freq:
                start = default_period_start(freq, end) or start   # un solo punto de una serie: su evolución
            if start:
                spec["period_start"] = start
            if end:
                spec["period_end"] = end
            changes.append(f"rango del turno anterior {start or 'inicio'} a {end or 'último dato'}")
        if not spec.get("period_start") and not spec.get("period_end"):
            freq = _freq(spec.get("frequency"))
            end = last_period(freq) if (last_period and freq) else None
            start = default_period_start(freq, end) if freq and end else None
            if start:
                spec["period_start"] = start
                changes.append(f"rango por defecto desde {start}")
        # Un solo período de una sola serie en línea no se puede graficar ("rango demasiado corto"): el modelo
        # terminaba respondiendo en texto. Se muestra la evolución hasta ese período (PLAN_MEDIDA_PAUTA §4.5).
        chart_type = str(((spec.get("chart") or {}) if isinstance(spec.get("chart"), dict) else {}).get("type") or "")
        if spec.get("period_start") and spec.get("period_start") == spec.get("period_end") and n_series <= 1 \
                and chart_type != "column":
            freq = _freq(spec.get("frequency"))
            start = default_period_start(freq, spec["period_end"]) if freq else None
            if start and start != spec["period_end"]:
                spec["period_start"] = start
                changes.append(f"un solo período: se grafica su evolución desde {start}")
        if self.min_start:
            from orchestrator.data._tools import _convert_period

            freq = _freq(spec.get("frequency"))
            if self.min_start == "default":
                last = last_period(freq) if (last_period and freq) else None
                start = default_period_start(freq, last) if last else None
            else:
                start = _convert_period(self.min_start, freq) if freq else None
            if start and (not spec.get("period_start") or str(spec["period_start"]) > start):
                changes.append(f"inicio del gráfico base {start}")
                spec["period_start"] = start
        if self.extend_to_last and last_period and spec.get("period_end"):
            # Rango heredado del gráfico activo o "últimos N años" cerrado en un año: llega hasta el último dato
            # (IMACEC minero y no minero hasta 2026-09, no 2025-12). El PIB anual ya sólo tiene años completos.
            freq = _freq(spec.get("frequency"))
            last = last_period(freq) if freq else None
            if last and str(spec["period_end"]) < str(last):
                changes.append(f"rango hasta el último dato {last}")
                spec["period_end"] = last
        if spec.get("period_start"):
            self.period_start = str(spec.get("period_start"))
        if spec.get("period_end"):
            self.period_end = str(spec.get("period_end"))
        self.adjustments.extend(changes)
        return changes

    def align_text_tool(self, name: str, args: Dict[str, Any]) -> List[str]:
        """Frecuencia (y métrica en tools que la reciben) de las tools de texto en turnos con gráfico."""
        changes: List[str] = []
        if not isinstance(args, dict):
            return changes
        asked = _freq(args.get("frequency"))
        if self.chart_turn and self.frequency and asked and asked != self.frequency:
            args["frequency"] = self.frequency
            changes.append(f"{name}: frecuencia {asked}→{self.frequency}")
        if self.chart_turn and self.metric and name in ("search_periods", "get_extrema") \
                and _metric(args.get("metric")) not in (None, self.metric):
            changes.append(f"{name}: métrica {args.get('metric')}→{self.metric}")
            args["metric"] = self.metric
        self.adjustments.extend(changes)
        return changes

    def after_tool(self, name: str, args: Dict[str, Any]) -> None:
        """Bloqueo por primer uso: la primera frecuencia consultada fija la del turno."""
        if name in ("get_series_data", "search_periods", "get_extrema", "plot_series") and isinstance(args, dict):
            spec = args.get("spec") if isinstance(args.get("spec"), dict) else args
            self.lock_frequency(spec.get("frequency"), "primer_uso")

    def filter_series_result(self, result: str) -> str:
        """En turnos con gráfico, los registros de get_series_data traen sólo la métrica de la vista.

        También en texto cuando la métrica es un nivel o % del PIB pedido (origen 'nivel', PLAN_MEDIDA_PAUTA): el
        modelo recibía yoy_pct junto a value y respondía una variación ("ahorro externo en términos del PIB").
        """
        if not ((self.chart_turn or self.metric_origin == "nivel") and self.metric):
            return result
        try:
            parsed = json.loads(result)
        except (TypeError, ValueError):
            return result
        records = parsed.get("records") if isinstance(parsed, dict) else None
        if not isinstance(records, list):
            return result
        metric = self.metric
        aliases = {"yoy_pct": ("yoy_pct", "yoy"), "pct": ("pct", "prev_period")}.get(metric, (metric,))
        if records and not any(isinstance(r, dict) and any(r.get(a) is not None for a in aliases) for r in records):
            metric = "value"   # cuadro sin esa métrica (contribuciones): se entrega el dato que existe
        keep = _KEEP_FIELDS[metric]
        if metric == "yoy_pct":
            keep = keep + ("yoy",)
        elif metric == "pct":
            keep = keep + ("prev_period",)
        parsed["records"] = [{k: r.get(k) for k in keep if k in r} for r in records if isinstance(r, dict)]
        parsed["vista"] = {
            "metrica": metric,
            "nota": (f"Vista del turno: reporta sólo {METRIC_NAMES[metric]}, la misma métrica del gráfico. "
                     "No mezcles con otras métricas ni con niveles."),
        }
        return json.dumps(parsed, ensure_ascii=False)

    # ── instrucción al LLM ────────────────────────────────────────────────
    def instruction(self) -> Optional[str]:
        if not (self.metric or self.frequency):
            return None
        parts = []
        if self.frequency:
            parts.append(f"frecuencia {FREQ_NAMES[self.frequency]} (frequency='{self.frequency}')")
        if self.metric:
            parts.append(f"métrica {METRIC_NAMES[self.metric]} (metric='{self.metric}')")
        if (self.period_start or self.period_end) and self.period_origin == "workspace":
            parts.append(f"rango del turno anterior {self.period_start or 'inicio'} a {self.period_end or 'último dato'}"
                         " (úsalo salvo que la pregunta pida otro período)")
        elif self.period_start or self.period_end:
            parts.append(f"rango {self.period_start or 'inicio'} a {self.period_end or 'último dato'}")
        return (
            "VISTA DEL TURNO: " + ", ".join(parts) + ". Si hay gráfico, el texto y el gráfico deben usar exactamente "
            "esta vista: misma frecuencia, misma métrica y el mismo rango. No cambies a niveles ni a otra variación "
            "dentro de la misma respuesta salvo que el usuario lo pida."
        )


def default_period_start(freq: Optional[str], last: Optional[str]) -> Optional[str]:
    """Inicio del rango por defecto contando hacia atrás desde el último período disponible."""
    if not freq or not last:
        return None
    n = DEFAULT_RANGE.get(freq)
    text = str(last)
    try:
        year = int(text[:4])
    except ValueError:
        return None
    if freq == "A":
        return str(year - n + 1)
    if freq == "T" and "-Q" in text:
        q = int(text.split("-Q")[1])
        idx = year * 4 + (q - 1) - (n - 1)
        return f"{idx // 4}-Q{idx % 4 + 1}"
    if freq == "M" and len(text) >= 7:
        m = int(text[5:7])
        idx = year * 12 + (m - 1) - (n - 1)
        return f"{idx // 12}-{idx % 12 + 1:02d}"
    return None


def build_turn_view(
    *,
    hybrid_series: Optional[List[Dict[str, Any]]] = None,
    requested_frequency: Optional[str] = None,
    workspace: Optional[Dict[str, Any]] = None,
    reuse_workspace: bool = False,
    calc_mode: Optional[str] = None,
    force_plot: bool = False,
    level: bool = False,
) -> TurnView:
    view = TurnView()
    _items = [x for x in hybrid_series or [] if isinstance(x, dict)]
    view.extend_to_last = bool(_items) and not any(
        x.get("periodo_tipo") in ("puntual", "rango_explicito", "primero") for x in _items)
    spec = (workspace or {}).get("last_spec") if reuse_workspace else None
    spec = spec if isinstance(spec, dict) else None
    view.chart_turn = bool(force_plot or spec)
    for item in hybrid_series or []:
        if isinstance(item, dict) and _metric(item.get("medida")):
            view.lock_metric(item.get("medida"), "clasificador")
            break
    if level:
        # Nivel pedido (resolve_measure: clasificador, precios corrientes, per cápita o cuadro sin variación).
        view.lock_metric("value", "nivel")
    if spec:
        view.lock_metric(spec.get("metric"), "grafico_activo")
    ws = workspace if (reuse_workspace and isinstance(workspace, dict)) else {}
    if ws and not spec:
        # Turno anterior sin gráfico ("grafícame lo anterior"): su métrica, frecuencia y período.
        ws_view = ws.get("view") if isinstance(ws.get("view"), dict) else {}
        view.lock_metric(ws_view.get("metric"), "vista_anterior")
        if str(ws.get("calc_mode") or "").lower() in _NO_METRIC_CALC:
            view.lock_metric("value", "vista_anterior")
    calc = str(calc_mode or "").strip().lower()
    if calc in _NO_METRIC_CALC:
        if view.metric_origin != "vista_anterior":
            view.metric, view.metric_origin = None, None
    else:
        view.lock_metric(CALC_TO_METRIC.get(calc), "reglas")
        view.lock_metric("yoy_pct", "default")
    view.lock_frequency(requested_frequency, "pedida")
    if spec:
        view.lock_frequency(spec.get("frequency"), "grafico_activo")
        view.period_start = spec.get("period_start")
        view.period_end = spec.get("period_end")
    elif ws:
        view.lock_frequency(ws.get("frequency"), "vista_anterior")
        if ws.get("period_start") or ws.get("period_end"):
            view.period_start = ws.get("period_start")
            view.period_end = ws.get("period_end")
            view.period_origin = "workspace"
    return view
