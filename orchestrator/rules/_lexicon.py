"""Léxico compartido de las reglas — única fuente de los regex sobre el texto.

Cada patrón vive UNA vez y lo importan tanto las reglas de entidad (``Nx``,
``entity_rules.py``) como las de datos (``CATxx``). Consolidar acá eliminó el
drift histórico (p. ej. dos versiones de NOMINAL donde solo una aceptaba
"nominalmente").

Los patrones que consolidan variantes que habían divergido son la UNIÓN de
ambas; los micro-deltas están documentados en el commit que los unificó.
"""
from __future__ import annotations

import re

# ─── Precio / nivel ────────────────────────────────────────────────────────────

# "nominal(es|mente)" / "precios corrientes". Unión de la variante de N6
# (aceptaba "nominalmente") y la de CAT09 (no).
NOMINAL_RE = re.compile(
    r"\bnominal(?:es|mente)?\b|\bprecios?\s+corrientes?\b",
    re.IGNORECASE,
)

# "nivel de X" donde X no es una palabra de variación.
LEVEL_RE = re.compile(
    r"\bnivel(?:es)?\s+de(?:l|la)?\s+(?!variaci|crecimient|ca[ií]da|aceleraci|alza|subid|bajad)\w+",
    re.IGNORECASE,
)

# El usuario pide explícitamente el NIVEL/MONTO de una serie (no su variación).
LEVEL_HINTS_RE = re.compile(
    r"\b(monto|nivel(?:es)?|valor(?:es)?\s+en\s+pesos?|"
    r"miles\s+de\s+millones|cu[aá]nt[oa]s?\s+pesos?|en\s+pesos?\b|"
    r"a\s+cu[aá]nto\s+ascien)",
    re.IGNORECASE,
)

PIB_REAL_RE = re.compile(
    r"\bpib\b.*\breal(?:es)?\b|\breal(?:es)?\b.*\bpib\b",
    re.IGNORECASE,
)

# ─── Variaciones / calc_mode ───────────────────────────────────────────────────

YOY_KEYWORDS_RE = re.compile(
    r"\b("
    r"interanual(?:es)?|"
    r"a[nñ]o\s+anterior|"
    r"mismo\s+per[ií]odo\s+del\s+a[nñ]o|"
    r"mismo\s+mes\s+del\s+a[nñ]o|"
    r"mismo\s+trimestre\s+del\s+a[nñ]o|"
    r"12\s*meses|doce\s+meses|"
    r"respecto\s+al\s+a[nñ]o\s+anterior|"
    r"variaci[oó]n\s+anual"
    r")\b",
    re.IGNORECASE,
)
VAR_MENSUAL_RE = re.compile(r"variaci[oó]n\s+mensual", re.IGNORECASE)
VAR_TRIMESTRAL_RE = re.compile(r"variaci[oó]n\s+trimestral", re.IGNORECASE)

# Intención de participación/share ("cuánto pesa", "qué porcentaje", …).
SHARE_INTENT_RE = re.compile(
    r"(?:cu[aá]nto\s+pesa|qu[eé]\s+porcentaje|participaci[oó]n|"
    r"peso\s+(?:del?|en))",
    re.IGNORECASE,
)

# ─── Crecimiento / horizonte temporal ─────────────────────────────────────────

# Verbos de crecimiento/variación. Unión de la variante de CAT15 (solo
# crecer/crecimiento) y los verbos de la desambiguación "economía" de CAT09.
CRECIMIENTO_RE = re.compile(
    r"\b(crec\w*|variaci[oó]n|cay[oó]|ca[ií]da|aument[oó]|expand[ií]\w*|expansi[oó]n)\b",
    re.IGNORECASE,
)

# Mención de "la economía" como sujeto.
ECONOMIA_RE = re.compile(
    r"\b(econom[ií]a|actividad\s+econ[oó]mica)\b",
    re.IGNORECASE,
)

# Mención de años (explícita o relativa).
ANIOS_RE = re.compile(r"\baños?\b", re.IGNORECASE)

# Guard: la pregunta ancla en mes/trimestre (incluye meses con nombre) →
# no forzar horizonte anual. Unión de los guards de CAT15 y CAT16.
MES_O_TRIMESTRE_RE = re.compile(
    r"\bmes(?:es|ual)?\b|\btrimestr\w*\b|"
    r"\b(enero|febrero|marzo|abril|mayo|junio|julio|agosto|"
    r"septiembre|setiembre|octubre|noviembre|diciembre)\b",
    re.IGNORECASE,
)

# Horizonte plurianual: "10 años", "últimos años", "última década", …
HORIZONTE_PLURIANUAL_RE = re.compile(
    r"\b(?:\d+|varios|últim[oa]s?|ultim[oa]s?|pasad[oa]s?|recientes?)\s+años?\b"
    r"|\búltim[oa]\s+d[eé]cada\b"
    r"|\bultima\s+decada\b",
    re.IGNORECASE,
)

# Número explícito de años del horizonte ("últimos 10 años").
N_ANIOS_RE = re.compile(r"\b(\d+)\s+años?\b", re.IGNORECASE)

# ─── Geografía ────────────────────────────────────────────────────────────────

ANTARTICA_RE = re.compile(r"\bantar[ct]ica\b", re.IGNORECASE)
MAGALLANES_RE = re.compile(r"\bmagallanes\b", re.IGNORECASE)

# ─── Otros ────────────────────────────────────────────────────────────────────

NO_MINERIA_RE = re.compile(r"\bminer(?:o|a|ia)\b")
