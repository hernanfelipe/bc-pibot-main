# Reglas de negocio y gatillantes de preguntas

Este documento da la **visión de flujo** de las reglas de negocio: cómo se
gatillan desde la pregunta del usuario y cómo impactan la respuesta final
(general vs específica) en el nodo de datos.

> **Referencia canónica por regla:** el detalle de cada regla (propósito,
> input, output, módulo) está en
> [`orchestrator/rules/README.md`](../orchestrator/rules/README.md).
> Este documento NO repite ese catálogo; lo complementa con el flujo.

> **Cambio de arquitectura (importante):** el antiguo monolito
> `rules/business_rule.py` fue **eliminado**. Las reglas de negocio del
> post-clasificador viven ahora en el paquete modular
> [`orchestrator/rules/`](../orchestrator/rules/) (funciones planas
> `CAT01`–`CAT20`, agrupadas por el campo que deciden),
> orquestadas por `apply_business_rules`.

---

## 1) Dónde vive cada parte

| Responsabilidad | Ubicación |
| --- | --- |
| Reglas del post-clasificador (mutan entidades) | [`orchestrator/rules/`](../orchestrator/rules/README.md) |
| Aplicación de reglas en el pipeline | `orchestrator/graph/nodes/data.py` (`apply_business_rules(ent)`) |
| Ruteo del grafo (chitchat / fuera de alcance / data / rag / calendario) | árbol sobre las 5 cabezas del clasificador, `orchestrator/graph/nodes/router.py` (las ex reglas de ruteo `Rule05/06/Greeting` fueron eliminadas) |
| Render del tipo de respuesta | `orchestrator/data/response.py` |
| Catálogo / selección de serie | `orchestrator/catalog/` + `orchestrator/data/` |

---

## 2) Flujo general (input → reglas → output)

1. Llega la pregunta + clasificación (`predict_raw`) al nodo `data`.
2. El nodo construye `ResolvedEntities` (`ent`) desde
   `predict_raw.interpretation.entities_normalized`.
3. `apply_business_rules(ent)` ejecuta el pipeline de reglas **en orden**
   (ver `_RULES_PIPELINE` en
   [`orchestrator/rules/pipeline.py`](../orchestrator/rules/pipeline.py)),
   mutando indicador, frecuencia, `calc_mode`, precio, período, etc.
4. Con las entidades resueltas se construyen los argumentos de búsqueda y se
   consulta la serie (catálogo + API BCCh).
5. `orchestrator/data/response.py` decide y renderiza la respuesta:
   - **general** cuando no hay una serie específica que responda;
   - **específica** (punto / rango) cuando sí la hay.

```mermaid
flowchart LR
   PRED[predict_raw] --> ENT[ResolvedEntities]
   ENT --> APR["apply_business_rules()"]
   APR --> SRCH[búsqueda de serie]
   SRCH --> RESP["response.py<br/>(general / específica)"]
```

---

## 3) Reglas de negocio (catálogo resumido)

El catálogo completo está en
[`orchestrator/rules/README.md`](../orchestrator/rules/README.md). Resumen:

| Regla | Para qué sirve |
| --- | --- |
| `CAT01` | Contribución grupal → abre desglose `general`. |
| `CAT02` | Variación natural / desestacionalizada → `prev_period`. |
| `CAT03` | IMACEC siempre mensual. |
| `CAT04` | PIB no mensual → trimestral. |
| `CAT07` | IMACEC sin actividad → `activity='imacec'`. |
| `CAT09` | Resuelve precio (`co`/`enc`). |
| `CAT10` | Participación / share. |
| `CAT12` | Alias geográfico Antártica → aviso. |
| `CAT13` | Pisos históricos + "primer dato disponible". |
| `CAT14` | PIB regional o por actividad → `yoy` por defecto (fusión de las ex Rule14/Rule18). |
| `CAT15` | "Crecimiento de Chile/la economía en años" y "PIB real" → PIB. |
| `CAT16` | PIB con horizonte plurianual → frecuencia anual. |
| `CAT17` | "Región que más/menos creció" → cuadro regional. |
| `CAT19` | Per cápita → cuadro sin desglose por actividad (`has_activity=0`). |
| `CAT20` | Ahorro externo → cuadro propio (`has_investment=0`, sin filtro de precio). |

> Las categorías `08` y `11` son **huecos históricos** de numeración; no se
> renumeran las reglas existentes.

---

## 4) ¿Qué modificar según objetivo?

| Objetivo | Dónde intervenir |
| --- | --- |
| Cambiar **cuándo aplica** una regla de negocio | módulo correspondiente en [`orchestrator/rules/`](../orchestrator/rules/) |
| Cambiar el **orden** de aplicación | `_RULES_PIPELINE` en [`pipeline.py`](../orchestrator/rules/pipeline.py) (¡con tests de regresión!) |
| Cambiar **redacción / tono** de la respuesta | `orchestrator/data/response.py` |
| Cambiar **mapeo de serie / cobertura** | `orchestrator/catalog/` (metadatos del catálogo) |
| Cambiar **ruteo** (chitchat / alcance / data / rag) | umbrales y árbol en `orchestrator/graph/nodes/router.py` (`ROUTER_TAU_*`) |

---

## 5) Casos de uso (comportamiento esperado)

| Pregunta | Reglas clave | Respuesta esperada |
| --- | --- | --- |
| `cuál es el valor del PIB` | `CAT09` (precio) + defaults de `calc_mode` | general o específica con variación coherente |
| `cuál es el valor del IMACEC` | `CAT03` (mensual), `CAT07` (actividad) | específica IMACEC |
| `PIB minero` | `CAT14` (rama actividad) → `yoy` | variación interanual de la actividad |
| `PIB de la región de Los Ríos` | `CAT14` (rama regional) → `yoy` | específica regional (o general si no hay serie) |
| `PIB de 1985` | `CAT13` (piso histórico) | serie histórica empalmada con nota de piso |
| `crecimiento de Chile en los últimos 10 años` | `CAT15` + `CAT16` | PIB anual de horizonte plurianual |
| `cuánto pesa la minería en el PIB` | `CAT10` (share) | participación (% sobre el PIB) |
| `cuál es el dólar` / `quién es la presidenta` | cabeza `scope` del router (< τ) | bloqueo con guardrail "solo PIB/IMACEC" |

---

## 6) Checklist de intervención segura

1. Identifica si el cambio es de **negocio** ([`orchestrator/rules/`](../orchestrator/rules/)) o de **redacción** (`response.py`).
2. Si tocas el pipeline, respeta el orden de `_RULES_PIPELINE` (hay dependencias documentadas).
3. Agrega/actualiza tests en `tests/` (p. ej. `test_rule10_participaciones.py`, `test_rules_pipeline_order.py`, `test_out_of_scope_gate.py`).
4. Si expones símbolos nuevos, sincroniza `__all__` (`orchestrator/rules/__init__.py`) y `tools/check_files_rules.py`.

## Documentación relacionada
- [Catálogo de reglas (canónico)](../orchestrator/rules/README.md)
- [Reglas fuera de `orchestrator/rules/` (inventario + plan de migración)](./REGLAS_FUERA_DE_RULES.md)
- [README del orquestador](../orchestrator/README.md)
- [README del nodo de datos](../orchestrator/data/README.md)
