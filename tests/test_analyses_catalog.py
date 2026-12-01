"""R9 — catálogo de análisis curado: scoring, validación y notes al LLM."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from orchestrator.catalog.sync import load_analyses, matching_analysis, resolve_analyses
from orchestrator.data import response as response_mod

ROOT = Path(__file__).resolve().parent.parent
DATA_STORE = ROOT / "orchestrator" / "memory" / "data_store"
IMACEC_CUADRO = "imacec_volumen_a_precios_del_ano_anterior_encadenado_series_empalmadas_promedio_2018_100"


def test_catalogo_tiene_las_cinco_entradas():
    ids = {a["id"] for a in load_analyses()}
    assert ids == {"imacec_nivel_y_variacion", "pib_trimestral", "pib_regional", "ahorro_externo", "pib_per_capita"}
    assert all(a.get("notes_source") for a in load_analyses())


def test_imacec_top1():
    top = resolve_analyses("¿cómo va el imacec?")[0]
    assert top["analysis"]["id"] == "imacec_nivel_y_variacion" and top["score"] >= 0.5


def test_pib_per_capita_con_tilde():
    assert resolve_analyses("PIB per cápita de Chile")[0]["analysis"]["id"] == "pib_per_capita"


def test_pregunta_ajena_sin_match():
    cands = resolve_analyses("receta de pan amasado")
    assert not cands or cands[0]["score"] < 0.5


def test_match_exige_mismo_cuadro():
    assert matching_analysis("¿cómo va el imacec?", IMACEC_CUADRO, 0.5)["id"] == "imacec_nivel_y_variacion"
    assert matching_analysis("¿cómo va el imacec?", "otro_cuadro", 0.5) is None


def test_catalogo_valida_contra_data_store():
    if not DATA_STORE.is_dir() or not any(DATA_STORE.glob("*.json")):
        pytest.skip("data_store local no disponible")
    import sys

    sys.path.insert(0, str(ROOT))
    from tools.validate_analyses import validate

    assert validate(DATA_STORE) == []


def test_mensaje_de_analisis_para_el_llm():
    msg = response_mod._build_analysis_message("¿cómo va el imacec?", {"cuadro_id": IMACEC_CUADRO})
    assert msg and msg["role"] == "system"
    assert "imacec_nivel_y_variacion" in msg["content"] and "mensual" in msg["content"]
    spec = json.loads(msg["content"].split("Spec sugerida si se pide gráfico: ", 1)[1])
    assert spec["frequency"] == "M" and spec["series"][0]["series_id"] == "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"
    assert response_mod._build_analysis_message("receta de pan", {"cuadro_id": IMACEC_CUADRO}) is None
