"""``normalize_component`` debe producir valores que existan en ``standard_names`` del catálogo.

Es el fallback del nodo data: cuando el head dice ``activity=specific`` pero no quedó
actividad normalizada, data deriva la actividad del span crudo con esta función
(``graph/nodes/data.py``). Si devuelve algo que el catálogo no conoce, la búsqueda
no matchea ningún cuadro y la consulta muere sin respuesta.

> Este archivo **no tenía un solo `assert`**: imprimía "✅ PASS"/"❌ FAIL" y siempre
> pasaba, pasara lo que pasara. También testeaba ``indicator_normalizer``, un módulo
> sin consumidores en producción que se eliminó junto con la familia paralela de
> normalizers de ``orchestrator/utils/``.
"""
import pytest

from orchestrator.utils.component_normalizer import normalize_component

# Vocabulario válido: `standard_names.component` del catálogo.
STANDARD_COMPONENTS = {
    "minero",
    "no minero",
    "produccion de bienes",
    "imacec",
    "industria",
    "resto de bienes",
    "comercio",
    "servicios",
    "a costo de factores",
    "impuestos sobre los productos",
}

CASES = [
    # (span crudo, componente canónico esperado)
    ("minería", "minero"),
    ("mineria", "minero"),
    ("sector minero", "minero"),
    ("no minero", "no minero"),
    ("producción de bienes", "produccion de bienes"),
    ("produccion de bienes", "produccion de bienes"),
    ("imacec", "imacec"),
    ("total", "imacec"),
    ("general", "imacec"),
    ("industria", "industria"),
    ("resto de bienes", "resto de bienes"),
    ("comercio", "comercio"),
    ("servicios", "servicios"),
    ("sector servicios", "servicios"),
    ("a costo de factores", "a costo de factores"),
    ("impuestos sobre los productos", "impuestos sobre los productos"),
]


@pytest.mark.parametrize("span, esperado", CASES, ids=[c[0] for c in CASES])
def test_normalize_component(span, esperado):
    assert normalize_component(span) == esperado


@pytest.mark.parametrize("span, esperado", CASES, ids=[c[0] for c in CASES])
def test_el_resultado_existe_en_el_catalogo(span, esperado):
    """Lo que de verdad importa: el valor tiene que existir en el catálogo.

    Un componente que el catálogo no conoce hace que la búsqueda no matchee ningún
    cuadro — la consulta muere sin respuesta.
    """
    assert normalize_component(span) in STANDARD_COMPONENTS
