"""El EFECTO calendario cita el blog del BCCh, no el calendario de publicaciones.

Contexto del fix:
  "Efecto calendario" es un fenómeno estadístico de las series (días hábiles,
  feriados móviles, año bisiesto). `_CALENDAR_KEYWORDS` matchea la palabra
  suelta "calendario", así que una consulta metodológica sobre el efecto
  calendario disparaba la maquinaria del CALENDARIO DE PUBLICACIONES:

    1. se inyectaban las fechas de publicación 2026 en el system prompt con la
       instrucción "Usa EXCLUSIVAMENTE estas fechas";
    2. el enlace "Calendario de Publicaciones 2026" se anteponía como PRIMERA
       fuente del footer, que corta en max_sources=2, dejando un solo slot para
       la fuente metodológica real;
    3. el filtro de retrieval por `topic` (pib/imacec) excluía el documento
       correcto según cómo se formulara la pregunta.

  La corrección introduce `_CALENDAR_EFFECT_RE` y la aplica en tres puntos:
  `_is_calendar_question` (prompt), `_build_methodology_footer` (fuentes) y el
  `meta_filter` de retrieval.

  El RUTEO no se toca: `Rule06_Calendario.INTENT_RE` es una copia independiente
  del regex y sigue forzando intent='method' → nodo rag. Eso es deliberado.

La fuente citable proviene del manifiesto del repo bc-pibot-db-main
(docs/manifest.jsondic → doc_id 'efecto_calendario_blog'), cuyos campos `link` y
`docname` viajan a la metadata de cada chunk.
"""
from __future__ import annotations

import pytest

from orchestrator.llm import llm_adapter
from orchestrator.llm.llm_adapter import (
    CALENDAR_LINK_LABEL,
    CALENDAR_URL,
    LLMAdapter,
    _extract_doc_reference,
    _is_calendar_question,
)
from orchestrator.graph.nodes.llm import _build_methodology_footer
from rules.post_classifier import Rule06_Calendario, _is_history_method_intent


BLOG_URL = (
    "https://www.bcentral.cl/web/banco-central/w/blog/"
    "la-importancia-del-efecto-calendario-en-la-actividad-economica-chilena"
)
BLOG_DOCNAME = (
    "Blog BCCh — La importancia del efecto calendario en la actividad económica chilena"
)


# ---------------------------------------------------------------------------
# Desambiguación: efecto calendario NO es calendario de publicaciones
# ---------------------------------------------------------------------------

EFECTO_CALENDARIO_CASES = [
    "que es el efecto calendario",
    "qué es el efecto calendario en la actividad económica",
    "efectos de calendario",
    "como afecta el efecto calendario al imacec",
    "el efecto del calendario en el pib",
    "cual es el efecto calendario de este mes",
]


@pytest.mark.parametrize("question", EFECTO_CALENDARIO_CASES, ids=[c[:42] for c in EFECTO_CALENDARIO_CASES])
def test_efecto_calendario_no_es_consulta_de_calendario(question):
    assert _is_calendar_question(question) is False, (
        f"{question!r} es metodológica: no debe activar el calendario de publicaciones"
    )


PUBLICACION_CASES = [
    "cuando se publica el pib",
    "cuando se publica el imacec",
    "dame el calendario de publicaciones del imacec",
    "cuando sale el imacec",
    "cual es la próxima publicación del pib",
    "proximo imacec",
]


@pytest.mark.parametrize("question", PUBLICACION_CASES, ids=[c[:42] for c in PUBLICACION_CASES])
def test_calendario_de_publicaciones_sigue_detectandose(question):
    assert _is_calendar_question(question) is True, (
        f"regresión: {question!r} sí es consulta de fechas de publicación"
    )


@pytest.mark.parametrize("question", EFECTO_CALENDARIO_CASES, ids=[c[:42] for c in EFECTO_CALENDARIO_CASES])
def test_el_ruteo_a_rag_se_conserva(question):
    """Rule06 sigue matcheando ⇒ intent='method' ⇒ nodo rag.

    Es lo que garantiza que la pregunta llegue al RAG (y que el gate de
    out-of-scope la deje pasar). Si esto se rompiera, la consulta quedaría a
    merced del clasificador.
    """
    assert Rule06_Calendario.is_calendar_intent(question) is True


# ---------------------------------------------------------------------------
# System prompt: no se inyectan las fechas de publicación
# ---------------------------------------------------------------------------

class _DummyRetriever:
    def invoke(self, payload):
        return []


