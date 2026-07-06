from orchestrator.data._business_rules import ResolvedEntities, apply_business_rules
from orchestrator.data.catalog_data_search import search_output_payloads


def test_imacec_before_1996_is_clamped_and_hist_is_zero():
    ent = ResolvedEntities(indicator_ent="imacec", period_ent=["1986"])
    apply_business_rules(ent)
    assert ent.hist == 0
    assert ent.period_ent == ["1996"]
    assert ent.historical_floor_instruction is not None


def test_pib_before_1960_is_clamped_to_1960_for_point():
    ent = ResolvedEntities(indicator_ent="pib", period_ent=["1955"])
    apply_business_rules(ent)
    assert ent.period_ent == ["1960"]
    assert ent.hist == 1
    assert ent.historical_floor_instruction is not None


def test_pib_range_before_1960_clamps_only_start():
    ent = ResolvedEntities(indicator_ent="pib", period_ent=["1950-01-01", "1970-12-31"])
    apply_business_rules(ent)
    assert ent.period_ent == ["1960-01-01", "1970-12-31"]
    assert ent.hist == 1


def test_hist_default_still_zero_when_no_period_is_provided():
    ent = ResolvedEntities(indicator_ent="pib", period_ent=[])
    apply_business_rules(ent)
    assert ent.hist == 0


def test_search_with_hist_zero_matches_non_historical_payloads():
    matches = search_output_payloads(
        "orchestrator/memory/data_store",
        indicator="imacec",
        hist=0,
    )
    assert len(matches) > 0


def test_search_with_hist_one_matches_historical_payloads():
    matches = search_output_payloads(
        "orchestrator/memory/data_store",
        indicator="pib",
        hist=1,
    )
    assert len(matches) > 0


# ---------------------------------------------------------------------------
# Tests: earliest (req_form_cls del clasificador BCCh--pibert)
# ---------------------------------------------------------------------------

def test_earliest_pib_no_frequency_defaults_to_annual_hist():
    """'primer PIB' sin frecuencia explícita → anual, hist=1, price=co."""
    ent = ResolvedEntities(indicator_ent="pib", req_form_cls="earliest")
    apply_business_rules(ent)
    assert ent.date_direction == "earliest"
    assert ent.frequency_ent == "a"
    assert ent.hist == 1
    assert ent.price == "co"


def test_earliest_pib_no_frequency_defaults_to_annual_hist():
    """'primer PIB' sin frecuencia → default anual, hist=1, price=co."""
    ent = ResolvedEntities(
        indicator_ent="pib", req_form_cls="earliest"
    )
    apply_business_rules(ent)
    assert ent.date_direction == "earliest"
    assert ent.frequency_ent == "a"
    assert ent.hist == 1
    assert ent.price == "co"


def test_earliest_pib_quarterly_preserves_frequency():
    """'primer PIB trimestral' → freq="q" se respeta, hist=0, price=enc → CCNN2018_P0_V2."""
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", req_form_cls="earliest"
    )
    apply_business_rules(ent)
    assert ent.date_direction == "earliest"
    assert ent.frequency_ent == "q"   # NO debe sobreescribirse con "a"
    assert ent.hist == 0              # NO debe apuntar a CCNN_HIST18_CORR
    assert ent.price == "enc"


def test_earliest_pib_sa_quarterly_preserves_frequency():
    """'primer PIB desestacionalizado' → freq="q", hist=0, price=enc."""
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", seasonality_ent="sa", req_form_cls="earliest"
    )
    apply_business_rules(ent)
    assert ent.date_direction == "earliest"
    assert ent.frequency_ent == "q"
    assert ent.hist == 0
    assert ent.price == "enc"


def test_earliest_pib_sa_without_frequency_defaults_to_quarterly():
    """'primer PIB desestacionalizado' SIN frecuencia explícita → trimestral.

    No existe serie PIB anual desestacionalizada histórica; el default anual
    dejaría freq=a + seasonality=sa → 0 matches ("serie no encontrada").
    La regla debe resolver a freq="q", hist=0, price="enc" → CCNN2018_P0_V2.
    """
    ent = ResolvedEntities(
        indicator_ent="pib", seasonality_ent="sa", req_form_cls="earliest"
    )
    apply_business_rules(ent)
    assert ent.date_direction == "earliest"
    assert ent.frequency_ent == "q"   # NO "a": no hay histórico anual SA
    assert ent.hist == 0
    assert ent.price == "enc"


def test_earliest_pib_sa_resolves_to_payload_not_empty():
    """Q3 end-to-end: la búsqueda en data_store devuelve al menos 1 payload."""
    from orchestrator.graph.nodes.data import _build_search_kwargs
    from orchestrator.data.catalog_data_search import search_output_payloads

    ent = ResolvedEntities(
        indicator_ent="pib", seasonality_ent="sa", req_form_cls="earliest",
        calc_mode_cls="original", activity_cls="none", region_cls="none",
        investment_cls="none",
    )
    apply_business_rules(ent)
    kwargs = _build_search_kwargs(ent)
    matches = search_output_payloads("orchestrator/memory/data_store", **kwargs)
    assert len(matches) >= 1, f"Q3 sin matches con kwargs={kwargs}"


def test_earliest_imacec_no_frequency_defaults_to_monthly():
    """'primer IMACEC' sin frecuencia explícita → mensual, sin hist flag."""
    ent = ResolvedEntities(indicator_ent="imacec", req_form_cls="earliest")
    apply_business_rules(ent)
    assert ent.date_direction == "earliest"
    assert ent.frequency_ent == "m"
    assert ent.hist is None
