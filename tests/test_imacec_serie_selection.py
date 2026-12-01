"""
Test riguroso de selección de serie para consultas IMACEC genéricas.

Garantiza que la consulta "cual es el valor del imacec del ultimo mes":
  1. Activa Rule07 → activity_ent='imacec' (anclaje al agregado).
  2. NO selecciona "IMACEC a costo de factores" (ICF) en _pick_level_target_series.
  3. Si selecciona alguna serie de nivel, debe ser la serie IMACEC agregada.
  4. _is_level_only_query devuelve False (IMACEC es índice, default es yoy_pct).
"""
from __future__ import annotations

import pytest

from rules.post_classifier import ResolvedEntities, apply_business_rules
from orchestrator.data._instructions import _is_level_only_query
from orchestrator.data._prefetch import _pick_level_target_series


# Cuadro IMACEC sintético basado en el data_store real:
# - Primera entrada: IMACEC agregado (F032.IMC.IND...)
# - Segunda entrada: "A costo de factores" (F032.ICF.IND...)
# El bug original devolvía la segunda con startswith("imacec").
_OBS_IMACEC = {
    "cuadro_name": "Imacec, ponderaciones anuales encadenadas, referencia 2018",
    "frequency": "M",
    "series": [
        {
            "id": "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M",
            "short_title": "Imacec",
            "classification": {"indicator": "imacec", "price": "enc"},
        },
        {
            "id": "F032.ICF.IND.Z.Z.EP18.Z.Z.0.M",
            "short_title": "A costo de factores",
            "classification": {"indicator": "imacec", "price": "enc"},
        },
        {
            "id": "F032.PRO.IND.Z.Z.EP18.Z.Z.0.M",
            "short_title": "Producción de bienes",
            "classification": {"indicator": "imacec", "price": "enc"},
        },
    ],
}


QUESTION = "cual es el valor del imacec del ultimo mes"


# ---------------------------------------------------------------------------
# 1. Rule07: activity_ent default
# ---------------------------------------------------------------------------

def test_rule07_imacec_anchors_activity_for_value_query():
    """Sin contribution explícito, IMACEC + sin activity → activity_ent='imacec'."""
    ent = ResolvedEntities(
        indicator_ent="imacec",
        activity_ent=None,
        calc_mode_cls="original",  # NO contribution
        intent_cls="value",
        question=QUESTION,
    )
    apply_business_rules(ent)
    assert ent.activity_ent == "imacec", (
        f"Rule07 debe anclar activity_ent='imacec' para evitar deriva del LLM "
        f"hacia 'IMACEC a costo de factores'. Actual: {ent.activity_ent!r}"
    )


def test_rule07_imacec_respects_explicit_activity():
    """Si el usuario ya especificó actividad, Rule07 NO la sobrescribe."""
    ent = ResolvedEntities(
        indicator_ent="imacec",
        activity_ent="mineria",
        calc_mode_cls="original",
        question="cuanto crecio la mineria en el imacec",
    )
    apply_business_rules(ent)
    assert ent.activity_ent == "mineria"


# ---------------------------------------------------------------------------
# 2. _is_level_only_query: NO trata IMACEC genérico como nivel
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("calc_mode", ["", "original", "yoy"])
def test_is_level_only_query_imacec_value_returns_false(calc_mode):
    ctx = {
        "intent_cls": "value",
        "calc_mode_cls": calc_mode,
        "indicator_ent": "imacec",
    }
    assert _is_level_only_query(QUESTION, ctx) is False, (
        f"IMACEC con intent_cls=value y calc_mode={calc_mode!r} NUNCA debe "
        f"tratarse como consulta de nivel (es índice base 2018=100)."
    )


# ---------------------------------------------------------------------------
# 3. _pick_level_target_series: NUNCA devuelve ICF
# ---------------------------------------------------------------------------

def test_pick_level_target_never_returns_icf():
    """Aunque _is_level_only_query devuelva False (caso normal), si por alguna
    razón se llama a _pick_level_target_series con cuadro IMACEC, el resultado
    NO debe ser la serie 'A costo de factores'."""
    ctx = {
        "indicator_ent": "imacec",
        "intent_cls": "value",
        "calc_mode_cls": "original",
    }
    picked = _pick_level_target_series(QUESTION, ctx, _OBS_IMACEC)
    if picked is not None:
        sid = picked.get("id", "")
        title = picked.get("short_title", "")
        assert "ICF" not in sid, (
            f"Selección incorrecta: serie ICF (a costo de factores). id={sid}"
        )
        assert "factores" not in title.lower(), (
            f"Selección incorrecta: '{title}'. La serie correcta es 'Imacec'."
        )


def test_pick_level_target_imacec_total_first_when_icf_first_in_list():
    """Garantiza que aunque ICF aparezca PRIMERO en la lista de series, el
    pick devuelve el IMACEC agregado o None — nunca ICF."""
    obs_icf_first = {
        "cuadro_name": "Imacec",
        "series": [
            _OBS_IMACEC["series"][1],  # ICF primero (provocador del bug)
            _OBS_IMACEC["series"][0],  # IMACEC agregado segundo
            _OBS_IMACEC["series"][2],
        ],
    }
    ctx = {"indicator_ent": "imacec", "intent_cls": "value"}
    picked = _pick_level_target_series(QUESTION, ctx, obs_icf_first)
    if picked is not None:
        assert picked.get("short_title", "").lower() == "imacec", (
            f"Bug regresión: con ICF primero en la lista se devolvió "
            f"{picked.get('short_title')!r}. Debe ser exactamente 'Imacec'."
        )


# ---------------------------------------------------------------------------
# 4. Pipeline integrado: simula entities_ctx tras data_node
# ---------------------------------------------------------------------------

def test_full_pipeline_imacec_value_query():
    """Pipeline end-to-end de entidades + reglas + decisión de nivel."""
    # Simula salida del clasificador para "cual es el valor del imacec del ultimo mes"
    ent = ResolvedEntities(
        indicator_ent="imacec",
        activity_ent=None,
        calc_mode_cls="original",
        req_form_cls="point",
        intent_cls="value",
        question=QUESTION,
    )
    apply_business_rules(ent)

    # Post-rules: activity_ent debe estar anclado
    assert ent.activity_ent == "imacec"

    # entities_ctx tal como llegaría a stream_data_response
    from dataclasses import asdict
    ctx = asdict(ent)

    # _is_level_only_query: False (IMACEC es índice)
    assert _is_level_only_query(QUESTION, ctx) is False

    # Si por bypass se llamara a _pick_level_target_series, NO devuelve ICF
    picked = _pick_level_target_series(QUESTION, ctx, _OBS_IMACEC)
    if picked is not None:
        assert "ICF" not in picked.get("id", "")
        assert "factores" not in picked.get("short_title", "").lower()
