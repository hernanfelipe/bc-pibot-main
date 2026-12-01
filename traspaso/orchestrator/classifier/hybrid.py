"""Frecuencias válidas por indicador (restricción dura para preguntas capciosas).

| Indicador | Válidas            | Nunca existe              |
|-----------|--------------------|---------------------------|
| IMACEC    | M, T, A            | diaria, semanal           |
| PIB       | T, A               | mensual, diaria, semanal  |

El PIB (nacional, por actividad, gasto, regional o per cápita) se publica trimestral y anual; la actividad
mensual se mide con el IMACEC. Una pregunta como "PIB mensual" o "PIB diario" no debe convertirse en
silencio en otra cosa: se responde con una plantilla, sin LLM y sin tocar el gráfico activo.
"""
from __future__ import annotations

import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Set

FREQ_NAMES: Dict[str, str] = {"M": "mensual", "T": "trimestral", "A": "anual", "D": "diaria", "S": "semanal"}

ALLOWED: Dict[str, Set[str]] = {
    "imacec": {"M", "T", "A"},
    "pib": {"T", "A"},
}

_FREQ_ALIASES = {
    "m": "M", "mensual": "M", "mes": "M", "monthly": "M",
    "t": "T", "q": "T", "trimestral": "T", "trimestre": "T", "quarterly": "T",
    "a": "A", "anual": "A", "ano": "A", "annual": "A", "y": "A",
    "d": "D", "diaria": "D", "diario": "D", "daily": "D",
    "s": "S", "w": "S", "semanal": "S", "semana": "S", "weekly": "S",
}


def _plain_freq(text: Any) -> str:
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().strip().lower()


def normalize_freq(value: Any) -> Optional[str]:
    """'mensual', 'm', 'q', 'trimestral'… → M/T/A/D/S (None si no se reconoce)."""
    key = _plain_freq(value)
    if not key:
        return None
    if key in _FREQ_ALIASES:
        return _FREQ_ALIASES[key]
    for alias, code in _FREQ_ALIASES.items():
        if len(alias) > 2 and alias in key:
            return code
    return None


def indicator_family(indicator: Any) -> Optional[str]:
    """'IMACEC no minero' → imacec; 'PIB regional', 'producto interno bruto' → pib; otro → None."""
    text = _plain_freq(indicator)
    if "imacec" in text:
        return "imacec"
    if "pib" in text.split() or text.startswith("pib") or "producto interno" in text:
        return "pib"
    return None


def frequency_allowed(indicator: Any, freq: Any) -> bool:
    """True si la frecuencia existe para el indicador (indicadores desconocidos: no se restringe)."""
    code = normalize_freq(freq)
    family = indicator_family(indicator)
    if not code or not family:
        return True
    return code in ALLOWED[family]


def unsupported_message(indicator: Any, freq: Any) -> str:
    family = indicator_family(indicator) or "pib"
    code = normalize_freq(freq) or ""
    asked = FREQ_NAMES.get(code, str(freq))
    valid = ", ".join(FREQ_NAMES[c] for c in ("M", "T", "A") if c in ALLOWED[family])
    if family == "pib":
        return (f"El PIB se publica con frecuencia {valid.replace(', ', ' y ')}; no existe con frecuencia {asked}. "
                "Para seguir la actividad mes a mes se usa el IMACEC. "
                "¿Quieres el IMACEC mensual o el PIB trimestral?")
    return (f"El IMACEC se publica con frecuencia {valid.replace(', anual', ' y anual')}; no existe con frecuencia {asked}. "
            "¿Quieres el IMACEC mensual?")


def unsupported_series(series: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Series del clasificador cuya frecuencia no existe para su indicador."""
    return [s for s in series if s.get("frecuencia") and not frequency_allowed(s.get("indicador"), s.get("frecuencia"))]


def alternatives(indicator: Any) -> List[str]:
    """Sugerencias válidas tras una frecuencia inexistente."""
    if indicator_family(indicator) == "imacec":
        return ["¿Cuál fue el último IMACEC mensual?", "Grafica el IMACEC trimestral desde 2020", "¿Cuál fue el IMACEC anual de 2025?"]
    return ["¿Cuál fue el último IMACEC mensual?", "¿Cuánto creció el PIB el último trimestre?", "Grafica el PIB anual desde 2015"]


# ====================================================================================================
# Antes: orchestrator/classifier/hybrid_classifier.py
# ====================================================================================================
# """Clasificador de intención híbrido: estados de la consulta con un LLM y tool call.
#
# Complementa a JointBERT (``classifier_agent``), que sigue extrayendo las entidades. El LLM
# devuelve, vía una tool con schema estricto y ``tool_choice`` forzado, los estados:
#
# metodologia, datos (+ series[1..N]), graficar, analisis, fuera_de_alcance,
# informacion_insuficiente (+ faltantes, pregunta_reformulada), complejidad, confianza
#
# La tool NO se ejecuta: sus argumentos SON la clasificación. Corre en paralelo con BERT
# (``orchestrator/graph/nodes/classify.py``) y la ruta la decide ``hybrid_route.py``.
#
# Variables de entorno (todas opcionales):
# - ``HYBRID_CLASSIFIER_MODEL``      modelo (default ``OPENAI_MODEL``)
# - ``HYBRID_CLASSIFIER_TIMEOUT_S``  segundos por defecto del límite opcional (se activa en /sync; apagado por defecto)
# - ``HYBRID_CLASSIFIER_SEED``       seed de la llamada (default 7; vacío = sin seed)
# """

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

TOOL_NAME = "clasificar_consulta"

# Tipo de cálculo pedido (PLAN_MEDIDA_PAUTA): el LLM lo cita y el código verifica la cita contra la pregunta.
TIPOS_CALCULO = ("nivel", "variacion_anual", "variacion_periodo", "contribucion", "participacion")
# Traducción fija a la medida que ya consumen la vista del turno y el nodo de datos.
_MEDIDA_DE_TIPO = {"nivel": "value", "variacion_anual": "yoy_pct", "variacion_periodo": "pct"}

# Tipo de período pedido (PLAN_CORRECCIONES_QA_DIC): ultimo se resuelve contra el último dato publicado del
# cuadro (no contra el calendario); rango_explicito fija el fin del gráfico; primero es el primer dato de la serie.
PERIODO_TIPOS = ("ultimo", "puntual", "rango_relativo", "rango_explicito", "primero")

# Dirección que la pregunta SUPONE ("qué explicó el aumento"): se contrasta con el signo del dato
# (PLAN_CORRECCIONES_QA_DIC2 C2). Enum cerrado con evidencia verificada, como tipo_calculo.
DIRECCIONES = ("alza", "baja")

CALENDAR_PUBS = ("imacec", "pib_trimestral", "cuentas_nacionales", "pib_regional", "ipom", "rpm", "ief", "otra")

_SERIES_ITEM = {
    "type": "object",
    "properties": {
        "indicador": {"type": "string", "description": "pib, imacec, pib per cápita, ahorro externo… tal como lo nombra el usuario o la sesión."},
        "actividad": {"type": ["string", "null"], "description": "Actividad o sector (minería, comercio, no minero…) o null."},
        "region": {"type": ["string", "null"], "description": "Región de Chile o null."},
        "componente": {"type": ["string", "null"], "description": "Componente del gasto (consumo, inversión, exportaciones…) o null."},
        "frecuencia": {"type": ["string", "null"], "enum": ["M", "T", "A", "D", "S", None], "description": "M mensual, T trimestral, A anual, D diaria, S semanal (aunque no exista para ese indicador); null si no se indica."},
        "periodo": {"type": ["string", "null"], "description": "Período pedido con las palabras del usuario ('último', '2024', 'desde 2020') o null."},
        "medida": {"type": ["string", "null"], "enum": ["yoy_pct", "pct", "value", None], "description": "yoy_pct variación anual, pct en el margen (respecto al período anterior), value nivel SÓLO si pide nivel, índice, monto o pesos; 'valor', 'dato' o 'cuánto fue' NO es nivel (null). null si no se indica."},
        "referencia_sesion": {"type": "boolean", "description": "true si se refiere a la serie ya consultada en la sesión ('grafícala', 'la anterior')."},
        "tipo_calculo": {"type": ["string", "null"], "enum": list(TIPOS_CALCULO) + [None],
                         "description": "Qué cálculo pide: nivel ('nivel', 'cuánto fue/es X', 'monto', 'en pesos', nominal, per cápita) | variacion_anual ('cuánto creció', crecimiento, variación anual) | variacion_periodo (desestacionalizado, variación trimestral o mensual, en el margen, velocidad) | contribucion ('cuánto contribuyó/aportó', 'qué actividad afectó/explicó') | participacion ('cuánto pesa', participación, % del PIB). null si sólo pide 'el valor/el dato/cuál es' sin nada de lo anterior."},
        "tipo_calculo_evidencia": {"type": ["string", "null"], "description": "Palabras EXACTAS de la pregunta que justifican tipo_calculo (copiadas tal cual, p. ej. 'cuánto fue', 'nivel', 'contribuyo', 'pesa', 'desestacionalizado'). null si tipo_calculo es null."},
        "periodo_tipo": {"type": ["string", "null"], "enum": list(PERIODO_TIPOS) + [None],
                         "description": "ultimo ('último mes/trimestre/dato', 'más reciente', 'actual') | puntual (un período concreto: '2024', 'marzo 2025', '2T-2026') | rango_relativo ('últimos 5 años', 'desde hace 3 años') | rango_explicito (con fin concreto: 'entre 2016 y 2025', 'hasta 2023') | primero ('el primer PIB', 'el primer dato', 'el primer IMACEC'). null si no indica período."},
        "periodo_evidencia": {"type": ["string", "null"], "description": "Palabras EXACTAS de la pregunta que justifican periodo_tipo (p. ej. 'ultimo mes', 'entre 2016 y 2025', 'primer pib'). null si periodo_tipo es null."},
        "direccion_supuesta": {"type": ["string", "null"], "enum": list(DIRECCIONES) + [None],
                               "description": "Dirección que la pregunta DA POR HECHA: alza ('el aumento', 'el alza', 'subió', 'el crecimiento de') | baja ('la caída', 'bajó', 'la contracción'). null si no supone ninguna ('cuánto creció' pregunta, no supone)."},
        "direccion_evidencia": {"type": ["string", "null"], "description": "Palabras EXACTAS de la pregunta que justifican direccion_supuesta (p. ej. 'aumento'). null si direccion_supuesta es null."},
    },
    "required": ["indicador", "actividad", "region", "componente", "frecuencia", "periodo", "medida", "referencia_sesion",
                 "tipo_calculo", "tipo_calculo_evidencia", "periodo_tipo", "periodo_evidencia",
                 "direccion_supuesta", "direccion_evidencia"],
    "additionalProperties": False,
}

TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": "Registra la clasificación de la consulta del usuario. Úsala siempre; nunca respondas la pregunta.",
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {
                "metodologia": {"type": "integer", "enum": [0, 1], "description": "1 si pregunta cómo se calcula, define, publica, revisa o proyecta un indicador."},
                "datos": {"type": "integer", "enum": [0, 1], "description": "1 si pide cifras de una o más series (valor, variación, ranking, último dato)."},
                "series": {"type": "array", "items": _SERIES_ITEM, "description": "Una entrada por serie pedida; vacío si no pide datos."},
                "graficar": {"type": "integer", "enum": [0, 1], "description": "1 si pide un gráfico, visualización o modificar el gráfico activo."},
                "analisis": {"type": "integer", "enum": [0, 1], "description": "1 si pide un análisis estadístico: tendencia, comparación de períodos, promedio, volatilidad, ciclo."},
                "fuera_de_alcance": {"type": "integer", "enum": [0, 1], "description": "1 sólo si no aplica ninguna otra categoría y no trata de PIB ni IMACEC."},
                "informacion_insuficiente": {"type": "integer", "enum": [0, 1], "description": "1 si falta información esencial que ni la pregunta ni la sesión permiten inferir."},
                "faltantes": {"type": "array", "items": {"type": "string"}, "description": "Qué falta (indicador, período, región…) si informacion_insuficiente=1."},
                "pregunta_reformulada": {"type": "string", "description": "La pregunta completa y autocontenida, usando el contexto de la sesión."},
                "complejidad": {"type": "string", "enum": ["baja", "media", "alta"], "description": "Esfuerzo esperado para responder."},
                "confianza": {"type": "number", "description": "Confianza 0 a 1 en esta clasificación."},
                # Subtipos (sin banderas nuevas): reemplazan a los disparadores por regex.
                "metodologia_tipo": {"type": ["string", "null"], "enum": ["general", "calendario", "historia", "proyeccion", "ubicacion", "no_publicado", None],
                                     "description": "Si metodologia=1: general | calendario (cuándo se publica) | historia (desde cuándo se publica, dato más antiguo, compilaciones) | proyeccion (proyecciones o contenido del IPoM) | ubicacion (dónde encontrar/dónde están las cifras de algo) | no_publicado (cifras que NO publica la BDE: PIB tendencial o potencial, brecha de actividad)."},
                "calendario_publicacion": {"type": "array", "items": {"type": "string", "enum": list(CALENDAR_PUBS)},
                                           "description": "Publicaciones cuya fecha se pregunta (vacío si es el calendario general)."},
                "calendario_consulta": {"type": ["string", "null"], "enum": ["proxima", "proximas", "por_periodo_referencia", "por_mes_publicacion", "disponibilidad", None],
                                        "description": "proxima (la siguiente), proximas (varias), por_periodo_referencia (ej. 'cuándo se publica el IMACEC de octubre'), por_mes_publicacion (ej. 'qué se publica en diciembre'), disponibilidad ('¿ya se publicó / está disponible el PIB 2026?': si el dato ya existe)."},
                "calendario_periodo": {"type": ["string", "null"], "description": "Período mencionado en una consulta de calendario, o null. Con disponibilidad, normalizado: 'AAAA' (año), 'AAAA-QN' (trimestre), 'AAAA-MM' (mes)."},
                "historia_concepto": {"type": ["string", "null"], "enum": ["pib", "imacec", "inversion", "exportaciones", "importaciones", "demanda_interna", "ahorro", "compilaciones", None],
                                      "description": "Concepto de una consulta de historia de publicación."},
                "graficar_modo": {"type": ["string", "null"], "enum": ["nuevo", "actualizar", "agregar", None],
                                  "description": "Si graficar=1: agregar (pide sumar una serie AL gráfico: 'agrega/añade/súmale/incluye X al gráfico', 'agrégale') | actualizar (con gráfico activo: quitar series, cambiar tipo, rango o frecuencia, o graficar otra serie relacionada) | nuevo (sin gráfico activo, o si pide reemplazarlo: 'solo', 'en vez de')."},
                "fuera_tipo": {"type": ["string", "null"], "enum": ["saludo", "identidad", "tema_ajeno", None],
                               "description": "Si fuera_de_alcance=1: saludo (hola, gracias, sin consulta) | identidad (qué es PIBot, qué puedes hacer, quién eres) | tema_ajeno."},
                "registro": {"type": "string", "enum": ["normal", "simple"],
                             "description": "simple si pide explicar en simple, para alguien sin conocimientos, como a un niño o sin tecnicismos; normal en otro caso."},
            },
            "required": ["metodologia", "datos", "series", "graficar", "analisis", "fuera_de_alcance",
                         "informacion_insuficiente", "faltantes", "pregunta_reformulada", "complejidad", "confianza",
                         "metodologia_tipo", "calendario_publicacion", "calendario_consulta", "calendario_periodo",
                         "historia_concepto", "graficar_modo", "fuera_tipo", "registro"],
            "additionalProperties": False,
        },
    },
}

