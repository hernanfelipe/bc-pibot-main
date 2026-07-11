"""Infraestructura común para las reglas de negocio del post-clasificador.

Reúne el contenedor mutable ``ResolvedEntities``, helpers de normalización,
el logger de traza ``_trace`` y patrones/léxicos compartidos por varias
familias de reglas.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ============================================================================
# INFRAESTRUCTURA COMÚN
# ============================================================================

def _ensure_text(s: Any) -> str:
    return str(s or "")


def _is_empty_value(value: Any) -> bool:
    if value in (None, "", "none", "None", "null", "NULL"):
        return True
    if isinstance(value, (list, tuple, set, dict)) and len(value) == 0:
        return True
    return False


def _is_empty_cls(value: Any) -> bool:
    return value in (None, "none", "general", "", {}, [], ())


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

    applied_rules: List[Dict[str, Any]] = field(default_factory=list)


def _trace(ent: ResolvedEntities, cat: str, name: str, msg: str) -> None:
    """Registro estandarizado: [RULE] CAT_ID nombre | trace."""
    logger.info("[RULE] %s %s | %s", cat, name, msg)
    ent.applied_rules.append({"category": cat, "name": name, "trace": msg})


# Hints de actividad → indicador (usados por ingest.py para deducción)
_PIB_ACTIVITY_HINTS = {
    "agropecuario", "pesca", "industria", "electricidad", "construccion",
    "construcción", "restaurantes", "transporte", "comunicaciones",
    "servicio_financieros", "servicios_financieros", "servicios_empresariales",
    "servicio_viviendas", "servicios_vivienda", "servicio_personales",
    "servicios_personales", "admin_publica", "administracion_publica",
    "administración_pública", "impuestos",
}
_IMACEC_ACTIVITY_HINTS = {
    "bienes", "mineria", "minería", "industria", "resto_bienes",
    "servicios", "no_mineria", "no_minería",
}
_PREVIOUS_ACTIVITY_HINTS = {"comercio", "impuesto"}


# Hints léxicos compartidos: el usuario pide explícitamente el NIVEL/MONTO
# de una serie (no su variación). Usado por Rule14 (PIB regional) y Rule18
# (PIB por actividad) para NO forzar a yoy cuando hay intención de nivel.
_LEVEL_HINTS_RE = re.compile(
    r"\b(monto|nivel(?:es)?|valor(?:es)?\s+en\s+pesos?|"
    r"miles\s+de\s+millones|cu[aá]nt[oa]s?\s+pesos?|en\s+pesos?\b|"
    r"a\s+cu[aá]nto\s+ascien)",
    re.IGNORECASE,
)
