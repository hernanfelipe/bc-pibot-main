"""Tests de Rule20 — cobertura territorial y métrica reportada (fix/FIXED_2.xlsx).

Cubre las 5 consultas del archivo y sus PARÁFRASIS, de modo que la misma pregunta
formulada de otra manera siga resolviéndose igual:

  · PLAN-A · Ahorro externo → SIEMPRE nivel en pesos a precios corrientes.
    Nunca un porcentaje ni una variación, se pregunte como se pregunte.
  · PLAN-B · "Velocidad" regional → no existe PIB regional desestacionalizado;
    se reporta la variación interanual y se advierte la limitación.
  · PLAN-C · PIB comunal → la combinación (region_cls='specific' + region_ent=None)
    delata un territorio sub-regional; se mapea a su región con tabla fija.

Y protege por regresión las consultas que NO deben verse afectadas (regiones
reales, homónimos comuna/región, consultas nacionales).

No se mockea el modelo ML: se construyen las entidades del clasificador a mano y
se ejecuta el pipeline determinista, igual que en test_earliest_pib_imacec.py.
"""
from __future__ import annotations

import pytest

from rules.post_classifier import (
    ResolvedEntities,
    Rule20_CoberturaTerritorialYMetrica as Rule20,
    _comuna_a_region,
    apply_business_rules,
)


def _resolve(**kwargs) -> ResolvedEntities:
    """Construye las entidades del clasificador y corre el pipeline de reglas."""
    base = dict(
        activity_cls="none",
        investment_cls="none",
        intent_cls="value",
        frequency_ent="q",
        req_form_cls="latest",
        calc_mode_cls="original",
        region_cls="none",
    )
    base.update(kwargs)
    ent = ResolvedEntities(**base)
    apply_business_rules(ent)
    return ent


# ---------------------------------------------------------------------------
# PLAN-A · Ahorro externo: SIEMPRE nivel en pesos, nunca porcentaje/variación
# ---------------------------------------------------------------------------
# (consulta, indicador que entrega el clasificador)
AHORRO_CASES = [
    # Las 3 filas de FIXED_2.xlsx
    ("cual fue el ahorro externo en terminos del pib primer trimestre 2026", "ahorro_externo_pib"),
    ("ahorro externo a precios corrientes primer trimestre 2026", "ahorro_externo"),
    ("cual fue el ahorro externo del primer trimestre 2026", "ahorro_externo"),
    # Paráfrasis
    ("cuanto fue el ahorro externo", "ahorro_externo"),
    ("ahorro externo del ultimo trimestre", "ahorro_externo"),
    ("cual es el ahorro externo respecto del pib", "ahorro_externo_pib"),
    ("ahorro externo como porcentaje del pib", "ahorro_externo_pib"),
]


@pytest.mark.parametrize(
    "question,indicator", AHORRO_CASES, ids=[c[0][:46] for c in AHORRO_CASES]
)
def test_ahorro_externo_siempre_reporta_nivel(question, indicator):
    ent = _resolve(question=question, indicator_ent=indicator)

    # Se reconduce SIEMPRE al cuadro en pesos, incluso si venía el de % del PIB.
    assert ent.indicator_ent == "ahorro_externo"
    assert ent.calc_mode_cls == "original"   # nivel, no variación
    assert ent.price == "co"                 # precios corrientes
    assert ent.answer_note, "debe fijar la redacción del ahorro externo"
    nota = ent.answer_note.lower()
    assert "nivel" in nota
    assert "nunca un porcentaje" in nota


def test_ahorro_externo_en_terminos_del_pib_no_entrega_porcentaje():
    """Fila 1: el caso que entregaba -1,9% debe converger al nivel en pesos."""
    ent = _resolve(
        question="cual fue el ahorro externo en terminos del pib primer trimestre 2026",
        indicator_ent="ahorro_externo_pib",
    )
    assert ent.indicator_ent != "ahorro_externo_pib", "no debe quedar en el cuadro de % del PIB"
    assert ent.calc_mode_cls != "yoy" and ent.calc_mode_cls != "prev_period"