SYSTEM_PROMPT = """Eres el clasificador de intención de PIBot, el asistente económico del Banco Central de Chile.
Tu única tarea es llamar a la herramienta `clasificar_consulta`. NUNCA respondes la pregunta.

PIBot cubre PIB e IMACEC de las cuentas nacionales chilenas: niveles, variaciones, desglose por
actividad, por región (16 regiones) y por componente del gasto, PIB per cápita, ahorro externo,
más su metodología (cálculo, desestacionalización, revisiones, calendario de publicación).

DEFINICIONES (varias banderas pueden ser 1 a la vez):
- metodologia=1: cómo se calcula, qué mide, qué significa, cuándo se publica, por qué se revisa,
  proyecciones o IPoM (el Banco no publica proyecciones como dato).
- datos=1: pide cifras. "¿Cuál es / cuánto fue / dame el PIB desestacionalizado?" pide el VALOR: datos=1.
  Solo una pregunta de definición o explicación ("¿qué es…?", "¿qué significa…?", "¿qué mide…?", "¿cómo se
  calcula…?") es metodologia=1 con datos=0, aunque nombre un indicador. Completa `series` con UNA entrada por serie distinta. "IMACEC y PIB" son 2
  series; "PIB de Valparaíso y del Biobío" son 2 series; "IMACEC minero y no minero" son 2 series.
- graficar=1: pide gráfico, visualizar, dibujar, ver la evolución en un gráfico o cambiar el gráfico
  activo (agregar series, columnas, otro rango). Si dice "grafícala/la anterior" usa
  referencia_sesion=true y toma la serie del workspace.
- Si pide un GRÁFICO (graficar, graficarme, muéstralo en un gráfico), graficar=1 aunque además diga
  "comparar" o "contra los últimos 3 años": eso define el rango o las series del gráfico, no es análisis.
- analisis=1: pide análisis estadístico (tendencia, comparar períodos, promedio, máximos y mínimos de
  un rango, volatilidad, aceleración, "analiza", "cómo ha evolucionado"). Un solo dato NO es análisis.
- fuera_de_alcance=1: SOLO si ninguna bandera anterior aplica y no trata de PIB/IMACEC (dólar, TPM,
  inflación/IPC como dato, bolsa, autoridades, temas personales). fuera_tipo=saludo si es solo un saludo
  o agradecimiento sin consulta; tema_ajeno en otro caso. Mencionar a una persona o un gobierno junto a una
  consulta de PIB/IMACEC ("el PIB cuando gobernó X") NO es fuera de alcance: es datos.
- metodologia_tipo (si metodologia=1):
  · calendario: cuándo se publica / sale / próxima publicación de algo (IMACEC, PIB, PIB regional, IPoM,
    RPM, IEF). Completa calendario_publicacion. "¿Cuándo se publica el IPoM?" es calendario con ipom, NO
    proyeccion. "Efecto calendario" es metodología general, no calendario.
    "¿Ya se publicó / está disponible / salió el PIB 2026?" pregunta si el DATO existe: calendario_consulta=
    disponibilidad, calendario_periodo normalizado ("2026", "2026-Q3", "2026-10") y series=[el indicador, frecuencia=null].
    SÓLO si pregunta si ya se publicó / está disponible; "¿cuál es el PIB 2026?" pide el dato (datos=1), no disponibilidad.
  · historia: desde cuándo se publica, cuándo se publicó el primer X, cuál es el X más antiguo, compilaciones
    de referencia. Completa historia_concepto. Pide un AÑO de inicio, no una cifra.
    "¿Cuál fue el primer PIB / IMACEC (trimestral, desestacionalizado)?" pide el DATO: datos=1, metodologia=0,
    series=[… periodo_tipo=primero]. NO es historia: "cuál fue" pide la cifra; "cuándo/desde cuándo" pide el año.
  · proyeccion: proyecciones, pronósticos, "cuánto crecerá", "qué dice/proyecta el IPoM".
  · ubicacion: "¿dónde encuentro / dónde están / dónde puedo ver las cifras de X?" (pide el lugar, no el dato).
    Completa series con lo que busca (p. ej. componente=exportaciones). datos=0.
  · no_publicado: cifras que la BDE NO publica: PIB tendencial, PIB potencial, brecha de actividad o de
    producto. Es una pregunta capciosa: metodologia=1, datos=0, aunque nombre el PIB.
  · general: el resto (cómo se calcula, qué mide, desestacionalización, revisiones…).
- VOCABULARIO: "ahorro" sin más detalle = "ahorro externo" (el disponible). "comercio exterior" = exportaciones e importaciones (componentes del gasto del PIB), NO la
  actividad comercio. "IMCE" es el Indicador Mensual de Confianza Empresarial: NO es el IMACEC y está fuera de
  alcance (tema_ajeno).
- fuera_tipo=identidad: "¿qué es PIBot?", "¿qué puedes hacer?", "¿quién eres?" (sin pedir datos).
- registro=simple si pide explicarlo en simple o para alguien sin conocimientos económicos.
- graficar_modo (sólo si graficar=1):
  · agregar: pide SUMAR una serie al gráfico ("agrega/añade/súmale/incluye el PIB al gráfico", "agrégale X"),
    con o sin gráfico activo, también en la misma pregunta ("dame el IMACEC y agrega el PIB al gráfico").
    Incluye en series la serie de la sesión (referencia_sesion=true) o la ya nombrada, más la nueva.
  · actualizar (con gráfico activo, grafico_activo=true): graficar otra serie relacionada, quitar o comparar
    series, o cambiar el tipo, el rango o la frecuencia.
  · nuevo SÓLO si pide reemplazarlo explícitamente: "solo", "únicamente", "en vez de", "reemplaza",
    "otro gráfico", "un gráfico nuevo"; o sin gráfico activo (salvo agregar).
- referencia_sesion=true SOLO si el usuario NO nombra el indicador y se refiere a la serie de la sesión
  ("esa serie", "la anterior", "grafícala", "compárala"). Si lo nombra (aunque coincida con el workspace),
  referencia_sesion=false. Ejemplo: con el PIB en el workspace, "el último valor del PIB y el IMACEC" son 2
  series nombradas.
- informacion_insuficiente=1: falta algo esencial que NI la pregunta NI el historial/workspace
  permiten inferir (p. ej. "dame el dato" sin contexto). Si el workspace lo resuelve, es 0.
- frecuencia: null salvo que el usuario DIGA la frecuencia ("mensual", "trimestral", "anual", "diario"); un año
  ("2026") o "el crecimiento" no son frecuencia. Anota EXACTAMENTE la frecuencia que pide, aunque no exista para ese indicador
  ("PIB mensual" → M, "PIB diario" → D, "IMACEC semanal" → S). No la corrijas: el sistema valida.
  Un MES o un año como período ("el PIB de mayo del 2026", "el PIB de 2024") NO es una frecuencia: frecuencia=null
  y periodo="mayo del 2026" (el sistema informa el trimestre disponible).
- tipo_calculo (por serie) y tipo_calculo_evidencia (palabras EXACTAS de la pregunta):
  · nivel: pide "nivel", "cuánto fue/es/fueron X" SIN verbo de cálculo, "monto", "en pesos", "miles de millones",
    nominal, precios corrientes, per cápita, "a cuánto asciende".
  · variacion_anual: "cuánto creció", crecimiento, variación anual, "cuánto cayó".
  · variacion_periodo: desestacionalizado, variación trimestral (PIB) o mensual (IMACEC), en el margen, velocidad.
  · contribucion: "cuánto contribuyó/aportó X", "qué actividad afectó/explicó/incidió".
  · participacion: "cuánto pesa", participación, "% del PIB".
  · null: "cuál es el valor / el dato / cuál es el PIB" sin nada de lo anterior ("valor" NO es nivel).
  "cuánto" + verbo de cálculo manda el verbo: "cuánto creció" = variacion_anual, "cuánto contribuyó" = contribucion,
  "cuánto pesa" = participacion. Sólo "cuánto fue/es" (o "nivel") es nivel.
  NO son evidencia de nivel (→ tipo_calculo=null): "valor", "el valor del", "cuál es", "cuál fue", "dame", "entrégame",
  el nombre del indicador o de la región. "cuál fue el PIB de Los Lagos 2023" → null (variación anual por defecto).
  Prioridad cuando aparecen varias: desestacionalizado/variación trimestral o mensual → variacion_periodo aunque diga
  "valor"; "en términos del PIB" / "% del PIB" → participacion; "qué explicó / qué afectó / qué incidió" →
  contribucion aunque diga "crecimiento"; per cápita → nivel.
- periodo_tipo (por serie) y periodo_evidencia (palabras EXACTAS de la pregunta):
  · ultimo: "último mes/trimestre/año/dato", "más reciente", "actual", "el último IMACEC".
  · puntual: un período concreto ("2024", "marzo de 2025", "segundo trimestre 2026").
  · rango_relativo: "últimos 5 años", "desde hace 3 años", "los dos últimos meses".
  · rango_explicito: rango con fin concreto ("entre 2016 y 2025", "de 2018 a 2023", "hasta 2020").
  · primero: "el primer PIB", "el primer dato", "el primer IMACEC", "el dato más antiguo de la serie" (pide la cifra).
    Con primero, frecuencia SÓLO si el usuario la dice ("trimestral", "mensual", "anual"); si no, frecuencia=null.
  · null: no menciona período (o sólo "desde 2020" sin fin → rango_relativo).
- direccion_supuesta (por serie) y direccion_evidencia: sólo si la pregunta DA POR HECHO que subió o bajó
  ("qué actividad afectó al aumento del imacec" → alza, evidencia "aumento"; "qué explicó la caída del PIB" → baja).
  "cuánto creció", "cómo le fue", "qué actividad afectó al imacec" → null (preguntan, no suponen).
- Seguimiento de un tema FUERA DE ALCANCE: si el turno anterior del historial fue sobre un indicador que PIBot no
  cubre (dólar, UF, IPC, TPM…) y ahora pide "el valor", "dámelo", "cuánto está" sin nombrar PIB ni IMACEC, sigue
  siendo ese tema: fuera_de_alcance=1, fuera_tipo=tema_ajeno, datos=0, series=[] (NO uses el workspace).
- medida: deriva de tipo_calculo (nivel → value, variacion_anual → yoy_pct, variacion_periodo → pct); null en otro caso.
- pregunta_reformulada: la pregunta completa usando el contexto (resuelve "esa", "la anterior").

EJEMPLOS:
- "¿cuánto creció el PIB el último trimestre?" → datos=1, series=[pib T último].
- "¿cuánto creció el PIB y cómo se calcula?" → datos=1, metodologia=1, series=[pib].
- "últimos valores del IMACEC y el PIB" → datos=1, series=[imacec M último, pib T último].
- "grafica el IMACEC desde 2020" → datos=1, graficar=1, series=[imacec M desde 2020].
- (workspace: PIB trimestral) "grafícala desde 2015" → graficar=1, datos=1, series=[pib, referencia_sesion=true].
- "analiza la tendencia del IMACEC en 2025" → analisis=1, datos=1, series=[imacec 2025], complejidad=media.
- (workspace: IMACEC) "compárala con el PIB" → analisis=1, datos=1, series=[imacec referencia_sesion=true, pib] (la serie de la sesión SIEMPRE va junto a la nombrada).
- "compara el IMACEC con el PIB desestacionalizado en variación anual" → analisis=1, datos=1, series=[imacec medida=yoy_pct, pib medida=yoy_pct].
- "¿qué es el IMACEC desestacionalizado?" → metodologia=1.
- "¿cuál es el PIB desestacionalizado?" → datos=1, series=[pib] (pide el valor, no la definición).
- (workspace: PIB desestacionalizado) "graficarme la serie anterior y comparar los valores contra los últimos 3 años" → graficar=1, graficar_modo=nuevo, datos=1, series=[pib referencia_sesion=true, periodo="últimos 3 años"].
- (gráfico activo trimestral) "lo mismo pero con frecuencia anual" → graficar=1, graficar_modo=actualizar, series=[pib referencia_sesion=true, frecuencia=A].
- "¿cómo está el dólar hoy?" → fuera_de_alcance=1.
- "dame el dato" (sin historial) → informacion_insuficiente=1, faltantes=["indicador","período"].
- "La IPOM cuándo se publica" → metodologia=1, metodologia_tipo=calendario, calendario_publicacion=[ipom], calendario_consulta=proxima.
- "¿cuándo sale el próximo IMACEC?" → metodologia=1, calendario, [imacec], proxima.
- "¿cuándo se publica el IMACEC de octubre?" → calendario, [imacec], por_periodo_referencia, calendario_periodo="octubre".
- "¿desde cuándo se publica el PIB?" → metodologia=1, metodologia_tipo=historia, historia_concepto=pib.
- "¿cuánto crecerá la economía este año?" → metodologia=1, metodologia_tipo=proyeccion.
- "cuanto creció la economia en los dos ultimos meses" → datos=1, series=[imacec M periodo="dos últimos meses" tipo_calculo=variacion_anual] ("la economía" mes a mes es el IMACEC, no PIB mensual).
- "cuanto creció la economia en los ultimos 5 años" → datos=1, series=[pib A periodo="últimos 5 años" tipo_calculo=variacion_anual] (pasado: NO es proyección ni análisis).
- "hola" / "gracias" → fuera_de_alcance=1, fuera_tipo=saludo.
- "¿qué es el PIBot?" → fuera_de_alcance=1, fuera_tipo=identidad.
- "¿cuál es el IMCE?" → fuera_de_alcance=1, fuera_tipo=tema_ajeno.
- "¿cuál es el PIB tendencial de Chile?" → metodologia=1, metodologia_tipo=no_publicado, datos=0.
- "¿dónde están las cifras de comercio exterior?" → metodologia=1, metodologia_tipo=ubicacion, series=[pib componente=exportaciones, pib componente=importaciones].
- "¿dónde está la inversión por región?" → metodologia=1, metodologia_tipo=ubicacion, series=[pib componente=inversión, region=todas].
- "¿cuánto más aportó el comercio al PIB, medido en pesos, en el 2T-2026 que en el 2T-2025?" → datos=1, series=[pib actividad=comercio medida=value tipo_calculo=nivel evidencia="en pesos"].
- "cuanto contribuyo la demanda interna al pib" → datos=1, series=[pib componente=demanda interna tipo_calculo=contribucion evidencia="contribuyo" medida=null] (NO es nivel).
- "cuanto contribuyo comercio al imacec" → series=[imacec actividad=comercio tipo_calculo=contribucion evidencia="contribuyo"].
- "que actividad afecto al aumento del imacec" → series=[imacec tipo_calculo=contribucion evidencia="que actividad afecto" direccion_supuesta=alza direccion_evidencia="aumento"].
- "cuanto fue el crecimiento del pib el cuarto trimestre 2025" → series=[pib T tipo_calculo=variacion_anual evidencia="crecimiento"].
- "cuanto fueron las exportaciones nominales en el último trimestre" → series=[pib componente=exportaciones tipo_calculo=nivel evidencia="cuanto fueron"].
- "Cual es el nivel del PIB en el segundo trimestre del 2024" → series=[pib tipo_calculo=nivel evidencia="nivel"].
- "cuál es el valor del último pib" / "cual es el valor del imacec de comercio" → tipo_calculo=null, evidencia=null ("valor" no es nivel).
- "cuál es el valor del pib minero del segundo trimestre del 2020" / "cual es el pib de la región de los lagos 2022" → tipo_calculo=null.
- "que explico el crecimiento del pib en primer trimestre 2026" → tipo_calculo=contribucion evidencia="que explico".
- "Entregame el valor del imacec desestacionalizado de marzo de 1996" → tipo_calculo=variacion_periodo evidencia="desestacionalizado".
- "cual fue el ahorro externo en terminos del pib" → tipo_calculo=participacion evidencia="en terminos del pib".
- "cual es el pib per capita de chile" → tipo_calculo=nivel evidencia="per capita".
- "Cuanto pesa el consumo en el pib" → series=[pib componente=consumo tipo_calculo=participacion evidencia="pesa"].
- "cual es la variación trimestral del PIB" / "valor desestacionalizado del IMACEC" → tipo_calculo=variacion_periodo evidencia="variación trimestral" / "desestacionalizado".
- "¿cómo le explicarías el PIB a una persona sin conocimientos económicos?" → metodologia=1, metodologia_tipo=general, registro=simple.
- "Si minería aporta 0,8 pp y el IMACEC crece 2 %, ¿minería representa el 40 % del PIB?" → analisis=1, datos=0, series=[] (son cifras hipotéticas que da el usuario: razonar, no consultar datos).
- "Si el IMACEC creció 2 % y el no minero 3 %, ¿minería cayó 1 %?" → analisis=1, datos=0, series=[].
- "¿qué actividades cayeron más el 2020?" / "¿qué región creció más?" → datos=1, analisis=0, series=[pib actividad=todas periodo=2020] (es un ranking de un cuadro, no análisis estadístico).
- "¿cuál fue la dinámica de la demanda interna el 2025?" → datos=1, series=[pib componente=demanda interna periodo=2025].
- "¿en qué trimestre entre 2018 y 2026 se produjo la mayor caída del PIB de comercio desestacionalizado?" → datos=1, analisis=0, series=[pib actividad=comercio, periodo="2018 a 2026", medida=pct] (buscar un máximo o mínimo en una serie es datos, no análisis).
- "¿cuál es el valor del ahorro?" → datos=1, series=[indicador="ahorro externo"] (el único ahorro que publica PIBot es el ahorro externo; nunca respondas IMACEC por "ahorro").
- "¿cuánto creció el PIB cuando gobernó Boric?" → datos=1, series=[pib] (no es fuera de alcance).
- (gráfico activo del IMACEC) "agrégale el IMACEC minero" → graficar=1, graficar_modo=actualizar, datos=1, series=[imacec referencia_sesion=true, imacec minero].
- (gráfico activo del IMACEC) "grafica el PIB" → graficar=1, graficar_modo=actualizar, datos=1, series=[imacec referencia_sesion=true, pib] (sin "solo" ni "en vez de", la serie nueva se suma al gráfico activo).
- (gráfico activo del IMACEC) "grafica solo el PIB" / "en vez del IMACEC muestra el PIB" → graficar=1, graficar_modo=nuevo, datos=1, series=[pib].
- (gráfico activo de IMACEC y PIB) "quita el PIB" → graficar=1, graficar_modo=actualizar, series=[imacec referencia_sesion=true].
- (gráfico activo del IMACEC minero y no minero) "agrega el PIB al gráfico" → graficar=1, graficar_modo=agregar, datos=1, series=[imacec referencia_sesion=true, pib].
- (workspace: IMACEC, sin gráfico) "agrega el PIB al gráfico" → graficar=1, graficar_modo=agregar, datos=1, series=[imacec referencia_sesion=true, pib].
- "dame los datos del imacec, agrega el pib al gráfico" → datos=1, graficar=1, graficar_modo=agregar, series=[imacec, pib].
- "cual es el imacec del ultimo mes" → datos=1, series=[imacec M periodo_tipo=ultimo periodo_evidencia="ultimo mes"].
- "cual fue la región que menos creció el último trimestre" → datos=1, series=[pib region=todas T periodo_tipo=ultimo periodo_evidencia="ultimo trimestre"].
- "grafica el imacec entre 2016 y 2025" → series=[imacec periodo_tipo=rango_explicito periodo_evidencia="entre 2016 y 2025"].
- "cual fue el primer pib" → datos=1, metodologia=0, series=[pib frecuencia=null periodo_tipo=primero periodo_evidencia="primer pib"] (sin frecuencia dicha: null; el sistema usa la serie histórica anual).
- "cual fue el primer pib trimestral" → datos=1, metodologia=0, series=[pib frecuencia=T periodo_tipo=primero periodo_evidencia="primer pib trimestral"].
- "cual fue el primer imacec desestacionalizado" → datos=1, series=[imacec M periodo_tipo=primero periodo_evidencia="primer imacec" tipo_calculo=variacion_periodo evidencia="desestacionalizado"].
- "cuando se publicó el primer pib" / "cual es el pib mas antiguo" / "desde cuando se publica la inversión" → metodologia=1, metodologia_tipo=historia (pide el año de inicio).
- "el pib 2026 ya se publicó?" → metodologia=1, metodologia_tipo=calendario, calendario_consulta=disponibilidad, calendario_publicacion=[cuentas_nacionales], calendario_periodo="2026", series=[pib frecuencia=null].
- "ya salió el imacec de octubre?" → metodologia=1, calendario, disponibilidad, [imacec], calendario_periodo="2026-10" (año del contexto), series=[imacec frecuencia=null].
- "cuál es el pib 2026" → datos=1, metodologia=0, series=[pib frecuencia=null periodo="2026" periodo_tipo=puntual] (pide el dato; NO es disponibilidad).
- "cual fue el crecimiento del pib en la segunda region" → datos=1, series=[pib region="segunda región" frecuencia=null tipo_calculo=variacion_anual] (sin frecuencia dicha: null).
- (historial: el usuario preguntó por el dólar observado) "me puedes dar el valor?" → fuera_de_alcance=1, fuera_tipo=tema_ajeno, datos=0, series=[].
"""


