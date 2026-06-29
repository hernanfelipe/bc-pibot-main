"""PIB regional: defaults, clarificaciones geográficas y ranking
(CAT14, CAT12, CAT17).

    Rule14_PibRegionalDefaultYoY → default YoY para PIB regional puntual
    Rule12_PibRegional           → alias geográfico Antártica/Magallanes
    Rule17_PibRegionalRanking    → "región que más/menos creció"
"""
from __future__ import annotations

import re

from ._shared import _LEVEL_HINTS_RE, ResolvedEntities, _ensure_text, _trace


# ============================================================================
# TIPO DE CONSULTA: 14 — PIB REGIONAL · default YoY
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Para PIB regional la convención canónica del BCCh es reportar la
#   variación interanual (YoY), que es la vista por defecto del cuadro
#   Cuentas Nacionales > PIB Regional. Si el clasificador no detectó
#   intención variacional explícita (queda ``calc_mode=original``) y la
#   pregunta es puntual (``req_form=point``), forzamos
#   ``calc_mode_cls='yoy'`` para que:
#     1. ``_instructions.py::_is_level_only_query`` NO tome la ruta de NIVEL.
#     2. El URL builder use ``cbCalculo=YTYPCT`` (consistente con la imagen
#        del cuadro BDE).
#     3. El LLM reporte ``yoy_pct`` y no el monto en miles de millones.
#
#   Guardas (todas en AND para evitar afectar otras consultas):
#     - indicator_ent == 'pib'
#     - region_cls == 'specific' AND region_ent normalizada
#     - calc_mode_cls == 'original' (sin señal variacional del clasificador)
#     - req_form_cls in ('point', 'latest')
#     - sin señal léxica de "nivel/monto/valor en pesos" en la pregunta
#
#   Si el usuario pide explícitamente el nivel ("monto", "valor en pesos",
#   "miles de millones", "cuántos pesos"), la regla NO se activa y se
#   conserva ``calc_mode=original``.
#
# Input   : ent.indicator_ent, ent.region_cls, ent.region_ent,
#           ent.calc_mode_cls, ent.req_form_cls, ent.question
# Output  : ent.calc_mode_cls = 'yoy'  (cuando aplica)
# ============================================================================


class Rule14_PibRegionalDefaultYoY:
    """REGLA_14_PIB_REGIONAL_DEFAULT_YOY."""

    CAT = "CAT14"

    # Alias para compatibilidad: la fuente de verdad es ``_LEVEL_HINTS_RE``.
    LEVEL_HINTS_RE = _LEVEL_HINTS_RE

    @classmethod
    def force_yoy(cls, ent: ResolvedEntities) -> None:
        if (str(ent.indicator_ent or "").strip().lower()) != "pib":
            return
        if (str(ent.region_cls or "").strip().lower()) != "specific":
            return
        if not (str(ent.region_ent or "").strip()):
            return
        if (str(ent.calc_mode_cls or "").strip().lower()) != "original":
            return
        # Aplica tanto a req_form='point' (período explícito) como a
        # req_form='latest' (consulta genérica "cuál es el pib de la región X").
        if (str(ent.req_form_cls or "").strip().lower()) not in ("point", "latest"):
            return
        q = _ensure_text(ent.question)
        if cls.LEVEL_HINTS_RE.search(q):
            return
        ent.calc_mode_cls = "yoy"
        _trace(
            ent,
            cls.CAT,
            "pib_regional_default_yoy",
            f"region_ent={ent.region_ent} → calc_mode=yoy",
        )

    # Methods / Functions / Exceptions: (none)


# ============================================================================
# TIPO DE CONSULTA: 12 — PIB REGIONAL · clarificaciones geográficas (BUG-B2)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   "La Antártica" no existe como región independiente en el PIB Regional.
#   Es parte de la Región XII: "Magallanes y de la Antártica Chilena".
#   El normalizer mapea "antartica" → "magallanes" (correcto), pero cuando
#   el usuario dice "antártica" SIN mencionar "magallanes", es necesario
#   aclarar la situación en la respuesta para no devolver datos silenciosamente.
#   Se detecta aquí y se propaga via region_alias_note al data node (response.py).
#
# Input   : ent.region_ent, ent.question
# Output  : ent.region_alias_note = "antartica_standalone"
# ============================================================================


