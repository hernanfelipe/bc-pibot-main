"""Suite de regresión para el fix "primer dato" (earliest) de PIB / IMACEC.

Dos capas:

  1. DETERMINISTA (siempre corre, sin LLM): valida el comportamiento de las
     reglas de negocio y del anchor de datos a partir de las ENTIDADES del
     clasificador (req_form_cls, indicator_ent, frequency_ent, seasonality_ent,
     date_direction), NO del string de la pregunta. Cubre los 5 casos base, los
     parafraseos (A1-A3, B1) a nivel de "dada la entidad earliest, la regla
     resuelve el cuadro correcto", y los controles negativos (C1, C2).

  2. INTEGRACIÓN (marcada @pytest.mark.integration, se salta si el servicio no
     responde): envía las 11 consultas al contenedor real vía
     http://localhost:8512/api/chat/invoke y valida periodo/valor esperados con
     tolerancia a la variabilidad del LLM (reintentos acotados). Es la capa que
     valida que el CLASIFICADOR mapea los parafraseos ("fue", "más antiguo",
     "publicado") a req_form_cls=earliest sin regex por frase.

Ejecutar solo determinista:   pytest tests/test_earliest_pib_imacec.py -m "not integration"
Ejecutar integración:         pytest tests/test_earliest_pib_imacec.py -m integration
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

import pytest

from orchestrator.data._business_rules import ResolvedEntities, apply_business_rules
from orchestrator.data.catalog_data_search import search_output_payloads
from orchestrator.graph.nodes.data import _build_search_kwargs

DATA_STORE = "orchestrator/memory/data_store"
ENDPOINT = os.getenv("PIBOT_ENDPOINT", "http://localhost:8512/api/chat/invoke")


# ===========================================================================
# CAPA 1 — DETERMINISTA (reglas de negocio, sin LLM)
# ===========================================================================
#
# Cada caso declara las ENTIDADES que el clasificador JointBERT produce para la
# consulta (confirmadas contra los logs en vivo del contenedor). El test aplica
# apply_business_rules y verifica el ruteo resultante.
#
# id, indicator_ent, seasonality_ent, frequency_ent(None=no especificada),
#     expected_freq, expected_hist, expected_price, expected_calc, expected_dd
EARLIEST_ENTITY_CASES = [
    ("case1_pib_anual",       "pib",    None, None, "a", 1,    "co",  None,          "earliest"),
    ("case2_imacec",          "imacec", None, "m",  "m", None, None,  None,          "earliest"),
    ("case3_pib_trimestral",  "pib",    None, "q",  "q", 0,    "enc", None,          "earliest"),
    ("case4_imacec_sa",       "imacec", "sa", "m",  "m", None, None,  "prev_period", "earliest"),
    ("case5_pib_sa",          "pib",    "sa", None, "q", 0,    "enc", "prev_period", "earliest"),
    # Parafraseos: mismas entidades que su caso base (el clasificador mapea
    # "fue" / "más antiguo" / "publicado" a req_form_cls=earliest).
    ("A1_primer_imacec_fue",  "imacec", None, "m",  "m", None, None,  None,          "earliest"),
    ("A2_imacec_mas_antiguo", "imacec", None, None, "m", None, None,  None,          "earliest"),
    ("A3_imacec_hist_antiguo","imacec", None, None, "m", None, None,  None,          "earliest"),
    ("B1_primer_pib_public",  "pib",    None, None, "a", 1,    "co",  None,          "earliest"),
]


@pytest.mark.parametrize(
    "cid,ind,sea,freq_in,exp_freq,exp_hist,exp_price,exp_calc,exp_dd",
    EARLIEST_ENTITY_CASES,
    ids=[c[0] for c in EARLIEST_ENTITY_CASES],
)
def test_earliest_rules_resolution(cid, ind, sea, freq_in, exp_freq, exp_hist, exp_price, exp_calc, exp_dd):
    """Dada la entidad req_form_cls=earliest + indicador/estacionalidad, las
    reglas resuelven frecuencia/hist/price/calc/date_direction correctos."""
    ent = ResolvedEntities(
        indicator_ent=ind,
        seasonality_ent=sea,
        frequency_ent=freq_in,
        req_form_cls="earliest",
        calc_mode_cls="original",
        activity_cls="none",
        region_cls="none",
        investment_cls="none",
        question=cid,
    )
    apply_business_rules(ent)
    assert ent.date_direction == exp_dd, f"{cid}: date_direction"
    assert ent.frequency_ent == exp_freq, f"{cid}: frequency_ent"
    assert ent.hist == exp_hist, f"{cid}: hist"
    if exp_price is not None:
        assert ent.price == exp_price, f"{cid}: price"
    if exp_calc is not None:
        assert str(ent.calc_mode_cls).lower() == exp_calc, f"{cid}: calc_mode"


@pytest.mark.parametrize(
    "cid,ind,sea,freq_in,exp_freq,exp_hist,exp_price,exp_calc,exp_dd",
    EARLIEST_ENTITY_CASES,
    ids=[c[0] for c in EARLIEST_ENTITY_CASES],
)
def test_earliest_resolves_to_payload(cid, ind, sea, freq_in, exp_freq, exp_hist, exp_price, exp_calc, exp_dd):
    """Ningún caso earliest debe caer al fallback "serie no encontrada":
    la búsqueda en data_store devuelve >=1 payload."""
    ent = ResolvedEntities(
        indicator_ent=ind,
        seasonality_ent=sea,
        frequency_ent=freq_in,
        req_form_cls="earliest",
        calc_mode_cls="original",
        activity_cls="none",
        region_cls="none",
        investment_cls="none",
        question=cid,
    )
    apply_business_rules(ent)
    kwargs = _build_search_kwargs(ent)
    matches = search_output_payloads(DATA_STORE, **kwargs)
    assert len(matches) >= 1, f"{cid}: sin payload (kwargs={kwargs})"


# ---- Controles negativos: earliest NO debe dispararse ----------------------

def test_C1_region_santiago_no_earliest():
    """C1: PIB regional (Santiago) sin req_form=earliest → NO earliest defaults
    (freq no forzada a anual, hist no=1, sin date_direction=earliest)."""
    ent = ResolvedEntities(
        indicator_ent="pib",
        region_ent="metropolitana",
        region_cls="specific",
        frequency_ent="q",
        req_form_cls="point",
        calc_mode_cls="original",
        activity_cls="none",
        investment_cls="none",
        question="Cual es el pib de la region de Santiago",
    )
    apply_business_rules(ent)
    assert ent.date_direction != "earliest"
    assert ent.hist == 0                      # Rule13: PIB regional → hist=0
    assert ent.frequency_ent == "q"           # NO forzada a "a" por earliest


def test_C2_region_araucania_desde_1990_no_earliest():
    """C2: PIB regional con rango explícito 'desde 1990' → date_direction NO
    earliest; el período de inicio se conserva (1990), no un default earliest."""
    ent = ResolvedEntities(
        indicator_ent="pib",
        region_ent="araucania",
        region_cls="specific",
        frequency_ent="a",
        period_ent=["1990-01-01"],
        req_form_cls="range",
        calc_mode_cls="original",
        activity_cls="none",
        investment_cls="none",
        question="Cual es la serie del pib de la araucania desde 1990",
    )
    apply_business_rules(ent)
    assert ent.date_direction != "earliest"
    assert ent.hist == 0
    # El período explícito 1990 se conserva (no se reescribe a un default nacional).
    assert any("1990" in str(p) for p in (ent.period_ent or [])), "período 1990 perdido"


# ---- Anchor de datos: primer período/valor correcto por caso ---------------

ANCHOR_CASES = [
    # cid, payload_file, freq_key, expected_first_period, has_first_yoy, has_first_pct
    ("case1_pib_anual",
     "gasto_del_producto_interno_bruto_informacion_historica_a_precios_corrientes_anual_desde_1960_miles_de_millones_de_pesos_A.json",
     "A", "1960", True, False),
    ("case2_imacec",
     "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_M.json",
     "M", "1996-01", True, False),
    ("case3_pib_trimestral",
     "pib_referencia_2018_miles_de_millones_de_pesos_T.json",
     "T", "1996-Q1", True, True),
    ("case4_imacec_sa",
     "imacec_volumen_a_precios_del_ano_anterior_encadenado_desestacionalizado_series_empalmadas_promedio_2018_100_M.json",
     "M", "1996-01", False, True),
    ("case5_pib_sa",
     "pib_referencia_2018_miles_de_millones_de_pesos_T.json",
     "T", "1996-Q1", True, True),
]


@pytest.mark.parametrize(
    "cid,fname,freq,exp_period,has_yoy,has_pct",
    ANCHOR_CASES,
    ids=[c[0] for c in ANCHOR_CASES],
)
def test_earliest_anchor_first_period(cid, fname, freq, exp_period, has_yoy, has_pct):
    """El anchor (_compute_first_available) expone el primer período y la primera
    variación disponible del cuadro correcto."""
    from orchestrator.data._instructions import _compute_first_available_from_observations
    path = os.path.join(DATA_STORE, fname)
    if not os.path.exists(path):
        pytest.skip(f"payload no encontrado: {fname}")
    payload = json.load(open(path, encoding="utf-8"))
    fa = _compute_first_available_from_observations(payload)
    assert freq in fa, f"{cid}: frecuencia {freq} ausente en anchor"
    block = fa[freq]
    assert str(block.get("period")) == exp_period, f"{cid}: primer período"
    if has_yoy:
        assert block.get("first_yoy_period") is not None, f"{cid}: falta first_yoy"
    if has_pct:
        assert block.get("first_pct_period") is not None, f"{cid}: falta first_pct"


# ===========================================================================
# CAPA 2 — INTEGRACIÓN (contenedor real; tolerante a variabilidad LLM)
# ===========================================================================

def _invoke(message: str, timeout: float = 90.0) -> str:
    body = json.dumps({"message": message}).encode("utf-8")
    req = urllib.request.Request(ENDPOINT, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return str(data.get("response") or "")


def _service_up() -> bool:
    try:
        _invoke("ping", timeout=10.0)
        return True
    except Exception:
        return False


def _norm(text: str) -> str:
    return re.sub(r"[\s*]+", " ", text or "").lower()


def _prose(text: str) -> str:
    """Solo el cuerpo de la respuesta (sin Fuente/URL, CSV ni followups), para
    que tokens como '2026' del parámetro cbFechaTermino de la URL no generen
    falsos positivos en los chequeos must_not."""
    body = str(text or "")
    for sep in ("**Fuente", "##CSV_DOWNLOAD", "##FOLLOWUP", "🔗"):
        body = body.split(sep)[0]
    return body


# id, pregunta, tokens que DEBEN aparecer (en alguno de los reintentos),
#     tokens que NO deben aparecer
# NOTA (corrección BDE): el cuadro CCNN_HIST18_CORR publica la serie nominal
# EMPALMADA referencia 2018 (F032.PIB.FLU.N.CLP.HIST18...). Antes se ingestaba el
# vintage antiguo (...HIST..., 1960-2015), cuyo nivel 1960 era 4,381696 y cuya
# variación 1961 daba 12,3. Con la serie correcta el nivel 1960 es 0,00463221 y
# la variación 1961 es 12,2, idéntico al cuadro publicado.
INTEGRATION_CASES = [
    ("case1", "Cual es el primer PIB de Chile",
     [["1960"], ["0,005", "0,00463221"]], []),
    ("case2", "Cual es el primer IMACEC",
     [["1996-01"], ["42,49"]], []),
    ("case3", "Cual fue el primer PIB trimestral",
     [["1996-q1"], ["20.264", "20264"]], []),
    ("case4", "Cual es el primer IMACEC desestacionalizado",
     [["1996-02"], ["1,2"]], ["2026"]),
    ("case5", "Cual es el primer PIB desestacionalizado",
     [["1996-q2"], ["1,0"]], ["2026"]),
    ("A1", "Cual fue el primer imacec",
     [["1996-01"], ["42,49"]], []),
    ("A2", "Cual es el valor del imacec mas antiguo",
     [["1996-01"], ["42,49"]], []),
    ("A3", "Cual es el valor del imacec historico disponible mas antiguo",
     [["1996-01"], ["42,49"]], []),
    ("B1", "Cual fue el primer pib publicado",
     [["1960"], ["0,005", "0,00463221"]], []),
    # Controles negativos: earliest NO debe filtrarse
    ("C1", "Cual es el pib de la region de Santiago",
     [["metropolitana", "santiago"]], ["1960", "0,00463221", "0.00463221"]),
    ("C2", "Cual es la serie del pib de la araucania desde 1990",
     [["1990", "2013"]], []),
]


@pytest.mark.integration
@pytest.mark.parametrize(
    "cid,question,must_groups,must_not",
    INTEGRATION_CASES,
    ids=[c[0] for c in INTEGRATION_CASES],
)
def test_integration_live(cid, question, must_groups, must_not):
    if not _service_up():
        pytest.skip(f"servicio no disponible en {ENDPOINT}")

    # Reintentos acotados: el LLM es estocástico; se acepta si ALGÚN intento
    # cumple todos los grupos "must" y ninguno de los "must_not".
    attempts = 3
    last = ""
    for _ in range(attempts):
        resp = _invoke(question)
        last = resp
        prose = _norm(_prose(resp))       # cuerpo de la respuesta (sin URL/footer)
        full = _norm(resp)                # respuesta completa (para tokens must)
        ok_must = all(any(tok.lower() in full for tok in group) for group in must_groups)
        ok_not = all(tok.lower() not in prose for tok in must_not)
        if ok_must and ok_not:
            break
    else:
        prose = _norm(_prose(last))
        full = _norm(last)
        for group in must_groups:
            assert any(tok.lower() in full for tok in group), f"{cid}: falta uno de {group}\n---\n{last[:500]}"
        for tok in must_not:
            assert tok.lower() not in prose, f"{cid}: token prohibido en el cuerpo '{tok}'\n---\n{last[:500]}"
