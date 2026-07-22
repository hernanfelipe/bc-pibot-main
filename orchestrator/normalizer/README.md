# `orchestrator/normalizer` — traducción de entidades a su forma canónica

Traduce los spans crudos que entrega el NER a los valores que entiende el catálogo
de series del BCCh. **Una sola responsabilidad: traducir lo que el usuario dijo.**

```
"santiago"       → metropolitana
"trimestral"     → q
"no minero"      → no_mineria
"febrero 2024"   → 2024-02-01
"la economía"    → (nada: es genérico, lo decide rules/)
```

---

## La línea que este paquete no cruza

Es la regla más importante del paquete, y la que explica casi todas sus decisiones:

> **No inventa lo que el usuario no dijo.**

Si la pregunta no menciona estacionalidad, `normalize_entities` devuelve `[]` para
esa clave — **no** un default. Decidir el default (¿`sa` o `nsa`?), inferir el
indicador desde la frecuencia, o resolver "el último trimestre" a un rango de
fechas son **reglas de negocio**, y viven en
[`orchestrator/rules/entity_rules.py`](../rules/entity_rules.py) (reglas N1–N12),
que corre como un paso **posterior y separado** en el nodo `classify`.

```python
>>> normalize_entities({"indicator": ["imacec"]})
{'indicator': ['imacec'], 'frequency': [], 'seasonality': [], 'activity': [], ...}
#                          ↑ vacío. El usuario no dijo la frecuencia.
#                            Inventarla es una REGLA, no una traducción.
```

Corolario: este paquete **no conoce al clasificador**. Nada de `HeadPrediction`,
`ClassificationResult`, `calc_mode`, `req_form` ni umbrales de confianza. Solo importa
stdlib y sus propios submódulos — es una librería de vocabulario y parsing, sin
dependencias del grafo. Hay un test que lo verifica
([`tests/test_normalizer_package_purity.py`](../../tests/test_normalizer_package_purity.py)):
importar este paquete no debe meter `orchestrator.classifier` en `sys.modules`.

---

## API

```python
from orchestrator.normalizer import normalize_entities
```

| Función | Entrada | Salida |
|---|---|---|
| `normalize_entities(raw)` | `Dict[str, List[str]]` (spans del NER) | `Dict[str, List[str]]` (valores canónicos; `[]` donde no hubo señal) |

También se exporta la traducción **por entidad** (`normalize_indicator`, `normalize_region`, …)
y los helpers de vocabulario que consume la capa de reglas (`split_conjoined`,
`has_per_capita_signal`, `activity_match_count`, `as_list`).

### ⚠️ La salida de `normalize_entities` **no es un resultado usable**

Es un **intermedio**. Mirá lo que devuelve para *"cómo le fue a la minería en la economía en 2024"*:

```
indicator   []                  ← "la economía" es genérico: no se traduce
frequency   []                  ← el usuario no la dijo
activity    []                  ← ni se intenta (ver abajo)
period      ['2024-01-01']      ← una fecha suelta, NO un rango
```

El resultado de verdad (`pib`, `a`, `nsa`, `minería`, rango completo) lo producen las
**reglas**. Por eso el grafo **no llama a esta función**: llama a
[`orchestrator.rules.resolve_entities`](../rules/entity_rules.py), que corre traducción
+ reglas de forma **atómica** y publica solo el resultado final.

Que sea atómico no es estética. Si esta cáscara se publicara y las reglas fallaran, el
nodo `data` buscaría una serie con `activity: []` — **indistinguible** de *"el usuario no
mencionó ninguna actividad"* — y correría con basura sin poder detectarlo.

También se exporta la traducción **por entidad** (`normalize_indicator`,
`normalize_seasonality`, `normalize_frequency`, `normalize_activity`,
`normalize_region`, `normalize_investment`, `normalize_price`, `normalize_period`),
más los helpers de vocabulario que consume la capa de reglas: `split_conjoined`,
`activity_match_count`, `has_per_capita_signal`, `as_list`.

---

## Estructura

| Módulo | Rol |
|---|---|
| `_vocab.py` | **Única fuente de verdad**: los diccionarios `sinónimo → clave canónica` de cada entidad, más meses, trimestres romanos, números en español y la zona horaria de referencia. |
| `_text.py` | Normalización de texto (minúsculas, sin tildes) y **fuzzy matching** contra un vocabulario (`fuzzy_match`, `best_vocab_key`). |
| `_period.py` | Todo lo temporal: parseo de fechas, referencias relativas ("hace 3 meses", "el año pasado"), décadas, inferencia de granularidad, y el armado del rango final. |
| `normalizer.py` | Orquesta la traducción: `normalize_entities`. |

### Agregar una entidad nueva

`normalize_entities` itera la tabla `_TRANSLATORS` (en `normalizer.py`), que mapea
cada entidad a su traductor y **es también la lista canónica de entidades y su
orden**. Agregar una entidad es agregar una fila ahí y su vocabulario en `_vocab.py`
— nada más.

Una fila en `None` significa *"esta entidad la resuelven las reglas"* (hoy solo
`activity`). Si tu entidad nueva necesita saber el valor de **otra** entidad para
traducirse, no va acá: va en `rules/entity_rules.py`.

### Agregar un sinónimo

Va en `_vocab.py` y en ningún otro lado. Si te ves tentado a hardcodear una lista de
términos dentro de una función, es una señal de que el vocabulario debería crecer.
(Justamente eso había pasado con `INDICATOR_TERMS`, que quedó muerto mientras
`normalize_indicator` mantenía su propia copia divergente.)

