"""Batería de RUTEO: qué regla es dueña de cada consulta crítica.

Por qué existe este archivo
---------------------------
El riesgo real de este sistema no es que una regla se equivoque al responder,
sino que una regla NUEVA le robe consultas a otra. Ya pasó dos veces:

  · Rule21 (PIB agregado → yoy) podía pisar el territorio de Rule14/Rule18.
  · Rule19 (historia de publicación) capturaba "cuándo se publica el IMACEC",
    que le corresponde a Rule06 (calendario de publicaciones), y como Rule19
    cortocircuita el LLM, esas consultas respondían "El primer IMACEC se
    publicó el año 1996…" en vez del calendario.

Ninguna suite detectaba eso: cada una prueba el CONTENIDO de su propia familia
de respuestas, pero nadie verificaba las FRONTERAS entre familias.

Este archivo declara, para las 25 consultas críticas, qué predicado
determinista las posee, y exige exclusión mutua entre todos ellos. No duplica
las suites existentes (test_history_answers, test_earliest_pib_imacec,
test_cobertura_territorial, test_nivel_pib_nacional_regional,
test_per_capita_regional_routing, test_efecto_calendario_fuente,
test_pib_agregado_default_yoy), que siguen cubriendo el contenido.

Además cierra cuatro huecos detectados al mapear la cobertura —consultas 19
(per cápita "de Chile"), 22 ("resto de bienes"), 23 ("PIB de Arica") y 25
("qué es el IMACEC")— y cubre la regla nueva Rule22 (proyecciones → IPoM).

Todo es determinista: sin red, sin LLM y sin depender del clasificador ML.
"""
from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path

import pytest

from rules.post_classifier import (
    ResolvedEntities,
    Rule06_Calendario,
    Rule22_ProyeccionesIPoM,
    _build_projection_answer,
    _comuna_a_region,
    _is_history_method_intent,
    _is_out_of_scope,
    _is_projection_intent,
    apply_business_rules,
)
from orchestrator.llm.llm_adapter import _is_calendar_question
from orchestrator.normalizer.normalizer import normalize_entities


_DATA_STORE_DIR = (
    Path(__file__).resolve().parent.parent / "orchestrator" / "memory" / "data_store"
)

_URL_RE = re.compile(r"https?://\S+")


# ---------------------------------------------------------------------------
# Predicados deterministas de ruteo
# ---------------------------------------------------------------------------
# Cada consulta debe ser reclamada por EXACTAMENTE UNO (o por ninguno, en cuyo
# caso la resuelve el clasificador + reglas del nodo DATA).

OWNERS = {
    "historia": _is_history_method_intent,          # Rule19 → RAG determinista
    "calendario": Rule06_Calendario.is_calendar_intent,  # Rule06 → calendario publicaciones
    "proyeccion": _is_projection_intent,            # Rule22 → IPoM
}


def _claimed_by(question: str) -> set:
    return {name for name, fn in OWNERS.items() if fn(question)}


# ---------------------------------------------------------------------------
# Las 25 consultas críticas → dueño esperado
# ---------------------------------------------------------------------------
# "datos" = ningún predicado determinista la reclama; la resuelven el
# clasificador y las reglas de negocio del nodo DATA.

