"""Tests para Rule10_Participaciones — TIPO 10: PARTICIPACIONES (share).

Cubre los dos paths de _matches:
  Path 1 — clasificador ya produce calc_mode_cls='share' (conf alta).
  Path 2 — fallback léxico: regex INTENT_RE + contexto de inversión.

Casos basados en los ejemplos del análisis arq/analisis_tipos_consulta_v3.html
y del log logs/run_detail_20260504.log.
"""

import pytest
from rules.post_classifier import ResolvedEntities, Rule10_Participaciones


# ---------------------------------------------------------------------------
# PATH 1 — clasificador ya entregó share (ejemplos del log 20260504)
# ---------------------------------------------------------------------------


def test_path1_clasificador_share_inversion_general():
    """'cual es la participacion de la inversion en chile'
    calc_mode_cls='share', investment_cls='general' → log conf=0.9988."""
    ent = ResolvedEntities(
        question="cual es la participacion de la inversion en chile",
        calc_mode_cls="share",
        investment_cls="general",
        indicator_ent=None,
    )
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.calc_mode_cls == "share"
    assert ent.frequency_ent == "a"
    assert ent.price_ent == "co"
    # investment_cls ya era 'general', no se pisa
    assert ent.investment_cls == "general"


def test_path1_clasificador_share_investment_none_se_fuerza_general():
    """Cuando investment_cls='none' y el clasificador produce share,
    Rule10 debe colocar investment_cls='general'."""
    ent = ResolvedEntities(
        question="cuanto pesa la inversion en chile",
        calc_mode_cls="share",
        investment_cls="none",
        indicator_ent=None,
    )
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.frequency_ent == "a"
    assert ent.price_ent == "co"
    assert ent.investment_cls == "general"


def test_path1_clasificador_share_indicador_pib_explicito():
    """Indicador pib explícito + calc_mode_cls='share' → aplica correctamente."""
    ent = ResolvedEntities(
        question="cual es la participacion del consumo en el pib",
        calc_mode_cls="share",
        investment_cls="general",
        indicator_ent="pib",
    )
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.frequency_ent == "a"
    assert ent.price_ent == "co"


def test_path1_sin_regex_pero_share_en_clasificador():
    """Texto sin keywords de INTENT_RE pero clasificador entrega share.
    El Path 1 debe activar la regla de todas formas."""
    ent = ResolvedEntities(
        question="cual es la proporcion del consumo en el producto interno",
        calc_mode_cls="share",
        investment_cls="none",
        indicator_ent=None,
    )
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.frequency_ent == "a"
    assert ent.price_ent == "co"


# ---------------------------------------------------------------------------
# PATH 1 — NO debe aplicar cuando indicator_ent='imacec'
# ---------------------------------------------------------------------------


def test_path1_imacec_no_aplica():
    """IMACEC no tiene series de participación — Rule10 no debe dispararse."""
    ent = ResolvedEntities(
        question="cual es la participacion del imacec",
        calc_mode_cls="share",
        investment_cls="none",
        indicator_ent="imacec",
    )
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.frequency_ent is None
    assert ent.price_ent is None


# ---------------------------------------------------------------------------
# PATH 2 — fallback léxico (clasificador NO entrega share)
# ---------------------------------------------------------------------------


def test_path2_cuanto_pesa_consumo_pib():
    """'cuánto pesa el consumo en el PIB' — regex match clásico.
    Aparece en test_out_of_scope_gate.py y en el análisis v3."""
    ent = ResolvedEntities(
        question="cuánto pesa el consumo en el PIB",
        calc_mode_cls="original",   # clasificador no detectó share
        investment_cls="general",
        indicator_ent="pib",
    )
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.calc_mode_cls == "share"
    assert ent.frequency_ent == "a"
    assert ent.price_ent == "co"


def test_path2_que_porcentaje_inversion():
    """'qué porcentaje representa la inversión' — regex 'qué porcentaje'."""
    ent = ResolvedEntities(
        question="qué porcentaje representa la inversión en el PIB",
        calc_mode_cls="yoy",
        investment_cls="specific",
        investment_ent="formacion_capital",
        indicator_ent=None,
    )
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.calc_mode_cls == "share"
    assert ent.frequency_ent == "a"


def test_path2_sin_investment_context_no_aplica():
    """Path 2: texto con regex pero sin contexto de inversión → no aplica."""
    ent = ResolvedEntities(
        question="qué porcentaje creció el IMACEC",
        calc_mode_cls="yoy",
        investment_cls="none",
        investment_ent=None,
        indicator_ent="imacec",
    )
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.frequency_ent is None
    assert ent.price_ent is None


def test_path2_indicador_imacec_no_aplica():
    """Path 2: regex presente pero indicador=imacec → no aplica."""
    ent = ResolvedEntities(
        question="cuánto pesa el sector minero en el imacec",
        calc_mode_cls="original",
        investment_cls="general",
        indicator_ent="imacec",
    )
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.frequency_ent is None


# ---------------------------------------------------------------------------
# Idempotencia — doble llamada no altera el resultado
# ---------------------------------------------------------------------------


def test_idempotencia_doble_llamada():
    """Aplicar la regla dos veces no produce cambios adicionales."""
    ent = ResolvedEntities(
        question="cual es la participacion de la inversion en chile",
        calc_mode_cls="share",
        investment_cls="general",
        indicator_ent=None,
    )
    Rule10_Participaciones.detect_share_intent(ent)
    freq_1 = ent.frequency_ent
    price_1 = ent.price_ent
    Rule10_Participaciones.detect_share_intent(ent)
    assert ent.frequency_ent == freq_1
    assert ent.price_ent == price_1

# Contains AI-generated edits.
