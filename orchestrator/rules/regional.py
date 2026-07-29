"""PIB regional: ranking y clarificaciones geográficas (CAT17, CAT12).

    pib_regional_ranking   → "región que más/menos creció" → cuadro regional (CAT17)
    antartica_standalone   → "antártica" sin "magallanes" → nota de alias (CAT12)
"""
from __future__ import annotations

import re

from ._lexicon import ANTARTICA_RE, MAGALLANES_RE
from ._shared import ResolvedEntities, _ensure_text, _trace, norm


# ─── CAT17 — ranking regional (más/menos creció) ──────────────────────────────
#
# "Cuál es la región que más/menos creció" no nombra una región específica pero
# implica el contexto de PIB regional. El clasificador a veces no detecta
# region_cls='general' (especialmente con "menos creció") → has_region=0 y
# ruteo al cuadro de PIB nacional. Se fuerza region_cls='general',
# indicator_ent='pib' y calc_mode='yoy' para que el catálogo devuelva el
# cuadro regional.

REGION_RE = re.compile(r"\bregi[oó]n\b", re.IGNORECASE)
CRECI_RE = re.compile(r"\bcreci(miento|[oó]|[eé]|[eé]n|endo)?\b", re.IGNORECASE)
COMP_RE = re.compile(r"\b(m[aá]s|menos|mayor(?:es)?|menor(?:es)?)\b", re.IGNORECASE)


def pib_regional_ranking(ent: ResolvedEntities) -> None:
    # Ya tiene región específica resuelta → no aplica (CAT14 lo maneja).
    if norm(ent.region_cls) == "specific" and norm(ent.region_ent):
        return
    q = _ensure_text(ent.question)
    if not (REGION_RE.search(q) and CRECI_RE.search(q) and COMP_RE.search(q)):
        return
    ent.indicator_ent = "pib"
    ent.region_cls = "general"
    if norm(ent.calc_mode_cls) not in ("yoy", "prev_period"):
        ent.calc_mode_cls = "yoy"
    _trace(ent, "CAT17", "pib_regional_ranking",
           "region_cls=general, indicator_ent=pib, calc_mode=yoy "
           "(ranking más/menos creció)")


# ─── CAT12 — alias geográfico Antártica/Magallanes (BUG-B2) ───────────────────
#
# "La Antártica" no existe como región independiente del PIB Regional: es parte
# de la Región XII "Magallanes y de la Antártica Chilena". El normalizer mapea
# antartica → magallanes (correcto), pero cuando el usuario dice "antártica"
# SIN mencionar "magallanes" hay que aclararlo en la respuesta para no devolver
# datos silenciosamente. Se propaga vía region_alias_note a response.py.

def antartica_standalone(ent: ResolvedEntities) -> None:
    if norm(ent.region_ent) != "magallanes":
        return
    q = ent.question or ""
    if ANTARTICA_RE.search(q) and not MAGALLANES_RE.search(q):
        ent.region_alias_note = "antartica_standalone"
        _trace(ent, "CAT12", "antartica_standalone",
               "region_alias_note=antartica_standalone")