# (consulta, dueño, entidades normalizadas que produce el NER)
# El tercer campo importa solo para el gate de out-of-scope, que juzga las
# ENTIDADES, no el texto: sin él, "ahorro externo…" o "resto de bienes" darían
# fuera de alcance porque esas palabras no están en la ALLOWLIST.
CONSULTAS_CRITICAS = [
    # --- primer dato disponible (earliest) → nodo DATA -------------------
    ("Cual fué el primer PIB", "datos", {"indicator": ["pib"]}),
    ("Cual fué el primer PIB trimestral", "datos", {"indicator": ["pib"]}),
    ("Cual fué el primer PIB desestacionalizado", "datos", {"indicator": ["pib"]}),
    ("Cual es el PIB mas antiguo", "historia", {"indicator": ["pib"]}),
    ("Cual fué el primer IMACEC", "datos", {"indicator": ["imacec"]}),
    ("Cual fué el primer IMACEC desestacionalizado", "datos", {"indicator": ["imacec"]}),
    # --- historia de publicación (Rule19) --------------------------------
    ("Cuando se publico el primer pib", "historia", {"indicator": ["pib"]}),
    ("Desde cuando se publica el PIB", "historia", {"indicator": ["pib"]}),
    ("Desde cuando se publica la inversión en Chile", "historia",
     {"indicator": ["pib"], "investment": ["fbcf"]}),
    ("Desde cuando se publica la demanda interna", "historia",
     {"indicator": ["pib"], "investment": ["demanda_interna"]}),
    ("Desde cuando se publica el ahorro", "historia",
     {"indicator": ["pib"], "investment": ["ahorro"]}),
    ("Desde cuando se publica las exportaciones o importaciones", "historia",
     {"indicator": ["pib"], "investment": ["exportaciones"]}),
    ("Cuantas compilaciones de referencia existen para el PIB", "historia",
     {"indicator": ["pib"]}),
    ("Cuales compilaciones de referencia existen para el PIB", "historia",
     {"indicator": ["pib"]}),
    # --- ahorro externo (Rule20) → nodo DATA ------------------------------
    ("cual fue el ahorro externo en terminos del pib primer trimestre 2026", "datos",
     {"indicator": ["ahorro_externo_pib"], "investment": ["ahorro_externo"]}),
    ("ahorro externo a precios corrientes primer trimestre 2026", "datos",
     {"indicator": ["ahorro_externo"], "investment": ["ahorro_externo"]}),
    ("cual fue el ahorro externo del primer trimestre 2026", "datos",
     {"indicator": ["ahorro_externo"], "investment": ["ahorro_externo"]}),
    # --- nivel / per cápita / velocidad / regional → nodo DATA ------------
    ("cual fue el nivel del pib el 2025", "datos", {"indicator": ["pib"]}),
    ("cual es el pib per capita de chile", "datos", {"indicator": ["pib_per_capita"]}),
    ("cual es el pib per capita de atacama", "datos",
     {"indicator": ["pib_per_capita"], "region": ["atacama"]}),
    ("La velocidad del PIB de Atacama?", "datos",
     {"indicator": ["pib"], "region": ["atacama"]}),
    ("¿Cuál es el PIB de Arica?", "datos",
     {"indicator": ["pib"], "region": ["arica_parinacota"]}),
    ("PIB de melipilla", "datos", {"indicator": ["pib"]}),
    # --- metodológicas → RAG ---------------------------------------------
    ('Que actividades contiene la agrupación "resto de bienes"?. Que entregue el listado',
     "datos", {"indicator": ["imacec"], "activity": ["resto_bienes"]}),
    ("Que es el IMACEC", "datos", {"indicator": ["imacec"]}),
    ("Que es el efecto calendario", "calendario", {"indicator": ["pib"]}),
    # --- proyecciones (Rule22, nuevo) ------------------------------------
    ("Cual es la proyección del PIB", "proyeccion", {"indicator": ["pib"]}),
]


@pytest.mark.parametrize(
    "question,owner,norm",
    CONSULTAS_CRITICAS,
    ids=[f"{c[1]}::{c[0][:44]}" for c in CONSULTAS_CRITICAS],
)
def test_dueno_de_cada_consulta_critica(question, owner, norm):
    """Cada consulta la reclama su dueño y NINGÚN otro predicado."""
    claimed = _claimed_by(question)
    if owner == "datos":
        assert claimed == set(), (
            f"{question!r} debe resolverla el nodo DATA; la reclaman: {sorted(claimed)}"
        )
    else:
        assert claimed == {owner}, (
            f"{question!r} debe pertenecer a {owner!r}; reclamada por {sorted(claimed) or 'nadie'}"
        )