def _calendar_injected(question: str, monkeypatch) -> bool:
    """¿`_build_messages` inyectó el bloque del calendario de publicaciones?

    Se instrumenta `_build_calendar_text`, que es lo único que produce ese
    bloque y cuya única llamada está guardada por `_is_calendar_question`.
    No se inspecciona el system prompt porque `SystemMessage` puede no estar
    disponible (langchain_core opcional), en cuyo caso `_build_messages`
    retorna [] antes de construirlo.
    """
    calls = []
    real = llm_adapter._build_calendar_text
    monkeypatch.setattr(
        llm_adapter,
        "_build_calendar_text",
        lambda *a, **k: (calls.append(1), real(*a, **k))[1],
    )
    adapter = LLMAdapter(streaming=False, retriever=_DummyRetriever(), mode="rag")
    adapter._build_messages(question, history=[], intent_info={})
    return bool(calls)


def test_prompt_no_inyecta_calendario_en_efecto_calendario(monkeypatch):
    assert _calendar_injected("que es el efecto calendario", monkeypatch) is False


def test_prompt_sigue_inyectando_calendario_en_consulta_de_fechas(monkeypatch):
    """Control negativo: la ruta de fechas de publicación no se degrada."""
    assert _calendar_injected("cuando se publica el proximo pib", monkeypatch) is True


def test_bloque_de_calendario_conserva_su_contenido():
    """El texto inyectado sigue siendo el calendario con su enlace oficial.

    PLAN_FIXED_251126: el calendario sale del JSON administrado en /sync y ya no está atado a 2026.
    """
    text = llm_adapter._build_calendar_text()
    assert "CALENDARIO DE PUBLICACIONES ESTADÍSTICAS" in text
    assert CALENDAR_URL in text


# ---------------------------------------------------------------------------
# Filtro de retrieval: sin topic para el efecto calendario
# ---------------------------------------------------------------------------

class _CapturingRetriever:
    """Captura el payload de retrieval para inspeccionar el filtro aplicado."""

    def __init__(self):
        self.payload = None

    def invoke(self, payload):
        self.payload = payload
        return []


def _captured_filter(question: str, intent_info=None):
    retriever = _CapturingRetriever()
    adapter = LLMAdapter(streaming=False, retriever=retriever, mode="rag")
    adapter._build_messages(question, history=[], intent_info=intent_info or {})
    payload = retriever.payload
    if not isinstance(payload, dict):
        return None
    return payload.get("filter")


@pytest.mark.parametrize(
    "question",
    ["que es el efecto calendario", "como afecta el efecto calendario al imacec"],
    ids=["sin_indicador", "con_imacec"],
)
def test_efecto_calendario_no_filtra_por_topic(question):
    """El efecto calendario vive en documentos con topic 'seasonality' y 'pib'.

    Filtrar por un solo topic dejaría fuera el documento correcto según cómo se
    formule la pregunta.
    """
    assert not _captured_filter(question)


def test_efecto_calendario_ignora_el_indicador_del_ner():
    """El override por entidad del NER (indicator=imacec) tampoco debe filtrar."""
    intent_info = {"normalized": {"indicator": ["imacec"]}}
    assert not _captured_filter("que es el efecto calendario", intent_info)


def test_filtro_por_topic_sigue_vigente_en_consultas_normales():
    assert _captured_filter("que es el imacec") == {"topic": "imacec"}
    assert _captured_filter("como se calcula el pib") == {"topic": "pib"}


# ---------------------------------------------------------------------------
# Footer de fuentes: el blog no compite con el calendario de publicaciones
# ---------------------------------------------------------------------------

class _SourcesAdapter:
    def __init__(self, sources):
        self._sources = sources

    def get_last_rag_sources(self):
        return self._sources


_BLOG_SOURCE = {"docname": BLOG_DOCNAME, "link": BLOG_URL}
_METODOLOGIA_SOURCE = {
    "docname": "Cuentas Nacionales - Métodos y Fuentes de información",
    "link": "https://www.bcentral.cl/documents/33528/3900200/cuentas.pdf",
}


def test_footer_de_efecto_calendario_encabeza_con_el_blog():
    adapter = _SourcesAdapter([_BLOG_SOURCE, _METODOLOGIA_SOURCE])
    footer = _build_methodology_footer(
        adapter, question="que es el efecto calendario", max_sources=2
    )
    assert CALENDAR_URL not in footer, "el calendario de publicaciones no aplica aquí"
    assert CALENDAR_LINK_LABEL not in footer
    assert BLOG_URL in footer
    # Los 2 slots quedan para las fuentes metodológicas reales.
    assert footer.count("- [") == 2
    assert footer.index(BLOG_URL) < footer.index(_METODOLOGIA_SOURCE["link"])


