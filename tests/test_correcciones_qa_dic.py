"""PLAN_CORRECCIONES_QA_DIC: una sección por falla (A1–A8), sin regex nuevas.

Las señales de lenguaje vienen del clasificador híbrido (campos cerrados con evidencia verificada) y las
decisiones se toman con código determinista sobre esos campos y sobre los datos del cuadro.
"""
import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.classifier.hybrid import HybridResult, parse_tool_arguments
from orchestrator.classifier.hybrid import resolve_hybrid_route
from orchestrator.data import _tools
from orchestrator.data.view import apply_hybrid_period, hybrid_periodo
from orchestrator.data.view import build_turn_view
from orchestrator.graph.nodes import data as data_mod
from rules.post_classifier import ResolvedEntities, Rule13_Historicos

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "orchestrator" / "memory" / "data_store"
REGIONAL_T = STORE / ("pib_anual_por_region_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_"
                      "referencia_2018_miles_de_millones_de_pesos_encadenados_T.json")
IMACEC_M = STORE / "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100_M.json"


def _load(path):
    if not path.exists():
        pytest.skip(f"sin data_store: {path.name}")
    return json.loads(path.read_text(encoding="utf-8"))


def _s(ind, ref=False, **kw):
    return {"indicador": ind, "referencia_sesion": ref, **kw}


def _graph(series, modo):
    return HybridResult(datos=1, graficar=1, graficar_modo=modo, confianza=0.9, series=series)


def _ent(**kw):
    ent = ResolvedEntities()
    for k, v in kw.items():
        setattr(ent, k, v)
    return ent


# ------------------------------------------------------------- clasificador: campos nuevos verificados
def test_periodo_tipo_con_evidencia_en_la_pregunta_se_conserva():
    r = parse_tool_arguments({"datos": 1, "series": [{"indicador": "imacec", "periodo_tipo": "ultimo",
                                                       "periodo_evidencia": "último mes"}]},
                             question="cual es el imacec del ultimo mes")
    assert r.series[0]["periodo_tipo"] == "ultimo"


def test_periodo_tipo_sin_evidencia_se_descarta():
    r = parse_tool_arguments({"datos": 1, "series": [{"indicador": "pib", "periodo_tipo": "primero",
                                                       "periodo_evidencia": "primer pib"}]},
                             question="cual es el pib de 2024")
    assert r.series[0]["periodo_tipo"] is None


def test_enums_nuevos_agregar_y_disponibilidad():
    r = parse_tool_arguments({"graficar": 1, "graficar_modo": "agregar", "metodologia": 1,
                              "metodologia_tipo": "calendario", "calendario_consulta": "disponibilidad"})
    assert r.graficar_modo == "agregar" and r.calendario_consulta == "disponibilidad"


# ------------------------------------------------------------- A1: agregar otro indicador al gráfico
def test_a1_agregar_otro_indicador_suma_al_grafico_activo():
    r = resolve_hybrid_route(_graph([_s("pib")], "agregar"), has_workspace=True, workspace_indicator="imacec")
    assert r.rule == "7_agregar_grafico" and r.reuse_workspace and r.force_plot


def test_a1_actualizar_con_otro_indicador_sigue_siendo_grafico_nuevo():
    # Caso de 6ae21b9: "qué actividad afectó el IMACEC, grafícalo" con el PIB activo.
    r = resolve_hybrid_route(_graph([_s("imacec")], "actualizar"), has_workspace=True, workspace_indicator="pib")
    assert r.rule == "7_graficar_serie_indicador_nuevo" and not r.reuse_workspace


def test_a1_agregar_sin_workspace_es_multiserie():
    r = resolve_hybrid_route(_graph([_s("imacec"), _s("pib")], "agregar"), has_workspace=False)
    assert r.sub == "data_multi" and r.force_plot


def test_a1_grafica_solo_reemplaza():
    r = resolve_hybrid_route(_graph([_s("pib")], "nuevo"), has_workspace=True, workspace_indicator="imacec")
    assert not r.reuse_workspace