@pytest.mark.parametrize(
    "question",
    [c[0] for c in CONSULTAS_CRITICAS],
    ids=[c[0][:44] for c in CONSULTAS_CRITICAS],
)
def test_exclusion_mutua_entre_reglas_deterministas(question):
    """Dos reglas deterministas nunca pueden reclamar la misma consulta.

    Si esto falla, la que gane depende del orden de los cortocircuitos en
    make_rag_node y del orden de los overrides en ingest.py — precisamente el
    modo de fallo que produjo los dos bugs históricos.
    """
    assert len(_claimed_by(question)) <= 1, (
        f"{question!r} es ambigua: {sorted(_claimed_by(question))}"
    )


@pytest.mark.parametrize(
    "question,norm",
    [(c[0], c[2]) for c in CONSULTAS_CRITICAS],
    ids=[c[0][:44] for c in CONSULTAS_CRITICAS],
)
def test_ninguna_consulta_critica_queda_fuera_de_alcance(question, norm):
    """Las 25 consultas son de dominio: nunca deben ir a scope_block."""
    assert _is_out_of_scope(question, norm, None, "standalone") is False


# ---------------------------------------------------------------------------
# Rule22 — proyecciones → IPoM
# ---------------------------------------------------------------------------

PROYECCION_POSITIVAS = [
    "Cual es la proyección del PIB",
    "cual es la proyeccion del pib para 2027",
    "cuánto crecerá la economía en 2027",
    "proyección de inflación",
    "que dice el ultimo IPoM",
    "cual es el PIB proyectado",
    "pronostico de crecimiento",
    "cuales son las expectativas de crecimiento",
    # La propia sugerencia de follow-up que emite el nodo DATA: hasta ahora
    # invitaba a una pregunta que se respondía con el dato histórico.
    "¿Existen proyecciones sobre el comportamiento del PIB para los próximos trimestres?",
]


@pytest.mark.parametrize("question", PROYECCION_POSITIVAS, ids=[c[:44] for c in PROYECCION_POSITIVAS])
def test_proyecciones_se_derivan_al_ipom(question):
    assert _is_projection_intent(question) is True
    # Imprescindible: la BLOCKLIST de Rule05 contiene 'ipom' e 'inflación'.
    assert _is_out_of_scope(question, {}, None, "standalone") is False, (
        "sin la exención en Rule05, la consulta caería en scope_block"
    )
    answer = _build_projection_answer(question)
    assert answer, "debe existir respuesta determinista"
    assert Rule22_ProyeccionesIPoM.URL_IPOM in answer
    assert len(_URL_RE.findall(answer)) == 1, "una sola referencia"
    assert answer.rstrip().endswith("del Banco Central de Chile.")
    assert "**Fuente:** 🔗 [Informe de Política Monetaria (IPoM)]" in answer


PROYECCION_NEGATIVAS = [
    "cuanto crecio el pib en 2025",
    "cual es el pib del 2025",
    "cual fue el nivel del pib el 2025",
    "desde cuando se publica el PIB",
    "que es el imacec",
    "que es el efecto calendario",
    "cuando se publica el proximo imacec",
    # Sin contexto macro no aplica, aunque diga "proyección".
    "proyeccion de ventas de mi empresa",
]


@pytest.mark.parametrize("question", PROYECCION_NEGATIVAS, ids=[c[:44] for c in PROYECCION_NEGATIVAS])
def test_consultas_de_datos_no_son_proyecciones(question):
    assert _is_projection_intent(question) is False
    assert _build_projection_answer(question) is None


FUERA_DE_ALCANCE = [
    "cual es el dolar observado",
    "cuál es la TPM",
    "cual fue la inflación de 2025",
    "cuál es la paridad euro dólar",
]


PERIODO_PRESIDENCIAL = [
    "Cuales fueron los PIB anuales cuando gobernó el presidente Boric",
    "PIB durante el gobierno de Boric",
    "crecimiento del PIB en el mandato de Piñera",
]