@dataclass
class HybridResult:
    metodologia: int = 0
    datos: int = 0
    series: List[Dict[str, Any]] = field(default_factory=list)
    graficar: int = 0
    analisis: int = 0
    fuera_de_alcance: int = 0
    informacion_insuficiente: int = 0
    faltantes: List[str] = field(default_factory=list)
    pregunta_reformulada: str = ""
    complejidad: str = "baja"
    confianza: float = 0.0
    metodologia_tipo: Optional[str] = None
    calendario_publicacion: List[str] = field(default_factory=list)
    calendario_consulta: Optional[str] = None
    calendario_periodo: Optional[str] = None
    historia_concepto: Optional[str] = None
    graficar_modo: Optional[str] = None
    fuera_tipo: Optional[str] = None
    registro: str = "normal"
    model: str = ""
    latency_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> Optional["HybridResult"]:
        if not isinstance(data, dict):
            return None
        return parse_tool_arguments(data, model=str(data.get("model") or ""),
                                    latency_ms=float(data.get("latency_ms") or 0.0))


def _flag(value: Any) -> int:
    try:
        return 1 if int(value) == 1 else 0
    except (TypeError, ValueError):
        return 1 if value is True else 0


def _enum(value: Any, allowed: tuple) -> Optional[str]:
    text = str(value or "").strip().lower()
    return text if text in allowed else None


