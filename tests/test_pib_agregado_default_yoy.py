"""Rule21 — el PIB AGREGADO NACIONAL se responde con la variación interanual.

Bug corregido (3 consultas críticas del PIB):
  - "cual es el pib del 2025"                     → entregaba 215.645,5 miles de
                                                     millones de pesos encadenados
  - "cual es el valor del pib del ultimo trimestre" → entregaba 52.958,5
  - "cual es el pib de los dos ultimos años"       → entregaba 210.469,5 y 215.645,5

Causa: `Rule14` cubre el PIB regional y `Rule18` el PIB por actividad, pero no
existía la regla equivalente para el agregado nacional. El clasificador dejaba
`calc_mode=original`, con lo que `_is_level_only_query` (escalón 4) devolvía True
y se inyectaba el prefetch de NIVEL, que elimina `yoy_pct`/`pct` de los records:
el LLM quedaba físicamente imposibilitado de reportar la variación.

Corrección: `Rule21_PibAgregadoDefaultYoY` fuerza `calc_mode_cls='yoy'` (y
`seasonality_ent='nsa'` cuando viene vacío, para no alternar entre la serie
original y la desestacionalizada del mismo cuadro). El cuadro y la serie NO
cambian: "PIB, referencia 2018" declara calc_mode ['original','prev_period','yoy'].

Los casos de NIVEL (nivel/monto/en pesos/nominal/per cápita/ahorro externo/primer
dato histórico) deben permanecer intactos: están cubiertos como controles negativos.
"""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pytest

from rules.post_classifier import (
    ResolvedEntities,
    Rule09_NivelesNominales,
    Rule13_Historicos,
    Rule14_PibRegionalDefaultYoY,
    Rule18_PibActivityDefaultYoY,
    Rule20_CoberturaTerritorialYMetrica,
    Rule21_PibAgregadoDefaultYoY,
    _RULES_PIPELINE,
    apply_business_rules,
)
from orchestrator.graph.nodes.data import _build_search_kwargs, _filter_series_by_entities
from orchestrator.data.catalog_data_search import search_output_payloads
from orchestrator.data._instructions import (
    _build_metric_priority_instruction,
    _is_level_only_query,
)
from orchestrator.data._prefetch import _build_level_prefetch_messages
from orchestrator.data._export import _build_filtered_source_url


_DATA_STORE_DIR = (
    Path(__file__).resolve().parent.parent
    / "orchestrator" / "memory" / "data_store"
)

_CUADRO_PIB = "PIB, referencia 2018 (miles de millones de pesos)"
_SERIE_PIB_NSA_ENC = "F032.PIB.FLU.R.CLP.EP18.Z.Z.0.T"


def _resolve(**kwargs) -> dict:
    """Replica la cadena real del data node contra el data_store en disco.

    Mismo patrón que tests/test_nivel_pib_nacional_regional.py: reglas →
    search_kwargs → search_output_payloads → filtro de series → prefetch de
    nivel → URL de referencia. Sin red y sin mockear el modelo ML.
    """
    base = dict(
        activity_cls="none",
        investment_cls="none",
        region_cls="none",
        intent_cls="value",
        calc_mode_cls="original",
        period_ent=[],
    )
    base.update(kwargs)
    ent = ResolvedEntities(**base)
    apply_business_rules(ent)
    ctx = asdict(ent)

    matches = search_output_payloads(str(_DATA_STORE_DIR), **_build_search_kwargs(ent))
    out = {
        "ent": ent,
        "ctx": ctx,
        "fired": any(r["category"] == "CAT21" for r in ent.applied_rules),
        "calc_mode_cls": ent.calc_mode_cls,
        "seasonality_ent": ent.seasonality_ent,
        "price": ent.price,
        "level_only": _is_level_only_query(ent.question, ctx),
        "cuadro": matches[0]["cuadro_name"] if matches else None,
        "series_ids": [],
        "prefetch": None,
        "url": None,
        "record": None,
    }
    if not matches:
        return out

    obs = _filter_series_by_entities(matches[0]["payload"], ent)
    out["obs"] = obs
    out["series_ids"] = [s.get("series_id") for s in (obs.get("series") or [])]
    pf = _build_level_prefetch_messages(ent.question, ctx, obs)
    out["prefetch"] = pf
    freq = {"a": "A", "q": "T", "m": "M"}.get(
        str(ent.frequency_ent or "").strip().lower(), "A"
    )
    out["url"] = _build_filtered_source_url(
        obs, ctx, {"series_id": out["series_ids"][0] if out["series_ids"] else "", "frequency": freq}
    )
    return out