def test_a1_base_del_grafico_sin_grafico_activo():
    state = {"hybrid": {"result": {"graficar_modo": "agregar"}}, "context": {"reuse_workspace": True},
             "workspace": {"series_ids": ["F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"], "frequency": "M",
                           "view": {"metric": "yoy_pct"}}}
    out = data_mod._agregar_base_chart(state)
    spec = out["workspace"]["last_spec"]
    assert [x["series_id"] for x in spec["series"]] == ["F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"] and spec["metric"] == "yoy_pct"
    # Con gráfico activo no se toca.
    state["workspace"]["last_spec"] = {"series": [{"series_id": "X"}]}
    assert data_mod._agregar_base_chart(state) is state


def test_a1_agregar_no_descarta_el_workspace():
    state = {"hybrid": {"result": {"graficar_modo": "agregar"}, "route": {"series": [_s("pib")]}},
             "context": {"reuse_workspace": True}, "workspace": {"indicator": "imacec"}}
    assert data_mod._drop_reuse_for_other_indicator(state)["context"]["reuse_workspace"] is True


def test_a1_plot_frecuencias_distintas_pasa_a_la_comun():
    imacec = _load(IMACEC_M)
    pib = _load(REGIONAL_T)
    total_imacec = next(s for s in imacec["series"] if s["series_id"] == "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M")
    total_pib = next(s for s in pib["series"] if s["series_id"] == "F032.PIB.FLU.R.CLP.EP18.Z.Z.0.T")
    payload = {"series": [{**total_imacec, "_cuadro_file": IMACEC_M.name},
                          {**total_pib, "_cuadro_file": REGIONAL_T.name}], "frequency": "M"}
    out = json.loads(_tools._handle_plot_series({"spec": {
        "chart": {"type": "line", "title": "IMACEC y PIB"}, "frequency": "M", "metric": "yoy_pct",
        "period_start": "2024-01", "period_end": "2026-09",
        "series": [{"series_id": total_imacec["series_id"]}, {"series_id": total_pib["series_id"]}]}}, payload))
    assert out.get("ok"), out
    assert out["_chart"]["spec"]["frequency"] == "T" and out["_chart"]["spec"]["period_start"] == "2024-Q1"
    assert "nota_frecuencia" in out


# ------------------------------------------------------------- A2: disponibilidad desde los datos
def _avail(monkeypatch, periods, periodo, pubs=("cuentas_nacionales",), indicador="pib"):
    from orchestrator.graph.nodes import hybrid as hyb

    freq = "M" if indicador == "imacec" else "T"
    records = [{"period": p, "yoy_pct": 1.234} for p in periods]
    serie = {"series_id": "S1", "short_title": indicador, "data": {freq: {"records": records}}}
    monkeypatch.setattr(hyb, "prepare_series", lambda state, item: {"obs": {"series": [serie], "source_url": "u"}})
    monkeypatch.setattr("orchestrator.calendar.next_by_publication", lambda pubs: {})
    res = HybridResult(metodologia=1, metodologia_tipo="calendario", calendario_consulta="disponibilidad",
                       calendario_publicacion=list(pubs), calendario_periodo=periodo, series=[_s(indicador)])
    return hyb.answer_availability({"question": "x"}, res)


def test_a2_pib_anual_sin_cuatro_trimestres_no_esta_disponible(monkeypatch):
    periods = [f"{y}-Q{q}" for y in (2024, 2025) for q in (1, 2, 3, 4)] + ["2026-Q1", "2026-Q2", "2026-Q3"]
    text = _avail(monkeypatch, periods, "2026")
    assert "aún no está disponible" in text and "3 de 4" in text and "**2025**" in text


def test_a2_pib_anual_completo_esta_disponible(monkeypatch):
    periods = [f"2025-Q{q}" for q in (1, 2, 3, 4)] + ["2026-Q1"]
    assert "Sí. El **PIB 2025** ya está disponible" in _avail(monkeypatch, periods, "2025")


def test_a2_mes_publicado_y_no_publicado(monkeypatch):
    periods = ["2026-08", "2026-09"]
    assert "ya está publicado" in _avail(monkeypatch, periods, "2026-09", ("imacec",), "imacec")
    text = _avail(monkeypatch, periods, "2026-10", ("imacec",), "imacec")
    assert "aún no está publicado" in text and "septiembre de 2026" in text


