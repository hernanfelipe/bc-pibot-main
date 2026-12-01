"""Tests de agrupación del catálogo para la sincronización segmentada (panel /sync)."""
from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.catalog.ingest_series import load_catalog
from orchestrator.catalog.sync import cuadro_group, group_summary, native_frequency, select_cuadros

_CATALOG = Path(__file__).resolve().parent.parent / "orchestrator" / "catalog" / "catalog.json"


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(str(_CATALOG))


def test_group_counts_match_catalog(catalog):
    summary = {g["key"]: g for g in group_summary(catalog)}
    assert summary["imacec"]["cuadros"] == 4
    assert summary["pib"]["cuadros"] == 21
    assert summary["pib_regional"]["cuadros"] == 53
    assert summary["otros"]["cuadros"] == 2
    assert sum(g["cuadros"] for g in summary.values()) == len(catalog)


def test_cuadro_con_indicator_revisar_cae_en_pib(catalog):
    revisar = [n for n, d in catalog.items() if "REVISAR" in str(d["classification"].get("indicator"))]
    assert revisar, "el catálogo ya no tiene el cuadro marcado REVISAR; ajustar el test"
    assert all(cuadro_group(catalog[n]) == "pib" for n in revisar)


def test_select_por_grupo_y_frecuencia(catalog):
    imacec = select_cuadros(catalog, ["imacec"])
    assert len(imacec) == 4
    # IMACEC es nativo mensual: pedir solo trimestral nativo no trae cuadros IMACEC.
    assert select_cuadros(catalog, ["imacec"], ["T"]) == {}
    # Sin filtros = carga full.
    assert len(select_cuadros(catalog)) == len(catalog)


def test_select_rechaza_valores_desconocidos(catalog):
    with pytest.raises(ValueError):
        select_cuadros(catalog, ["inflacion"])
    with pytest.raises(ValueError):
        select_cuadros(catalog, None, ["Q"])


def test_native_frequency():
    assert native_frequency("F032.IMC.IND.Z.Z.EP18.Z.Z.0.M") == "M"
    assert native_frequency("F032.PIB.FLU.R.CLP.EP18.Z.Z.0.T") == "T"
    assert native_frequency("F032.PIB.FLU.R.CLP.EP18.Z.Z.0.A") == "A"
    assert native_frequency("RARO") == "T"  # mismo default que ingest_series.detect_frequency


def test_group_summary_lee_frescura_de_archivos(catalog, tmp_path):
    name = next(n for n, d in catalog.items() if cuadro_group(d) == "imacec")
    from orchestrator.catalog.ingest_series import slugify

    (tmp_path / f"{slugify(name)}_M.json").write_text(
        '{\n  "dataset_meta": {\n    "generated_at_utc": "2026-10-01T10:00:00Z"\n  }\n}\n', encoding="utf-8"
    )
    summary = {g["key"]: g for g in group_summary(catalog, str(tmp_path))}
    assert summary["imacec"]["archivos"] == 1
    assert summary["imacec"]["generated_at_max"] == "2026-10-01T10:00:00Z"
    assert summary["pib"]["archivos"] == 0