def _record(res: dict, period: str) -> dict | None:
    """Record del período pedido en la primera serie tras el filtro."""
    freq = {"a": "A", "q": "T", "m": "M"}.get(
        str(res["ent"].frequency_ent or "").strip().lower(), "A"
    )
    for series in res["obs"].get("series") or []:
        for rec in ((series.get("data") or {}).get(freq) or {}).get("records") or []:
            if str(rec.get("period")) == period:
                return rec
    return None


# ---------------------------------------------------------------------------
# Las 3 consultas críticas del reporte
# ---------------------------------------------------------------------------

def test_pib_anual_2025_reporta_variacion_no_nivel():
    """"cual es el pib del 2025" → variación interanual, sin prefetch de nivel."""
    res = _resolve(
        indicator_ent="pib", frequency_ent="a", req_form_cls="point",
        period_ent=["2025"], question="cual es el pib del 2025",
    )
    assert res["fired"] is True
    assert res["calc_mode_cls"] == "yoy"
    assert res["seasonality_ent"] == "nsa", "serie original: es la cifra de titular"
    assert res["level_only"] is False
    assert res["prefetch"] is None, "el prefetch de nivel borra yoy_pct de los records"
    assert res["cuadro"] == _CUADRO_PIB, "el cuadro NO cambia al pasar a yoy"
    assert res["series_ids"] == [_SERIE_PIB_NSA_ENC], "una sola serie: sin ambigüedad nsa/sa"

    rec = _record(res, "2025")
    assert rec is not None and rec.get("yoy_pct") is not None, (
        "la variación debe estar disponible para el LLM"
    )

    url = res["url"]
    assert "cbCalculo=YTYPCT" in url, "el enlace BDE debe abrir la tabla de variación"
    assert "cbFechaInicio=2025" in url and "cbFechaTermino=2025" in url


def test_pib_ultimo_trimestre_reporta_variacion_no_nivel():
    """"cual es el valor del pib del ultimo trimestre" → variación interanual.

    "el valor" NO es solicitud de nivel (así lo dice el propio SYSTEM_PROMPT).
    """
    res = _resolve(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        question="cual es el valor del pib del ultimo trimestre",
    )
    assert res["fired"] is True
    assert res["calc_mode_cls"] == "yoy"
    assert res["level_only"] is False
    assert res["prefetch"] is None
    assert res["cuadro"] == _CUADRO_PIB
    assert res["series_ids"] == [_SERIE_PIB_NSA_ENC], (
        "sin filtro de estacionalidad el LLM alternaba entre -0,5% (nsa) y +0,2% (sa)"
    )

    rec = _record(res, "2026-Q1")
    assert rec is not None and rec.get("yoy_pct") is not None
    assert "cbCalculo=YTYPCT" in res["url"]


def test_pib_dos_ultimos_anos_reporta_variacion_no_nivel():
    """"cual es el pib de los dos ultimos años" → variación interanual (req_form=range)."""
    res = _resolve(
        indicator_ent="pib", frequency_ent="a", req_form_cls="range",
        period_ent=["2024", "2025"], question="cual es el pib de los dos ultimos años",
    )
    assert res["fired"] is True
    assert res["calc_mode_cls"] == "yoy"
    assert res["level_only"] is False
    assert res["prefetch"] is None
    assert res["cuadro"] == _CUADRO_PIB

    for period in ("2024", "2025"):
        rec = _record(res, period)
        assert rec is not None and rec.get("yoy_pct") is not None, period
    assert "cbCalculo=YTYPCT" in res["url"]