def test_a2_calendario_no_llama_proxima_a_una_fecha_pasada(monkeypatch):
    from orchestrator import calendar as store

    entry = {"fecha_publicacion": "2026-05-18", "publicacion": "pib_trimestral", "periodo_referencia": "",
             "titulo": "Cuentas Nacionales Trimestrales - 1er trim 2026", "url": ""}
    monkeypatch.setattr(store, "load", lambda force=False: {"entradas": [entry]})
    text = store.answer_calendar(["pib_trimestral"], "por_periodo_referencia", "2026", today=date(2026, 12, 1))
    assert "se publicó el **18-05-2026**" in text and "próxima" not in text.lower().split("fuente")[0]


# ------------------------------------------------------------- A3 + A7: "último" contra el cuadro
def test_a3_ultimo_mes_es_el_ultimo_publicado():
    obs = _load(IMACEC_M)
    last = _tools.published_last_period(obs, "M")
    ent = _ent(periodo_tipo="ultimo", frequency_ent="m", period_ent=["2026-10-01", "2026-10-31"])
    note = data_mod._snap_latest_period(ent, obs)
    assert note and last in note
    assert ent.period_ent[0] == f"{last}-01" and ent.req_form_cls == "latest"


def test_a7_regional_solo_regiones_y_ultimo_trimestre_regional():
    obs = _load(REGIONAL_T)
    ids = _tools.answer_series_ids(obs["series"])
    assert "F032.PIB.FLU.R.CLP.EP18.Z.Z.0.T" not in ids and len(ids) == 16
    assert _tools.published_last_period(obs, "T") == "2026-Q2"


def test_a7_ranking_regional_usa_el_ultimo_trimestre_con_regiones():
    obs = _load(REGIONAL_T)
    out = json.loads(_tools._handle_rank_series(
        {"frequency": "T", "period": "2026-Q3", "metric": "yoy_pct", "order": "asc"}, obs))
    assert out["period"] == "2026-Q2" and out["periodo_usado"] == "2026-Q2"
    titles = [e["short_title"] for e in out["ranking"]]
    assert all(t.startswith("Región") for t in titles)
    expected = min((s for s in obs["series"] if (s.get("classification_series") or {}).get("region")),
                   key=lambda s: s["latest_snapshot"]["T"]["yoy_pct"])
    assert titles[0] == expected["short_title"]


def test_a7_nota_no_publicado_usa_las_regiones():
    obs = _load(REGIONAL_T)
    ent = _ent(frequency_ent="q", period_ent=["2026-07-01", "2026-09-30"])
    note = data_mod._unpublished_note(ent, obs, "pib")
    assert note and "2026-Q2" in note


def test_a3_explicito_no_publicado_sigue_avisando():
    obs = _load(REGIONAL_T)
    ent = _ent(periodo_tipo="puntual", frequency_ent="q", period_ent=["2026-07-01", "2026-09-30"])
    assert data_mod._snap_latest_period(ent, obs) is None


# ------------------------------------------------------------- A4: seguimiento de un tema ajeno
def test_a4_seguimiento_fuera_de_alcance_no_usa_el_workspace():
    res = HybridResult(datos=1, confianza=0.9, series=[_s("pib", ref=True)])
    r = resolve_hybrid_route(res, has_workspace=True, workspace_indicator="pib", prev_out_of_scope=True)
    assert r.decision == "general" and r.rule == "1b_fuera_de_alcance_seguimiento"


def test_a4_seguimiento_nombrando_imacec_si_consulta_datos():
    res = HybridResult(datos=1, confianza=0.9, series=[_s("imacec")])
    r = resolve_hybrid_route(res, has_workspace=True, workspace_indicator="pib", prev_out_of_scope=True)
    assert r.decision == "data"