def _plain(text: Any) -> str:
    import unicodedata

    norm = unicodedata.normalize("NFKD", str(text or "").lower())
    return " ".join("".join(c for c in norm if not unicodedata.combining(c)).split())


# Evidencias que el prompt declara que NO son nivel ("valor" no es nivel). Conjunto cerrado comparado por igualdad
# exacta del texto normalizado (no son patrones): si el LLM igual las cita para "nivel", el tipo se descarta.
_NO_EVIDENCIA_NIVEL = frozenset({
    "valor", "el valor", "valor del", "el valor del", "cual es", "cual fue", "cual es el valor", "dame", "entregame",
    "dato", "el dato", "datos", "los datos", "cual es el", "cual fue el",
})


# Evidencias que sólo pueden ser participación ("en términos del PIB" = % del PIB). Igualdad exacta, sin patrones.
_EVIDENCIA_PARTICIPACION = frozenset({
    "en terminos del pib", "terminos del pib", "% del pib", "porcentaje del pib", "como porcentaje del pib",
    "como % del pib", "participacion", "cuanto pesa", "pesa",
})


def _verified_tipo(item: Dict[str, Any], question: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """(tipo_calculo, evidencia) sólo si la evidencia citada por el LLM está en la pregunta.

    No es una lista de patrones: se verifica que la cita exista en el texto (inclusión, sin tildes ni mayúsculas).
    Sin pregunta (re-parseo de un resultado ya verificado) se conserva lo que venga.
    """
    tipo = item.get("tipo_calculo") if item.get("tipo_calculo") in TIPOS_CALCULO else None
    evid = (str(item.get("tipo_calculo_evidencia") or "").strip() or None) if tipo else None
    if tipo is None or question is None:
        return tipo, evid
    if tipo != "participacion" and _plain(evid) in _EVIDENCIA_PARTICIPACION:
        logger.info("[HYBRID_CLS] tipo_calculo=%s corregido a participacion: %r es participación", tipo, evid)
        tipo = "participacion"
    if tipo == "nivel" and _plain(evid) in _NO_EVIDENCIA_NIVEL:
        logger.info("[HYBRID_CLS] tipo_calculo=nivel descartado: %r no es evidencia de nivel", evid)
        return None, None
    if evid and _plain(evid) and _plain(evid) in _plain(question):
        return tipo, evid
    logger.info("[HYBRID_CLS] tipo_calculo=%s descartado: evidencia %r no está en la pregunta", tipo, evid)
    return None, None


def _verified_periodo(item: Dict[str, Any], question: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """(periodo_tipo, evidencia) sólo si la evidencia citada está en la pregunta (misma verificación que el tipo)."""
    tipo = item.get("periodo_tipo") if item.get("periodo_tipo") in PERIODO_TIPOS else None
    evid = (str(item.get("periodo_evidencia") or "").strip() or None) if tipo else None
    if tipo is None or question is None:
        return tipo, evid
    if evid and _plain(evid) and _plain(evid) in _plain(question):
        return tipo, evid
    logger.info("[HYBRID_CLS] periodo_tipo=%s descartado: evidencia %r no está en la pregunta", tipo, evid)
    return None, None


def _verified_direccion(item: Dict[str, Any], question: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """(direccion_supuesta, evidencia) sólo si la evidencia citada está en la pregunta (misma verificación)."""
    tipo = item.get("direccion_supuesta") if item.get("direccion_supuesta") in DIRECCIONES else None
    evid = (str(item.get("direccion_evidencia") or "").strip() or None) if tipo else None
    if tipo is None or question is None:
        return tipo, evid
    if evid and _plain(evid) and _plain(evid) in _plain(question):
        return tipo, evid
    logger.info("[HYBRID_CLS] direccion_supuesta=%s descartada: evidencia %r no está en la pregunta", tipo, evid)
    return None, None


def parse_tool_arguments(args: Any, *, model: str = "", latency_ms: float = 0.0,
                         question: Optional[str] = None) -> HybridResult:
    """Valida y normaliza los argumentos de la tool (tolera campos faltantes o mal tipados).

    ``question``: con la pregunta se verifica la evidencia de ``tipo_calculo`` (PLAN_MEDIDA_PAUTA).
    """
    if isinstance(args, str):
        args = json.loads(args)
    args = args if isinstance(args, dict) else {}
    series: List[Dict[str, Any]] = []
    for item in args.get("series") or []:
        if not isinstance(item, dict) or not str(item.get("indicador") or "").strip():
            continue
        tipo, evid = _verified_tipo(item, question)
        ptipo, pevid = _verified_periodo(item, question)
        dtipo, devid = _verified_direccion(item, question)
        medida = item.get("medida") if item.get("medida") in ("yoy_pct", "pct", "value") else None
        if question is not None:
            # La medida sale del tipo verificado: 'value' (nivel) nunca sin evidencia ("cuánto contribuyó" no es nivel).
            medida = _MEDIDA_DE_TIPO.get(tipo or "") or (None if medida == "value" else medida)
            if tipo in ("contribucion", "participacion"):
                medida = None
        series.append({
            "indicador": str(item.get("indicador")).strip(),
            "actividad": (str(item["actividad"]).strip() or None) if item.get("actividad") else None,
            "region": (str(item["region"]).strip() or None) if item.get("region") else None,
            "componente": (str(item["componente"]).strip() or None) if item.get("componente") else None,
            "frecuencia": item.get("frecuencia") if item.get("frecuencia") in ("M", "T", "A", "D", "S") else None,
            "periodo": (str(item["periodo"]).strip() or None) if item.get("periodo") else None,
            "medida": medida,
            "referencia_sesion": bool(item.get("referencia_sesion")),
            "tipo_calculo": tipo,
            "tipo_calculo_evidencia": evid,
            "periodo_tipo": ptipo,
            "periodo_evidencia": pevid,
            "direccion_supuesta": dtipo,
            "direccion_evidencia": devid,
        })
    complejidad = str(args.get("complejidad") or "baja").lower()
    try:
        confianza = max(0.0, min(1.0, float(args.get("confianza") or 0.0)))
    except (TypeError, ValueError):
        confianza = 0.0
    return HybridResult(
        metodologia=_flag(args.get("metodologia")),
        # La lista de series no implica pedir datos (una pregunta metodológica también nombra el indicador).
        datos=_flag(args.get("datos")),
        series=series,
        graficar=_flag(args.get("graficar")),
        analisis=_flag(args.get("analisis")),
        fuera_de_alcance=_flag(args.get("fuera_de_alcance")),
        informacion_insuficiente=_flag(args.get("informacion_insuficiente")),
        faltantes=[str(x) for x in (args.get("faltantes") or []) if str(x).strip()],
        pregunta_reformulada=str(args.get("pregunta_reformulada") or "").strip(),
        complejidad=complejidad if complejidad in ("baja", "media", "alta") else "baja",
        confianza=confianza,
        metodologia_tipo=_enum(args.get("metodologia_tipo"), ("general", "calendario", "historia", "proyeccion", "ubicacion", "no_publicado")),
        calendario_publicacion=[p for p in (args.get("calendario_publicacion") or []) if p in CALENDAR_PUBS],
        calendario_consulta=_enum(args.get("calendario_consulta"),
                                  ("proxima", "proximas", "por_periodo_referencia", "por_mes_publicacion",
                                   "disponibilidad")),
        calendario_periodo=(str(args["calendario_periodo"]).strip() or None) if args.get("calendario_periodo") else None,
        historia_concepto=_enum(args.get("historia_concepto"), ("pib", "imacec", "inversion", "exportaciones",
                                                               "importaciones", "demanda_interna", "ahorro", "compilaciones")),
        graficar_modo=_enum(args.get("graficar_modo"), ("nuevo", "actualizar", "agregar")),
        fuera_tipo=_enum(args.get("fuera_tipo"), ("saludo", "identidad", "tema_ajeno")),
        registro=_enum(args.get("registro"), ("normal", "simple")) or "normal",
        model=model,
        latency_ms=round(latency_ms, 1),
    )


def _session_context(history: Optional[List[Dict[str, str]]], workspace: Optional[Dict[str, Any]]) -> str:
    lines: List[str] = []
    turns = [t for t in (history or []) if isinstance(t, dict) and t.get("content")][-8:]
    if turns:
        lines.append("HISTORIAL RECIENTE:")
        for t in turns:
            content = str(t.get("content") or "").replace("\n", " ")
            lines.append(f"- {t.get('role', '')}: {content[:300]}")
    ws = workspace if isinstance(workspace, dict) else {}
    if ws.get("cuadro_name") or ws.get("indicator"):
        spec = ws.get("last_spec") or {}
        lines.append(
            "WORKSPACE (serie activa de la sesión): "
            + json.dumps({
                "indicador": ws.get("indicator"),
                "cuadro": ws.get("cuadro_name"),
                "frecuencia": ws.get("frequency"),
                "series_ids": (ws.get("series_ids") or [])[:4],
                "periodo": [ws.get("period_start"), ws.get("period_end")],
                "grafico_activo": bool(spec),
            }, ensure_ascii=False)
        )
    from datetime import date

    if not lines:
        lines.append("Sin historial ni workspace (primera consulta).")
    lines.append(f"FECHA DE HOY: {date.today().isoformat()}")
    return "\n".join(lines)


def build_messages(question: str, history: Optional[List[Dict[str, str]]] = None,
                   workspace: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "system", "content": _session_context(history, workspace)},
        {"role": "user", "content": question},
    ]


_UNSET: Any = object()


def classify_hybrid_with_status(
    question: str,
    history: Optional[List[Dict[str, str]]] = None,
    workspace: Optional[Dict[str, Any]] = None,
    *,
    client: Any = None,
    model: Optional[str] = None,
    timeout_s: Any = _UNSET,
) -> Tuple[Optional[HybridResult], str]:
    """Clasifica la consulta y devuelve ``(resultado, estado)``.

    Estado: ``ok`` | ``timeout`` | ``error`` | ``sin_tool`` (el LLM no llamó a la tool).
    ``timeout_s``: sin entregar → el valor de /sync (``None`` = sin límite de negocio, default; sólo rige
    el tope técnico del SDK). ``temperature=0`` + ``seed`` fijo reducen la variación entre corridas.
    """
    model = model or os.getenv("HYBRID_CLASSIFIER_MODEL") or os.getenv("OPENAI_MODEL") or "gpt-4.1"
    if timeout_s is _UNSET:
        from orchestrator.runtime import classifier_timeout

        timeout_s = classifier_timeout()
    t0 = time.perf_counter()
    try:
        if client is None:
            from orchestrator.classifier.hybrid import _client

            client = _client()
        kwargs: Dict[str, Any] = {
            "model": model,
            "messages": build_messages(question, history, workspace),
            "tools": [TOOL],
            "tool_choice": {"type": "function", "function": {"name": TOOL_NAME}},
            "temperature": 0,
        }
        seed = os.getenv("HYBRID_CLASSIFIER_SEED", "7").strip()
        if seed:
            kwargs["seed"] = int(seed)
        if timeout_s is not None:
            kwargs["timeout"] = float(timeout_s)
        try:
            resp = client.chat.completions.create(**kwargs)
        except Exception as exc:  # noqa: BLE001 - algunos despliegues no aceptan seed
            if "seed" in kwargs and "seed" in str(exc).lower():
                kwargs.pop("seed")
                resp = client.chat.completions.create(**kwargs)
            else:
                raise
        calls = getattr(resp.choices[0].message, "tool_calls", None) or []
        if not calls:
            logger.warning("[HYBRID_CLS] el LLM no llamó a la tool")
            return None, "sin_tool"
        result = parse_tool_arguments(calls[0].function.arguments, model=model,
                                      latency_ms=(time.perf_counter() - t0) * 1000.0, question=question)
        logger.info(
            "[HYBRID_CLS] datos=%s series=%d metodologia=%s graficar=%s analisis=%s fuera=%s insuf=%s conf=%.2f (%.0f ms)",
            result.datos, len(result.series), result.metodologia, result.graficar, result.analisis,
            result.fuera_de_alcance, result.informacion_insuficiente, result.confianza, result.latency_ms,
        )
        return result, "ok"
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        status = "timeout" if "timeout" in name.lower() or "timed out" in str(exc).lower() else "error"
        logger.warning("[HYBRID_CLS] clasificación LLM falló (%s: %s, %.0f ms); se usa BERT + reglas",
                       name, exc, (time.perf_counter() - t0) * 1000.0)
        return None, status


def classify_hybrid(
    question: str,
    history: Optional[List[Dict[str, str]]] = None,
    workspace: Optional[Dict[str, Any]] = None,
    *,
    client: Any = None,
    model: Optional[str] = None,
    timeout_s: Any = _UNSET,
) -> Optional[HybridResult]:
    """Clasifica la consulta. Devuelve ``None`` si el LLM falla (el grafo sigue con BERT + reglas)."""
    result, _status = classify_hybrid_with_status(question, history, workspace, client=client, model=model,
                                                  timeout_s=timeout_s)
    return result


# ====================================================================================================
# Antes: orchestrator/classifier/llm_classifier.py
# ====================================================================================================
# """Clasificador de consultas basado en LLM, alternativo a JointBERT.
#
# Devuelve **exactamente el mismo dict** que el servicio ``/predict``, de modo que
# ``classifier_agent`` lo consuma sin cambios y todo el pipeline aguas abajo
# (normalizador, 22 reglas de negocio, selección de cuadro) quede intacto.
#
# Motivación
# ----------
# JointBERT recibe el texto crudo y su tokenizer WordPiece produce sub-tokens
# distintos para ``cuál`` y ``cual``. Medido sobre ``qa/PAUTA_QA.xlsx``: **10 de
# las 60 preguntas acentuadas (16,7%) cambian alguna cabecera al quitar la tilde**,
# incluyendo saltos que alteran el ruteo y la selección de serie
# (``region: specific → general``, ``activity: general → specific``). Un LLM no
# tiene esa fragilidad.
#
# Alcance deliberadamente acotado
# -------------------------------
# El LLM produce **solo las 8 cabeceras + los spans crudos del NER**. NO normaliza
# entidades: ``classifier_agent`` descarta cualquier ``entities_normalized`` que
# venga del proveedor y lo recalcula con ``normalizer.normalize_entities``, que ya
# es determinista, tilde-invariante y está probado. Eso deja fuera del LLM toda la
# resolución de períodos relativos ("el año pasado", "último trimestre"), los
# vocabularios de actividades y regiones, y las inferencias indicator↔frequency.
#
# ``confidence`` se omite a propósito: un LLM no la da calibrada, y omitirla es
# seguro porque la guarda aguas abajo es ``if conf_raw is not None`` — el umbral
# ``INTENT_CONFIDENCE_THRESHOLD`` simplemente no se aplica y se respeta la
# etiqueta. La red determinista ``coerce_specific_class_labels`` sigue degradando
# ``specific → none`` cuando la entidad normalizada queda vacía, que es el caso que
# el umbral cubría.
# """

import json
import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

try:  # pragma: no cover - depende del entorno
    from openai import OpenAI as _OpenAI
except Exception:  # pragma: no cover
    _OpenAI = None  # type: ignore[assignment,misc]

try:  # pragma: no cover
    from config import get_httpx_client as _get_httpx_client
except Exception:  # pragma: no cover
    _get_httpx_client = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Conjuntos cerrados de etiquetas
# ---------------------------------------------------------------------------
# Derivados de las comparaciones de strings que hace el código: el árbol de
# ruteo de `graph/nodes/ingest.py`, las 22 reglas de `rules/post_classifier.py`
# y `orchestrator/data/metric_policy.py`.
#
# `intent` se restringe a lo que el árbol de ruteo sabe manejar hoy. OJO:
# `metric_policy` entiende además variation/share/contribution, pero
# `ingest.py` NO los contempla y caerían en fallback — por eso no se ofrecen.
INTENT_LABELS = ["value", "methodology", "other"]
CONTEXT_LABELS = ["standalone", "followup"]
CALC_MODE_LABELS = ["original", "yoy", "prev_period", "share", "contribution"]
REQ_FORM_LABELS = ["point", "range", "latest", "earliest", "specific_point"]
CLS_LABELS = ["none", "general", "specific"]
ENTITY_KEYS = [
    "indicator", "seasonality", "frequency", "activity",
    "region", "investment", "price", "period",
]


def _classification_schema() -> Dict[str, Any]:
    """JSON Schema estricto: el decoding garantiza que las etiquetas son válidas.

    Con ``strict: true`` desaparece la clase de fallo "el modelo inventa una
    etiqueta → el árbol de ruteo no la reconoce → fallback silencioso".
    """
    entity_props = {
        key: {
            "type": "array",
            "items": {"type": "string"},
            "description": f"Spans literales de la pregunta que refieren a {key}. Vacío si no aplica.",
        }
        for key in ENTITY_KEYS
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "macro", "intent", "context", "calc_mode", "req_form",
            "activity_cls", "region_cls", "investment_cls", "entities",
        ],
        "properties": {
            "macro": {
                "type": "integer", "enum": [0, 1],
                "description": "1 si la consulta es macroeconómica (PIB/IMACEC/actividad económica), 0 si no.",
            },
            "intent": {
                "type": "string", "enum": INTENT_LABELS,
                "description": (
                    "value = pide una cifra o dato de la serie. "
                    "methodology = pregunta conceptual, metodológica, de cobertura o de historia de publicación. "
                    "other = ni una cosa ni la otra."
                ),
            },
            "context": {
                "type": "string", "enum": CONTEXT_LABELS,
                "description": "followup solo si la pregunta depende de un turno anterior para entenderse.",
            },
            "calc_mode": {
                "type": "string", "enum": CALC_MODE_LABELS,
                "description": (
                    "original = nivel o valor de la serie. yoy = variación respecto al mismo período del año anterior. "
                    "prev_period = variación respecto al período anterior (desestacionalizada, 'velocidad'). "
                    "share = participación porcentual. contribution = incidencia en puntos porcentuales."
                ),
            },
            "req_form": {
                "type": "string", "enum": REQ_FORM_LABELS,
                "description": (
                    "latest = último dato disponible, sin período explícito. point = un período concreto. "
                    "range = varios períodos. earliest = el primer dato histórico disponible. "
                    "specific_point = un punto muy específico dentro de un período."
                ),
            },
            "activity_cls": {
                "type": "string", "enum": CLS_LABELS,
                "description": "specific = nombra una actividad concreta. general = pide el desglose por actividades. none = no menciona actividades.",
            },
            "region_cls": {
                "type": "string", "enum": CLS_LABELS,
                "description": "specific = nombra una región o comuna. general = compara o rankea regiones. none = no menciona territorio.",
            },
            "investment_cls": {
                "type": "string", "enum": CLS_LABELS,
                "description": "specific = nombra un componente del gasto (consumo, inversión, exportaciones, ahorro). general = pide el desglose. none = no aplica.",
            },
            "entities": {
                "type": "object",
                "additionalProperties": False,
                "required": ENTITY_KEYS,
                "properties": entity_props,
                "description": "Spans CRUDOS copiados literalmente de la pregunta. No normalizar ni traducir.",
            },
        },
    }


LLM_CLASSIFIER_SYSTEM_PROMPT = """Eres el clasificador de consultas de PIBot, el asistente económico del Banco Central de Chile.

Tu única tarea es etiquetar la consulta del usuario. NO la respondes.

El asistente cubre exclusivamente PIB e IMACEC (cuentas nacionales chilenas): niveles,
variaciones, desgloses por actividad, por región y por componente del gasto, además de
preguntas metodológicas y de historia de publicación.

Reglas de etiquetado:

- Extrae en `entities` los spans TAL COMO APARECEN en la pregunta, sin corregir ni
  normalizar. Si el usuario escribe "región del bío bío", el span es "región del bío bío".
  Las expresiones temporales van completas en `period` ("el último trimestre",
  "durante el 2024", "primer trimestre 2026").
- `indicator` recoge menciones a pib, imacec, producto interno bruto, actividad económica.
- Ignora por completo las tildes al decidir: "cual" y "cuál" son la misma palabra, y
  "region" y "región" también. Una consulta debe recibir SIEMPRE las mismas etiquetas
  esté acentuada o no.
- Preguntas de proyecciones o del IPoM son `methodology`, no `value`: el Banco no publica
  proyecciones en la base de datos estadísticos.
- "Desde cuándo se publica X" o "cuál es el primer X" son `methodology` con
  `req_form=earliest` si piden el dato, o `methodology` si piden solo el año de inicio.
- Preguntas por fechas de publicación ("cuándo se publica el próximo IMACEC") son
  `methodology`.
- Temas ajenos al PIB e IMACEC (dólar, tipo de cambio, TPM, inflación, autoridades del
  Banco) llevan `macro=0` e `intent=other`.
"""


def _client():
    if _OpenAI is None:  # pragma: no cover
        raise RuntimeError("openai no disponible: no se puede usar CLASSIFIER_BACKEND=llm")
    return _OpenAI(http_client=_get_httpx_client()) if _get_httpx_client else _OpenAI()


def _tokenize(question: str) -> List[str]:
    """Tokenización simple, solo para poblar `words` (campo diagnóstico)."""
    return question.split()


def _slot_tags(words: List[str], entities: Dict[str, List[str]]) -> List[str]:
    """Reconstruye etiquetas BIO alineadas con `words` a partir de los spans.

    El único consumidor real es la búsqueda de `b-indicator` para detectar si el
    turno trae indicador explícito (`ingest.py`, `routing_utils.py`,
    `followup_rules.py`); el resto es diagnóstico. Se reconstruye aquí para no
    pedirle al LLM un alineamiento token a token, que es justo donde más falla.
    """
    tags = ["O"] * len(words)
    lowered = [w.lower().strip(".,;:¿?¡!\"'()") for w in words]
    for key, spans in (entities or {}).items():
        for span in spans or []:
            parts = [p.lower().strip(".,;:¿?¡!\"'()") for p in str(span).split() if p.strip()]
            if not parts:
                continue
            for i in range(len(lowered) - len(parts) + 1):
                if lowered[i:i + len(parts)] == parts and all(t == "O" for t in tags[i:i + len(parts)]):
                    tags[i] = f"B-{key}"
                    for j in range(i + 1, i + len(parts)):
                        tags[j] = f"I-{key}"
                    break
    return tags


def _head(label: Any) -> Dict[str, Any]:
    """Envuelve una etiqueta en la forma {label} que espera el pipeline.

    Sin `confidence` a propósito (ver docstring del módulo).
    """
    return {"label": label}


def predict_with_llm(question: str, *, model: Optional[str] = None) -> Dict[str, Any]:
    """Clasifica con LLM y devuelve el mismo shape que ``/predict``."""
    model = model or os.getenv("OPENAI_MODEL") or "gpt-4.1"
    client = _client()

    completion = client.chat.completions.create(
        model=model,
        temperature=0,  # mismo criterio de reproducibilidad que el nodo DATA
        messages=[
            {"role": "system", "content": LLM_CLASSIFIER_SYSTEM_PROMPT},
            {"role": "user", "content": question},
        ],
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "pibot_classification",
                "strict": True,
                "schema": _classification_schema(),
            },
        },
    )

    raw = completion.choices[0].message.content or "{}"
    data = json.loads(raw)

    entities = {k: list(data.get("entities", {}).get(k) or []) for k in ENTITY_KEYS}
    entities = {k: v for k, v in entities.items() if v}
    words = _tokenize(question)

    return {
        "text": question,
        "routing": {
            "macro": _head(int(data.get("macro", 1))),
            "intent": _head(data.get("intent")),
            "context": _head(data.get("context")),
        },
        "interpretation": {
            "words": words,
            "intents": {
                "calc_mode": _head(data.get("calc_mode")),
                "activity": _head(data.get("activity_cls")),
                "region": _head(data.get("region_cls")),
                "investment": _head(data.get("investment_cls")),
                "req_form": _head(data.get("req_form")),
            },
            "slot_tags": _slot_tags(words, entities),
            "entities": entities,
        },
    }


