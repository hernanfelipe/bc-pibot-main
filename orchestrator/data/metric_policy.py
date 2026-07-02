"""Política única de métrica de respuesta derivada del clasificador.

Centraliza la decisión de QUÉ métrica reportar (level / yoy_pct / pct /
share / contribution) en función de las señales del JointBERT classifier
(``intent``, ``calc_mode``, ``price``, ``indicator``). Las reglas de
``rules/post_classifier.py`` no se modifican: este módulo es el consumidor
oficial río abajo, en reemplazo de la escalera léxica que vivía dentro de
``_is_level_only_query``.

Decisiones puras y testeables. No mira el texto crudo de la pregunta salvo
para overrides ya resueltos por las reglas (``calc_mode_cls='prev_period'``
implica que la regla 02 de variaciones naturales ya disparó).
"""
from __future__ import annotations

from typing import Any, Dict, Literal

ResponseMetric = Literal["level", "yoy_pct", "pct", "share", "contribution"]


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def resolve_response_metric(
    intent_cls: Any,
    calc_mode_cls: Any,
    price_ent: Any,
    indicator_ent: Any,
) -> ResponseMetric:
    """Tabla de verdad determinista (intent, calc_mode, price) → métrica.

    El criterio: si el head ``intent`` del clasificador dice ``value`` con
    ``calc_mode`` neutro (``''`` u ``original``), reportamos NIVEL. Eso
    cubre paráfrasis ("monto", "cifra", "cuánto", "valor", "nivel del PIB
    nominal") sin necesidad de regex léxico adicional.
    """
    intent = _norm(intent_cls)
    cm = _norm(calc_mode_cls)
    price = _norm(price_ent)
    indicator = _norm(indicator_ent)

    if intent == "share":
        return "share"
    if intent == "contribution":
        return "contribution"

    if intent == "variation":
        if cm == "prev_period":
            return "pct"
        return "yoy_pct"

    if intent == "value":
        if cm in ("", "original"):
            # IMACEC es un índice base 2018=100 publicado siempre en volumen
            # encadenado. La convención chilena es responder con yoy_pct salvo
            # que el usuario pida explícitamente el nivel del índice (ese caso
            # lo captura el fallback léxico en response.py).
            #
            # IMPORTANTE: Rule09_NivelesNominales.assign_price (step 4) pone
            # price="enc" como fallback para TODA consulta IMACEC, aunque el
            # usuario NO haya pedido el encadenado explícitamente. Por eso la
            # condición excluye SOLO price="co" (precios corrientes pedido
            # explícitamente) — "enc" NO es señal de preferencia por el nivel.
            if indicator == "imacec" and price != "co":
                return "yoy_pct"
            # Mismo principio para el PIB encadenado: Rule09 step 4 pone
            # price="enc" para toda consulta PIB sin precio explícito. Solo
            # price="co" (pedido explícitamente o via LEVEL_RE en step 3)
            # justifica reportar el nivel nominal o corriente.
            if indicator == "pib" and price != "co":
                return "yoy_pct"
            return "level"
        if cm == "yoy":
            return "yoy_pct"
        if cm == "prev_period":
            return "pct"

    # Default conservador: si calc_mode es contribution/share lo respetamos.
    if cm == "contribution":
        return "contribution"
    if cm == "share":
        return "share"
    if cm == "prev_period":
        return "pct"

    return "yoy_pct"


def cuadro_supports(cuadro: Dict[str, Any], metric: ResponseMetric) -> bool:
    """True si el cuadro declara soporte para la métrica solicitada.

    Lee ``classification.calc_mode`` (lista) del JSON del cuadro. Series
    como ``pib_..._volumen_a_precios_del_ano_anterior_encadenado_...``
    declaran ``["original", "prev_period", "yoy"]`` por lo que pueden
    responder tanto nivel como yoy. Cuadros de contribución regional sólo
    declaran ``["contribution"]``.
    """
    if not isinstance(cuadro, dict):
        return False
    classification = cuadro.get("classification") or {}
    calc_modes = classification.get("calc_mode") or []
    if isinstance(calc_modes, str):
        calc_modes = [calc_modes]
    calc_modes_norm = {_norm(m) for m in calc_modes}

    if metric == "level":
        return "original" in calc_modes_norm
    if metric == "yoy_pct":
        return "yoy" in calc_modes_norm
    if metric == "pct":
        return "prev_period" in calc_modes_norm
    if metric == "share":
        return "share" in calc_modes_norm
    if metric == "contribution":
        return "contribution" in calc_modes_norm
    return False


def cuadro_price_kind(cuadro: Dict[str, Any]) -> str:
    """Devuelve 'nominal' | 'real' | 'mixed' según ``classification.price``."""
    classification = (cuadro or {}).get("classification") or {}
    price = _norm(classification.get("price"))
    if price == "co":
        return "nominal"
    if price == "enc":
        return "real"
    return "mixed"


def methodology_note_for_price_gap(
    requested_price: Any, cuadro: Dict[str, Any]
) -> str:
    """Genera nota explicativa cuando el cuadro disponible no coincide con
    la variante de precios solicitada (típicamente PIB regional nominal,
    donde sólo existe la serie en volumen encadenado)."""
    req = _norm(requested_price)
    kind = cuadro_price_kind(cuadro)
    if req == "co" and kind == "real":
        return (
            "Nota metodológica: el cuadro disponible se publica en volumen a "
            "precios del año anterior encadenado (referencia 2018), no en "
            "precios corrientes. El valor reportado corresponde a esa serie."
        )
    if req == "enc" and kind == "nominal":
        return (
            "Nota metodológica: el cuadro disponible se publica a precios "
            "corrientes (nominal), no en volumen encadenado."
        )
    return ""
