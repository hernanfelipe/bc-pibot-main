"""Normalización de entidades — traduce VALORES a su forma canónica.

    "santiago"      → metropolitana
    "trimestral"    → q
    "febrero 2024"  → 2024-02-01

**No inventa lo que el usuario no dijo.** Si no hay span de estacionalidad la
traducción devuelve vacío, no un default: decidir los defaults es una regla de
negocio y vive en ``orchestrator/rules/``. Ver el docstring de ``normalizer.py``
para el contrato completo.

API pública:
    - ``normalize_entities(raw)`` → ``Dict[str, List[str]]`` con los valores canónicos.

⚠️ **Su salida es un intermedio, no un resultado usable.** ``activity`` sale vacía,
``indicator`` sale vacío si el span era genérico, y ``period`` sale como fechas
sueltas en vez de rango — todo eso lo resuelven las reglas. El grafo **no** llama a
esta función: llama a ``orchestrator.rules.resolve_entities``, que corre traducción
+ reglas de forma **atómica** y publica solo el resultado final.

Los submódulos (``_vocab``, ``_text``, ``_period``) se importan por su ruta completa
donde haga falta.
"""

from orchestrator.normalizer.normalizer import normalize_entities

__all__ = [
    "normalize_entities",
]