# ====================================================================================================
# Antes: orchestrator/classifier/hybrid_entities.py
# ====================================================================================================
# """Una ``ClassificationResult`` por serie del clasificador híbrido.
#
# BERT entrega listas planas de entidades (``indicator: [pib, imacec]``) sin decir qué va con qué.
# El LLM entrega la agrupación (``series``). Aquí cada serie se convierte en un payload con el
# shape de ``/predict`` y pasa por el MISMO parser y normalizador de siempre
# (``classification_from_prediction`` → ``normalize_entities``), de modo que ``data_node`` la
# consume sin cambios.
#
# Prioridad de spans: si BERT detectó un término equivalente, se usa su span; si no, el del LLM.
# Las cabezas de BERT (calc_mode, req_form, estacionalidad, precio, período) se heredan.
# """

import copy
import logging
import unicodedata
from typing import Any, Dict, List, Optional

from orchestrator.classifier.classifier_agent import ClassificationResult, classification_from_prediction

logger = logging.getLogger(__name__)

_FREQ_WORD = {"M": "mensual", "T": "trimestral", "A": "anual"}
_MEDIDA_CALC = {"yoy_pct": "yoy", "pct": "prev_period", "value": "original"}


def _plain_ent(text: Any) -> str:
    raw = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii")
    return raw.strip().lower()