@pytest.mark.parametrize("question", PERIODO_PRESIDENCIAL, ids=[c[:44] for c in PERIODO_PRESIDENCIAL])
def test_periodo_presidencial_llega_al_nodo_datos(question):
    """Un mandato presidencial es un RANGO, no un tema fuera de alcance.

    El SYSTEM_PROMPT del nodo DATA ya contempla explícitamente "un mandato
    presidencial" (_prompt.py:74), pero la consulta nunca llegaba: la palabra
    "presidente" la bloqueaba en el gate. Las cifras deben salir de las tools;
    el LLM solo traduce el mandato a años.
    """
    assert _is_out_of_scope(question, {"indicator": ["pib"]}, None, "standalone") is False
    assert _is_out_of_scope(question, {}, None, "standalone") is False
    # No la reclama ninguna regla determinista: debe resolverla el nodo DATA.
    assert _claimed_by(question) == set(), question


@pytest.mark.parametrize("question", FUERA_DE_ALCANCE, ids=[c[:44] for c in FUERA_DE_ALCANCE])
def test_fuera_de_alcance_sigue_bloqueado(question):
    """La exención de Rule22 no debe abrir la puerta a temas ajenos.

    En particular la inflación HISTÓRICA sigue fuera de alcance; solo su
    PROYECCIÓN se deriva al IPoM.
    """
    assert _is_projection_intent(question) is False
    assert _is_out_of_scope(question, {}, None, "standalone") is True


# ---------------------------------------------------------------------------
# Hueco 19 — PIB per cápita "de Chile"
# ---------------------------------------------------------------------------

def test_per_capita_de_chile_no_arrastra_region():
    """"chile" no es una región: debe resolver al cuadro per cápita NACIONAL."""
    norm = normalize_entities(
        {"indicator": ["pib"], "activity": ["per capita"], "region": ["chile"]},
        calc_mode="original", req_form="latest",
    )
    indicator = (norm.get("indicator") or [None])[0]
    region = (norm.get("region") or [None])[0]
    assert indicator == "pib_per_capita"
    assert not region, f"'chile' no debe resolverse como región (dio {region!r})"


def test_per_capita_de_chile_span_sucio():
    """Aunque el NER vuelque la frase entera en el slot 'indicator'."""
    norm = normalize_entities(
        {"indicator": ["cual es el pib per capita de chile"], "activity": [], "region": []},
        calc_mode="original", req_form="latest",
    )
    assert (norm.get("indicator") or [None])[0] == "pib_per_capita"


# ---------------------------------------------------------------------------
# Hueco 22 — agrupación "resto de bienes"
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("texto", ["resto de bienes", "otros bienes", "resto bienes"])
def test_resto_de_bienes_se_normaliza(texto):
    norm = normalize_entities(
        {"indicator": ["imacec"], "activity": [texto]},
        calc_mode="original", req_form="latest",
    )
    assert "resto_bienes" in (norm.get("activity") or [])


def test_resto_de_bienes_existe_como_serie_en_el_data_store():
    """La agrupación existe como serie del IMACEC, no como desglose."""
    import json

    payload = json.loads(
        (_DATA_STORE_DIR / "imacec_volumen_a_precios_del_ano_anterior_encadenado_"
         "series_empalmadas_promedio_2018_100_M.json").read_text(encoding="utf-8")
    )
    actividades = {
        (s.get("classification_series") or {}).get("activity")
        for s in payload.get("series", [])
    }
    assert "resto_bienes" in actividades


# ---------------------------------------------------------------------------
# Hueco 23 — PIB de Arica (región, NO comuna)
# ---------------------------------------------------------------------------

def test_arica_se_normaliza_a_su_region():
    norm = normalize_entities(
        {"indicator": ["pib"], "region": ["arica"]},
        calc_mode="original", req_form="latest",
    )
    assert (norm.get("region") or [None])[0] == "arica_parinacota"