---

## Fuzzy matching: los umbrales

Cada valor se compara contra su vocabulario con tolerancia a faltas de ortografía.
Los umbrales **no son uniformes** y la diferencia es deliberada:

| Dónde | Umbral | Por qué |
|---|---|---|
| `normalize_indicator` | 0.60 | Laxo: si ya sabemos que el span *es* un indicador, conviene traducirlo aunque venga mal escrito. |
| `is_generic_indicator` | 0.72 | Estricto, y contra un vocabulario **más corto** (`EXPLICIT_INDICATOR_TERMS`). Acá la pregunta es otra: *¿este span afirma un indicador?* Ante la duda, genérico → que lo infiera `rules/`. |
| `normalize_seasonality` | 0.70 (neg. 0.68) | |
| `normalize_price` | 0.70 | |
| `frequency` / `activity` / `region` / `investment` | 0.75 | Default del paquete. |
| `split_conjoined` (frase completa) | 0.90 | Muy estricto: solo evita partir "comercio y transporte" si la frase **entera** ya es una entrada del vocabulario. |
| Meses (`_period`) | 0.82 | Alto: los nombres de mes son cortos y se parecen entre sí ("marzo"/"mayo"). |

**Variantes negativas.** Cuando el input contiene el token `no`, el matcher evalúa
**primero** los sinónimos negativos (`prefer_negative_if_no=True`). Sin eso,
"IMACEC no minero" haría fuzzy-match con `mineria` y se perdería la negación.

---

## Períodos: lo que hay que saber

- **La salida siempre es un rango** `[inicio, fin]` en `YYYY-MM-DD`, nunca una fecha
  suelta — incluso para un `point` ("febrero 2024" → `["2024-02-01", "2024-02-28"]`).
- **El recorte del rango vive en un solo lugar**: la tabla `_BOUNDS` de `_period.py`
  (mensual / trimestral / anual). Todo el módulo pide rangos vía `period_range()`,
  `previous_period_range()` y `period_end()`; nadie los arma a mano.
- **"Último dato" ≠ "hoy".** `previous_period_range()` devuelve el período *anterior*
  al actual: el IMACEC de este mes todavía no se publicó.
- **`resolve_period` no se llama desde acá.** Necesita la frecuencia **final**, que
  recién decide la capa de reglas; por eso lo invoca `rules/entity_rules.py`.
  `normalize_entities` deja el período parseado span por span, sin rango.

### ⏰ El seam temporal: `reference_now()`

Toda referencia a "ahora" pasa por `_period.reference_now()` (America/Santiago).
**Es el único punto que hay que congelar en los tests:**

```python
import orchestrator.normalizer._period as period_mod

def test_algo(monkeypatch):
    monkeypatch.setattr(period_mod, "reference_now", lambda: datetime(2026, 3, 3))
```

> Parchear el nombre en cualquier otro módulo **no tiene efecto**: `_period` lo
> resuelve como global propio en cada llamada. Ya pasó — había 5 tests parcheando un
> alias re-exportado en `normalizer.py`, y el freeze era un no-op silencioso: los
> tests corrían contra la fecha real y solo pasaban cuando la expectativa no dependía
> del mes.

---

## Dos entidades que no se terminan de resolver acá

Por dominio, no por comodidad. Son las dos entidades cuya resolución depende de un
valor que **solo las reglas pueden decidir**:

- **`activity` — no se traduce acá en absoluto. Sale `[]`.**
  Su *vocabulario* depende del indicador (IMACEC, PIB nacional y PIB regional tienen
  desgloses distintos: la misma palabra puede ser válida en un cuadro y no existir en
  otro). Y el indicador **final** lo deciden las reglas (N1/N7/N9): "la actividad
  económica de la minería en Atacama" no trae indicador explícito, y recién la regla
  N7 —hay región ⇒ PIB— determina contra qué vocabulario hay que traducir.
  Traducirla acá daría un valor plausible pero potencialmente equivocado, así que se
  difiere entera: `rules/entity_rules.py` la resuelve **una sola vez**, desde el span
  crudo, con el vocabulario correcto.

- **`period` — sale parseado span por span, pero sin rango.**
  Resolver el rango necesita la frecuencia **final**: "2020" es un punto si la serie
  es anual y cuatro trimestres si es trimestral. Cada span se parsea a `YYYY-MM-DD`;
  el rango lo arma `rules/entity_rules.py` (vía `resolve_period`) con la frecuencia
  ya decidida.

> **Por qué importa el caso de `activity`:** que sea la única entidad con vocabulario
> dependiente del contexto es *la razón* por la que `normalize_entities` es
> context-free. Al diferirla, esta capa no necesita conocer ningún otro valor para
> hacer su trabajo: es span → valor, entidad por entidad, sin estado. Esa propiedad es
> lo que mantiene honesto el resto del paquete.

---

## Consumidores

| Quién | Qué usa |
|---|---|
| `rules/entity_rules.py` | **el único consumidor real**: `normalize_entities` (dentro de `resolve_entities`) + la traducción por entidad + `split_conjoined`, `has_per_capita_signal`, `resolve_period`, `infer_frequency_from_period` |
| `data/_instructions.py` | `best_vocab_key` + `ACTIVITY_TERMS_PIB` |

El nodo `classify` **no** importa este paquete: llama a `rules.resolve_entities`, que
lo usa por dentro.

Ver [`docs/detallado/02-clasificacion-y-ruteo.md`](../../docs/detallado/02-clasificacion-y-ruteo.md) §2
para el flujo completo normalizar → reglas.