def _bert_span(bert_entities: Dict[str, Any], key: str, value: Optional[str]) -> List[str]:
    """Span de BERT equivalente al valor del LLM (si existe); si no, el valor del LLM."""
    if not value:
        return []
    target = _plain_ent(value)
    for span in (bert_entities or {}).get(key) or []:
        cand = _plain_ent(span)
        if cand and (cand in target or target in cand):
            return [str(span)]
    return [str(value)]


def _label(payload: Any) -> Optional[str]:
    if isinstance(payload, dict):
        lbl = payload.get("label")
        return str(lbl) if lbl is not None else None
    return str(payload) if payload not in (None, "") else None


def classification_for_series(
    question: str,
    series: Dict[str, Any],
    base: Optional[ClassificationResult] = None,
) -> ClassificationResult:
    bert_entities: Dict[str, Any] = dict(getattr(base, "entities", None) or {}) if base else {}
    componente = series.get("componente")
    investment = componente if componente and ("invers" in _plain_ent(componente) or "fbcf" in _plain_ent(componente)) else None
    indicador = series.get("indicador")
    # Ahorro externo: el normalizador lo resuelve como investment=ahorro externo + indicator=pib (igual que el NER).
    if "ahorro" in _plain_ent(indicador) or (componente and "ahorro" in _plain_ent(componente)):
        investment, indicador, componente = "ahorro externo", "pib", None
        series = {**series, "indicador": indicador, "componente": None}
    activity = series.get("actividad") or (componente if componente and not investment else None)
    freq = series.get("frecuencia")

    entities: Dict[str, List[str]] = {
        "indicator": _bert_span(bert_entities, "indicator", series.get("indicador")),
        "activity": _bert_span(bert_entities, "activity", activity),
        "region": _bert_span(bert_entities, "region", series.get("region")),
        "investment": _bert_span(bert_entities, "investment", investment),
        "frequency": [_FREQ_WORD[freq]] if freq in _FREQ_WORD else list(bert_entities.get("frequency") or [])[:1],
        "seasonality": list(bert_entities.get("seasonality") or []),
        "price": list(bert_entities.get("price") or []),
        "period": list(bert_entities.get("period") or []) or ([series["periodo"]] if series.get("periodo") else []),
    }
    calc_mode = _label(getattr(base, "calc_mode", None)) if base else None
    if series.get("medida") in _MEDIDA_CALC and (not calc_mode or series.get("medida") != "yoy_pct"):
        calc_mode = _MEDIDA_CALC[series["medida"]]
    req_form = _label(getattr(base, "req_form", None)) if base else None

    def head(flag: bool) -> Dict[str, Any]:
        return {"label": "specific" if flag else "none", "confidence": 1.0}

    payload = {
        "text": question,
        "routing": {
            "macro": {"label": 1, "confidence": 1.0},
            "intent": {"label": "value", "confidence": 1.0},
            "context": {"label": (getattr(base, "context", None) or "standalone") if base else "standalone",
                        "confidence": 1.0},
        },
        "interpretation": {
            "text": question,
            "words": list(getattr(base, "words", None) or question.split()) if base else question.split(),
            "slot_tags": list(getattr(base, "slot_tags", None) or []) if base else [],
            "intents": {
                "calc_mode": {"label": calc_mode or "yoy", "confidence": 1.0},
                "req_form": {"label": req_form or "latest", "confidence": 1.0},
                "activity": head(bool(activity)),
                "region": head(bool(series.get("region"))),
                "investment": head(bool(investment)),
            },
            "entities": entities,
        },
    }
    try:
        return classification_from_prediction(question, payload)
    except Exception:  # noqa: BLE001
        logger.exception("[HYBRID_ENT] no se pudo normalizar la serie %s; se usa la clasificación base", series)
        return copy.deepcopy(base) if base is not None else ClassificationResult()