# ---------------------------------------------------------------------------
# Paráfrasis: la misma pregunta formulada de otra manera resuelve igual
# ---------------------------------------------------------------------------

PARAFRASIS = [
    ("cual es el pib", "q", "latest", []),
    ("dame el pib", "q", "latest", []),
    ("pib actual", "q", "latest", []),
    ("cuanto fue el pib en 2024", "a", "point", ["2024"]),
    ("necesito el dato del pib", "q", "latest", []),
    ("cual fue el pib el 2023", "a", "point", ["2023"]),
    ("cual es la cifra del pib", "q", "latest", []),
]


@pytest.mark.parametrize(
    "question,freq,req_form,period",
    PARAFRASIS,
    ids=[c[0][:40] for c in PARAFRASIS],
)
def test_parafrasis_del_pib_agregado_resuelven_a_yoy(question, freq, req_form, period):
    res = _resolve(
        indicator_ent="pib", frequency_ent=freq, req_form_cls=req_form,
        period_ent=period, question=question,
    )
    assert res["fired"] is True, f"{question!r} debe activar Rule21"
    assert res["calc_mode_cls"] == "yoy"
    assert res["level_only"] is False
    assert res["prefetch"] is None


def test_instruccion_de_metrica_yoy_esta_disponible():
    """Con calc_mode='yoy' el LLM recibe la regla estricta de variación."""
    instruction = _build_metric_priority_instruction("yoy")
    assert instruction is not None
    assert "yoy_pct" in instruction


# ---------------------------------------------------------------------------
# Controles negativos: hints léxicos de NIVEL (fix/PLAN_01 y PLAN_02 intactos)
# ---------------------------------------------------------------------------

def test_nivel_explicito_sigue_entregando_nivel():
    """Regresión de test_nivel_pib_nacional_regional::case2 — no debe cambiar."""
    res = _resolve(
        indicator_ent="pib", frequency_ent="a", req_form_cls="point",
        period_ent=["2025"], question="cual fue el nivel del pib el 2025",
    )
    assert res["fired"] is False, "hint de nivel → Rule21 no dispara"
    assert res["calc_mode_cls"] == "original", "Rule09 gana sobre el default yoy"
    assert res["level_only"] is True
    assert res["prefetch"] is not None
    assert "cbCalculo=NONE" in res["url"]


LEVEL_HINT_CASES = [
    "cual fue el nivel del pib",
    "cual es el monto del pib",
    "cual es el valor del pib en pesos",
    "cuantos pesos es el pib",
    "cual es el pib en miles de millones",
    "cuanto asciende el pib",
    "a cuanto asciende el pib",
]


@pytest.mark.parametrize("question", LEVEL_HINT_CASES, ids=[c[:38] for c in LEVEL_HINT_CASES])
def test_hints_lexicos_de_nivel_no_activan_la_regla(question):
    res = _resolve(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest", question=question,
    )
    assert res["fired"] is False, f"{question!r} pide el NIVEL"
    assert res["calc_mode_cls"] != "yoy"


PRICE_CASES = [
    "cual es el pib nominal del 2025",
    "cual es el pib a precios corrientes",
    "cual es el pib real",
]


@pytest.mark.parametrize("question", PRICE_CASES, ids=[c[:38] for c in PRICE_CASES])
def test_nominal_y_precios_corrientes_siguen_en_nivel(question):
    res = _resolve(
        indicator_ent="pib", frequency_ent="a", req_form_cls="point",
        period_ent=["2025"], question=question,
    )
    assert res["fired"] is False
    assert res["price"] == "co", "Rule09 marca precios corrientes"
    assert res["calc_mode_cls"] != "yoy"


