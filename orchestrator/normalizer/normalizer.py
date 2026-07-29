"""
NER Normalizer — Normalización de entidades para indicadores económicos chilenos.

Punto de entrada principal del pipeline de normalización que transforma las
entidades crudas detectadas por el modelo NER en valores canónicos listos
para consultar el catálogo de series (IMACEC / PIB).

Arquitectura del paquete:
    _vocab.py   → Diccionarios de vocabulario (única fuente de verdad)
    _text.py    → Normalización de texto y matching fuzzy
    _period.py  → Parseo y resolución de períodos temporales
    normalizer.py (este archivo) → ``normalize_entities``: la traducción

**Solo traduce VALORES**: un span que el usuario dijo → su forma canónica.
    "santiago"      → metropolitana
    "trimestral"    → q
    "no minero"     → no_mineria
    "febrero 2024"  → 2024-02-01

Lo que este módulo **NO** hace, deliberadamente:

  - **No inventa lo que el usuario no dijo.** Si no hay span de estacionalidad,
    ``normalize_seasonality`` devuelve ``None``, no un default. Decidir el
    default (y la cascada indicator/frequency, y la resolución del período) son
    reglas de negocio del BCCh y viven en ``orchestrator/rules/entity_rules.py``.
  - **No conoce al clasificador.** Nada de ``HeadPrediction``,
    ``ClassificationResult`` ni confianzas; nada de ``calc_mode`` o ``req_form``.
    Los heads los lee ``orchestrator/rules/entity_rules.py::resolve_entities``.

Por eso **solo importa stdlib y sus propios submódulos**: es una librería de
vocabulario y parsing, sin dependencias del grafo, del clasificador ni de las
reglas de negocio. Hay un test que lo verifica
(``tests/test_normalizer_package_purity.py``).

⚠️ **La salida de ``normalize_entities`` no es utilizable por sí sola.** Es un
intermedio: ``activity`` sale vacía (su vocabulario depende del indicador FINAL,
que deciden las reglas), ``indicator`` sale vacío si el span era genérico, y
``period`` sale como fechas sueltas, no como rango. Quien la consume es
``orchestrator/rules/entity_rules.py::resolve_entities``, que corre los dos pasos
de forma **atómica** y publica solo el resultado final. Nadie más debería llamarla
directo sobre una clasificación real.

Fuzzy matching: cada valor se compara contra su vocabulario con tolerancia a
faltas de ortografía, priorizando variantes negativas cuando el input contiene
"no" (ej: "no minero" → ``no_mineria``, no ``mineria``).
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from orchestrator.normalizer._period import normalize_single_period
from orchestrator.normalizer._text import best_vocab_key, is_generic_indicator, normalize_text
from orchestrator.normalizer._vocab import (
    ACTIVITY_TERMS_IMACEC,
    ACTIVITY_TERMS_PIB,
    ACTIVITY_TERMS_PIB_REGIONAL,
    FREQUENCY_TERMS,
    INDICATOR_TERMS,
    INVESTMENT_TERMS,
    PER_CAPITA_TERMS,
    PRICE_TERMS,
    REGION_TERMS,
    SEASONALITY_TERMS,
)

# ═══════════════════════════════════════════════════════════════════════════════
# Helpers de contexto
# ═══════════════════════════════════════════════════════════════════════════════

def _activity_vocab(indicator: Optional[str], regional: bool = False) -> Dict[str, List[str]]:
    """Selecciona el vocabulario de actividades según indicador y contexto regional."""
    if indicator == "pib":
        return ACTIVITY_TERMS_PIB_REGIONAL if regional else ACTIVITY_TERMS_PIB
    # Una vez que el indicador ya es pib_per_capita, la única "actividad" válida
    # es per_capita; reutilizamos el vocabulario PIB nacional (que la incluye).
    if indicator == "pib_per_capita":
        return ACTIVITY_TERMS_PIB
    return ACTIVITY_TERMS_IMACEC


def has_per_capita_signal(*raw_values: Optional[Union[str, List[str]]]) -> bool:
    """``True`` si algún valor crudo contiene la señal *per cápita*.

    Detección declarativa contra ``PER_CAPITA_TERMS`` (fuente única de verdad),
    NO regex sobre el texto crudo. ``per cápita`` es un modificador de primera
    clase del indicador (equivalente a seasonality/frequency) y su detección debe
    ser independiente del contexto regional: la presencia de una región no debe
    ocultarlo. Tiene prioridad sobre la región para la selección de cuadro.

    Usa CONTENCIÓN (no solo ratio de string completo) porque el span crudo que
    entrega el NER upstream a menudo incluye texto adyacente dentro del mismo
    slot (p. ej. ``"per capita de atacama"`` o ``"pib per capita de atacama"``
    cuando el modificador y la región quedan pegados en la misma entidad). Un
    ratio de similitud sobre el string completo cae por debajo del umbral en
    esos casos aunque la frase objetivo esté presente; la contención sigue
    siendo 100% declarativa contra ``PER_CAPITA_TERMS``, solo cambia cómo se
    compara el término contra el texto (substring en vez de ratio global).
    """
    vocab = {"per_capita": PER_CAPITA_TERMS}
    for value in raw_values:
        for token in as_list(value):
            if not token:
                continue
            token_norm = normalize_text(token)
            if any(normalize_text(term) in token_norm for term in PER_CAPITA_TERMS):
                return True
            if best_vocab_key(token, vocab, threshold=0.75):
                return True
    return False


def activity_match_count(raw_values: List[str], vocab: Dict[str, List[str]]) -> int:
    """Cuántos de los valores dados matchean contra el vocabulario dado."""
    return sum(
        1 for r in raw_values if r and best_vocab_key(
            r, vocab, threshold=0.75, prefer_negative_if_no=True, negative_threshold=0.72,
        )
    )


def split_conjoined(
    entity_key: str,
    raw_values: List[str],
    indicator: Optional[str] = None,
) -> List[str]:
    """Divide valores con conjunción "y" salvo que la frase completa ya matchee.

    ``indicator`` solo importa para ``activity``: su vocabulario depende de él. El
    resto de las entidades tienen vocabulario fijo y lo ignoran.
    """
    if entity_key == "activity":
        vocab = _activity_vocab(indicator)
    elif entity_key == "region":
        vocab = REGION_TERMS
    elif entity_key == "investment":
        vocab = INVESTMENT_TERMS
    else:
        return raw_values

    expanded: List[str] = []
    for raw in raw_values:
        if not raw:
            continue
        if best_vocab_key(raw, vocab=vocab, threshold=0.9):
            if raw not in expanded:
                expanded.append(raw)
            continue
        parts = [p.strip() for p in re.split(r"\s+y\s+", raw, flags=re.IGNORECASE) if p.strip()]
        for p in (parts if len(parts) > 1 else [raw]):
            if p not in expanded:
                expanded.append(p)
    return expanded


def as_list(value: Optional[Union[str, List[str]]]) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [v for v in value if v]
    return [value] if value else []


# ═══════════════════════════════════════════════════════════════════════════════
# Normalización individual por entidad
# ═══════════════════════════════════════════════════════════════════════════════

def normalize_indicator(value: Optional[str]) -> Optional[str]:
    """Traduce un span de indicador a ``pib`` / ``imacec``.

    ``None`` si el span es genérico ("la economía", "el banco central") o no
    matchea: inferir el indicador ausente es una decisión de negocio y vive en
    ``orchestrator/rules/entity_rules.py::infer_indicator``.
    """
    if is_generic_indicator(value):
        return None

    n = normalize_text(value)
    if re.search(r"\bimacec\b", n):
        return "imacec"
    if re.search(r"\bpib\b", n) or "producto interno bruto" in n:
        return "pib"

    return best_vocab_key(n, INDICATOR_TERMS, threshold=0.6)


def normalize_seasonality(value: Optional[str]) -> Optional[str]:
    """Traduce un span de estacionalidad a ``sa`` / ``nsa``.

    ``None`` si no hay span o no matchea: el default (que depende de
    ``calc_mode``) lo decide
    ``orchestrator/rules/entity_rules.py::default_seasonality``.
    """
    if not value:
        return None
    return best_vocab_key(
        value,
        {"sa": SEASONALITY_TERMS.get("sa", []), "nsa": SEASONALITY_TERMS.get("nsa", [])},
        threshold=0.7,
        prefer_negative_if_no=True,
        negative_threshold=0.68,
    )


def normalize_frequency(value: Optional[str]) -> Optional[str]:
    """Normaliza ``frequency`` a código ``m``/``q``/``a``."""
    if not value:
        return None
    return best_vocab_key(value, FREQUENCY_TERMS, threshold=0.75)


def normalize_activity(
    value: Optional[str],
    indicator: Optional[str],
    *,
    regional: bool = False,
) -> Tuple[Optional[str], List[str]]:
    """Traduce un span de actividad contra el vocabulario del indicador dado.

    ``indicator`` y ``regional`` son **valores** (no heads): seleccionan el
    vocabulario (IMACEC / PIB nacional / PIB regional). Quién decide que el
    contexto es regional, y las reglas de negocio sobre actividades (p. ej. que
    el cuadro de contribuciones del PIB no tenga desglose "no minero") viven en
    ``orchestrator/rules/entity_rules.py``.
    """
    return _match_or_keep(
        value,
        _activity_vocab(indicator, regional=regional),
        threshold=0.75,
        prefer_negative_if_no=True,
        negative_threshold=0.72,
    )


def _match_or_keep(
    value: Optional[str],
    vocab: Dict[str, List[str]],
    threshold: float,
    **kwargs: Any,
) -> Tuple[Optional[str], List[str]]:
    """Match fuzzy contra *vocab*; si no matchea, devuelve el span sin traducir.

    Contrato de las entidades multivalor: ``(valor_canónico, [])`` cuando matchea,
    ``(None, [span_crudo])`` cuando no — el span sobrevive para que la capa de
    reglas pueda re-intentar con más contexto.
    """
    if not value:
        return None, []
    match = best_vocab_key(value, vocab, threshold=threshold, **kwargs)
    return (match, []) if match else (None, [value])


def normalize_region(value: Optional[str]) -> Tuple[Optional[str], List[str]]:
    """Normaliza ``region`` a clave canónica de región de Chile."""
    return _match_or_keep(value, REGION_TERMS, threshold=0.75)


def normalize_investment(value: Optional[str]) -> Tuple[Optional[str], List[str]]:
    """Normaliza ``investment`` a componente de gasto conocido."""
    return _match_or_keep(value, INVESTMENT_TERMS, threshold=0.75)


def normalize_price(value: Optional[str]) -> Optional[str]:
    """Normaliza ``price`` a código ``enc`` o ``co``."""
    if not value:
        return None
    return best_vocab_key(value, PRICE_TERMS, threshold=0.70)


def normalize_period(value: Optional[str]) -> Tuple[Optional[str], List[str]]:
    """Parsea un solo valor de período a ``YYYY-MM-DD`` (fallback simple)."""
    return normalize_single_period(value)


# ═══════════════════════════════════════════════════════════════════════════════
# API principal: normalize_entities
# ═══════════════════════════════════════════════════════════════════════════════

# Qué traductor le corresponde a cada entidad. Es también la lista canónica de
# entidades y su orden: `normalize_entities` itera esta tabla, así que agregar una
# entidad es agregar una fila acá y su vocabulario en `_vocab.py`.
#
# `activity` va a None a propósito: es la única entidad cuyo VOCABULARIO depende de
# otra entidad (el indicador: IMACEC / PIB nacional / PIB regional tienen desgloses
# distintos), y el indicador FINAL solo lo deciden las reglas (N1/N7/N9). Traducirla
# acá daría un valor plausible pero potencialmente equivocado, y de todos modos
# `rules/entity_rules.py` la re-traduce desde el span crudo. Se emite `[]`.
#
# Con `activity` fuera, ningún traductor necesita contexto: esta capa es puramente
# span → valor, entidad por entidad.
_Translator = Callable[[str], Optional[str]]

_TRANSLATORS: Dict[str, Optional[_Translator]] = {
    "indicator":   normalize_indicator,
    "seasonality": normalize_seasonality,
    "frequency":   normalize_frequency,
    "activity":    None,                              # ← la resuelven las reglas
    "region":      lambda span: normalize_region(span)[0],
    "investment":  lambda span: normalize_investment(span)[0],
    "price":       normalize_price,
    "period":      lambda span: normalize_period(span)[0],
}


def normalize_entities(entities: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Traduce los spans del NER a sus valores canónicos. **Solo eso.**

    Sin contexto y sin defaults: lo que el usuario NO dijo queda **vacío**. Si no
    mencionó estacionalidad, la clave sale ``[]`` — no un default. Inventar los
    valores ausentes (y la cascada indicador↔frecuencia) son decisiones de
    negocio, y viven en ``orchestrator/rules/entity_rules.py``.
    Dos entidades no se terminan de resolver acá, por dominio:

      - ``activity``: **no se traduce**. Su vocabulario depende del indicador final,
        que deciden las reglas; ver el comentario de ``_TRANSLATORS``. Sale ``[]``.
      - ``period``: sale parseado span por span, **no** como rango — resolver el
        rango necesita la frecuencia final, que también decide la capa de reglas.
    """
    entities = entities or {}

    out: Dict[str, List[str]] = {}
    for key, translate in _TRANSLATORS.items():
        values: List[str] = []
        if translate is not None:
            for span in split_conjoined(key, entities.get(key) or []):
                value = translate(span) if span else None
                if value and value not in values:
                    values.append(value)
        out[key] = values
    return out


__all__ = [
    # API principal: traducción de todas las entidades.
    "normalize_entities",
    # Traducción por-valor (span crudo → valor canónico). Sin contexto.
    "normalize_indicator",
    "normalize_seasonality",
    "normalize_frequency",
    "normalize_activity",
    "normalize_region",
    "normalize_investment",
    "normalize_price",
    "normalize_period",
    # Helpers de vocabulario que consume el pipeline de reglas (rules/).
    "activity_match_count",
    "as_list",
    "has_per_capita_signal",
    "split_conjoined",
]