# ---------------------------------------------------------------------------
# PLAN-B · No existe "velocidad" (desestacionalizada) regional
# ---------------------------------------------------------------------------
VELOCIDAD_CASES = [
    ("La velocidad del PIB de Atacama?", "atacama", "prev_period"),
    ("velocidad del pib del biobio", "biobio", "prev_period"),
    ("cual es la velocidad del PIB de Los Lagos", "los_lagos", "original"),
    ("variacion desestacionalizada del pib de valparaiso", "valparaiso", "prev_period"),
    ("pib de la region metropolitana respecto al periodo anterior", "metropolitana", "prev_period"),
]


@pytest.mark.parametrize(
    "question,region,calc_in",
    VELOCIDAD_CASES,
    ids=[c[0][:46] for c in VELOCIDAD_CASES],
)
def test_velocidad_regional_reporta_yoy_y_advierte(question, region, calc_in):
    ent = _resolve(
        question=question,
        indicator_ent="pib",
        region_ent=region,
        region_cls="specific",
        calc_mode_cls=calc_in,
    )
    assert ent.calc_mode_cls == "yoy", "debe reportar la interanual, no la t-1 NSA"
    assert ent.answer_note, "debe advertir que no hay velocidad regional"
    nota = ent.answer_note.lower()
    assert "desestacionalizado" in nota
    assert "nacional" in nota


def test_velocidad_nacional_no_se_ve_afectada():
    """Control: la velocidad SÍ existe a nivel nacional → no se toca."""
    ent = _resolve(
        question="cual es la velocidad del PIB",
        indicator_ent="pib",
        region_cls="none",
        calc_mode_cls="prev_period",
        seasonality_ent="sa",
    )
    assert ent.calc_mode_cls == "prev_period", "la velocidad nacional se mantiene"
    assert ent.answer_note is None


# ---------------------------------------------------------------------------
# PLAN-C · Comuna/ciudad → región (tabla fija en post_classifier)
# ---------------------------------------------------------------------------
COMUNA_CASES = [
    # Fila 5 de FIXED_2.xlsx + paráfrasis y otras regiones
    ("PIB de melipilla", "melipilla", "metropolitana"),
    ("cual es el pib de puente alto", "puente alto", "metropolitana"),
    ("pib de vina del mar", "vina del mar", "valparaiso"),
    ("producto interno bruto de rancagua", "rancagua", "ohiggins"),
    ("cuanto es el PIB de Puerto Varas", "puerto varas", "los_lagos"),
    ("pib de temuco", "temuco", "araucania"),
    ("pib de punta arenas", "punta arenas", "magallanes"),
]


@pytest.mark.parametrize(
    "question,comuna,region", COMUNA_CASES, ids=[c[0][:46] for c in COMUNA_CASES]
)
def test_comuna_se_mapea_a_su_region(question, comuna, region):
    # El clasificador detecta territorio pero NO resuelve región: esa es la señal.
    ent = _resolve(
        question=question,
        indicator_ent="pib",
        region_ent=None,
        region_cls="specific",
    )
    assert ent.region_ent == region, f"{comuna} debe resolver a {region}"
    assert ent.answer_note, "debe advertir que no hay PIB comunal"
    nota = ent.answer_note.lower()
    assert "no publica pib comunal" in nota
    assert comuna.split()[0] in nota.lower()


def test_comuna_con_tilde_se_reconoce():
    """El match ignora tildes: 'Ñuñoa'/'nunoa', 'Concepción'/'concepcion'."""
    ent = _resolve(
        question="cual es el PIB de Concepción",
        indicator_ent="pib",
        region_ent=None,
        region_cls="specific",
    )
    assert ent.region_ent == "biobio"


