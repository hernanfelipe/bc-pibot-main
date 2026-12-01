"""Tabla de prioridades de la ruta híbrida (una prueba por fila)."""
from orchestrator.classifier.hybrid import HybridResult
from orchestrator.classifier.hybrid import resolve_hybrid_route as route


def S(ind, ref=False, **kw):
    base = {"indicador": ind, "actividad": None, "region": None, "componente": None, "frecuencia": None,
            "periodo": None, "medida": None, "referencia_sesion": ref}
    base.update(kw)
    return base


def H(**kw):
    return HybridResult(**kw)


def test_none_keeps_current_decision():
    assert route(None, has_workspace=False) is None
    assert route(H(), has_workspace=False) is None


def test_blocklist_no_longer_routes_persona_plus_pib_is_data():
    # Regresión corregida: "el PIB cuando gobernó X" es datos aunque nombre a una persona.
    r = route(H(datos=1, series=[S("pib")], confianza=0.9), has_workspace=False, blocklisted=True)
    assert r.decision == "data"


def test_low_confidence_keeps_current_decision():
    assert route(H(datos=1, series=[S("pib")], confianza=0.3), has_workspace=False) is None


def test_incoherent_subtype_without_flag_is_ignored():
    assert route(H(metodologia_tipo="calendario"), has_workspace=False) is None


def test_saludo_goes_to_general():
    r = route(H(fuera_de_alcance=1, fuera_tipo="saludo"), has_workspace=False)
    assert r.decision == "general" and r.rule.endswith("saludo")


def test_calendar_history_projection_subroutes():
    r = route(H(metodologia=1, metodologia_tipo="calendario", calendario_publicacion=["ipom"]), has_workspace=False)
    assert (r.decision, r.sub) == ("hybrid", "calendar")
    r = route(H(metodologia=1, metodologia_tipo="historia", historia_concepto="pib", datos=1, series=[S("pib")]),
              has_workspace=False)
    assert (r.decision, r.sub) == ("hybrid", "history")
    r = route(H(metodologia=1, metodologia_tipo="proyeccion"), has_workspace=False)
    assert (r.decision, r.sub) == ("hybrid", "projection")


def test_session_series_count_for_multi_series():
    # Caso reportado: con el PIB en la sesión, "el PIB y el IMACEC" son 2 series aunque una sea de sesión.
    r = route(H(datos=1, series=[S("pib", ref=True), S("imacec")]), has_workspace=True)
    assert (r.decision, r.sub, len(r.series)) == ("hybrid", "data_multi", 2)


def test_chart_update_with_workspace():
    r = route(H(graficar=1, graficar_modo="actualizar", series=[S("imacec", ref=True)]), has_workspace=True)
    assert (r.decision, r.force_plot, r.reuse_workspace) == ("data", True, True)


def test_2_out_of_scope_goes_to_general():
    assert route(H(fuera_de_alcance=1), has_workspace=False).decision == "general"
    # si además pide datos, no es fuera de alcance
    assert route(H(fuera_de_alcance=1, datos=1, series=[S("pib")]), has_workspace=False).decision == "data"


def test_3_insufficient_without_context_clarifies():
    r = route(H(informacion_insuficiente=1), has_workspace=False)
    assert (r.decision, r.sub) == ("hybrid", "clarify")
    # con workspace no se aclara: el contexto completa la pregunta
    assert route(H(informacion_insuficiente=1, datos=1, series=[S("pib", ref=True)]), has_workspace=True).decision == "data"


def test_4_analysis():
    r = route(H(analisis=1, datos=1, series=[S("imacec")]), has_workspace=False)
    assert (r.decision, r.sub, r.reuse_workspace) == ("hybrid", "analysis", False)
    r = route(H(analisis=1, series=[S("pib", ref=True)]), has_workspace=True)
    assert r.reuse_workspace is True


def test_5_chart_uses_session_or_named_series():
    r = route(H(graficar=1, series=[S("pib", ref=True)]), has_workspace=True)
    assert (r.decision, r.force_plot, r.reuse_workspace) == ("data", True, True)
    r = route(H(graficar=1, datos=1, series=[S("imacec")]), has_workspace=False)
    assert (r.decision, r.force_plot, r.reuse_workspace) == ("data", True, False)
    r = route(H(graficar=1, datos=1, series=[S("imacec"), S("pib")]), has_workspace=False)
    assert (r.decision, r.sub, r.force_plot) == ("hybrid", "data_multi", True)
    r = route(H(graficar=1), has_workspace=False)
    assert (r.decision, r.sub) == ("hybrid", "clarify")


def test_6_data_plus_methodology():
    r = route(H(datos=1, metodologia=1, series=[S("pib")]), has_workspace=False)
    assert (r.decision, r.sub) == ("hybrid", "data_rag")


def test_7_multi_series_and_dedup():
    r = route(H(datos=1, series=[S("imacec"), S("pib")]), has_workspace=False)
    assert (r.decision, r.sub, len(r.series)) == ("hybrid", "data_multi", 2)
    r = route(H(datos=1, series=[S("pib"), S("PIB")]), has_workspace=False)
    assert r.decision == "data"


def test_8_single_series_data():
    assert route(H(datos=1, series=[S("pib")]), has_workspace=False).decision == "data"


def test_9_methodology():
    assert route(H(metodologia=1), has_workspace=False).decision == "rag"
