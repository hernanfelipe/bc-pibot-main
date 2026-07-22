"""Reglas de negocio del post-clasificador (PIBot).

Paquete modular que reemplaza al antiguo monolito ``rules/post_classifier.py``.
Cada familia de reglas vive en su propio módulo; ``pipeline`` orquesta el
orden de ejecución y expone ``apply_business_rules``.

Son **dos pipelines independientes**:

    - ``apply_entity_rules`` (``entity_rules.py``) — corre en el nodo **classify**,
      sobre ``Dict[str, List[str]]``: los defaults que el usuario no dijo (N1–N12).
      El grafo NO lo llama directo: llama a ``resolve_entities``, que corre
      traducción + reglas de forma **atómica** sobre el ``ClassificationResult``.
    - ``apply_business_rules`` (``pipeline.py``) — corre en el nodo **data**, sobre
      ``ResolvedEntities``, con traza ``CATxx``.

El **ruteo** del grafo no vive acá: lo decide el árbol sobre las 5 cabezas del
clasificador en ``orchestrator/graph/nodes/router.py`` (las antiguas reglas de
ruteo Rule05/Rule06/RuleGreeting fueron eliminadas junto con el nodo intent).

Estructura
----------
    entity_rules.py       → N1–N12 (defaults) + N14 (coerción de req_form)
                            + resolve_entities (LA entrada del nodo classify)
    _shared.py            → ResolvedEntities, helpers, _trace, _LEVEL_HINTS_RE
    contribution.py       → Rule01, Rule07, Rule10
    seasonality.py        → Rule02
    imacec.py             → Rule03
    pib_growth.py         → Rule04, Rule15, Rule16
    prices.py             → Rule09
    historical.py         → Rule13
    pib_regional.py       → Rule12, Rule14, Rule17
    pib_activity.py       → Rule18
    catalog_overrides.py  → Rule19, Rule20 (overrides del filtro de catálogo)
    pipeline.py           → _RULES_PIPELINE + apply_business_rules
"""
from __future__ import annotations

from ._shared import ResolvedEntities
from .catalog_overrides import Rule19_PerCapitaCuadro, Rule20_AhorroExternoCuadro
from .contribution import (
    Rule01_ContribucionGrupal,
    Rule07_ContribucionIndividual,
    Rule10_Participaciones,
)
from .entity_rules import (
    HeadContext,
    apply_entity_rules,
    coerce_req_form_from_period_and_frequency,
    resolve_entities,
)
from .historical import Rule13_Historicos
from .imacec import Rule03_ValidacionPeriodoIMACEC
from .pib_activity import Rule18_PibActivityDefaultYoY
from .pib_growth import (
    Rule04_CrecimientoPIB,
    Rule15_CrecimientoChileToPIB,
    Rule16_PibLargoPlazoAnual,
)
from .pib_regional import (
    Rule12_PibRegional,
    Rule14_PibRegionalDefaultYoY,
    Rule17_PibRegionalRanking,
)
from .pipeline import apply_business_rules
from .prices import Rule09_NivelesNominales
from .seasonality import Rule02_VariacionesDesest

__all__ = [
    # API pública
    "ResolvedEntities",
    "apply_business_rules",
    "resolve_entities",
    "apply_entity_rules",
    "coerce_req_form_from_period_and_frequency",
    "HeadContext",
    # Clases por tipo de consulta
    "Rule01_ContribucionGrupal",
    "Rule02_VariacionesDesest",
    "Rule03_ValidacionPeriodoIMACEC",
    "Rule04_CrecimientoPIB",
    "Rule07_ContribucionIndividual",
    "Rule09_NivelesNominales",
    "Rule10_Participaciones",
    "Rule12_PibRegional",
    "Rule13_Historicos",
    "Rule14_PibRegionalDefaultYoY",
    "Rule15_CrecimientoChileToPIB",
    "Rule16_PibLargoPlazoAnual",
    "Rule17_PibRegionalRanking",
    "Rule18_PibActivityDefaultYoY",
    "Rule19_PerCapitaCuadro",
    "Rule20_AhorroExternoCuadro",
]
