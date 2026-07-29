"""Follow-up suggestion helpers for PIBot graph."""

from __future__ import annotations

import datetime
import logging
import re
from typing import Any, Dict, List, Optional

from .state import AgentState

logger = logging.getLogger(__name__)

_CHART_BLOCK_PATTERN = re.compile(r"##CHART_START(?P<body>.*?)##CHART_END", re.DOTALL)


def _coerce_indicator_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, list):
        for item in value:
            resolved = _coerce_indicator_value(item)
            if resolved:
                return resolved
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, dict):
        for key in ("standard_name", "normalized", "original", "text_normalized", "label"):
            candidate = value.get(key)
            resolved = _coerce_indicator_value(candidate)
            if resolved:
                return resolved
    return None


def extract_chart_metadata_from_output(output: str) -> Optional[Dict[str, str]]:
    if not output:
        return None
    match = _CHART_BLOCK_PATTERN.search(output)
    if not match:
        return None
    body = match.group("body") or ""
    domain_match = re.search(r"domain\s*=\s*([A-Za-z0-9_\- ]+)", body, flags=re.IGNORECASE)
    if not domain_match:
        return None
    domain = domain_match.group(1).strip().upper()
    if not domain:
        return None
    return {
        "chart_domain": domain,
        "chart_ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def generate_suggested_questions(state: AgentState) -> List[str]:
    suggestions: List[str] = []
    # Entidades normalizadas del turno (classification.series.entities.normalized).
    classification = state.get("classification")
    series = getattr(classification, "series", None) if classification is not None else None
    signals = getattr(series, "entities", None)
    normalized = getattr(signals, "normalized", None)
    normalized = normalized if isinstance(normalized, dict) else {}
    indicator = _coerce_indicator_value(normalized.get("indicator"))
    component = _coerce_indicator_value(normalized.get("activity"))
    seasonality = _coerce_indicator_value(normalized.get("seasonality"))
    period: Optional[str] = _coerce_indicator_value(normalized.get("period"))

    if not indicator:
        suggestions.extend(
            [
                "¿Quieres que busque los datos más recientes?",
                "¿Te muestro un gráfico con la última variación?",
                "¿Prefieres consultar IMACEC o PIB?",
            ]
        )
    else:
        indicator_lower = indicator.lower()
        if seasonality:
            if "desestacionalizado" in seasonality.lower():
                suggestions.append(f"¿Cuál es el {indicator} sin desestacionalizar?")
            else:
                suggestions.append(f"¿Cuál es el {indicator} desestacionalizado?")
        else:
            suggestions.append(f"¿Cuál es el {indicator} desestacionalizado?")

        if "imacec" in indicator_lower:
            if not component or str(component).lower() == "total":
                suggestions.append("¿Cómo estuvo el IMACEC minero?")
            elif "minero" in str(component).lower():
                suggestions.append("¿Cómo estuvo el IMACEC no minero?")
            else:
                suggestions.append("¿Cómo estuvo el IMACEC total?")

        if "pib" in indicator_lower:
            if not component:
                suggestions.append("¿Cuál es la variación del PIB por sectores?")

        suggestions.append(f"¿Qué mide el {indicator}?")

        if period:
            suggestions.append(f"¿Cómo ha evolucionado el {indicator} en los últimos años?")

    seen = set()
    unique_suggestions = []
    for s in suggestions:
        normalized_key = re.sub(r"[^a-z0-9]+", "", s.lower())
        if normalized_key not in seen:
            seen.add(normalized_key)
            unique_suggestions.append(s)
    return unique_suggestions[:3]


__all__ = [
    "extract_chart_metadata_from_output",
    "generate_suggested_questions",
]