# ---------------------------------------------------------------------------
# Controles negativos: otros indicadores
# ---------------------------------------------------------------------------

def test_pib_per_capita_sigue_siendo_nivel():
    res = _resolve(
        indicator_ent="pib_per_capita", frequency_ent="a", req_form_cls="latest",
        question="cual es el pib per capita",
    )
    assert res["fired"] is False
    assert res["calc_mode_cls"] != "yoy"


def test_ahorro_externo_sigue_en_nivel_a_precios_corrientes():
    """Rule20 PLAN-A: el ahorro externo NUNCA se reporta como variación."""
    res = _resolve(
        indicator_ent="ahorro_externo", frequency_ent="q", req_form_cls="point",
        period_ent=["2026-Q1"],
        question="cual fue el ahorro externo del primer trimestre 2026",
    )
    assert res["fired"] is False
    assert res["calc_mode_cls"] == "original"
    assert res["price"] == "co"
    assert res["ent"].answer_note is not None


def test_imacec_no_se_ve_afectado():
    res = _resolve(
        indicator_ent="imacec", frequency_ent="m", req_form_cls="latest",
        calc_mode_cls="", question="cual es el valor del ultimo imacec",
    )
    assert res["fired"] is False, "Rule21 es sólo para PIB"
    assert res["level_only"] is False


# ---------------------------------------------------------------------------
# Controles negativos: territorio, actividad y componentes del gasto
# ---------------------------------------------------------------------------

def test_pib_regional_lo_sigue_resolviendo_rule14():
    res = _resolve(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        region_cls="specific", region_ent="atacama", seasonality_ent="nsa",
        question="cual es el pib de atacama",
    )
    assert res["fired"] is False, "el territorio es competencia de Rule14"
    assert res["calc_mode_cls"] == "yoy"
    assert any(r["category"] == "CAT14" for r in res["ent"].applied_rules)


def test_nivel_pib_regional_sigue_en_nivel():
    res = _resolve(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        region_cls="specific", region_ent="atacama", seasonality_ent="nsa",
        question="cual es el nivel del pib de atacama",
    )
    assert res["fired"] is False
    assert res["price"] == "enc", "el PIB regional no tiene cuadro nominal"
    assert res["calc_mode_cls"] == "original"


def test_pib_por_actividad_lo_sigue_resolviendo_rule18():
    res = _resolve(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        activity_cls="specific", activity_ent="mineria", question="cual es el pib minero",
    )
    assert res["fired"] is False, "la actividad es competencia de Rule18"
    assert res["calc_mode_cls"] == "yoy"
    assert any(r["category"] == "CAT18" for r in res["ent"].applied_rules)


BLOQUEO_POR_DESGLOSE = [
    ("region_cls", "general", "ranking regional"),
    ("activity_cls", "general", "apertura por actividad"),
    ("activity_cls", "specific", "actividad específica"),
    ("investment_cls", "general", "componentes del gasto"),
    ("investment_cls", "specific", "componente del gasto específico"),
]


@pytest.mark.parametrize(
    "field,value,motivo",
    BLOQUEO_POR_DESGLOSE,
    ids=[f"{c[0]}={c[1]}" for c in BLOQUEO_POR_DESGLOSE],
)
def test_cualquier_desglose_bloquea_la_regla(field, value, motivo):
    """'general' NO cuenta como vacío: hay desglose y la regla no debe reclamar
    la consulta como agregado nacional."""
    kwargs = dict(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        intent_cls="value", calc_mode_cls="original",
        activity_cls="none", investment_cls="none", region_cls="none",
        question="cual es el pib",
    )
    kwargs[field] = value
    ent = ResolvedEntities(**kwargs)
    Rule21_PibAgregadoDefaultYoY.force_yoy(ent)
    assert ent.calc_mode_cls == "original", motivo
    assert ent.applied_rules == []


