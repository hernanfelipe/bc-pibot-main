"""Reglas de RUTEO (no mutan series) — consumidas por ingest.py.

    Rule05_FueraDeAlcance → out-of-scope (bloqueo)
    Rule06_Calendario     → intención de calendario de publicación
    RuleGreeting          → saludos puros

A diferencia de las reglas de datos, estas NO mutan ``ResolvedEntities``:
devuelven un booleano que ingest.py usa para decidir el ruteo del grafo.
"""
from __future__ import annotations

import re
from typing import Any, Dict

from ._shared import _ensure_text, _is_empty_value


# ============================================================================
# TIPO DE CONSULTA: 05 — FUERA DE ALCANCE
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Bloquea preguntas que no son sobre PIB/IMACEC. Esta regla es de RUTEO
#   (la consume ingest.py); no muta ``ResolvedEntities``.
#
#   Reglas en orden:
#     1. Calendario PIB/IMACEC → en alcance.
#     2. NER detectó activity/region/investment → en alcance.
#     3. NER detectó person/organization/location → fuera de alcance.
#     4. Followup con indicador previo PIB/IMACEC → en alcance.
#     5. Allowlist textual (pib/imacec/...) → en alcance.
#     6. indicator normalizado en {pib, imacec} → en alcance.
#     7. Caso contrario → fuera de alcance.
#
# Input   : question, current_norm, prev_indicator, context_label
# Output  : bool (True = bloquear)
# ============================================================================


class Rule05_FueraDeAlcance:
    """REGLA_05_FUERA_DE_ALCANCE."""

    CAT = "CAT05"

    # ---- Regex --------------------------------------------------------
    ALLOWLIST_RE = re.compile(
        r"\b("
        r"pib|imacec|"
        r"producto\s+interno\s+bruto|"
        r"cuentas?\s+nacional(?:es)?|"
        r"actividad\s+econ[oó]mica|"
        r"econom[ií]a"
        r")\b"
        r"|"
        # Ranking regional implícito: "región que más/menos creció/crecimiento"
        # No menciona PIB/IMACEC explícitamente pero es una consulta de datos macro.
        r"(?=.*\bregi[oó]n\b)(?=.*\b(m[aá]s|menos|mayor|menor)\b)(?=.*\bcreci)",
        re.IGNORECASE,
    )

    # Blocklist textual: cualquier mención clara a tópicos fuera de
    # PIB/IMACEC fuerza out-of-scope incluso si el clasificador
    # devolvió indicator=imacec por defecto. Tiene PRECEDENCIA sobre
    # la allowlist y sobre el follow-up macro: si el usuario pregunta
    # explícitamente por dólar/paridades/tasa/persona, la respuesta
    # debe ser scope_block.
    BLOCKLIST_RE = re.compile(
        r"\b("
        r"paridad(?:es)?|"
        r"d[oó]lar(?:es)?|euro|yen|yuan|libra\s+esterlina|"
        r"peso\s+(?:chileno|argentino|colombiano|mexicano|uruguayo|peruano)|"
        r"tipos?\s+de\s+cambio|tcn|tcr|tcm|"
        r"tasa(?:s)?\s+(?:de\s+)?(?:inter[eé]s|pol[ií]tica|tpm)|tpm|"
        r"inflaci[oó]n|ipc|ipom|ipsa|"
        r"presidenta?|presidente|vicepresidente|gerente|ministr[oa]|director(?:a)?|consejer[oa]|"
        r"qui[eé]n(?:es)?\s+(?:es|son|fue|fueron)|c[oó]mo\s+se\s+llama"
        r")\b",
        re.IGNORECASE,
    )

    # ---- LOGICA GENERAL ----------------------------------------------
    @classmethod
    def is_out_of_scope(
        cls,
        question: str,
        current_norm: Dict[str, Any],
        prev_indicator: Any,
        context_label: str,
    ) -> bool:
        q = _ensure_text(question)
        if not q.strip():
            return False
        if Rule06_Calendario.is_calendar_intent(q):
            return False

        norm = current_norm if isinstance(current_norm, dict) else {}

        # Hard blocklist: precede a cualquier allowlist/follow-up para
        # neutralizar el sesgo del clasificador (que tiende a etiquetar
        # como IMACEC textos desconocidos como paridades, dólar, etc.).
        if cls.BLOCKLIST_RE.search(q):
            return True

        if cls._has_macro_entity(norm):
            return False
        if cls._has_proper_noun(norm):
            return True
        if cls._is_followup_macro(prev_indicator, context_label):
            return False
        if cls.ALLOWLIST_RE.search(q):
            return False
        return cls._indicator_not_allowed(norm)

    # ---- Methods ------------------------------------------------------
    @staticmethod
    def _has_macro_entity(norm: Dict[str, Any]) -> bool:
        return any(
            not _is_empty_value(norm.get(k))
            for k in ("activity", "region", "investment")
        )

    @staticmethod
    def _has_proper_noun(norm: Dict[str, Any]) -> bool:
        return any(
            not _is_empty_value(norm.get(ent))
            for ent in ("person", "organization", "location", "per", "org", "loc")
        )

    @staticmethod
    def _is_followup_macro(prev_indicator: Any, context_label: str) -> bool:
        if str(context_label or "").strip().lower() != "followup":
            return False
        return str(prev_indicator or "").strip().lower() in ("pib", "imacec")

    @staticmethod
    def _indicator_not_allowed(norm: Dict[str, Any]) -> bool:
        """True (= fuera de alcance) si hay indicator y no es pib/imacec.
        Si no hay indicator, también queda fuera (no matchea nada)."""
        indicator = norm.get("indicator")
        if not indicator:
            return True
        allowed = {"pib", "imacec"}
        if isinstance(indicator, (list, tuple, set)):
            return not any(str(x).strip().lower() in allowed for x in indicator)
        return str(indicator).strip().lower() not in allowed

    # Functions / Exceptions: (none)