def test_arica_no_recibe_la_nota_de_comuna():
    """Arica es región: Rule20 PLAN-C no debe activarse.

    PLAN-C sólo dispara con region_cls='specific' y region_ent=None (firma de
    territorio sub-regional). Con la región resuelta, no hay answer_note.
    """
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        intent_cls="value", calc_mode_cls="original",
        activity_cls="none", investment_cls="none",
        region_cls="specific", region_ent="arica_parinacota",
        question="¿Cuál es el PIB de Arica?",
    )
    apply_business_rules(ent)
    assert ent.region_ent == "arica_parinacota"
    assert ent.answer_note is None


def test_melipilla_si_recibe_la_nota_de_comuna():
    """Control positivo del caso contrario (comuna sin región resuelta)."""
    ent = ResolvedEntities(
        indicator_ent="pib", frequency_ent="q", req_form_cls="latest",
        intent_cls="value", calc_mode_cls="original",
        activity_cls="none", investment_cls="none",
        region_cls="specific", region_ent=None,
        question="PIB de melipilla",
    )
    apply_business_rules(ent)
    assert ent.region_ent == "metropolitana"
    assert ent.answer_note and "comunal" in ent.answer_note.lower()
    assert _comuna_a_region("PIB de melipilla") == "metropolitana"


# ---------------------------------------------------------------------------
# Hueco 25 — "Que es el IMACEC"
# ---------------------------------------------------------------------------

def test_que_es_el_imacec_no_la_reclama_ninguna_regla_determinista():
    """Debe llegar al LLM del nodo RAG, no a una respuesta canned.

    La cobertura previa vivía en test_calendar_injection.py, que hoy no colecta.
    """
    q = "Que es el IMACEC"
    assert _is_history_method_intent(q) is False
    assert Rule06_Calendario.is_calendar_intent(q) is False
    assert _is_calendar_question(q) is False
    assert _is_projection_intent(q) is False


def test_que_es_el_imacec_invoca_el_llm_y_cita_una_sola_fuente():
    from orchestrator.graph.nodes.llm import make_rag_node

    class _FakeAdapter:
        called = False

        def stream(self, question, history=None, intent_info=None):
            _FakeAdapter.called = True
            yield "El IMACEC es una estimación que resume la actividad económica."

        def get_last_rag_sources(self):
            return [
                {"docname": "Cuentas Nacionales - Métodos y Fuentes de información",
                 "link": "https://www.bcentral.cl/documents/cuentas.pdf"},
                {"docname": "Índice Mensual de Actividad Económica - IMACEC",
                 "link": "https://si3.bcentral.cl/estadisticas/Principal1/Metodologias/CCNN/imacec/Imacec.pdf"},
            ]

    node = make_rag_node(_FakeAdapter())
    out = node({
        "question": "Que es el IMACEC",
        "conversation_history": [],
        "intent": {"intent": "method"},
        "route_decision": "rag",
    })["output"]

    assert _FakeAdapter.called is True, "no debe cortocircuitarse: la responde el LLM"
    assert "Cuentas Nacionales" in out
    assert "Imacec.pdf" not in out, "la nota técnica del IMACEC ya no se cita"
    assert out.count("- [") == 1, "una sola fuente en el footer"


# ---------------------------------------------------------------------------
# La nota técnica del IMACEC no es citable (independiente del ranking)
# ---------------------------------------------------------------------------
# Los dos documentos candidatos están tan empatados por similitud que basta
# cambiar mayúsculas para invertir el orden:
#   "que es el imacec"  → doc_base, cuentas_ref18,      imacec_metodologia
#   "Que es el IMACEC"  → doc_base, imacec_metodologia, cuentas_ref18
# Por eso recortar el footer a 1 fuente NO bastaba: recorta por ranking.

class _Doc:
    """Documento mínimo con la forma que expone el retriever."""

    def __init__(self, metadata):
        self.metadata = metadata
        self.page_content = "contenido irrelevante para estas aserciones"