def test_a4_serie_completada_desde_el_workspace_no_cuenta_como_pedida():
    # Caso real: demanda interna → dólar → "¿me puedes dar el valor?": el LLM devolvió la serie del workspace
    # como nombrada (referencia_sesion=false). No está en la pregunta: sigue el tema ajeno.
    res = HybridResult(datos=1, confianza=0.95, series=[_s("pib", componente="demanda interna")])
    r = resolve_hybrid_route(res, has_workspace=True, workspace_indicator="pib", prev_out_of_scope=True,
                             question="me puedes dar el valor?")
    assert r.decision == "general"
    r = resolve_hybrid_route(HybridResult(datos=1, confianza=0.95, series=[_s("imacec")]), has_workspace=True,
                             workspace_indicator="pib", prev_out_of_scope=True, question="y el imacec?")
    assert r.decision == "data"
    con_tipo = [_s("pib", tipo_calculo="variacion_anual", tipo_calculo_evidencia="crecio")]
    r = resolve_hybrid_route(HybridResult(datos=1, confianza=0.95, series=con_tipo), has_workspace=True,
                             workspace_indicator="pib", prev_out_of_scope=True, question="cuanto crecio la economia")
    assert r.decision == "data"


def test_a4_sin_turno_ajeno_previo_el_valor_usa_la_sesion():
    res = HybridResult(datos=1, confianza=0.9, series=[_s("imacec", ref=True)])
    r = resolve_hybrid_route(res, has_workspace=True, workspace_indicator="imacec")
    assert r.decision == "data" and r.reuse_workspace


# ------------------------------------------------------------- A5 + A6: el gráfico llega al último dato
def _align(series, end, last="2026-09", freq="M"):
    view = build_turn_view(hybrid_series=series)
    spec = {"frequency": freq, "metric": "yoy_pct", "period_start": "2016-01", "period_end": end}
    view.align_plot(spec, last_period=lambda f: last, n_series=2)
    return spec


def test_a5_rango_heredado_se_extiende_al_ultimo_dato():
    assert _align([_s("imacec", actividad="mineria")], "2025-12")["period_end"] == "2026-09"


def test_a5_rango_explicito_o_puntual_se_respeta():
    for tipo in ("rango_explicito", "puntual"):
        assert _align([_s("imacec", periodo_tipo=tipo)], "2025-12")["period_end"] == "2025-12"


def test_a5_sin_hibrido_no_cambia():
    view = build_turn_view(hybrid_series=None)
    spec = {"frequency": "M", "metric": "yoy_pct", "period_start": "2016-01", "period_end": "2025-12"}
    view.align_plot(spec, last_period=lambda f: "2026-09")
    assert spec["period_end"] == "2025-12"


def test_a6_pib_anual_termina_en_el_ultimo_anio_completo():
    # El último período anual del cuadro ya es el último año con 4 trimestres (agregación de ingest_series).
    assert _align([_s("pib", frecuencia="A")], "2024", last="2025", freq="A")["period_end"] == "2025"


# ------------------------------------------------------------- A8: primer dato frente a historia
def test_a8_primero_activa_el_primer_dato():
    ent = _ent(period_ent=["2026-07-01", "2026-09-30"], req_form_cls="point")
    assert apply_hybrid_period(ent, [_s("pib", periodo_tipo="primero")]) == "primero"
    assert ent.req_form_cls == "earliest" and ent.period_ent == []


def test_a8_primero_sin_frecuencia_pedida_limpia_la_del_normalizador():
    ent = _ent(frequency_ent="q", req_form_cls="point")
    apply_hybrid_period(ent, [_s("pib", periodo_tipo="primero")])
    assert ent.frequency_ent is None
    Rule13_Historicos.apply_floor(_ent(indicator_ent="pib", seasonality_ent="nsa", req_form_cls="earliest"))
    ent = _ent(frequency_ent="a")
    apply_hybrid_period(ent, [_s("pib", periodo_tipo="primero", frecuencia="T")])
    assert ent.frequency_ent == "q"


def test_a8_desestacionalizado_es_variacion_periodo_anterior():
    ent = _ent(indicator_ent="pib", seasonality_ent="sa", req_form_cls="earliest", calc_mode_cls="original")
    Rule13_Historicos.apply_floor(ent)
    assert ent.calc_mode_cls == "prev_period" and ent.frequency_ent == "q"