def test_comuna_larga_gana_sobre_prefijo():
    """'san pedro de la paz' no debe confundirse con 'san pedro de atacama'."""
    assert _comuna_a_region("pib de san pedro de la paz") == "biobio"
    assert _comuna_a_region("pib de san pedro de atacama") == "antofagasta"


# --- Territorio NO mapeado: nunca se le atribuye una cifra ajena ------------

TERRITORIO_DESCONOCIDO = [
    "PIB de pueblo inexistente",
    "cual es el pib de villa alegre del sur",
    "pib de tal cual comuna",
]


@pytest.mark.parametrize(
    "question", TERRITORIO_DESCONOCIDO, ids=[c[:46] for c in TERRITORIO_DESCONOCIDO]
)
def test_territorio_no_mapeado_no_arrastra_filtro_regional(question):
    """Sin match en la tabla se limpia region_cls, que es la causa raíz del bug.

    Con region_cls='specific' y region_ent=None la búsqueda viajaba con
    has_region=1 SIN filtro de región y terminaba rotulando un cuadro regional
    arbitrario con el nombre del territorio.
    """
    ent = _resolve(
        question=question,
        indicator_ent="pib",
        region_ent=None,
        region_cls="specific",
    )
    assert ent.region_cls == "none", "no debe quedar has_region=1 sin filtro"
    assert ent.region_ent is None
    assert ent.answer_note, "debe advertir que la cifra es nacional"
    assert "nacional" in ent.answer_note.lower()


# ---------------------------------------------------------------------------
# Negativos: consultas que NO deben verse afectadas
# ---------------------------------------------------------------------------
# Homónimos comuna/región: cuando el normalizador SÍ resuelve la región,
# region_ent viene con valor y la rama de comuna nunca se activa.
HOMONIMOS = ["antofagasta", "valparaiso", "coquimbo"]


@pytest.mark.parametrize("region", HOMONIMOS)
def test_homonimo_resuelto_como_region_no_activa_rama_comunal(region):
    ent = _resolve(
        question=f"cual es el pib de {region}",
        indicator_ent="pib",
        region_ent=region,          # el normalizador ya lo resolvió a REGIÓN
        region_cls="specific",
    )
    assert ent.region_ent == region
    assert ent.answer_note is None, "una región real no debe gatillar la nota comunal"


NO_NOTE_CASES = [
    # (question, indicator, region_ent, region_cls, calc_mode)
    ("PIB de la region de Atacama", "pib", "atacama", "specific", "original"),
    ("cual es el PIB", "pib", None, "none", "original"),
    ("cual es el valor del ultimo imacec", "imacec", None, "none", "original"),
    ("cuanto crecio el pib en 2024", "pib", None, "none", "yoy"),
]


@pytest.mark.parametrize(
    "question,indicator,region_ent,region_cls,calc",
    NO_NOTE_CASES,
    ids=[c[0][:46] for c in NO_NOTE_CASES],
)
def test_consultas_normales_no_reciben_nota(question, indicator, region_ent, region_cls, calc):
    ent = _resolve(
        question=question,
        indicator_ent=indicator,
        region_ent=region_ent,
        region_cls=region_cls,
        calc_mode_cls=calc,
    )
    assert ent.answer_note is None, f"{question!r} no debe recibir answer_note"


# ---------------------------------------------------------------------------
# Integridad de la tabla fija
# ---------------------------------------------------------------------------

def test_tabla_comunas_apunta_a_regiones_validas():
    """Toda comuna mapea a una región con etiqueta definida."""
    for comuna, region in Rule20._COMUNA_A_REGION.items():
        assert region in Rule20._REGION_LABEL, f"{comuna} → región desconocida {region!r}"


def test_tabla_comunas_cubre_las_16_regiones():
    """La tabla debe tener al menos una comuna por región."""
    cubiertas = set(Rule20._COMUNA_A_REGION.values())
    faltantes = set(Rule20._REGION_LABEL) - cubiertas
    assert not faltantes, f"regiones sin comunas en la tabla: {sorted(faltantes)}"