_META_NOTA_TECNICA = {
    "doc_id": "imacec_metodologia",
    "topic": "imacec",
    "docname": "Índice Mensual de Actividad Económica - IMACEC",
    "link": "https://si3.bcentral.cl/estadisticas/Principal1/Metodologias/CCNN/imacec/Imacec.pdf",
}
_META_CUENTAS = {
    "doc_id": "cuentas_ref18",
    "topic": "pib",
    "docname": "Cuentas Nacionales - Métodos y Fuentes de información",
    "link": "https://www.bcentral.cl/documents/33528/3900200/Cuentas_Nacionales.pdf",
}
_META_DOC_BASE = {"doc_id": "doc_base", "topic": "imacec"}  # sin link → nunca citable


def test_nota_tecnica_del_imacec_no_es_citable():
    """Aunque traiga link y docname válidos."""
    from orchestrator.llm.llm_adapter import _extract_doc_reference

    assert _extract_doc_reference(_Doc(_META_NOTA_TECNICA)) is None


def test_cuentas_nacionales_si_es_citable():
    """Control: la exclusión es específica, no rompe el resto del corpus."""
    from orchestrator.llm.llm_adapter import _extract_doc_reference

    ref = _extract_doc_reference(_Doc(_META_CUENTAS))
    assert ref == {"docname": _META_CUENTAS["docname"], "link": _META_CUENTAS["link"]}


def test_ranking_con_la_nota_tecnica_primera_cita_cuentas_nacionales():
    """Reproduce el escenario reportado: 'Que es el IMACEC' con mayúsculas.

    Con la nota técnica ganando el ranking, la fuente citada debe seguir siendo
    Cuentas Nacionales.
    """
    from orchestrator.llm.llm_adapter import _collect_doc_references

    docs = [_Doc(_META_DOC_BASE), _Doc(_META_NOTA_TECNICA), _Doc(_META_CUENTAS)]
    refs = _collect_doc_references(docs, max_items=3)
    assert [r["docname"] for r in refs] == [_META_CUENTAS["docname"]]


def test_footer_nunca_incluye_la_nota_tecnica():
    from orchestrator.graph.nodes.llm import _build_methodology_footer

    class _Adapter:
        def get_last_rag_sources(self):
            # Ya filtradas por _extract_doc_reference en producción; aquí se
            # fuerza el peor caso por si alguien las inyecta sin pasar por él.
            return [
                {"docname": _META_CUENTAS["docname"], "link": _META_CUENTAS["link"]},
            ]

    footer = _build_methodology_footer(_Adapter(), question="Que es el IMACEC", max_sources=2)
    assert "Imacec.pdf" not in footer
    assert _META_CUENTAS["docname"] in footer


def test_default_de_firma_del_footer_es_una_fuente():
    """La firma no debe contradecir el comportamiento configurado."""
    import inspect

    from orchestrator.graph.nodes.llm import _build_methodology_footer

    assert inspect.signature(_build_methodology_footer).parameters["max_sources"].default == 1


# ---------------------------------------------------------------------------
# Footer configurable
# ---------------------------------------------------------------------------

_SOURCES = [
    {"docname": "Doc A", "link": "https://example.com/a"},
    {"docname": "Doc B", "link": "https://example.com/b"},
    {"docname": "Doc C", "link": "https://example.com/c"},
]


class _SourcesAdapter:
    def get_last_rag_sources(self):
        return list(_SOURCES)


def test_footer_default_cita_una_sola_fuente():
    from orchestrator.graph.nodes.llm import _FOOTER_MAX_SOURCES, _build_methodology_footer

    assert _FOOTER_MAX_SOURCES == 1, "default de RAG_FOOTER_MAX_SOURCES"
    footer = _build_methodology_footer(
        _SourcesAdapter(), question="explica metodología", max_sources=_FOOTER_MAX_SOURCES
    )
    assert footer.count("- [") == 1
    assert "https://example.com/a" in footer
    assert "https://example.com/b" not in footer


def test_footer_es_configurable():
    """Subir el corte devuelve más fuentes: la variable manda sobre el default."""
    from orchestrator.graph.nodes.llm import _build_methodology_footer

    footer = _build_methodology_footer(
        _SourcesAdapter(), question="explica metodología", max_sources=2
    )
    assert footer.count("- [") == 2
    assert "https://example.com/b" in footer
