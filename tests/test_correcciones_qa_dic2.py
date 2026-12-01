"""Correcciones QA dic-2 (PLAN_CORRECCIONES_QA_DIC2): workspace que no sirve, premisa, variación anual, panel."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestrator.classifier.hybrid import parse_tool_arguments
from orchestrator.data import _tools
from orchestrator.graph.nodes import data as data_mod
from rules.post_classifier import ResolvedEntities

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "orchestrator" / "memory" / "data_store"

INDICE = {"indicator": "imacec", "calc_mode": ["original", "prev_period", "yoy"], "seasonality": "nsa",
          "frequency": ["m", "q", "a"], "price": "enc", "has_activity": [0, 1]}
PIB_T = {"indicator": "pib", "calc_mode": ["original", "prev_period", "yoy"], "seasonality": ["nsa", "sa"],
         "frequency": ["m", "q", "a"], "price": ["enc", "co"], "has_activity": 0}
CONTRIB = {"indicator": "imacec", "calc_mode": "contribution", "seasonality": "nsa", "price": "enc"}
HIST_CO = {"indicator": "pib", "calc_mode": ["original", "prev_period", "yoy"], "seasonality": "nsa",
           "frequency": "a", "price": "co", "hist": 1}


def _ent(**kw):
    ent = ResolvedEntities()
    for k, v in kw.items():
        setattr(ent, k, v)
    return ent


def _reused(cls):
    return {"classification": cls, "payload": {"classification": cls, "series": [{"series_id": "x"}]}}


# ------------------------------------------------------------- C1: el workspace sólo si su cuadro sirve
@pytest.mark.parametrize("cls,ent_kw,inherited,sirve", [
    # 1: contribución pedida sobre el cuadro del índice → no sirve
    (INDICE, {"calc_mode_cls": "contribution"}, None, False),
    # 3: primer PIB (Rule13: histórico, precios corrientes) sobre el PIB trimestral → no sirve
    (PIB_T, {"calc_mode_cls": "yoy", "hist": 1, "price": "co"}, "yoy", False),
    # "grafícalo con variación anual" sobre el PIB trimestral → sirve
    (PIB_T, {"calc_mode_cls": "yoy", "hist": 0, "price": "enc"}, None, True),
    # cálculo heredado del workspace (contribución) en un seguimiento → no se compara
    (CONTRIB, {"calc_mode_cls": "contribution"}, "contribution", True),
    # contribución sobre el cuadro de contribuciones → sirve
    (CONTRIB, {"calc_mode_cls": "contribution"}, None, True),
    # primer PIB sobre el cuadro histórico → sirve
    (HIST_CO, {"calc_mode_cls": "yoy", "hist": 1, "price": "co"}, None, True),
    # precios corrientes pedidos sobre un cuadro sólo encadenado → no sirve
    (INDICE, {"calc_mode_cls": "original", "price_ent": "co", "price": "co"}, None, False),
])
def test_c1_workspace_sirve_segun_el_cuadro(cls, ent_kw, inherited, sirve):
    why = data_mod._workspace_mismatch(_reused(cls), _ent(**ent_kw), inherited)
    assert (why is None) is sirve, why


def test_c1_al_descartar_vuelven_las_entidades_de_la_pregunta():
    before = _ent(seasonality_ent="nsa", activity_cls="general", activity_cls_resolved="general",
                  period_ent=["2024-01-01", "2024-12-31"], req_form_cls="point")
    ent = _ent(seasonality_ent=None, activity_cls="none", activity_cls_resolved="none", period_ent=[],
               req_form_cls="point")
    data_mod._restore_turn_entities(ent, before)
    assert ent.seasonality_ent == "nsa" and ent.activity_cls == "general" and ent.period_ent[0] == "2024-01-01"


def test_c1_cuadros_reales_contribucion_e_historico():
    files = {
        "contrib": STORE / "imacec_contribucion_porcentual_respecto_de_igual_periodo_del_ano_anterior_referencia_2018_M.json",
        "indice": STORE / "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_M.json",
    }
    if not all(p.exists() for p in files.values()):
        pytest.skip("sin data_store")
    indice = json.loads(files["indice"].read_text(encoding="utf-8"))
    contrib = json.loads(files["contrib"].read_text(encoding="utf-8"))
    ent = _ent(calc_mode_cls="contribution")
    assert data_mod._workspace_mismatch({"payload": indice}, ent, None)
    assert data_mod._workspace_mismatch({"payload": contrib}, ent, None) is None


# ------------------------------------------------------------- C2: premisa contradicha por el dato
def _contrib_payload(total_value):
    rec = lambda v: {"data": {"M": {"records": [{"period": "2026-09", "value": 0.4}, {"period": "2026-10", "value": v}]}}}
    return {"classification": {"calc_mode": "contribution"}, "frequency": "M", "series": [
        {"series_id": "F032.IMC.V12.Z.Z.2018.Z.Z.0.M", "short_title": "Imacec", "is_contribution": True, **rec(total_value)},
        {"series_id": "F032.IMC.V12.Z.Z.2018.03.Z.0.M", "short_title": "Minería", "is_contribution": True, **rec(-0.9)},
        {"series_id": "F032.IMC.V12.Z.Z.2018.COM.Z.0.M", "short_title": "Comercio", "is_contribution": True, **rec(-0.2)},
    ]}


def test_c2_aumento_con_caida_genera_nota():
    note = data_mod._premise_note([{"direccion_supuesta": "alza"}], _contrib_payload(-1.74238),
                                  _ent(frequency_ent="m", req_form_cls="latest"))
    assert note and "cayó 1,7%" in note and "octubre de 2026" in note.lower()


@pytest.mark.parametrize("direccion,valor", [("alza", 1.2), ("baja", -0.5), (None, -1.7)])
def test_c2_sin_contradiccion_no_hay_nota(direccion, valor):
    route = [{"direccion_supuesta": direccion}] if direccion else [{}]
    assert data_mod._premise_note(route, _contrib_payload(valor), _ent(frequency_ent="m")) is None


def test_c2_direccion_con_evidencia_verificada():
    item = {"indicador": "imacec", "direccion_supuesta": "alza", "direccion_evidencia": "aumento"}
    ok = parse_tool_arguments({"series": [item]}, question="que actividad afecto al aumento del imacec")
    assert ok.series[0]["direccion_supuesta"] == "alza"
    no = parse_tool_arguments({"series": [item]}, question="que actividad afecto al imacec")
    assert no.series[0]["direccion_supuesta"] is None


# ------------------------------------------------------------- C3: variación anual sobre un gráfico ya anual → anual
def _state(tipo="variacion_anual", force_plot=True):
    return {"hybrid": {"force_plot": force_plot, "route": {"series": [{"indicador": "pib", "tipo_calculo": tipo}]}}}


@pytest.mark.parametrize("state,metric,current,esperado", [
    (_state(), "yoy_pct", "T", True),                   # PIB trimestral yoy → anual
    (_state(), "yoy_pct", "M", True),                   # IMACEC mensual yoy → anual
    (_state(), "value", "M", False),                    # gráfico en nivel: "variación anual" = yoy, misma frecuencia
    (_state(), "yoy_pct", "A", False),                  # ya es anual
    (_state(tipo="variacion_periodo"), "yoy_pct", "T", False),
    (_state(force_plot=False), "yoy_pct", "T", False),  # sin gráfico
])
def test_c3_variacion_anual_sobre_grafico_anual(state, metric, current, esperado):
    ws = {"last_spec": {"metric": metric}}
    assert data_mod._yoy_chart_to_annual(state, ws, current) is esperado


# ------------------------------------------------------------- C4: rango real y series que coinciden
def _serie(sid, title, vals):
    return {"series_id": sid, "short_title": title,
            "data": {"T": {"records": [{"period": p, "yoy_pct": v} for p, v in vals]}}}


def _plot(series, period_start="2020-Q1", period_end="2026-Q4"):
    payload = {"series": series, "frequency": "T"}
    return json.loads(_tools._handle_plot_series({"spec": {
        "chart": {"type": "line", "title": "t"}, "frequency": "T", "metric": "yoy_pct",
        "period_start": period_start, "period_end": period_end,
        "series": [{"series_id": s["series_id"]} for s in series]}}, payload))


VALS = [("2025-Q4", 1.55), ("2026-Q1", -0.38), ("2026-Q2", 0.03), ("2026-Q3", -1.09)]


def test_c4_rango_del_panel_es_el_graficado():
    out = _plot([_serie("F032.PIB.FLU.R.CLP.EP18.Z.Z.0.T", "PIB", VALS)])
    assert out["ok"] and out["_chart"]["spec"]["period_start"] == "2025-Q4"
    assert out["_chart"]["spec"]["period_end"] == "2026-Q3"


def test_c4_series_identicas_segunda_punteada_y_nota():
    out = _plot([_serie("F032.PIB.FLU.R.CLP.EP18.Z.Z.0.T", "PIB", VALS),
                 _serie("F032.IMC.IND.Z.Z.EP18.Z.Z.0.M", "Imacec", VALS)])
    estilos = [s.get("estilo") for s in out["_chart"]["spec"]["series"]]
    assert estilos == [None, "punteada"] and "nota_coincidencia" in out


def test_c4_series_distintas_sin_nota():
    otra = [(p, v + 0.5) for p, v in VALS]
    out = _plot([_serie("F032.IMC.IND.Z.Z.EP18.03.Z.0.M", "Minería", VALS),
                 _serie("F032.IMC.IND.Z.Z.EP18.N03.Z.0.M", "No minero", otra)])
    assert "nota_coincidencia" not in out
    assert all(s.get("estilo") is None for s in out["_chart"]["spec"]["series"])


@pytest.mark.parametrize("q,freq,esperado", [
    ("lo puedes graficar con variacion anual", "T", False),
    ("grafícalo trimestral con variación anual", "T", True),
    ("la variación anual por trimestre", "T", True),
    ("muéstralo mensual", "M", True),
    ("con variacion anual, promesa", "M", False),   # "mes" sólo como palabra completa
])
def test_c3_frecuencia_nombrada_en_la_pregunta(q, freq, esperado):
    assert data_mod._names_frequency(q, freq) is esperado


@pytest.mark.parametrize("rel", ["orchestrator/graph/nodes/data.py", "orchestrator/data/_tools.py",
                                 "orchestrator/classifier/hybrid.py", "orchestrator/data/view.py"])
def test_sin_nombres_duplicados_en_el_modulo(rel):
    """Una definición repetida a nivel de módulo pisa a la anterior (pasó con _FREQ_WORDS en data.py)."""
    import ast
    from collections import Counter

    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    names = Counter()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names[node.name] += 1
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    # logger se repite tras la consolidación (mismo getLogger(__name__)): inofensivo.
    assert [n for n, c in names.items() if c > 1 and n != "logger"] == []


@pytest.mark.parametrize("q,freq,esperado", [
    ("grafica el pib anual", "A", True),
    ("lo puedes graficar con variacion anual", "A", False),
    ("cual fue el crecimiento anual del pib", "A", False),
    ("grafica el pib desde 2020", "A", False),
])
def test_frecuencia_anual_no_es_la_medida(q, freq, esperado):
    assert data_mod._names_frequency(q, freq) is esperado


def test_frecuencia_del_clasificador_solo_si_se_nombra():
    def st(q, f):
        return {"question": q, "hybrid": {"route": {"series": [{"indicador": "pib", "frecuencia": f}]}}}
    assert data_mod._requested_frequency(st("grafica el pib desde 2020", "A")) is None
    assert data_mod._requested_frequency(st("grafica el pib trimestral desde 2020", "T")) == "T"
