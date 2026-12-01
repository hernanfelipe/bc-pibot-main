"""Robustez ante tildes, medida sobre el set completo de la pauta de QA.

Contexto
--------
Se reportó que "cual es el pib de la región de atacama" responde bien y
"cuál…" a veces cae fuera de contexto. La investigación descartó las reglas: el
barrido de todos los `re.Pattern` del pipeline mostró que son tilde-invariantes,
y la causa está en el clasificador ML, que recibe el texto crudo y cuyo tokenizer
produce sub-tokens distintos. Medido sobre esta misma pauta: **10 de las 60
preguntas acentuadas (16,7%) cambian alguna cabecera al quitar la tilde**.

Estas pruebas fijan la mitad que SÍ está bajo nuestro control —la capa
determinista— y evitan que futuras reglas nazcan frágiles. El clasificador se
mide aparte con `tools/score_classifier.py`, que necesita red.

Tres capas:
  1. invariancia de los predicados de ruteo sobre las 128 preguntas × variantes;
  2. meta-test por introspección sobre TODOS los regex compilados del pipeline
     — es la capa que detectó `Rule12.ANTARTICA_RE`, que no matcheaba "antártica";
  3. coherencia con la clasificación declarada en la columna `TIPO DE PREGUNTA`.

No requieren red, LLM ni el clasificador arriba.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from rules.post_classifier import (
    Rule06_Calendario,
    _comuna_a_region,
    _is_history_method_intent,
    _is_out_of_scope,
    _is_projection_intent,
)

PAUTA = Path(__file__).resolve().parent.parent / "qa" / "PAUTA_QA.xlsx"
SHEET = "S1"
COL_QUESTION, COL_TYPE = 2, 6  # 1-indexadas, verificadas contra el archivo

pytestmark = pytest.mark.skipif(
    not PAUTA.exists(), reason=f"no está la pauta de QA en {PAUTA}"
)


# ---------------------------------------------------------------------------
# Carga de la pauta
# ---------------------------------------------------------------------------

def _load_pauta() -> List[Tuple[str, str]]:
    import openpyxl

    wb = openpyxl.load_workbook(PAUTA, read_only=True, data_only=True)
    ws = wb[SHEET]
    rows: List[Tuple[str, str]] = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        q = str(row[COL_QUESTION - 1] or "").strip()
        if q:
            rows.append((q, str(row[COL_TYPE - 1] or "").strip()))
    wb.close()
    return rows


PREGUNTAS: List[Tuple[str, str]] = _load_pauta() if PAUTA.exists() else []


def _strip_accents(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    )


def _variantes(question: str) -> Dict[str, str]:
    """Formas en que un evaluador podría escribir la misma pregunta."""
    sin = _strip_accents(question)
    return {
        "original": question,
        "sin_tildes": sin,
        "cual_acentuado": re.sub(r"\bcual\b", "cuál", sin, flags=re.IGNORECASE),
        "que_acentuado": re.sub(r"\bque\b", "qué", sin, flags=re.IGNORECASE),
    }


# Predicados deterministas que deciden la ruta al margen del modelo ML.
PREDICADOS = {
    "historia": _is_history_method_intent,
    "calendario": Rule06_Calendario.is_calendar_intent,
    "proyeccion": _is_projection_intent,
    "comuna": lambda q: _comuna_a_region(q) or "",
}


# ---------------------------------------------------------------------------
# 1. Invariancia de los predicados de ruteo
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "question", [q for q, _ in PREGUNTAS], ids=[q[:44] for q, _ in PREGUNTAS]
)
def test_predicados_invariantes_ante_tildes(question: str):
    """La ruta determinista no puede depender de una tilde."""
    variantes = _variantes(question)
    base = {name: fn(variantes["original"]) for name, fn in PREDICADOS.items()}
    for etiqueta, texto in variantes.items():
        for name, fn in PREDICADOS.items():
            assert fn(texto) == base[name], (
                f"{name!r} cambia en la variante {etiqueta!r}: "
                f"{question!r} -> {texto!r}"
            )


@pytest.mark.parametrize(
    "question", [q for q, _ in PREGUNTAS], ids=[q[:44] for q, _ in PREGUNTAS]
)
def test_alcance_invariante_ante_tildes(question: str):
    """El gate de fuera de alcance tampoco puede depender de una tilde.

    Se evalúa con `norm` vacío a propósito: es el peor caso, el que se da
    cuando el clasificador no entrega entidades.
    """
    variantes = _variantes(question)
    base = _is_out_of_scope(variantes["original"], {}, None, "standalone")
    for etiqueta, texto in variantes.items():
        assert _is_out_of_scope(texto, {}, None, "standalone") == base, (
            f"el alcance cambia en la variante {etiqueta!r}: {texto!r}"
        )


# ---------------------------------------------------------------------------
# 2. Meta-test: TODOS los regex del pipeline deben ser tilde-invariantes
# ---------------------------------------------------------------------------

def _compiled_patterns() -> Iterator[Tuple[str, Any]]:
    """Recorre por introspección los `re.Pattern` de los módulos de decisión.

    Incluye los anidados en clases y en tuplas (p. ej. `Rule19._CONCEPTOS`),
    que es donde viven las reglas de negocio.
    """
    import orchestrator.data._instructions as m_instr
    import orchestrator.llm.llm_adapter as m_llm
    import rules.post_classifier as m_rules

    for mod in (m_rules, m_llm, m_instr):
        for name in dir(mod):
            obj = getattr(mod, name, None)
            if isinstance(obj, re.Pattern):
                yield f"{mod.__name__}.{name}", obj
            elif isinstance(obj, type):  # clases de reglas
                for attr in dir(obj):
                    sub = getattr(obj, attr, None)
                    if isinstance(sub, re.Pattern):
                        yield f"{mod.__name__}.{name}.{attr}", sub
                    elif isinstance(sub, tuple):
                        for i, item in enumerate(sub):
                            if isinstance(item, tuple) and item and isinstance(item[0], re.Pattern):
                                yield f"{mod.__name__}.{name}.{attr}[{i}]", item[0]


# Sondas con tilde y su equivalente sin tilde. Cubren el vocabulario que
# realmente aparece en la pauta.
SONDAS = [
    "cuál es el pib de la región de atacama",
    "qué es el imacec",
    "cuándo se publica el próximo imacec",
    "cuál fue la variación del pib",
    "región de la antártica",
    "cuánto creció la economía",
    "desde cuándo se publica la inversión",
    "cuál es la proyección del pib",
    "pib per cápita de chile",
    "el imacec de marzo según el último informe",
]


@pytest.mark.parametrize("sonda", SONDAS, ids=[s[:40] for s in SONDAS])
def test_todos_los_regex_son_invariantes_ante_tildes(sonda: str):
    """Ningún regex de decisión puede cambiar su veredicto por un acento.

    Este test detectó `Rule12.ANTARTICA_RE = r"\\bantar[ct]ica\\b"`, que no
    matcheaba "antártica" y dejaba sin aclaración las consultas por esa región.
    """
    sin = _strip_accents(sonda)
    fallos = []
    for nombre, patron in _compiled_patterns():
        if bool(patron.search(sonda)) != bool(patron.search(sin)):
            fallos.append(nombre)
    assert not fallos, (
        f"regex sensibles a tildes con {sonda!r}: {sorted(set(fallos))}. "
        "Añade las alternativas acentuadas (p. ej. `[aá]`) o normaliza el texto antes."
    )


# ---------------------------------------------------------------------------
# 3. Coherencia con la clasificación declarada en la pauta
# ---------------------------------------------------------------------------

def _por_tipo(fragmento: str) -> List[str]:
    return [q for q, t in PREGUNTAS if fragmento.lower() in t.lower()]


def test_fuera_de_contexto_se_bloquea():
    """Las declaradas FUERA DE CONTEXTO deben bloquearse por señal textual.

    Se evalúa con `norm` vacío: la BLOCKLIST es puramente textual y debe bastar,
    sin depender de que el NER entregue entidades.
    """
    preguntas = _por_tipo("FUERA DE CONTEXTO")
    assert preguntas, "la pauta debería traer casos de fuera de contexto"
    for q in preguntas:
        assert _is_out_of_scope(q, {}, None, "standalone") is True, q


def test_proyecciones_se_derivan_al_ipom():
    for q in _por_tipo("Proyecciones"):
        assert _is_projection_intent(q) is True, q
        assert _is_out_of_scope(q, {}, None, "standalone") is False, q


def test_efecto_calendario_no_es_proyeccion_ni_historia():
    for q in _por_tipo("Efecto Calendario"):
        assert _is_projection_intent(q) is False, q
        assert _is_history_method_intent(q) is False, q


def test_la_pauta_tiene_el_volumen_esperado():
    """Guardia de integridad: si la pauta encoge, las pruebas de arriba pierden valor."""
    assert len(PREGUNTAS) >= 120, f"solo {len(PREGUNTAS)} preguntas cargadas de la pauta"