class Rule12_PibRegional:
    """REGLA_12_PIB_REGIONAL — clarificaciones geográficas."""

    CAT = "CAT12"

    # ---- Regex --------------------------------------------------------
    ANTARTICA_RE  = re.compile(r"\bantar[ct]ica\b", re.IGNORECASE)
    MAGALLANES_RE = re.compile(r"\bmagallanes\b",   re.IGNORECASE)

    # ---- LOGICA GENERAL ----------------------------------------------
    @classmethod
    def flag_antartica_standalone(cls, ent: ResolvedEntities) -> None:
        """Marca consultas donde el usuario dijo 'antártica' sin 'magallanes'."""
        if str(ent.region_ent or "").strip().lower() != "magallanes":
            return
        q = ent.question or ""
        if cls.ANTARTICA_RE.search(q) and not cls.MAGALLANES_RE.search(q):
            ent.region_alias_note = "antartica_standalone"
            _trace(ent, cls.CAT, "antartica_standalone",
                   "region_alias_note=antartica_standalone")

    # Methods / Functions / Exceptions / Regex: (none)


# ============================================================================
# TIPO DE CONSULTA: 17 — PIB REGIONAL RANKING (más/menos creció)
# ============================================================================
#
# EXPLICACIÓN DEL PROCESO
#   Consultas como "cuál es la región que más/menos creció el último trimestre"
#   o "qué región creció más/menos" no nombran una región específica, pero sí
#   implican el contexto de PIB regional. El clasificador a veces no detecta
#   region_cls="general" para estas preguntas (especialmente con "menos creció"),
#   lo que resulta en has_region=0 y ruteo al cuadro de PIB nacional.
#   Esta regla fuerza region_cls="general", indicator_ent="pib" y
#   calc_mode_cls="yoy" para que el catalog devuelva el cuadro regional.
#
# Input   : ent.question con patrón "regi[oó]n" + "más/menos creció"
# Output  : ent.region_cls="general", ent.indicator_ent="pib",
#           ent.calc_mode_cls="yoy"
# ============================================================================


class Rule17_PibRegionalRanking:
    """REGLA_17_PIB_REGIONAL_RANKING — región que más/menos creció."""

    CAT = "CAT17"

    # Pregunta que menciona "región" + comparativo de crecimiento (cualquier orden relativo)
    # Cubre: "región que más/menos creció", "región creció más/menos", etc.
    REGION_RE = re.compile(r"\bregi[oó]n\b", re.IGNORECASE)
    CRECI_RE = re.compile(r"\bcreci(miento|[oó]|[eé]|[eé]n|endo)?\b", re.IGNORECASE)
    COMP_RE = re.compile(r"\b(m[aá]s|menos|mayor(?:es)?|menor(?:es)?)\b", re.IGNORECASE)

    @classmethod
    def force_regional_ranking(cls, ent: ResolvedEntities) -> None:
        # Ya tiene región específica resuelta → no aplica (Rule14 lo maneja)
        if (
            str(ent.region_cls or "").strip().lower() == "specific"
            and str(ent.region_ent or "").strip()
        ):
            return
        q = _ensure_text(ent.question)
        if not (cls.REGION_RE.search(q) and cls.CRECI_RE.search(q) and cls.COMP_RE.search(q)):
            return
        ent.indicator_ent = "pib"
        ent.region_cls = "general"
        if str(ent.calc_mode_cls or "").strip().lower() not in ("yoy", "prev_period"):
            ent.calc_mode_cls = "yoy"
        _trace(
            ent,
            cls.CAT,
            "pib_regional_ranking",
            "region_cls=general, indicator_ent=pib, calc_mode=yoy (ranking más/menos creció)",
        )