def test_footer_de_publicaciones_sigue_anteponiendo_el_calendario():
    """Control negativo: la fuente canónica del calendario no se degrada."""
    adapter = _SourcesAdapter([_METODOLOGIA_SOURCE])
    footer = _build_methodology_footer(
        adapter, question="cuando se publica el imacec", max_sources=2
    )
    assert CALENDAR_URL in footer
    assert footer.index(CALENDAR_URL) < footer.index(_METODOLOGIA_SOURCE["link"])


# ---------------------------------------------------------------------------
# Metadata: la entrada del manifiesto produce una fuente citable
# ---------------------------------------------------------------------------

class _Doc:
    def __init__(self, metadata):
        self.metadata = metadata
        self.page_content = "El efecto calendario es la parte de la evolución de una serie…"


def test_metadata_del_manifiesto_produce_fuente_citable():
    """Réplica exacta de la metadata que genera load_txt_rag.py para el blog."""
    doc = _Doc(
        {
            "doc_id": "efecto_calendario_blog",
            "topic": "seasonality",
            "tags": ["seasonality", "metodologia", "imacec", "pib"],
            "language": "es",
            "source": "/loaders/docs/efecto_calendario_blog_20260318.txt",
            "link": BLOG_URL,
            "docname": BLOG_DOCNAME,
        }
    )
    ref = _extract_doc_reference(doc)
    assert ref == {"docname": BLOG_DOCNAME, "link": BLOG_URL}


def test_chunk_sin_link_no_es_citable():
    """Por esto las 23 filas de doc_base sobre efecto calendario no pueden citarse."""
    doc = _Doc({"doc_id": "doc_base", "topic": "pib", "question": "¿Qué es el efecto calendario?"})
    assert _extract_doc_reference(doc) is None


# ---------------------------------------------------------------------------
# Frontera Rule19 (historia de publicación) ↔ Rule06 (calendario)
# ---------------------------------------------------------------------------
# `Rule19.PUBLICACION_RE` aceptaba "cuándo" a secas en PRESENTE, con lo que
# "cuándo se publica el IMACEC" —una pregunta por la PRÓXIMA publicación—
# quedaba capturada por Rule19. Como Rule19 cortocircuita el LLM en
# make_rag_node antes que cualquier otra cosa, esas consultas respondían con la
# historia ("El primer IMACEC se publicó el año 1996…") en vez del calendario.
# Ahora "cuándo" a secas solo cuenta en PASADO; el sentido histórico en presente
# exige "desde".

CALENDARIO_NO_HISTORIA = [
    "cuando se publica el imacec",
    "cuando se publica el proximo imacec",
    "cuando se publica el pib",
    "cuando se publica el proximo pib",
    "cuando se publica el pib regional",
    "cuando se publican las cuentas nacionales",
]


@pytest.mark.parametrize("question", CALENDARIO_NO_HISTORIA, ids=[c[:42] for c in CALENDARIO_NO_HISTORIA])
def test_proxima_publicacion_no_la_captura_rule19(question):
    assert _is_history_method_intent(question) is False, (
        f"{question!r} pregunta por la PRÓXIMA publicación: le corresponde a Rule06"
    )
    assert Rule06_Calendario.is_calendar_intent(question) is True
    assert _is_calendar_question(question) is True


HISTORIA_SIGUE_VIGENTE = [
    "Cuando se publico el primer pib",
    "cuando se publicó el primer imacec",
    "Desde cuando se publica el PIB",
    "¿en qué año se publicó el primer PIB?",
    "¿desde qué año se publica el PIB?",
    "desde cuándo se publica el producto interno bruto",
    "Desde cuando se publica la inversión en Chile",
    "¿desde cuándo se publica la FBCF?",
    "Desde cuando se publica el ahorro",
    "¿desde cuándo se publican las exportaciones?",
    "Desde cuando se publica el IMACEC",
    "cuál es el producto interno bruto más antiguo",
    "Cuantas compilaciones de referencia existen para el PIB",
]


@pytest.mark.parametrize("question", HISTORIA_SIGUE_VIGENTE, ids=[c[:42] for c in HISTORIA_SIGUE_VIGENTE])
def test_historia_de_publicacion_no_se_degrada(question):
    """Control negativo: el corpus de fix/PLAN_01_HISTORIA sigue en Rule19."""
    assert _is_history_method_intent(question) is True
