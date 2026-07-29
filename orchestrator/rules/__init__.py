"""Reglas de negocio del post-clasificador (PIBot).

Son **dos pipelines independientes**:

    - ``resolve_entities`` (``entity_rules.py``) — corre en el nodo **classify**:
      traduce lo que el usuario dijo (vía ``orchestrator/normalizer``) y decide
      lo que no dijo (reglas N1–N14), de forma **atómica** sobre el
      ``ClassificationResult``. Traza ``Nx``.
    - ``apply_business_rules`` (``pipeline.py``) — corre en el nodo **data**,
      sobre ``ResolvedEntities``: corrige lo que el usuario dijo pero es
      imposible o tiene otra política. Traza ``CATxx``.

Las reglas de datos son **funciones planas** agrupadas por el campo que
deciden; los patrones léxicos compartidos viven en ``_lexicon.py`` (única
fuente). El **ruteo** del grafo no vive acá: lo decide el árbol sobre las 5
cabezas del clasificador en ``orchestrator/graph/nodes/router.py``.

Estructura
----------
    entity_rules.py       → N1–N12 (defaults) + N14 (coerción de req_form)
                            + resolve_entities (LA entrada del nodo classify)
    _shared.py            → ResolvedEntities, norm, _trace/ntrace
    _lexicon.py           → regex compartidos (única fuente léxica)
    calc_mode.py          → CAT10 share, CAT02 variaciones/desest,
                            CAT14 default YoY (regional + actividad)
    indicator.py          → CAT03 imacec→m, CAT04 pib m→q,
                            CAT15 desambiguación crecimiento/pib-real,
                            CAT16 horizonte anual
    activity.py           → CAT01 contribución, CAT07 default imacec
    prices.py             → CAT09 precedencia de price
    regional.py           → CAT17 ranking regional, CAT12 antártica
    historical.py         → CAT13 pisos históricos + earliest
    catalog_overrides.py  → CAT19/CAT20 overrides del filtro de catálogo
    pipeline.py           → _RULES_PIPELINE + apply_business_rules
"""
from __future__ import annotations

from ._shared import ResolvedEntities
from .entity_rules import (
    HeadContext,
    apply_entity_rules,
    coerce_req_form_from_period_and_frequency,
    resolve_entities,
)
from .pipeline import apply_business_rules

__all__ = [
    "ResolvedEntities",
    "apply_business_rules",
    "resolve_entities",
    "apply_entity_rules",
    "coerce_req_form_from_period_and_frequency",
    "HeadContext",
]
