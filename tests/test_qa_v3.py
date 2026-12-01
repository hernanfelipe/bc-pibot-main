"""PLAN_QA_V3 (sin documentos): rutas fijas, vocabulario, redacción, período no publicado, ranking y gráficos."""
import json

from orchestrator.classifier import hybrid as hc
from orchestrator.classifier.hybrid import resolve_hybrid_route


def _r(**kw):
    base = {"confianza": 0.9}
    base.update(kw)
    return hc.parse_tool_arguments(base)


def test_identity_route():
    route = resolve_hybrid_route(_r(fuera_de_alcance=1, fuera_tipo="identidad"), has_workspace=False)
    assert (route.decision, route.sub) == ("hybrid", "identity")


def test_out_of_scope_tema_ajeno_still_general():
    route = resolve_hybrid_route(_r(fuera_de_alcance=1, fuera_tipo="tema_ajeno"), has_workspace=False)
    assert route.decision == "general"


def test_not_published_and_location_routes():
    r = resolve_hybrid_route(_r(metodologia=1, metodologia_tipo="no_publicado"), has_workspace=False)
    assert r.sub == "not_published"
    r = resolve_hybrid_route(_r(metodologia=1, metodologia_tipo="ubicacion",
                                series=[{"indicador": "pib", "componente": "exportaciones"}]), has_workspace=False)
    assert r.sub == "location" and r.series[0]["componente"] == "exportaciones"


def test_registro_parsed_with_default():
    assert _r().registro == "normal"
    assert _r(registro="simple").registro == "simple"


def test_prompt_vocabulary_examples():
    prompt = hc.SYSTEM_PROMPT
    assert "comercio exterior" in prompt and "IMCE" in prompt and "PIB tendencial" in prompt
    assert "registro=simple" in prompt


def test_fixed_answers_identity_and_not_published():
    from orchestrator.graph.nodes.hybrid import fixed_answer

    assert "PIBot" in fixed_answer("identity", {}, [])
    text = fixed_answer("not_published", {}, [])
    assert "no se publica en la Base de Datos Estadísticos" in text and "IPoM" in text


def test_location_answer_links_and_missing(monkeypatch):
    from orchestrator.graph.nodes import hybrid as h

    def fake_prepare(state, item):
        if item.get("componente") == "exportaciones":
            return {"obs": {"source_url": "https://bde/gasto", "cuadro_name": "Gasto del PIB"}, "match": {}}
        return None

    monkeypatch.setattr(h, "prepare_series", fake_prepare)
    monkeypatch.setattr(h, "_gasto_cuadro", lambda: {"source_url": "https://bde/gasto", "cuadro_name": "Gasto del PIB"})
    text = h.fixed_answer("location", {}, [{"indicador": "pib", "componente": "exportaciones"},
                                            {"indicador": "pib", "componente": "inversión", "region": "todas"}])
    assert "[Gasto del PIB](https://bde/gasto)" in text and "Catálogo BDE" in text
    assert "inversión por región" in text   # el cuadro nacional no se ofrece como si fuera regional


def test_contribution_and_simple_guides_in_adapter():
    from orchestrator.llm import llm_adapter as la

    assert "peso × variación" in la.CONTRIBUTION_GUIDE and "no se deduce" in la.CONTRIBUTION_GUIDE
    assert "REGISTRO SIMPLE" in la.SIMPLE_REGISTER_GUIDE


def test_wording_instruction_annual_and_valuation():
    from orchestrator.data.response import _wording_instruction

    out = _wording_instruction("A", {"indicator_ent": "pib"},
                               {"cuadro_name": "PIB, volumen a precios del año anterior encadenado"})
    assert "en términos anuales" in out and "volumen a precios del año anterior encadenado" in out
    assert _wording_instruction("M", {"indicator_ent": "imacec"}, {"cuadro_name": "IMACEC"}) is None


def test_unpublished_period_note(monkeypatch):
    from orchestrator.graph.nodes import data as d
    from rules.post_classifier import ResolvedEntities

    ent = ResolvedEntities()
    ent.period_ent = ["2026-10-01", "2026-10-31"]
    ent.frequency_ent = "m"
    obs = {"frequency": "M", "cuadro_name": "IMACEC",
           "series": [{"series_id": "X", "data": {"M": {"records": [{"period": "2026-08"}, {"period": "2026-09"}]}}}]}
    monkeypatch.setattr("orchestrator.calendar.load", lambda force=False: {"entradas": [
        {"fecha_publicacion": "2026-12-01", "publicacion": "imacec", "periodo_referencia": "", "titulo": "IMACEC - octubre 2026"}]})
    note = d._unpublished_note(ent, obs, "imacec")
    assert "octubre de 2026" in note and "2026-09" in note and "01-12-2026" in note
    ent.period_ent = ["2026-09-01", "2026-09-30"]
    assert d._unpublished_note(ent, obs, "imacec") is None


def test_series_levels_and_rank_by_level():
    from orchestrator.data import _tools

    ids = ["F032.PIB.FLU.R.CLP.EP18.Z.Z.1.T", "F032.PIB.FLU.R.CLP.EP18.07.Z.3.T", "F032.PIB.FLU.R.CLP.2018.07.32.3.T",
           "F032.PIB.FLU.R.CLP.2018.07.33.3.T", "F032.PIB.FLU.R.CLP.EP18.08.19.3.T"]
    series = [{"series_id": i, "short_title": t} for i, t in zip(ids, ["PIB", "Comercio, rest. y hoteles", "Comercio",
                                                                         "Restaurantes y hoteles", "Transporte"])]
    levels = _tools.series_levels(series)
    assert levels[ids[0]] == "total" and levels[ids[1]] == "principal" and levels[ids[2]] == "detalle"
    assert levels[ids[4]] == "principal"
    payload = {"series": series, "cuadro_summaries": {"rankings": {"A": {"2020": [
        {"series_id": i, "yoy_pct": v} for i, v in zip(ids, [-6.0, -15.0, -12.0, -40.0, -20.0])]}}}}
    out = json.loads(_tools.handle_tool_call("rank_series", {"frequency": "A", "period": "2020", "metric": "yoy_pct",
                                                             "order": "asc"}, payload))
    assert [r["series_id"] for r in out["ranking"]] == [ids[4], ids[1]] and out["nivel"] == "principal"


def test_single_period_column_chart_allowed():
    from orchestrator.data import _tools

    series = [{"series_id": f"R{i}", "short_title": f"Región {i}", "data": {"T": {"records": [
        {"period": "2026-Q2", "value": 1.0, "yoy_pct": 1.0}, {"period": "2026-Q3", "value": 2.0, "yoy_pct": 2.0}]}}}
        for i in range(16)]
    spec = {"chart": {"title": "PIB por región", "type": "column"}, "frequency": "T", "metric": "yoy_pct",
            "period_start": "2026-Q3", "period_end": "2026-Q3", "series": [{"series_id": f"R{i}"} for i in range(16)]}
    ok = json.loads(_tools.handle_tool_call("plot_series", {"spec": spec}, {"series": series}))
    assert ok.get("ok") is True and len(ok["plotted"]) == 16
    spec["chart"]["type"] = "line"
    err = json.loads(_tools.handle_tool_call("plot_series", {"spec": spec}, {"series": series}))
    assert "error" in err


def test_ahorro_series_maps_to_investment_entity():
    from orchestrator.classifier.hybrid import classification_for_series

    cls = classification_for_series("cual es el valor del ahorro?", {"indicador": "ahorro externo"}, None)
    ents = cls.entities
    assert ents["investment"] == ["ahorro externo"] and ents["indicator"] == ["pib"]
