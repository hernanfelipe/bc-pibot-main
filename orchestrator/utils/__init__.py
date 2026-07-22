"""Utilidades transversales.

``component_normalizer`` es lo único acá que normaliza entidades, y es un caso
acotado: el fallback del nodo data cuando el head dice ``activity=specific`` pero no
quedó actividad normalizada (``graph/nodes/data.py``).

**La normalización de entidades vive en ``orchestrator/normalizer/``**, no acá. Este
paquete llegó a tener una familia paralela (``period_normalizer``,
``indicator_normalizer``, ``seasonality_normalizer``) que sombreaba a ese paquete y
no tenía **un solo consumidor en producción**; se eliminó. Si necesitás traducir un
span a su valor canónico, el lugar es ``orchestrator/normalizer``.
"""

from orchestrator.utils.component_normalizer import ComponentNormalizer, normalize_component

__all__ = [
    'ComponentNormalizer',
    'normalize_component',
]