# ============================================================================
# TIPO DE CONSULTA: 06 — CALENDARIO DE PUBLICACIÓN
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Detecta intención de calendario/fechas de publicación. Esta regla es de
#   RUTEO (la consume ingest.py). Cuando matchea, ingest fuerza intent='method'
#   para enviar la consulta al RAG de calendario.
#
# Input   : question
# Output  : bool (True = es intención de calendario)
# ============================================================================


class Rule06_Calendario:
    """REGLA_06_CALENDARIO."""

    CAT = "CAT06"

    # ---- Regex --------------------------------------------------------
    INTENT_RE = re.compile(
        r"\bcalendario\b|"
        r"cu[aá]ndo\s+se\s+publica|"
        r"cu[aá]ndo\s+sale|"
        r"cu[aá]ndo\s+publican|"
        r"pr[oó]xim[oa]\s+publicaci[oó]n|"
        r"fecha.*publicaci[oó]n|"
        r"pr[oó]xim[oa]\s+(imacec|pib|cuentas\s+nacionales)",
        re.IGNORECASE,
    )

    # ---- LOGICA GENERAL ----------------------------------------------
    @classmethod
    def is_calendar_intent(cls, question: str) -> bool:
        return bool(question) and bool(cls.INTENT_RE.search(question))

    # Methods / Functions / Exceptions: (none)


# ============================================================================
# TIPO DE CONSULTA: GREETING — SALUDOS
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Detecta saludos puros ("hola", "buenos días"). Regla de RUTEO consumida
#   por ingest.py para enviar la conversación al greeting_node.
#
# Input   : question
# Output  : bool
# ============================================================================


class RuleGreeting:
    """REGLA_GREETING (saludos)."""

    CAT = "GREET"

    # ---- Regex --------------------------------------------------------
    # Lista de "tokens" de saludo. Una pregunta es saludo si toda ella
    # se compone de uno o más de estos tokens, separados por puntuación
    # o espacios (p.ej. "hola", "como estas", "hola, como estas",
    # "buenos dias que tal", "hola como va?").
    _GREETING_TOKEN_RE = (
        r"hola+|holi+|holaa+|hey|hi|hello|saludos?|"
        r"buen[oa]s?\s*(?:d[ií]as?|tardes?|noches?)?|buen\s*d[ií]a|"
        r"qu[eé]\s*tal|qu[eé]\s+haces|qu[eé]\s+onda|"
        r"c[oó]mo\s+(?:est[aá]s|est[aá]n|est[aá]is|va|vas|andas|te\s+va|estamos)|"
        r"todo\s+bien|y\s+t[uú]|y\s+vos|gracias"
    )
    GREETING_RE = re.compile(
        rf"^\s*(?:(?:{_GREETING_TOKEN_RE})\s*[,\.!\?¡¿]*\s*)+$",
        re.IGNORECASE,
    )

    # ---- LOGICA GENERAL ----------------------------------------------
    @classmethod
    def is_greeting(cls, question: str) -> bool:
        if not question:
            return False
        return bool(cls.GREETING_RE.match(question.strip()))

    # Methods / Functions / Exceptions: (none)
