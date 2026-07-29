"""Infraestructura común de las reglas de negocio.

Reúne el contenedor mutable ``ResolvedEntities``, los helpers de normalización
(``norm``, ``_ensure_text``, ``_extract_year``) y la traza de ambos pipelines:
``_trace`` (reglas de datos, ``CATxx``) y ``ntrace`` (reglas de entidad, ``Nx``).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def norm(value: Any) -> str:
    """Valor → string en minúsculas sin espacios de borde (``''`` si es None)."""
    return str(value or "").strip().lower()


def _ensure_text(s: Any) -> str:
    return str(s or "")


def _extract_year(token: Any) -> Optional[int]:
    m = re.search(r"(19|20)\d{2}", str(token or ""))
    return int(m.group(0)) if m else None


@dataclass
class ResolvedEntities:
    """Contenedor mutable con las entidades ajustadas por reglas de negocio."""

    indicator_ent: Optional[str] = None
    seasonality_ent: Optional[str] = None
    frequency_ent: Optional[str] = None
    activity_ent: Optional[str] = None
    region_ent: Optional[str] = None
    investment_ent: Optional[str] = None
    price_ent: Optional[str] = None
    period_ent: List[Any] = field(default_factory=list)

    calc_mode_cls: Any = None
    activity_cls: Any = None
    activity_cls_resolved: Any = None
    region_cls: Any = None
    investment_cls: Any = None
    req_form_cls: Any = None

    # ------------------------------------------------------------------
    # intent_cls
    # ------------------------------------------------------------------
    # SIN FUENTE desde la API 1.1.0: el head fino ``intent``
    # (value/variation/share/...) existía en la API vieja (``routing.intent``)
    # pero el contrato actual solo expone las 5 cabezas binarias de ruteo —
    # la intención de la consulta la decide el árbol del router sobre
    # ``RoutingSignals.scores``. ``data_node`` ya no lo setea, así que siempre
    # es ``None`` y ``orchestrator/data/_instructions.py::_is_level_only_query``
    # decide "nivel vs variación" con su fallback léxico (pasos 1/3/5).
    #
    # El campo y los checks semánticos de ``_is_level_only_query`` se conservan
    # como punto de enganche: si intent-api vuelve a exponer un head fino (lo
    # natural sería en ``interpretation.intents``), basta volver a poblar
    # ``intent_cls`` en data.py.
    intent_cls: Any = None

    price: Optional[str] = None
    hist: Optional[int] = None
    historical_floor_instruction: Optional[str] = None
    question: Optional[str] = None

    # BUG-A: dirección temporal ("earliest" = primer dato histórico disponible)
    date_direction: Optional[str] = None        # "earliest" | None

    # BUG-B2: nota de alias de región ambiguo (se propaga a response.py)
    region_alias_note: Optional[str] = None     # "antartica_standalone" | None

    # CAT19/CAT20 — overrides del filtro de catálogo. Las reglas los fijan (con
    # traza) y ``data.py::_build_search_kwargs`` solo los aplica sobre los kwargs
    # ya construidos: pisan el ``has_*`` derivado de los ``*_cls`` y pueden
    # retirar el filtro de ``price``.
    has_activity_override: Optional[int] = None
    has_investment_override: Optional[int] = None
    drop_price_filter: bool = False

    applied_rules: List[Dict[str, Any]] = field(default_factory=list)


def _trace(ent: ResolvedEntities, cat: str, name: str, msg: str) -> None:
    """Traza de las reglas de DATOS: ``[RULE] CATxx nombre | msg`` + entrada
    ``{category, name, trace}`` en ``ent.applied_rules``."""
    logger.info("[RULE] %s %s | %s", cat, name, msg)
    ent.applied_rules.append({"category": cat, "name": name, "trace": msg})


def ntrace(trace: Optional[List[Dict[str, str]]], rule: str, name: str, msg: str) -> None:
    """Traza de las reglas de ENTIDAD (Nx): ``[NRULE]`` + entrada
    ``{rule, name, trace}`` en el colector (si se pidió uno).

    Espejo de ``_trace`` con otro prefijo para distinguir las dos familias en el
    log: corren en nodos distintos (classify vs data) y sobre estructuras
    distintas. Con ``trace=None`` solo loguea (los tests llaman
    ``apply_entity_rules`` sin colector).

    ⚠️ Trazar **solo cuando la regla cambia el resultado**. Una regla que se
    evalúa y no dispara no va a la traza: si entrara, el ruido taparía la señal
    y la traza dejaría de responder "¿por qué salió esto?".
    """
    logger.info("[NRULE] %s %s | %s", rule, name, msg)
    if trace is not None:
        trace.append({"rule": rule, "name": name, "trace": msg})
