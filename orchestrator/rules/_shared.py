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
    # Etiqueta del head ``intent`` del clasificador (uvicorn /predict →
    # ``ClassificationResult.intent``). Valores típicos:
    #   - "value"      → consulta por el NIVEL/MONTO de la serie
    #                    (ej. "cuál es el valor del IMACEC", "monto del PIB")
    #   - "variation"  → consulta por una variación (yoy/pct/aceleración)
    #   - "share"      → consulta por participación (% sobre el PIB)
    #   - "contribution" / "rank" / "extrema" / "metadata" → otros tipos
    #
    # Se propaga desde ``data_node`` (orchestrator/graph/nodes/data.py)
    # leyendo ``classification.intent`` y se consume en
    # ``orchestrator/data/_instructions.py::_is_level_only_query`` para decidir
    # de forma SEMÁNTICA (no léxica) si la pregunta es de nivel.
    # Antes de este campo la decisión dependía de regex sobre el texto crudo,
    # lo que generaba falsos negativos con paráfrasis ("cifra", "monto",
    # "cuánto fue", "dame el ..."). El head ``intent`` cubre esas paráfrasis
    # con confianza > 0.99 según los reportes del clasificador.
    #
    # Default ``None`` para compatibilidad: si el campo no se setea (p. ej.
    # tests que construyen ResolvedEntities a mano), el comportamiento
    # vuelve al fallback léxico previo.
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
