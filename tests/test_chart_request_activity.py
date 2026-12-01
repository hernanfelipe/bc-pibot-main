"""El verbo del pedido ("Grafica…") no es una actividad económica.

El clasificador lo etiqueta a veces como activity="Grafica" con activity_cls=specific; eso activaba
"actividad no disponible" (tools apagadas) y el modelo respondía "no puedo graficar".
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from orchestrator.graph.nodes.data import _extract_entities_from_state
from orchestrator.utils.component_normalizer import drop_non_activity_words, is_non_activity_word


@pytest.mark.parametrize("word", ["Grafica", "grafica", "gráfica", "graficame", "Grafícame", "graficar", "grafico", "plotea", "visualiza", "muéstrame"])
def test_palabras_de_pedido(word):
    assert is_non_activity_word(word)


@pytest.mark.parametrize("word", ["servicios", "minería", "comercio", "industria manufacturera", "impuestos", "bienes", "resto de bienes", "", None, 3])
def test_actividades_reales_no_se_descartan(word):
    assert not is_non_activity_word(word)


def test_drop_en_listas():
    assert drop_non_activity_words(["grafica", "mineria"]) == (["mineria"], True)
    assert drop_non_activity_words("Grafica") == (None, True)
    assert drop_non_activity_words(["comercio"]) == (["comercio"], False)


def _state(raw_activity, normalized_activity, activity_label="specific"):
    classification = SimpleNamespace(
        predict_raw={"interpretation": {
            "entities": {"indicator": ["imacec"], "activity": raw_activity},
            "entities_normalized": {"indicator": ["imacec"], "seasonality": ["nsa"], "frequency": ["m"],
                                    "activity": normalized_activity, "period": ["2020-01-01", "2026-11-30"]},
        }},
        activity={"label": activity_label, "confidence": 0.99},
        region={"label": "none", "confidence": 0.99}, investment={"label": "none", "confidence": 0.99},
        calc_mode="original", req_form="range", intent="value",
        entities={"indicator": ["imacec"], "activity": raw_activity}, normalized=None,
    )
    return {"question": "Grafica el IMACEC desde 2020", "classification": classification, "entities": []}


def test_grafica_no_es_actividad_y_se_neutraliza_la_clase():
    # Caso real de los logs: normalized activity=[] pero la actividad cruda es "Grafica"
    _, _, ent = _extract_entities_from_state(_state(["Grafica"], []))
    assert ent.activity_ent in (None, "")
    assert ent.activity_cls == "none" and ent.activity_cls_resolved == "none"
    assert ent.indicator_ent == "imacec"


def test_grafica_en_la_actividad_normalizada():
    _, _, ent = _extract_entities_from_state(_state(["Grafica"], ["grafica"]))
    assert ent.activity_ent in (None, "") and ent.activity_cls == "none"


def test_actividad_real_se_conserva():
    _, _, ent = _extract_entities_from_state(_state(["minería"], ["minero"]))
    assert ent.activity_ent == "minero" and ent.activity_cls == "specific"


def test_actividad_real_junto_al_verbo():
    _, _, ent = _extract_entities_from_state(_state(["Grafica", "minería"], ["grafica", "minero"]))
    assert ent.activity_ent == "minero" and ent.activity_cls == "specific"