# ---------------------------------------------------------------------------
# Controles negativos: temporalidad e histórico (fix/PLAN_01_HISTORIA)
# ---------------------------------------------------------------------------

def test_primer_dato_historico_no_se_ve_afectado():
    res = _resolve(
        indicator_ent="pib", frequency_ent="a", req_form_cls="earliest",
        question="cual fue el primer pib",
    )
    assert res["fired"] is False
    assert res["ent"].date_direction == "earliest"
    assert res["calc_mode_cls"] != "yoy"


def test_familia_historica_no_se_ve_afectada():
    res = _resolve(
        indicator_ent="pib", frequency_ent="a", req_form_cls="range",
        period_ent=["1961", "1970"], question="cual es el pib entre 1961 y 1970",
    )
    assert res["fired"] is False, "hist=1 congela la familia histórica"
    assert str(res["ent"].hist) == "1"


CALC_MODES_PRESERVADOS = ["yoy", "prev_period", "share", "contribution"]


@pytest.mark.parametrize("calc_mode", CALC_MODES_PRESERVADOS)
def test_calc_modes_ya_resueltos_no_se_pisan(calc_mode):
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        intent_cls="value", calc_mode_cls=calc_mode,
        activity_cls="none", investment_cls="none", region_cls="none",
        question="cual es el pib",
    )
    Rule21_PibAgregadoDefaultYoY.force_yoy(ent)
    assert ent.calc_mode_cls == calc_mode


def test_velocidad_nacional_conserva_prev_period():
    res = _resolve(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        calc_mode_cls="prev_period", seasonality_ent="sa",
        question="la velocidad del pib",
    )
    assert res["fired"] is False
    assert res["calc_mode_cls"] == "prev_period"
    assert res["seasonality_ent"] == "sa", "no se pisa la estacionalidad pedida"


REQ_FORMS_NO_APLICAN = ["earliest", "specific_point", "none", ""]


@pytest.mark.parametrize("req_form", REQ_FORMS_NO_APLICAN, ids=[r or "vacio" for r in REQ_FORMS_NO_APLICAN])
def test_req_forms_fuera_de_alcance(req_form):
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", req_form_cls=req_form,
        intent_cls="value", calc_mode_cls="original",
        activity_cls="none", investment_cls="none", region_cls="none",
        question="cual es el pib",
    )
    Rule21_PibAgregadoDefaultYoY.force_yoy(ent)
    assert ent.calc_mode_cls == "original"


def test_seasonality_explicita_no_se_pisa():
    """Si el usuario pidió la serie desestacionalizada, se respeta."""
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        intent_cls="value", calc_mode_cls="original", seasonality_ent="sa",
        activity_cls="none", investment_cls="none", region_cls="none",
        question="cual es el pib",
    )
    Rule21_PibAgregadoDefaultYoY.force_yoy(ent)
    assert ent.calc_mode_cls == "yoy"
    assert ent.seasonality_ent == "sa"


# ---------------------------------------------------------------------------
# Contrato de orden en el pipeline
# ---------------------------------------------------------------------------

def test_rule21_corre_despues_de_las_reglas_de_las_que_depende():
    """El orden es carga estructural: Rule21 sólo puede decidir cuando price,
    hist/date_direction, territorio, región y actividad ya están resueltos."""
    idx = _RULES_PIPELINE.index(Rule21_PibAgregadoDefaultYoY.force_yoy)
    for dependency in (
        Rule20_CoberturaTerritorialYMetrica.resolve_territorio,
        Rule20_CoberturaTerritorialYMetrica.force_ahorro_externo_nivel,
        Rule09_NivelesNominales.assign_price,
        Rule13_Historicos.apply_floor,
        Rule14_PibRegionalDefaultYoY.force_yoy,
        Rule18_PibActivityDefaultYoY.force_yoy,
    ):
        assert idx > _RULES_PIPELINE.index(dependency), (
            f"Rule21 debe correr después de {dependency.__qualname__}"
        )
