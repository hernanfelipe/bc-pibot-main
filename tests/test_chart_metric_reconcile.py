"""El gráfico debe usar la misma métrica que el texto (yoy_pct) salvo pedido explícito 'en el margen'."""
from orchestrator.data._tools import reconcile_chart_metric as rc


def test_pct_without_cue_becomes_yoy():
    # Caso real: "graficame el último PIB" -> el LLM eligió pct y el gráfico mostró -3,78 % vs -1,1 % del texto.
    assert rc("pct", "graficame el último PIB") == "yoy_pct"


def test_margin_cue_keeps_pct():
    assert rc("pct", "grafica el PIB respecto al trimestre anterior") == "pct"
    assert rc("pct", "grafica la variación en el margen del IMACEC") == "pct"
    assert rc("yoy_pct", "grafica el IMACEC mes a mes") == "pct"


def test_prev_period_calc_mode_prefers_pct():
    assert rc("yoy_pct", "grafica el IMACEC", calc_mode="prev_period") == "pct"


def test_level_is_respected():
    assert rc("value", "grafica el IMACEC desde 2020") == "value"


def test_previous_chart_metric_is_respected_in_followups():
    assert rc("pct", "ahora en columnas", prev_metric="pct") == "pct"


def test_invalid_metric_is_returned_untouched():
    assert rc("", "grafica el PIB") == ""