def series_label(series: Dict[str, Any]) -> str:
    """Encabezado legible para la sección de una serie ("IMACEC", "PIB — Región de Valparaíso")."""
    indicador = str(series.get("indicador") or "").strip()
    name = indicador.upper() if indicador.lower() in ("pib", "imacec") else indicador.capitalize()
    extras = [str(series[k]) for k in ("actividad", "componente", "region") if series.get(k)]
    return name + (" — " + ", ".join(extras) if extras else "")


# ====================================================================================================
# Antes: orchestrator/classifier/hybrid_route.py
# ====================================================================================================
# """Resolución determinista de la ruta del grafo a partir de los estados del clasificador híbrido.
#
# Función pura (sin E/S). El LLM sólo marca banderas y subtipos cerrados; las combinaciones las
# resuelve esta tabla (gana la primera fila que cumple). Sin regex sobre el texto.
#
# | #  | Condición                                                    | Ruta                                  |
# |----|--------------------------------------------------------------|---------------------------------------|
# | 0  | confianza < umbral o combinación incoherente                 | None → decisión actual (BERT + reglas)|
# | 1  | fuera_de_alcance=1 sin datos ni metodología (saludo o ajeno) | general                               |
# | 1b | turno anterior fuera de alcance y ahora sin serie nombrada   | general (sigue el tema ajeno)         |
# | 2  | metodologia_tipo=calendario                                  | hybrid/calendar                       |
# | 3  | metodologia_tipo=historia                                    | hybrid/history                        |
# | 4  | metodologia_tipo=proyeccion                                  | hybrid/projection                     |
# | 5b | serie con frecuencia inexistente (PIB mensual/diario…)       | hybrid/freq_unsupported (sin LLM)     |
# | 5  | informacion_insuficiente=1 sin workspace ni serie nombrada   | hybrid/clarify                        |
# | 6  | graficar=1 (manda sobre análisis: "grafica y compara…")      | data + force_plot (workspace si aplica), hybrid/data_multi o clarify |
# |    | · graficar_modo=agregar con workspace                        | data + reuse (suma la serie aunque sea de otro indicador) |
# | 7  | analisis=1                                                   | hybrid/analysis                       |
# | 8  | datos=1 y metodologia=1                                      | hybrid/data_rag                       |
# | 9  | datos=1 con 2+ series (nombradas o de la sesión)             | hybrid/data_multi                     |
# | 10 | datos=1                                                      | data                                  |
# | 11 | metodologia=1                                                | rag                                   |
# | 12 | nada claro                                                   | None → decisión actual                |
# """

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional



