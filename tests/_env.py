"""Qué necesita el entorno para que un test pueda correr de verdad.

Sin esto, un ``pytest`` sobre un checkout limpio da ~40 rojos que **no son bugs**:
son tests de integración a los que les falta el entorno. Ese ruido enmascara los
fallos reales — con 40 rojos permanentes, nadie mira la lista y una regresión de
verdad pasa desapercibida.

El skip es **condicional**: donde el entorno sí está (la imagen Docker, o un CI que
corrió el stage ``ingest``), los tests corren igual. No se desactivan — se vuelven
honestos.
"""
from pathlib import Path

import pytest

_DATA_STORE = Path(__file__).resolve().parent.parent / "orchestrator" / "memory" / "data_store"

_NO_DATA_STORE = f"""falta el data_store (payloads JSON precalculados, uno por cuadro).

No se versiona a proposito: es grande y derivado (.gitignore:29).
Para generarlo hacen falta credenciales de la API del Banco Central:

    set BDE_USER=...  &&  set BDE_PASS=...
    python -m orchestrator.catalog.ingest_series \\
        --catalog orchestrator/catalog/catalog.json \\
        --output orchestrator/memory/data_store

Es lo que corre el stage `ingest` del Dockerfile en cada build.
Detalle: docs/detallado/05-pipeline-datos.md, seccion 4.
Esperado en: {_DATA_STORE}"""


def data_store_available() -> bool:
    return _DATA_STORE.is_dir() and any(_DATA_STORE.glob("*.json"))


def data_store_dir() -> str:
    """Ruta del data_store — o **skippea el test que la llame** si no está poblado.

    Se invoca desde los helpers de cada test (no como fixture ni como marker de
    módulo) **a propósito**: así el skip alcanza *solo* a los tests que realmente
    tocan el data_store.

    Marcar el módulo entero sería un error: en estos archivos conviven tests de
    reglas (que no lo necesitan y hoy pasan) con tests de búsqueda de catálogo (que
    sí). En ``test_per_capita_regional_routing`` pasan 16 de 27 sin data_store —
    marcar el módulo apagaría esos 16 y perderíamos cobertura real sin enterarnos.
    """
    if not data_store_available():
        pytest.skip(_NO_DATA_STORE)
    return str(_DATA_STORE)
