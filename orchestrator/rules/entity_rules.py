"""Reglas de entidad — los defaults que el usuario NO dijo (N1–N12, y N14).

Corre en el nodo **classify**, como paso **posterior y separado** a la
normalización:

    1. ``normalizer.normalize_entities(raw)``  → traduce lo que el usuario dijo
    2. ``apply_entity_rules(raw, normalized, ctx)`` → decide lo que no dijo   ← este módulo

Además de los defaults, aloja la única regla que corrige un **head** del modelo
en vez de una entidad: ``coerce_req_form_from_period_and_frequency`` (N14,
``point``/``specific_point`` → ``range`` cuando el período abarca más de un
punto). Vive acá porque opera sobre datos planos —un string y un dict—, igual
que el resto del módulo.

``resolve_entities`` (al final del archivo) es **la única entrada que el grafo debe
invocar**: corre los dos pasos de arriba de forma **atómica** sobre un
``ClassificationResult``. El intermedio del paso 1 —una cáscara: ``activity`` vacía,
``indicator`` vacío si el span era genérico, ``period`` como fechas sueltas— nunca
se publica; en ``entities.normalized`` solo se escribe el resultado final. Si las
reglas fallan, queda **vacío** (detectable) en vez de a medio cocinar (indetectable).

El normalizer traduce *valores* (``"santiago"`` → ``metropolitana``) y devuelve
``[]`` cuando no hay señal. Este módulo responde las preguntas que esa capa no
puede: si el usuario no mencionó estacionalidad, ¿cuál corresponde?; si dijo "la
economía", ¿PIB o IMACEC?; si no dio frecuencia, ¿cuál se asume?; ¿a qué rango
de fechas equivale "el último trimestre"?

Sigue llamando al normalizer para dos entidades, y es inherente al dominio:
``activity`` se traduce con el indicador **final** (el vocabulario cambia
entre IMACEC / PIB nacional / PIB regional) y ``period`` se resuelve con la
frecuencia **final** — y ambos pueden ser inferidos acá. Las reglas **usan** el
normalizer como librería; la dependencia va en un solo sentido.

El pipeline interno de ``apply_entity_rules`` es una cascada con un orden fijo
por dependencia de datos (cada paso consume el resultado FINAL del anterior):

    1. ``_single_values``       — lo dicho + defaults de valor único (N1, N2, N6, N7)
    2. multi-valor              — entidades con varios spans (``_resolve_spans``)
    3. cascada indicator/frequency (N9, N10)
    4. seasonality final        — N8 (PIB regional → nsa), con el indicador final
    5. activity final           — N3, contra el vocabulario del indicador final
    6. promociones de indicador — N5 (per cápita) y N11 (ahorro externo)
    7. ajuste final de frequency — N12
    8. period                   — con la frecuencia final

Segundo pipeline del paquete, **independiente** de ``apply_business_rules``
(``pipeline.py``): este corre en el nodo **classify** sobre ``Dict[str, List[str]]``
y traza ``Nx``; aquel corre en el nodo **data** sobre ``ResolvedEntities`` y traza
``CATxx``. Corre en classify —y no en data— por una restricción dura del grafo:
el **router** lee ``entities.normalized["indicator"]`` y **rag** lee las entidades
para el prompt, ambos **antes** de que el nodo data exista.

⚠️ Varias de estas reglas se **solapan** con el pipeline de datos (N2↔CAT02,
N9/N12↔CAT03/04/16, N6↔CAT09), pero el reparto es complementario: esta capa
decide **lo que el usuario no dijo** (defaults ante ausencia de span), la de
datos corrige **lo que dijo pero es imposible o tiene otra política**. Los
patrones léxicos compartidos viven en ``_lexicon.py`` (única fuente).
Ver ``rules/README.md`` §1.1 y ``docs/REGLAS_FUERA_DE_RULES.md``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple, Union

from orchestrator.normalizer._period import (
    infer_frequency_from_period,
    is_year_only_ref,
    parse_yyyymmdd,
    resolve_period,
)
from orchestrator.normalizer._text import is_generic_indicator, normalize_text
from orchestrator.normalizer._vocab import ACTIVITY_TERMS_IMACEC, ACTIVITY_TERMS_PIB
from orchestrator.normalizer.normalizer import (
    activity_match_count,
    as_list,
    has_per_capita_signal,
    normalize_activity,
    normalize_frequency,
    normalize_indicator,
    normalize_investment,
    normalize_price,
    normalize_region,
    normalize_entities,
    normalize_seasonality,
    split_conjoined,
)

from ._lexicon import NOMINAL_RE, NO_MINERIA_RE
from ._shared import norm, ntrace

if TYPE_CHECKING:  # pragma: no cover
    # Solo para la anotación de ``resolve_entities``.
    from orchestrator.classifier.models import ClassificationResult

logger = logging.getLogger(__name__)

_ENTITY_KEYS = (
    "indicator", "seasonality", "frequency", "activity",
    "region", "investment", "price", "period",
)

# Tipo del colector de traza: la lista donde se registran las reglas que
# dispararon (ver ``_shared.ntrace``).
Trace = List[Dict[str, str]]


@dataclass(frozen=True)
class HeadContext:
    """Lo que el clasificador sabe de la PREGUNTA (no de las entidades).

    Los labels llegan **ya resueltos a string**: ``resolve_entities`` (al final de
    este archivo) lee el ``label`` de cada ``HeadPrediction`` y arma este contexto.
    Los demás puntos del módulo no conocen ``HeadPrediction``.
    """

    calc_mode: Optional[str] = None
    req_form: Optional[str] = None
    region_label: Optional[str] = None
    investment_label: Optional[str] = None

    @property
    def req_form_norm(self) -> str:
        return norm(self.req_form)


def _first(values: Optional[List[str]]) -> Optional[str]:
    return values[0] if values else None


# ═══════════════════════════════════════════════════════════════════════════════
# Reglas puras (helpers reutilizados por los pasos de la cascada)
# ═══════════════════════════════════════════════════════════════════════════════

# N1 — sin indicador (o genérico: "la economía", "el banco central"), se deriva
# de la frecuencia. Sin frecuencia tampoco, el default del sistema es IMACEC.
_INDICATOR_BY_FREQUENCY = {"m": "imacec", "q": "pib", "a": "pib"}


def infer_indicator(
    translated: Optional[str],
    raw_span: Optional[str],
    frequency: Optional[str],
) -> Optional[str]:
    """N1 — el indicador que el normalizer no pudo traducir, se infiere.

    Tres casos, y la distinción importa: un span **genérico** (o ausente) cae al
    default IMACEC; un span que existía pero **no matcheó** solo se infiere desde
    la frecuencia, sin default.
    """
    if translated:
        return translated
    if is_generic_indicator(raw_span):
        return _INDICATOR_BY_FREQUENCY.get(frequency, "imacec")
    return _INDICATOR_BY_FREQUENCY.get(frequency)


def default_seasonality(calc_mode: Optional[str]) -> str:
    """N2 — una variación contra el período anterior se lee sobre la serie
    desestacionalizada; el resto, sobre la original."""
    return "sa" if calc_mode == "prev_period" else "nsa"


def is_regional_pib(
    indicator: Optional[str],
    region_value: Optional[str] = None,
    region_label: Optional[str] = None,
) -> bool:
    """``True`` si la consulta es PIB con contexto regional (por entidad o por head)."""
    if indicator != "pib":
        return False
    return bool(region_value) or region_label in {"specific", "general"}


def _drops_no_mineria(value: str, indicator: Optional[str], calc_mode: Optional[str]) -> bool:
    """N3 — el cuadro de contribuciones del PIB no tiene desglose "no minero":
    descartar la actividad abre el desglose completo."""
    if indicator != "pib" or calc_mode != "contribution":
        return False
    n = normalize_text(value)
    if "no" not in set(n.split()):
        return False
    return bool(NO_MINERIA_RE.search(n))


def resolve_activity(
    value: Optional[str],
    indicator: Optional[str],
    calc_mode: Optional[str],
    *,
    regional: bool,
) -> Tuple[Optional[str], List[str]]:
    """N3 — traduce la actividad contra el indicador dado + descarte "no minero"."""
    if not value:
        return None, []
    if _drops_no_mineria(value, indicator, calc_mode):
        return None, [value]
    return normalize_activity(value, indicator, regional=regional)


def infer_price(price: Optional[str], *spans: Optional[str]) -> Optional[str]:
    """N6 — el NER a veces absorbe "nominal(es)" / "precios corrientes" dentro de
    otra entidad (p. ej. investment="exportaciones nominales"), dejando ``price``
    vacío. Se rescata la señal desde los spans crudos."""
    if price is not None:
        return price
    blob = " ".join(s for s in spans if s).lower()
    return "co" if NOMINAL_RE.search(blob) else None


# ═══════════════════════════════════════════════════════════════════════════════
# Paso 1 — lo dicho, con los defaults de valor único
# ═══════════════════════════════════════════════════════════════════════════════

def _single_values(
    raw: Dict[str, List[str]],
    normalized: Dict[str, List[str]],
    calc_mode: Optional[str],
    trace: Optional[Trace] = None,
) -> Dict[str, Optional[str]]:
    """Un valor por entidad: la traducción del paso previo + los defaults.

    ``activity`` NO se resuelve acá: su vocabulario depende del indicador FINAL,
    que recién existe después de la cascada — la resuelve ``_final_activity``.
    """
    ind_raw = _first(raw.get("indicator"))
    act_raw = _first(raw.get("activity"))
    inv_raw = _first(raw.get("investment"))

    freq = _first(normalized.get("frequency"))
    region = _first(normalized.get("region"))
    investment = _first(normalized.get("investment"))
    period = _first(normalized.get("period"))

    # N1 — el indicador que el normalizer no pudo traducir, se infiere.
    said_indicator = _first(normalized.get("indicator"))
    indicator = infer_indicator(said_indicator, ind_raw, freq)
    if indicator and not said_indicator:
        ntrace(trace, "N1", "infer_indicator",
               f"sin indicador explícito (span={ind_raw or '-'!r}, frequency={freq or '-'}) "
               f"-> indicator={indicator}")

    # N2 — sin span de estacionalidad, el default depende del calc_mode.
    # (N8 —PIB regional → nsa— corre después de la cascada, con el indicador final.)
    said_seasonality = _first(normalized.get("seasonality"))
    seasonality = said_seasonality or default_seasonality(calc_mode)
    if not said_seasonality:
        ntrace(trace, "N2", "default_seasonality",
               f"sin estacionalidad explícita (calc_mode={calc_mode or '-'}) "
               f"-> seasonality={seasonality}")

    # N6 — el NER absorbió "nominal"/"precios corrientes" dentro de otra entidad.
    said_price = _first(normalized.get("price"))
    price = infer_price(said_price, inv_raw, act_raw, ind_raw)
    if price and not said_price:
        ntrace(trace, "N6", "infer_price",
               f"señal nominal/corrientes absorbida en otro span -> price={price}")

    # N7 — indicador ausente + contexto regional/inversión → PIB (trimestral).
    if not ind_raw and (region is not None or investment is not None):
        ctx = f"region={region}" if region is not None else f"investment={investment}"
        indicator = "pib"
        if not freq:
            freq = "q"
            ntrace(trace, "N7", "region_or_investment_implies_pib",
                   f"sin indicador + {ctx} -> indicator=pib, frequency=q")
        else:
            ntrace(trace, "N7", "region_or_investment_implies_pib",
                   f"sin indicador + {ctx} -> indicator=pib")

    # N8 (anticipo, sin traza) — el PIB regional solo existe en serie original.
    # Corre con el indicador PRE-promoción per cápita a propósito: "pib per
    # cápita de atacama" también hereda nsa. El paso 4 (`_force_regional_nsa`)
    # la vuelve a aplicar con el indicador final, y esa aplicación es la que traza.
    if is_regional_pib(indicator, region_value=region):
        seasonality = "nsa"

    # N5 (anticipo, sin traza) — la señal per cápita promueve el indicador ANTES
    # de la cascada, para que ésta no le asigne los defaults de PIB. La promoción
    # que traza (y fija activity/frequency) es ``_promote_per_capita``, al final.
    if has_per_capita_signal(act_raw, ind_raw):
        indicator = "pib_per_capita"

    return {
        "indicator": indicator,
        "seasonality": seasonality,
        "frequency": freq,
        "activity": None,
        "region": region,
        "investment": investment,
        "price": price,
        "period": period,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# Paso 2 — multi-valor (una entidad puede traer varios spans)
# ═══════════════════════════════════════════════════════════════════════════════

def _span_resolvers(
    calc_mode: Optional[str], base: Dict[str, Optional[str]]
) -> Dict[str, Callable[[str], Optional[str]]]:
    """Traductor por entidad para spans múltiples (espejo contextual del
    ``_TRANSLATORS`` del normalizer: mismo dispatch, pero con los defaults y el
    indicador base ya resueltos)."""
    regional = is_regional_pib(base.get("indicator"), base.get("region"))
    return {
        "indicator": lambda s: infer_indicator(
            normalize_indicator(s), s, base.get("frequency")),
        "seasonality": lambda s: normalize_seasonality(s) or default_seasonality(calc_mode),
        "frequency": normalize_frequency,
        "activity": lambda s: resolve_activity(
            s, base.get("indicator"), calc_mode, regional=regional)[0],
        "region": lambda s: normalize_region(s)[0],
        "investment": lambda s: normalize_investment(s)[0],
        "price": normalize_price,
    }


def _resolve_spans(
    resolver: Callable[[str], Optional[str]], spans: List[str]
) -> List[str]:
    """Resuelve N spans de una entidad, deduplica y preserva orden."""
    out: List[str] = []
    for span in spans:
        value = resolver(span) if span else None
        if value and value not in out:
            out.append(value)
    return out


# ═══════════════════════════════════════════════════════════════════════════════
# Paso 3 — cascada indicator / frequency (N9, N10)
# ═══════════════════════════════════════════════════════════════════════════════

def _cascade_indicator_frequency(
    response: Dict[str, Any],
    raw: Dict[str, List[str]],
    ctx: HeadContext,
    trace: Optional[Trace],
) -> None:
    """Decide indicador y frecuencia cuando el usuario no los dijo (N9 + N10)."""
    req_norm = ctx.req_form_norm
    raw_indicator = _first(raw.get("indicator"))
    raw_frequency = _first(raw.get("frequency"))
    ind_is_generic = is_generic_indicator(raw_indicator)

    # Contexto regional / inversión: por entidad o por head.
    region_lbl = norm(ctx.region_label) or None
    inv_lbl = norm(ctx.investment_label) or None
    has_r_or_i = (
        region_lbl not in {None, "none"}
        or bool(response.get("region"))
        or bool(raw.get("region"))
        or inv_lbl not in {None, "none"}
        or bool(response.get("investment"))
        or bool(raw.get("investment"))
    )

    # Cobertura de actividades: ¿todos los spans pertenecen a un solo desglose?
    split_acts = split_conjoined("activity", raw.get("activity") or [], None)
    imacec_cnt = activity_match_count(split_acts, ACTIVITY_TERMS_IMACEC) if split_acts else 0
    pib_cnt = activity_match_count(split_acts, ACTIVITY_TERMS_PIB) if split_acts else 0
    all_imacec = bool(split_acts) and imacec_cnt == len(split_acts)
    all_pib = bool(split_acts) and pib_cnt == len(split_acts)

    # N10 — inferencia de frequency desde el período (solo si no es explícita).
    period_raw = raw.get("period") or []
    is_imacec = "imacec" in response.get("indicator", [])
    skip_period_inf = req_norm == "range" and is_imacec and not ind_is_generic
    inferred_freq = (
        infer_frequency_from_period(period_raw)
        if req_norm in {"point", "range", "latest"} and not raw_frequency and not skip_period_inf
        else None
    )
    if inferred_freq:
        ntrace(trace, "N10", "frequency_from_period",
               f"granularidad del período {period_raw} -> frequency={inferred_freq} "
               f"(la consume la cascada N9)")

    # N9 — cascada.
    if ind_is_generic and has_r_or_i:
        response["indicator"] = ["pib"]
        if not raw_frequency:
            response["frequency"] = [inferred_freq or "q"]
        ntrace(trace, "N9", "generic_indicator_with_region_or_investment",
               f"indicador genérico + contexto regional/inversión -> indicator=pib, "
               f"frequency={(response.get('frequency') or ['-'])[0]}")
    elif ind_is_generic and not raw_frequency:
        if inferred_freq == "m":
            response["indicator"], response["frequency"] = ["imacec"], ["m"]
            why = "frecuencia mensual inferida del período"
        elif inferred_freq in {"q", "a"}:
            response["indicator"], response["frequency"] = ["pib"], [inferred_freq]
            why = f"frecuencia {inferred_freq} inferida del período"
        elif all_imacec and not has_r_or_i:
            response["indicator"], response["frequency"] = ["imacec"], ["m"]
            why = "todas las actividades pertenecen al desglose IMACEC"
        elif has_r_or_i or all_pib:
            response["indicator"], response["frequency"] = ["pib"], ["q"]
            why = "contexto regional/inversión o actividades del desglose PIB"
        else:
            response["indicator"], response["frequency"] = ["imacec"], ["m"]
            why = "sin ninguna señal -> default del sistema"
        ntrace(trace, "N9", "generic_indicator_cascade",
               f"indicador genérico sin frecuencia: {why} -> "
               f"indicator={response['indicator'][0]}, frequency={response['frequency'][0]}")
    elif not raw_frequency and "pib" in response.get("indicator", []) and req_norm != "earliest":
        # Para consultas "earliest" no se inyecta la frecuencia por defecto;
        # el pipeline de datos (CAT13) fija la frecuencia correcta (anual).
        response["frequency"] = [inferred_freq or "q"]
        ntrace(trace, "N9", "pib_default_frequency",
               f"PIB sin frecuencia explícita -> frequency={response['frequency'][0]}")
    elif not raw_frequency and "imacec" in response.get("indicator", []):
        response["frequency"] = [inferred_freq or "m"]
        ntrace(trace, "N9", "imacec_default_frequency",
               f"IMACEC sin frecuencia explícita -> frequency={response['frequency'][0]}")
    elif not raw_frequency and inferred_freq and not response.get("frequency"):
        response["frequency"] = [inferred_freq]


# ═══════════════════════════════════════════════════════════════════════════════
# Pasos 4–7 — con el indicador FINAL
# ═══════════════════════════════════════════════════════════════════════════════

def _force_regional_nsa(
    response: Dict[str, Any], region_label: Optional[str], trace: Optional[Trace]
) -> bool:
    """N8 — el PIB regional solo existe en serie original.

    Se traza SIEMPRE que aplique, aunque el valor ya fuera ``nsa``. N8 no es un
    default sino una **restricción dura**: si N2 ya había puesto ``nsa`` por su
    cuenta, callarse acá daría a entender que la estacionalidad la decidió el
    calc_mode — y no: con calc_mode=prev_period, N2 diría ``sa`` y N8 lo pisaría
    igual. Retorna si el contexto es PIB regional (lo consume ``_final_activity``).
    """
    final_ind = _first(response.get("indicator"))
    final_reg = _first(response.get("region"))
    regional = is_regional_pib(final_ind, final_reg, region_label)
    if regional:
        prev = (response.get("seasonality") or ["-"])[0]
        overrode = f" (era {prev})" if prev != "nsa" else ""
        ntrace(trace, "N8", "pib_regional_forces_nsa",
               f"PIB regional: el cuadro solo existe en serie original, sin importar el "
               f"calc_mode -> seasonality=nsa{overrode}")
        response["seasonality"] = ["nsa"]
    return regional


def _final_activity(
    response: Dict[str, Any],
    raw: Dict[str, List[str]],
    calc_mode: Optional[str],
    regional: bool,
    trace: Optional[Trace],
) -> None:
    """N3 — la actividad FINAL: cada span traducido contra el vocabulario del
    indicador final (la cascada N9 pudo haberlo cambiado)."""
    if not raw.get("activity"):
        return
    final_ind = _first(response.get("indicator"))
    acts: List[str] = []
    for span in split_conjoined("activity", raw["activity"], final_ind):
        value, _ = resolve_activity(span, final_ind, calc_mode, regional=regional)
        if value and value not in acts:
            acts.append(value)
        elif value is None and _drops_no_mineria(span, final_ind, calc_mode):
            ntrace(trace, "N3", "no_mineria_not_in_contribution",
                   f"'{span}' no tiene desglose en PIB-contribución -> se descarta "
                   f"(abre el desglose completo)")
    response["activity"] = acts


def _promote_per_capita(
    response: Dict[str, Any],
    raw: Dict[str, List[str]],
    has_explicit_freq: bool,
    trace: Optional[Trace],
) -> None:
    """N5 — per cápita es un modificador de primera clase del INDICADOR, no una
    actividad. La detección es agnóstica a la región: en contexto regional el
    vocabulario de actividades se restringe y ocultaría la señal. Tiene prioridad
    sobre la región (cuadro nacional vs regional)."""
    if not (
        "per_capita" in (response.get("activity") or [])
        or has_per_capita_signal(raw.get("activity"), raw.get("indicator"))
    ):
        return
    was_ind = (response.get("indicator") or ["-"])[0]
    response["indicator"] = ["pib_per_capita"]
    if "per_capita" not in (response.get("activity") or []):
        response["activity"] = ["per_capita"]
    # Los cuadros de PIB per cápita (nacional y regional) son SOLO anuales.
    # Si la frecuencia no fue explícita, la cascada pudo haber fijado 'q'
    # asumiendo un PIB genérico; esa suposición ya no aplica.
    if not has_explicit_freq:
        response["frequency"] = ["a"]
        ntrace(trace, "N5", "per_capita_promotion",
               f"señal per cápita -> indicator=pib_per_capita (era {was_ind}), "
               f"activity=per_capita, frequency=a (los cuadros per cápita son solo anuales)")
    else:
        ntrace(trace, "N5", "per_capita_promotion",
               f"señal per cápita -> indicator=pib_per_capita (era {was_ind}), "
               f"activity=per_capita")


def _promote_ahorro_externo(
    response: Dict[str, Any],
    raw_indicator: Optional[str],
    trace: Optional[Trace],
) -> None:
    """N11 — ahorro externo es un indicador propio (cuadro CCNN2018_M3).

    El clasificador lo tagea como INVESTMENT (no como indicador), y los pasos
    previos lo colapsan a indicator=pib por la regla "hay investment → PIB",
    enrutándolo al cuadro de Gasto del PIB (bug: devolvía el PIB nominal). Se
    promueve de forma declarativa a partir de la entidad investment del NER.
    Con "…en términos del PIB" el NER co-emite indicator=pib junto al investment;
    esa co-ocurrencia selecciona la serie de porcentaje del PIB
    (``ahorro_externo_pib``). Es declarativo (entidad del clasificador), no regex
    sobre el texto."""
    if "ahorro_externo" not in (response.get("investment") or []):
        return
    was_ind = (response.get("indicator") or ["-"])[0]
    en_terminos_del_pib = (
        norm(raw_indicator) != "" and normalize_indicator(raw_indicator) == "pib"
    )
    response["indicator"] = ["ahorro_externo_pib" if en_terminos_del_pib else "ahorro_externo"]
    ntrace(trace, "N11", "ahorro_externo_promotion",
           f"investment=ahorro_externo{' + PIB co-mencionado' if en_terminos_del_pib else ''} "
           f"-> indicator={response['indicator'][0]} (era {was_ind}; es un indicador propio, "
           f"no un componente del Gasto del PIB)")


def _final_frequency_adjust(
    response: Dict[str, Any],
    req_norm: str,
    period_raw: List[str],
    has_explicit_freq: bool,
    trace: Optional[Trace],
) -> None:
    """N12 — ajuste final de frequency por naturaleza del indicador/período."""
    was_freq = (response.get("frequency") or ["-"])[0]
    if "imacec" in response.get("indicator", []) and not has_explicit_freq:
        response["frequency"] = ["m"]
        if was_freq != "m":
            ntrace(trace, "N12", "imacec_is_monthly",
                   f"IMACEC sin frecuencia explícita -> frequency=m (era {was_freq})")
    elif (
        req_norm in {"point", "range", "latest"}
        and "pib" in response.get("indicator", [])
        and any(is_year_only_ref(r) for r in period_raw if r)
        and not has_explicit_freq
    ):
        response["frequency"] = ["a"]
        if was_freq != "a":
            ntrace(trace, "N12", "pib_year_only_is_annual",
                   f"PIB con período de año puntual y sin frecuencia explícita "
                   f"-> frequency=a (era {was_freq})")


# ═══════════════════════════════════════════════════════════════════════════════
# Pipeline principal
# ═══════════════════════════════════════════════════════════════════════════════

def apply_entity_rules(
    raw: Dict[str, List[str]],
    normalized: Dict[str, List[str]],
    ctx: Optional[HeadContext] = None,
    trace: Optional[Trace] = None,
) -> Dict[str, Union[List[str], None]]:
    """Entidades normalizadas + contexto de la pregunta → entidades finales.

    Args:
        raw: spans crudos del NER (los miran N1, N5, N6, N9 y N10, que necesitan
            el texto original: si el span era genérico, si trae señal per cápita,
            si absorbió un "nominal", la granularidad del período…).
        normalized: la traducción previa (``normalizer.normalize_entities``).
        ctx: lo que el clasificador sabe de la pregunta (``HeadContext``).
        trace: colector **opcional**. Si se pasa una lista, se le agrega una entrada
            por cada regla que efectivamente cambió algo — la respuesta a "¿por qué
            salió IMACEC y no PIB?". Si es ``None``, las reglas solo se loguean.

    Retorna un diccionario donde cada entidad (excepto ``period``) es una lista y
    ``period`` es un rango ``[inicio, fin]`` o ``None``. La traza **no** va en ese
    diccionario: sale por ``trace``, porque el dict es ``entities.normalized`` y
    medio grafo lo itera por clave.
    """
    raw = raw or {}
    normalized = normalized or {}
    ctx = ctx or HeadContext()
    calc_mode = ctx.calc_mode
    has_explicit_freq = bool(str(_first(raw.get("frequency")) or "").strip())

    # ── Paso 1: lo dicho, con los defaults de valor único ───────────────────
    base = _single_values(raw, normalized, calc_mode, trace)

    # ── Paso 2: multi-valor ─────────────────────────────────────────────────
    resolvers = _span_resolvers(calc_mode, base)
    response: Dict[str, Any] = {}
    for key in _ENTITY_KEYS:
        if key == "period":
            continue
        spans = split_conjoined(key, raw.get(key) or [], base.get("indicator"))
        response[key] = (
            _resolve_spans(resolvers[key], spans)
            if len(spans) > 1
            else as_list(base.get(key))
        )

    # ── Paso 3: cascada indicator / frequency (N9, N10) ─────────────────────
    _cascade_indicator_frequency(response, raw, ctx, trace)

    # ── Pasos 4–7: con el indicador FINAL ───────────────────────────────────
    regional = _force_regional_nsa(response, norm(ctx.region_label) or None, trace)  # N8
    _final_activity(response, raw, calc_mode, regional, trace)                       # N3
    _promote_per_capita(response, raw, has_explicit_freq, trace)                     # N5
    _promote_ahorro_externo(response, _first(raw.get("indicator")), trace)           # N11
    _final_frequency_adjust(                                                         # N12
        response, ctx.req_form_norm, raw.get("period") or [], has_explicit_freq, trace)

    # ── Paso 8: resolver period con la frecuencia FINAL ─────────────────────
    response["period"] = resolve_period(
        raw_values=raw.get("period") or [],
        calc_mode=calc_mode,
        base_normalized=base,
        req_form=ctx.req_form,
        frequency=_first(response.get("frequency")),
    )

    return response


# ═══════════════════════════════════════════════════════════════════════════════
# N14 — la única regla que corrige un HEAD, no una entidad
# ═══════════════════════════════════════════════════════════════════════════════

def coerce_req_form_from_period_and_frequency(
    req_form: Optional[str],
    normalized_entities: Optional[Dict[str, Any]],
) -> Optional[str]:
    """N14 — si el period resuelto abarca más de un período para la frequency
    dada, convierte ``point`` / ``specific_point`` en ``range``.

    Es la única regla que corrige una **predicción del modelo** (el head
    ``req_form``) en vez de una entidad: el clasificador puede predecir ``point``
    para una pregunta cuyo período crudo en realidad cubre varios meses,
    trimestres o años (p. ej. "PIB trimestral 2020" con frecuencia trimestral
    resuelve a un rango de 4 trimestres). La corrección es determinística sobre
    el período **ya normalizado**, no una reinterpretación del modelo.

    Opera sobre datos planos (un string y un dict): no conoce ``HeadPrediction``
    ni umbrales de confianza. Quien la aplica al ``ClassificationResult`` es
    ``resolve_entities``, abajo.
    """
    rf = norm(req_form)
    if rf not in {"point", "specific_point"}:
        return req_form
    if not isinstance(normalized_entities, dict):
        return req_form

    pv = normalized_entities.get("period")
    if not isinstance(pv, list) or len(pv) < 2:
        return req_form

    start = parse_yyyymmdd(str(pv[0] or "").strip())
    end = parse_yyyymmdd(str(pv[-1] or "").strip())
    if start is None or end is None:
        return req_form

    fv = normalized_entities.get("frequency")
    fc = norm(fv[0]) if isinstance(fv, list) and fv else None

    if fc in {"a", "annual", "anual"}:
        same = start.year == end.year
    elif fc in {"q", "t", "quarterly", "trimestral"}:
        sq = ((start.month - 1) // 3) + 1
        eq = ((end.month - 1) // 3) + 1
        same = start.year == end.year and sq == eq
    else:
        same = start.year == end.year and start.month == end.month

    return req_form if same else "range"


# ═══════════════════════════════════════════════════════════════════════════════
# Entrada sobre el ClassificationResult — ATÓMICA
# ═══════════════════════════════════════════════════════════════════════════════

def resolve_entities(classification: ClassificationResult) -> Dict[str, Any]:
    """Deja las entidades de la clasificación **listas para usar**. Es atómica.

    Es la **única** entrada que debe invocar el grafo. Adentro corre los dos pasos,
    que son cosas distintas y por eso viven en paquetes distintos:

        1. ``normalizer.normalize_entities(raw)``  → traduce lo que el usuario dijo
        2. ``apply_entity_rules(...)``             → decide lo que NO dijo (N1–N12)

    …y después N14, la única regla que corrige un **head** (``req_form``).

    **El resultado del paso 1 nunca sale de esta función.** Se calcula local, se le
    pasa al paso 2, y en ``series.entities.normalized`` se escribe **solo el
    resultado final**.

    Esa atomicidad no es estética, evita un bug real. El paso 1 por sí solo produce
    una cáscara:

        indicator   []                  <- "la economia" es generico: no se traduce
        frequency   []                  <- el usuario no la dijo
        activity    []                  <- ni se intenta: su vocabulario depende
                                           del indicador FINAL, que decide el paso 2
        period      ['2024-01-01']      <- una fecha suelta, no un rango

    Si eso se publicara y el paso 2 fallara, el nodo data buscaría una serie con
    ``activity: []`` — que es **indistinguible** de "el usuario no mencionó ninguna
    actividad". Correría con basura sin poder detectarlo. Manteniendo el intermedio
    adentro, un fallo deja ``normalized`` **vacío**, que el nodo data sí sabe
    manejar.

    Publica en ``predict_raw["interpretation"]``:
      - ``entities_normalized`` — el contrato que consumen memoria y QA.
      - ``entity_rules_applied`` — la **traza**: qué regla decidió cada valor que el
        usuario no dijo. Es lo que hace respondible "¿por qué eligió IMACEC?" sin
        leer el código. Va afuera de ``entities_normalized`` porque ese dict lo itera
        por clave medio grafo.

    Es además la **aduana entre el modelo y el dominio**: el único lugar donde se
    leen los ``HeadPrediction`` y se los convierte en strings. De acá para abajo
    nadie vuelve a ver un head.

    Idempotente: si ``normalized`` ya está poblado, retorna sin recomputar.
    """
    series = classification.series
    if series.entities.normalized:
        return series.entities.normalized

    # Único punto donde se leen los heads. El label predicho se respeta tal cual:
    # la confianza no se consulta (queda en el head solo como trazabilidad).
    ctx = HeadContext(
        calc_mode=series.calc_mode.label,
        req_form=series.req_form.label,
        region_label=series.region.label,
        investment_label=series.investment.label,
    )

    # Paso 1 — traducción. Variable LOCAL: no se publica en ningún lado.
    translated = normalize_entities(series.entities.raw)

    # Paso 2 — las reglas. El resultado sigue siendo LOCAL: la publicación en
    # `series.entities.normalized` es la ÚLTIMA línea de la función, para que
    # una excepción en N14 o en el volcado a `predict_raw` deje `normalized`
    # vacío (la atomicidad prometida arriba) y no un estado a medias sin traza.
    trace: Trace = []
    resolved = apply_entity_rules(series.entities.raw, translated, ctx, trace)

    # N14 — la única regla que corrige un head. Corre con el período ya resuelto.
    coerced_req_form = coerce_req_form_from_period_and_frequency(series.req_form.label, resolved)
    if coerced_req_form != series.req_form.label:
        ntrace(trace, "N14", "coerce_req_form",
               f"el período resuelto {resolved.get('period')} abarca más de un punto para "
               f"frequency={(resolved.get('frequency') or ['-'])[0]} "
               f"-> req_form={coerced_req_form} (era {series.req_form.label})")
        series.req_form = replace(series.req_form, label=coerced_req_form)

    predict_raw = classification.predict_raw
    if isinstance(predict_raw, dict):
        interpretation_state = predict_raw.get("interpretation")
        interpretation_state = (
            dict(interpretation_state) if isinstance(interpretation_state, dict) else {}
        )
        interpretation_state["entities"] = series.entities.raw
        interpretation_state["entities_normalized"] = resolved
        interpretation_state["entity_rules_applied"] = trace
        predict_raw["interpretation"] = interpretation_state

    # Publicación — al final a propósito: es lo que hace atómica a la función.
    series.entities.normalized = resolved

    logger.debug("[RULES] Entidades tras las reglas: %s", resolved)
    return resolved


__all__ = [
    "HeadContext",
    "resolve_entities",
    "apply_entity_rules",
    "coerce_req_form_from_period_and_frequency",
    "is_regional_pib",
    "infer_indicator",
    "default_seasonality",
]