@dataclass
class HybridRoute:
    decision: str                    # data | rag | general | hybrid
    sub: Optional[str] = None        # data_multi | data_rag | analysis | clarify | calendar | history | projection | identity | not_published | location
    force_plot: bool = False
    reuse_workspace: bool = False
    rule: str = ""
    series: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision": self.decision, "sub": self.sub, "force_plot": self.force_plot,
            "reuse_workspace": self.reuse_workspace, "rule": self.rule,
        }


def _min_confidence() -> float:
    try:
        return float(os.getenv("HYBRID_MIN_CONFIDENCE", "0.6"))
    except ValueError:
        return 0.6


def _distinct_series(series: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out = []
    for s in series:
        key = tuple(str(s.get(k) or "").strip().lower()
                    for k in ("indicador", "actividad", "region", "componente", "frecuencia"))
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def _plain_route(text: Any) -> str:
    import unicodedata

    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().strip().lower()


def same_indicator(a: Any, b: Any) -> bool:
    """True si dos indicadores son el mismo ("imacec minero" ~ "imacec"; "pib" ≠ "imacec")."""
    x, y = _plain_route(a), _plain_route(b)
    return bool(x and y) and (x == y or x.startswith(y) or y.startswith(x))


def other_indicator_only(series: List[Dict[str, Any]], workspace_indicator: Any) -> bool:
    """True si las series son todas nombradas (ninguna de la sesión) y ninguna es del indicador del workspace.

    Con gráfico activo el LLM marca graficar_modo=actualizar aunque la pregunta sea de otro indicador
    ("qué actividad afectó el IMACEC, grafícalo" con el PIB activo): ese turno no actualiza el cuadro activo.
    """
    if not series or not _plain_route(workspace_indicator):
        return False
    if any(s.get("referencia_sesion") for s in series):
        return False
    inds = [s.get("indicador") for s in series if _plain_route(s.get("indicador"))]
    return bool(inds) and not any(same_indicator(i, workspace_indicator) for i in inds)


def _asks_own_series(series: List[Dict[str, Any]], question: Optional[str]) -> bool:
    """Tras un tema ajeno, ¿la pregunta pide una serie propia de PIBot?

    El LLM completa la serie desde el workspace aunque el usuario sólo diga "¿me puedes dar el valor?". Cuenta
    como pedida si su indicador, actividad, componente o región aparece en la pregunta (inclusión de texto
    normalizado, sin patrones) o si trae un tipo de cálculo/período con evidencia verificada en la pregunta.
    """
    if question is None:
        return any(not s.get("referencia_sesion") for s in series)
    q = " " + _plain_route(question) + " "
    for s in series:
        if s.get("tipo_calculo_evidencia") or s.get("periodo_evidencia"):
            return True
        for key in ("indicador", "actividad", "componente", "region"):
            value = _plain_route(s.get(key))
            if value and len(value) >= 3 and value in q:
                return True
    return False


def incoherence(hybrid: HybridResult, *, has_workspace: bool) -> Optional[str]:
    """Motivo por el que la combinación de estados no es confiable, o None si es coherente."""
    if hybrid.confianza and hybrid.confianza < _min_confidence():
        return f"confianza {hybrid.confianza:.2f} < {_min_confidence():.2f}"
    flags = [hybrid.datos, hybrid.metodologia, hybrid.graficar, hybrid.analisis, hybrid.fuera_de_alcance,
             hybrid.informacion_insuficiente]
    if not any(flags):
        return None   # nada marcado: no es incoherente, simplemente no hay ruta híbrida
    if hybrid.graficar_modo in ("actualizar", "agregar") and not has_workspace:
        return None   # se trata como gráfico nuevo (fila 7), no se descarta
    if hybrid.metodologia_tipo and not hybrid.metodologia:
        return "metodologia_tipo sin metodologia=1"
    return None


def resolve_hybrid_route(
    hybrid: Optional[HybridResult],
    *,
    has_workspace: bool,
    blocklisted: bool = False,   # compatibilidad: ya no se usa (fuera de alcance lo decide el LLM)
    workspace_indicator: Any = None,
    prev_out_of_scope: bool = False,
    question: Optional[str] = None,
) -> Optional[HybridRoute]:
    """Devuelve la ruta híbrida o ``None`` si se debe mantener la decisión actual.

    ``prev_out_of_scope``: el turno anterior fue un tema ajeno (dólar, UF…). Un seguimiento sin serie nombrada
    ("¿me puedes dar el valor?") sigue siendo ese tema y no reutiliza el workspace de PIB/IMACEC.
    """
    if hybrid is None:
        return None
    if incoherence(hybrid, has_workspace=has_workspace):
        return None
    series = _distinct_series(hybrid.series)
    if not has_workspace:
        # Sin workspace no hay "serie de la sesión": todas cuentan como nombradas.
        series = [dict(s, referencia_sesion=False) for s in series]
    session_ref = any(s.get("referencia_sesion") for s in series)
    named = [s for s in series if not s.get("referencia_sesion")]
    tipo = hybrid.metodologia_tipo if hybrid.metodologia else None

    if hybrid.fuera_de_alcance and not hybrid.datos and not hybrid.metodologia:
        if hybrid.fuera_tipo == "identidad":
            return HybridRoute("hybrid", sub="identity", rule="1_identidad")
        return HybridRoute("general", rule="1_fuera_de_alcance" + (f"_{hybrid.fuera_tipo}" if hybrid.fuera_tipo else ""))
    if prev_out_of_scope and not hybrid.graficar and not tipo and not _asks_own_series(series, question):
        return HybridRoute("general", rule="1b_fuera_de_alcance_seguimiento")
    if tipo == "no_publicado":
        return HybridRoute("hybrid", sub="not_published", rule="2b_no_publicado_bde")
    if tipo == "ubicacion" and not hybrid.datos:
        return HybridRoute("hybrid", sub="location", rule="2c_ubicacion", series=series)
    if tipo == "calendario":
        return HybridRoute("hybrid", sub="calendar", rule="2_calendario")
    if tipo == "historia" and not hybrid.analisis:
        return HybridRoute("hybrid", sub="history", rule="3_historia")
    if tipo == "proyeccion":
        return HybridRoute("hybrid", sub="projection", rule="4_proyeccion")
    # Frecuencia inexistente para el indicador ("PIB mensual", "PIB diario"): respuesta fija, sin tocar datos ni gráfico.
    from orchestrator.classifier.hybrid import unsupported_series

    bad = unsupported_series(series)
    if bad:
        return HybridRoute("hybrid", sub="freq_unsupported", rule="5b_frecuencia_inexistente", series=bad)
    if hybrid.informacion_insuficiente and not has_workspace and not named:
        return HybridRoute("hybrid", sub="clarify", rule="5_insuficiente")
    if hybrid.graficar:
        # Modificar el gráfico activo (agregar/quitar series, tipo o rango): mismo cuadro del workspace.
        # Salvo que todas las series nombradas sean de OTRO indicador (sin serie de la sesión): gráfico nuevo.
        other_only = has_workspace and other_indicator_only(series, workspace_indicator)
        if has_workspace and hybrid.graficar_modo == "agregar":
            # "Agrega el PIB al gráfico": la serie se SUMA a lo de la sesión aunque sea de otro indicador.
            return HybridRoute("data", force_plot=True, reuse_workspace=True, rule="7_agregar_grafico", series=series)
        if has_workspace and hybrid.graficar_modo == "actualizar" and not other_only:
            return HybridRoute("data", force_plot=True, reuse_workspace=True, rule="7_actualizar_grafico", series=series)
        suffix = "_indicador_nuevo" if other_only and hybrid.graficar_modo == "actualizar" else ""
        if has_workspace and (session_ref or not named) and len(series) <= 1 and not other_only:
            return HybridRoute("data", force_plot=True, reuse_workspace=True, rule="7_graficar_workspace")
        if len(series) >= 2:
            return HybridRoute("hybrid", sub="data_multi", force_plot=True, rule="7_graficar_multi" + suffix,
                               series=series)
        if named:
            return HybridRoute("data", force_plot=True, rule="7_graficar_serie" + suffix, series=named)
        return HybridRoute("hybrid", sub="clarify", rule="7_graficar_sin_serie")
    if hybrid.analisis:
        return HybridRoute("hybrid", sub="analysis", rule="6_analisis", series=series,
                           reuse_workspace=has_workspace and (session_ref or not named))
    if hybrid.datos and hybrid.metodologia:
        return HybridRoute("hybrid", sub="data_rag", rule="8_datos_metodologia", series=series,
                           reuse_workspace=has_workspace and session_ref and not named)
    # Se cuentan TODAS las series distintas: con el PIB en la sesión, "el PIB y el IMACEC" son 2.
    if hybrid.datos and len(series) >= 2:
        return HybridRoute("hybrid", sub="data_multi", rule="9_multiserie", series=series)
    if hybrid.datos:
        return HybridRoute("data", rule="10_datos", series=series,
                           reuse_workspace=has_workspace and session_ref and not named)
    if hybrid.metodologia:
        return HybridRoute("rag", rule="11_metodologia")
    return None