def test_a8_primer_pib_trimestral_cuadro_1996():
    ent = _ent(indicator_ent="pib", seasonality_ent="nsa", frequency_ent="q", req_form_cls="earliest")
    Rule13_Historicos.apply_floor(ent)
    assert ent.hist == 0 and ent.price == "enc" and ent.calc_mode_cls in (None, "", "original")


def test_a8_primer_pib_anual_cuadro_historico():
    ent = _ent(indicator_ent="pib", seasonality_ent="nsa", req_form_cls="earliest")
    Rule13_Historicos.apply_floor(ent)
    assert ent.hist == 1 and ent.price == "co" and ent.frequency_ent == "a"


def test_a8_mapa_logico_ruta_por_grupo():
    mapa = json.loads((ROOT / "tests" / "fixtures" / "pib_historico_mapa.json").read_text(encoding="utf-8"))
    assert len(mapa) == 11
    for row in mapa:
        if row["grupo"] == "DATOS":
            res = HybridResult(datos=1, confianza=0.9, series=[_s("pib", periodo_tipo=row["periodo_tipo"])])
            assert resolve_hybrid_route(res, has_workspace=False).decision == "data", row["id"]
        else:
            res = HybridResult(metodologia=1, metodologia_tipo="historia", historia_concepto=row["historia_concepto"],
                               confianza=0.9)
            assert resolve_hybrid_route(res, has_workspace=False).sub == "history", row["id"]


def test_hybrid_periodo_prefiere_la_serie_nombrada():
    assert hybrid_periodo([_s("pib", ref=True, periodo_tipo="ultimo"), _s("imacec", periodo_tipo="primero")]) == "primero"


# ------------------------------------------------------------- guardia: sin regex en los módulos tocados
@pytest.mark.parametrize("rel", [
    "orchestrator/classifier/hybrid.py",     # clasificador híbrido + ruta (antes hybrid_classifier/hybrid_route/…)
    "orchestrator/data/view.py",             # medida + vista del turno (antes measure/turn_view/chart_spec)
    "orchestrator/calendar.py",
    "orchestrator/graph/nodes/hybrid.py",
])
def test_sin_regex_en_modulos_tocados(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert not re.search(r"\bre\.(search|match|compile|sub|findall|fullmatch|split)\(", text), rel
    assert "import re\n" not in text, rel


def test_a1_agregar_conserva_el_inicio_del_grafico_base():
    view = build_turn_view(hybrid_series=[_s("imacec", ref=True), _s("pib")])
    view.min_start = "2021-10"
    spec = {"frequency": "T", "metric": "yoy_pct", "period_start": "2025-Q4"}
    view.align_plot(spec, last_period=lambda f: "2026-Q3", n_series=2)
    assert spec["period_start"] == "2021-Q4"


def test_a1_agregar_sin_rango_base_usa_el_rango_por_defecto():
    view = build_turn_view(hybrid_series=[_s("imacec", ref=True), _s("pib")])
    view.min_start = "default"
    spec = {"frequency": "T", "metric": "yoy_pct", "period_start": "2025-Q4"}
    view.align_plot(spec, last_period=lambda f: "2026-Q3", n_series=2)
    assert spec["period_start"] < "2025-Q4"


def test_valor_no_es_evidencia_de_nivel():
    r = parse_tool_arguments({"datos": 1, "series": [{"indicador": "imacec", "tipo_calculo": "nivel",
                                                       "tipo_calculo_evidencia": "valor"}]},
                             question="cual es el valor del imacec no minero del ultimo mes")
    assert r.series[0]["tipo_calculo"] is None
    r = parse_tool_arguments({"datos": 1, "series": [{"indicador": "pib", "tipo_calculo": "nivel",
                                                       "tipo_calculo_evidencia": "cuanto fue"}]},
                             question="cuanto fue el pib el 2024")
    assert r.series[0]["tipo_calculo"] == "nivel"


def test_evidencia_de_participacion_corrige_el_tipo():
    r = parse_tool_arguments({"datos": 1, "series": [{"indicador": "ahorro externo", "tipo_calculo": "nivel",
                                                       "tipo_calculo_evidencia": "en terminos del pib"}]},
                             question="cual fue el ahorro externo en terminos del pib primer trimestre 2026")
    assert r.series[0]["tipo_calculo"] == "participacion"
