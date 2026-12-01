"""Tests de las consultas de HISTORIA (Rule19_HistoriaPublicacion).

Cubre las 10 consultas de ``fix/FIXED.xlsx`` y sus PARÁFRASIS, de modo que la
misma pregunta formulada de otra manera siga entregando la respuesta correcta:

  · "¿desde cuándo se publica X?" / "¿cuándo se publicó el primer X?"
    → año de inicio + UN enlace al cuadro de la BDE (sin cifras, sin footer).
  · "¿cuál es el X más antiguo?" (sin pedir el valor) → misma respuesta.
  · "¿cuántas/cuáles compilaciones de referencia existen?" → lista + BDE.

Y protege por regresión las consultas que deben SEGUIR respondiéndose con
cifras por el nodo DATA (p.ej. "cuál es el *valor* del imacec más antiguo").

No se mockea el modelo ML: las funciones bajo prueba son deterministas.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from orchestrator.graph.nodes.llm import _contains_link, make_rag_node
from rules.post_classifier import (
    Rule19_HistoriaPublicacion,
    _build_history_answer,
    _is_history_method_intent,
)

URL_CORR = Rule19_HistoriaPublicacion.URL_HIST_CORR
URL_PPAG = Rule19_HistoriaPublicacion.URL_HIST_PPAG
URL_BDE = Rule19_HistoriaPublicacion.URL_BDE_ROOT

_URL_RE = re.compile(r"https?://\S+")


# ---------------------------------------------------------------------------
# 1) Consultas de FIXED.xlsx + paráfrasis → respuesta determinista con 1 enlace
# ---------------------------------------------------------------------------
# (consulta, año esperado, URL esperada)
HISTORY_CASES = [
    # --- fila 2/3/4 y paráfrasis: PIB -------------------------------------
    ("Cuando se publico el primer pib", "1960", URL_CORR),
    ("Desde cuando se publica el PIB", "1960", URL_CORR),
    ("Cual es el PIB mas antiguo", "1960", URL_CORR),
    ("¿en qué año se publicó el primer PIB?", "1960", URL_CORR),
    ("¿desde qué año se publica el PIB?", "1960", URL_CORR),
    ("desde cuándo se publica el producto interno bruto", "1960", URL_CORR),
    ("cuál es el producto interno bruto más antiguo", "1960", URL_CORR),
    # --- fila 5 y paráfrasis: inversión / FBCF ----------------------------
    ("Desde cuando se publica la inversión en Chile", "1960", URL_CORR),
    ("¿desde cuándo se publica la FBCF?", "1960", URL_CORR),
    ("desde qué año se publica la formación bruta de capital fijo", "1960", URL_CORR),
    # --- fila 6 y paráfrasis: demanda interna -----------------------------
    ("Desde cuando se publica la demanda interna", "1960", URL_CORR),
    ("¿desde qué año se publica la demanda interna?", "1960", URL_CORR),
    # --- fila 7 y paráfrasis: ahorro (cuadro DISTINTO: PPAG) --------------
    ("Desde cuando se publica el ahorro", "1960", URL_PPAG),
    ("¿desde cuándo se publica el ahorro en Chile?", "1960", URL_PPAG),
    # --- fila 8 y paráfrasis: exportaciones / importaciones ---------------
    ("Desde cuando se publica las exportaciones o importaciones", "1960", URL_CORR),
    ("¿desde cuándo se publican las exportaciones?", "1960", URL_CORR),
    ("desde qué año se publican las importaciones", "1960", URL_CORR),
    # --- IMACEC: piso 1996 y cuadro propio --------------------------------
    ("Desde cuando se publica el IMACEC", "1996", Rule19_HistoriaPublicacion.URL_IMACEC),
]


@pytest.mark.parametrize(
    "question,expected_year,expected_url",
    HISTORY_CASES,
    ids=[c[0][:45] for c in HISTORY_CASES],
)
def test_history_answer_has_year_url_and_single_reference(
    question, expected_year, expected_url
):
    assert _is_history_method_intent(question) is True

    answer = _build_history_answer(question)
    assert answer, f"sin respuesta determinista para {question!r}"
    assert expected_year in answer
    # La URL va SOLO en el footer de fuente, como hipervínculo markdown.
    assert f"]({expected_url})" in answer
    # Requisito 3: UNA sola referencia, nunca doble.
    assert len(_URL_RE.findall(answer)) == 1
    # Sin cifras de la serie (respuesta metodológica, no de datos).
    assert "miles de millones" not in answer.lower()
    # Redacción literal a fix/FIXED.xlsx.
    assert "base de datos estadísticos (series empalmadas)" in answer
    assert "(referencia 2018)" in answer
    # Formato de fuente estándar (igual al del nodo DATA).
    assert answer.endswith(
        f"**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)]({expected_url}) "
        "del Banco Central de Chile."
    )


def _footer(url: str) -> str:
    return f"\n\n**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)]({url}) del Banco Central de Chile."


# Redacción exacta esperada (columna RESPUESTA ESPERADA de fix/FIXED.xlsx),
# con la URL movida al footer estándar de fuente (pedido explícito del usuario:
# "Fuente: 🔗 (hipervínculo). Banco Central de Chile" en vez de la URL cruda
# embebida en la oración).
LITERAL_CASES = [
    (
        "Cuando se publico el primer pib",
        "El primer PIB se publicó el año 1960 y sus valores (referencia 2018) los "
        "pueden encontrar en el siguiente cuadro de la base de datos estadísticos "
        f"(series empalmadas).{_footer(URL_CORR)}",
    ),
    (
        "Desde cuando se publica la inversión en Chile",
        "La inversión en Chile se publica desde el año 1960 y puedes encontrar sus "
        "valores (referencia 2018) en el siguiente cuadro de la base de datos "
        f"estadísticos (series empalmadas).{_footer(URL_CORR)}",
    ),
    (
        "Desde cuando se publica el ahorro",
        "El ahorro en Chile se publica desde el año 1960 y puedes encontrar sus "
        "valores (referencia 2018) en el siguiente cuadro de la base de datos "
        f"estadísticos (series empalmadas).{_footer(URL_PPAG)}",
    ),
    (
        "Desde cuando se publica las exportaciones o importaciones",
        "Las exportaciones e importaciones en Chile se publican desde el año 1960 y "
        "puedes encontrar sus valores (referencia 2018) en el siguiente cuadro de la "
        f"base de datos estadísticos (series empalmadas).{_footer(URL_CORR)}",
    ),
    (
        "Cuantas compilaciones de referencia existen para el PIB",
        "Existen las compilaciones de referencia del año 1977, 1986, 1996, 2003, "
        "2008, 2013 y 2018. Esto se puede encontrar en la Base de Datos "
        f"Estadísticos.{_footer(URL_BDE)}",
    ),
]


@pytest.mark.parametrize(
    "question,expected", LITERAL_CASES, ids=[c[0][:40] for c in LITERAL_CASES]
)
def test_history_answer_matches_expected_text_verbatim(question, expected):
    """La respuesta debe ser textualmente la de la columna RESPUESTA ESPERADA.

    (El xlsx trae dos erratas que no se replican: la cláusula duplicada
    "puedes encontrar sus valores … los pueden encontrar" en las filas de
    componentes, y "La ahorro" → "El ahorro".)
    """
    assert _build_history_answer(question) == expected


def test_ahorro_usa_cuadro_ppag_y_no_corr():
    answer = _build_history_answer("Desde cuando se publica el ahorro")
    assert URL_PPAG in answer
    assert URL_CORR not in answer


# ---------------------------------------------------------------------------
# 2) Compilaciones de referencia (filas 9 y 10) + paráfrasis
# ---------------------------------------------------------------------------
COMPILACIONES_CASES = [
    "Cuantas compilaciones de referencia existen para el PIB",
    "Cuales compilaciones de referencia existen para el PIB",
    "¿qué compilaciones de referencia hay?",
    "cuántas compilaciones de referencia tiene el PIB",
    "listame las compilaciones de referencia",
]


@pytest.mark.parametrize("question", COMPILACIONES_CASES, ids=[c[:45] for c in COMPILACIONES_CASES])
def test_compilaciones_lista_completa_y_una_referencia(question):
    assert _is_history_method_intent(question) is True

    answer = _build_history_answer(question)
    assert answer
    for year in Rule19_HistoriaPublicacion.COMPILACIONES:
        assert str(year) in answer, f"falta compilación {year}"
    assert URL_BDE in answer
    assert len(_URL_RE.findall(answer)) == 1
    # Regresión fila 9: no debe "contar series del cuadro" (respondía "5").
    assert "5 compilaciones" not in answer


# ---------------------------------------------------------------------------
# 3) Negativos: deben SEGUIR resolviéndose por el nodo DATA (con cifras)
# ---------------------------------------------------------------------------
NON_HISTORY_CASES = [
    # fila 1 de FIXED.xlsx: pide el valor → sigue en DATA
    "Cual fué el primer PIB",
    "cual fué el primer pib publicado",
    "cual fué el primer imacec",
    # QA PAUTA_QA_PIBOT: piden explícitamente el VALOR
    "cuál es el valor del imacec más antiguo",
    "cuál es el valor del imacec histórico disponible más antiguo",
    "cuál es el valor del imacec desestacionalizado más antiguo",
    # disponibilidad de datos (no "se publica") → comportamiento actual
    "desde cuando hay datos disponibles del pib en la serie histórica",
    "desde cuando hay datos disponibles del imacec en la serie histórica",
    "desde que fecha esta disponible el imacec",
    # otras consultas de datos
    "cual fué la primera variación del pib histórica",
    "cual es el valor del pib de 1961",
    "cuanto creció la economia en los ultimos 5 años",
    # calendario: lo maneja Rule06, no Rule19
    "cual es la próxima fecha de publicación del IMACEC",
    # fuera de los conceptos conocidos
    "desde cuando se publica el dolar observado",
]


@pytest.mark.parametrize("question", NON_HISTORY_CASES, ids=[c[:45] for c in NON_HISTORY_CASES])
def test_non_history_questions_are_not_captured(question):
    assert _is_history_method_intent(question) is False
    assert _build_history_answer(question) is None


# ---------------------------------------------------------------------------
# 4) Nodo RAG: short-circuit determinista y supresión del footer
# ---------------------------------------------------------------------------
class _FakeAdapter:
    """Adapter que SIEMPRE devuelve texto y fuentes (para provocar el footer)."""

    def __init__(self, output: str):
        self._output = output
        self.called = False

    def stream(self, question, history=None, intent_info=None):
        self.called = True
        yield self._output

    def get_last_rag_sources(self):
        return [
            {"docname": "Doc A", "link": "https://example.com/a"},
            {"docname": "Doc B", "link": "https://example.com/b"},
        ]


def _run_rag(adapter, question):
    chunks = []

    def _writer(payload):
        value = payload.get("stream_chunks")
        if value:
            chunks.append(value)

    node = make_rag_node(adapter)
    result = node(
        {
            "question": question,
            "conversation_history": [],
            "intent": {"intent": "method"},
            "route_decision": "rag",
        },
        writer=_writer,
    )
    return result.get("output", ""), chunks


def test_rag_node_short_circuits_history_without_calling_llm():
    adapter = _FakeAdapter("respuesta del modelo que no debería usarse")
    output, chunks = _run_rag(adapter, "Desde cuando se publica el PIB")

    assert adapter.called is False, "no debe invocarse el LLM en historia"
    assert URL_CORR in output
    assert "1960" in output
    # Requisito 3: sin doble referencia.
    assert "Para mayor información, puedes consultar" not in output
    assert len(_URL_RE.findall(output)) == 1
    assert chunks and URL_CORR in chunks[0]


def test_footer_suppressed_when_answer_already_has_link():
    """Regla general: si la respuesta ya trae enlace, no se agrega el footer."""
    adapter = _FakeAdapter(
        "Las compilaciones son 1977 y 2018. Ver https://si3.bcentral.cl/siete/"
    )
    # Pregunta que NO dispara Rule19 → pasa por el LLM y llega al guard.
    output, _ = _run_rag(adapter, "explica la metodología del deflactor")

    assert adapter.called is True
    assert "Para mayor información, puedes consultar" not in output


def test_footer_still_added_when_answer_has_no_link():
    """Contrato vigente: sin enlace en el cuerpo, el footer se mantiene."""
    adapter = _FakeAdapter("Respuesta metodológica base sin referencias.")
    output, _ = _run_rag(adapter, "explica la metodología del deflactor")

    assert adapter.called is True
    assert "Para mayor información, puedes consultar" in output
    assert "[Doc A](https://example.com/a)" in output


@pytest.mark.parametrize(
    "text,expected",
    [
        ("sin enlaces aquí", False),
        ("ver https://si3.bcentral.cl/siete/", True),
        ("ver [BDE](https://si3.bcentral.cl/siete/)", True),
        ("", False),
    ],
)
def test_contains_link_detector(text, expected):
    assert _contains_link(text) is expected


# ---------------------------------------------------------------------------
# 5) Datos del cuadro histórico CCNN_HIST18_CORR == BDE
# ---------------------------------------------------------------------------
# El cuadro publica la serie nominal EMPALMADA referencia 2018 (…HIST18…).
# Antes se ingestaba el vintage antiguo (…HIST…, 1960-2015), que daba 12,3 en
# 1961 en vez del 12,2 publicado. Estos valores provienen del cuadro:
# https://si3.bcentral.cl/Siete/ES/Siete/Cuadro/CAP_CCNN/MN_CCNN76/CCNN_HIST18_CORR/637854521469707003
#   ?cbFechaInicio=1960&cbFechaTermino=2026&cbFrecuencia=ANNUAL&cbCalculo=YTYPCT
_HIST_STORE = (
    Path(__file__).resolve().parents[1]
    / "orchestrator" / "memory" / "data_store"
    / "gasto_del_producto_interno_bruto_informacion_historica_a_precios_corrientes_anual_desde_1960_miles_de_millones_de_pesos_A.json"
)

# yoy_pct redondeado a 1 decimal, 1961-1976, tal como los muestra la BDE.
BDE_YTYPCT = {
    "PIB": [12.2, 17.4, 51.6, 51.3, 39.5, 43.1, 29.6, 38.4, 45.5, 43.3, 28.6, 87.1, 391.6, 696.1, 290.2, 258.1],
    "Demanda interna": [13.6, 14.5, 53.2, 49.1, 37.4, 42.7, 29.3, 39.1, 43.5, 45.6, 30.5, 91.3, 384.8, 679.5, 300.8, 237.3],
    "Formación bruta de capital fijo": [16.1, 18.6, 62.6, 44.7, 35.4, 38.2, 30.3, 43.8, 41.0, 51.0, 25.5, 66.3, 379.8, 964.0, 303.1, 172.8],
    "Resto demanda interna": [13.1, 13.7, 51.4, 50.0, 37.7, 43.6, 29.1, 38.3, 44.0, 44.6, 31.5, 96.0, 385.6, 635.6, 300.3, 251.8],
    "Exportaciones de bienes y servicios": [-2.0, 16.9, 64.9, 51.1, 51.9, 54.5, 27.0, 34.8, 71.0, 27.8, -2.8, 63.8, 580.3, 1070.6, 380.8, 258.1],
    "Importaciones de bienes y servicios": [10.0, -3.1, 75.7, 35.9, 34.1, 51.5, 24.9, 40.3, 56.4, 42.2, 11.0, 102.9, 471.6, 900.0, 436.1, 175.6],
}


def _hist_cuadro():
    with _HIST_STORE.open(encoding="utf-8") as fh:
        return json.load(fh)


def test_cuadro_historico_usa_serie_hist18_y_llega_al_ultimo_anio():
    d = _hist_cuadro()
    by_title = {s["short_title"]: s for s in d["series"]}
    # Las 6 series del cuadro publicado.
    assert set(by_title) == set(BDE_YTYPCT)
    # Vintage correcto: referencia 2018 (…HIST18…), no el antiguo (…HIST…).
    for s in d["series"]:
        assert "HIST18" in s["series_id"], f"{s['short_title']} usa vintage antiguo"
    periods = [r["period"] for r in by_title["PIB"]["data"]["A"]["records"]]
    assert periods[0] == "1960"
    assert int(periods[-1]) >= 2024, "la serie debe llegar al último año publicado"


@pytest.mark.parametrize("serie", sorted(BDE_YTYPCT), ids=lambda s: s[:28])
def test_yoy_del_cuadro_historico_coincide_con_bde(serie):
    """Cada variación redondeada a 1 decimal debe ser idéntica a la del cuadro."""
    d = _hist_cuadro()
    recs = {r["period"]: r for s in d["series"] if s["short_title"] == serie
            for r in s["data"]["A"]["records"]}
    for offset, year in enumerate(range(1961, 1977)):
        raw = recs[str(year)].get("yoy_pct")
        assert raw is not None, f"{serie} {year} sin yoy_pct"
        assert round(raw, 1) == BDE_YTYPCT[serie][offset], (
            f"{serie} {year}: {round(raw, 1)} != BDE {BDE_YTYPCT[serie][offset]}"
        )


def test_niveles_del_pib_historico_coinciden_con_bde():
    """Los niveles (miles de millones de pesos) también deben calzar con el cuadro."""
    d = _hist_cuadro()
    recs = {r["period"]: r for r in d["series"][0]["data"]["A"]["records"]}
    for year, expected in (("2010", 110778), ("2013", 137309), ("2015", 158623)):
        assert abs(recs[year]["value"] - expected) < 300, (
            f"{year}: {recs[year]['value']} no calza con BDE {expected}"
        )
