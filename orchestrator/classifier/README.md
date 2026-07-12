# Clasificación de intents (`orchestrator/classifier/`)

Esta capa convierte cada pregunta del usuario en un `ClassificationResult`
tipado que alimenta al nodo `classify` del grafo (y, aguas abajo, al `router`
de árbol y al nodo `data`). La clasificación se realiza
**vía API remota** (microservicio intent-api expuesto en `PREDICT_URL`), no
con un modelo local.

## Archivos
- `models.py`: las dataclasses del contrato tipado (`ClassificationResult`,
  `RoutingSignals`, `SeriesSignals`, `EntitySignals`, `HeadPrediction`) que
  consumen los nodos del grafo.
- `classifier_agent.py`: punto de entrada. Llama a `PREDICT_URL` y parsea el
  payload crudo a `ClassificationResult` (heads tipados + scores de ruteo +
  NER crudo). **No normaliza**: eso corre en el nodo data
  (`orchestrator/graph/nodes/data.py::normalize_classification`).
- `__init__.py`: reexporta la API pública de la capa.

(El antiguo `intent_store.py` — telemetría de intents por turno en PG/Redis —
fue eliminado: grababa `intent="unknown"` por turno y su único camino de
lectura estaba muerto. Si la fase 2 de followup necesita historial de
intents, se rediseñará grabando el intent resuelto por el router.)

## Flujo resumido
1. `classify_question(question)` delega en `_classify_via_predict_api(question)`.
   El historial conversacional no participa en la clasificación.
2. `_classify_via_predict_api` hace `POST PREDICT_URL {"text": question}` y parsea
   la respuesta (`routing` + `interpretation`) sin normalizar nada.
3. Se devuelve `ClassificationResult` (tipado, con señales crudas). La
   normalización de entidades y la coerción de `req_form` corren recién en el
   nodo data; las clases `specific` (activity/region/investment) con entidad
   vacía las maneja el mismo nodo con las instrucciones prevalidadas de
   `orchestrator/data/_instructions.py`.

## Contrato AgentState

El nodo `classify` deja una única superficie de consumo para el resto del
grafo: `state["classification"]`, el objeto `ClassificationResult` tipado.
Las señales que consumen los prompts (label de intención, entidades, flag de
calendario) las derivan los nodos rag/fallback desde el estado — no existe un
dict `intent_info` paralelo.

La respuesta de **`PREDICT_URL`** trae dos bloques relevantes en un único
payload:

```json
{
  "text": "...",
  "routing": {
    "macro":       { "label": 1, "confidence": 0.98 },
    "scope":       { "label": 1, "confidence": 0.91 },
    "data":        { "label": 1, "confidence": 0.83 },
    "metodologia": { "label": 0, "confidence": 0.93 },
    "calendario":  { "label": 0, "confidence": 0.98 }
  },
  "interpretation": {
    "intents": {
      "calc_mode":  { "label": "yoy",      "confidence": 0.99 },
      "activity":   { "label": "specific", "confidence": 0.99 },
      "region":     { "label": "none",     "confidence": 0.99 },
      "investment": { "label": "none",     "confidence": 0.99 },
      "req_form":   { "label": "range",    "confidence": 0.99 }
    },
    "entities":            { "indicator": ["pib"] },
    "entities_normalized": { "indicator": ["imacec"], "seasonality": ["sa"], "frequency": ["m"] }
  }
}
```

### 1) `routing` — autoritativo para el ruteo
Son las **5 cabezas binarias del setfit** (`macro`, `scope`, `data`,
`metodologia`, `calendario`), cada una `{label: 0|1, confidence}`.
`_classify_via_predict_api` construye una cabeza tipada
`BinaryHeadPrediction(p_true, label, confidence)` por cada una, **directo**
(`BinaryHeadPrediction.from_payload(routing_payload.get(head))` uno por uno —
mismo patrón que los heads de `SeriesSignals`, sin función intermedia: son 5
nombres fijos conocidos). `BinaryHeadPrediction.from_payload` (`models.py`)
convierte a **P(clase 1)** — la confianza es del label predicho, así que
`p_true = confidence si label==1, si no 1-confidence` — conservando
`label`/`confidence` como procedencia. `classification.routing.scores` es una
**propiedad derivada** `{head: p_true}` (lo que consume el router); el bloque
crudo queda en `classification.routing.raw`. Entradas legacy de `routing` que
no son cabezas (`intent`/`context` con labels string) nunca se leen, porque no
se itera el dict completo. (El bloque alternativo `routing_tree` — contrato
anterior a la API 1.1.0 — fue retirado: ya no se lee.)

El nodo `router` ([`router.py`](../graph/nodes/router.py)) lee esos scores con
`resolve_tree_route` (árbol jerárquico con umbrales `ROUTER_TAU_*`) y decide
`route_decision` (`data` / `rag` / `fallback` / `out_of_scope`) + `fallback_case`.
Scores ausentes o inválidos ⇒ fallback seguro con log de error.

### 2) `interpretation` — señales para el nodo DATA
Se guarda completo en `classification.predict_raw`
y se tipan atajos en `classification.series` (`SeriesSignals`):
- `series.calc_mode`, `.activity`, `.region`, `.investment`, `.req_form` —
  cada uno un `HeadPrediction(label, confidence)`: **cada head conserva su
  propia confianza** (el nodo data aplica el umbral 0.65 a
  activity/region/investment). No hay head `intent`: la intención la decide
  el árbol del router sobre `routing.scores`.
- `series.entities` (`EntitySignals`): `raw` (NER crudo, única fuente al
  clasificar) y `normalized` (vacío hasta que corra la normalización) —
  también parametrizan la serie.

**El clasificador NO normaliza**: solo trae los datos de la API y los guarda
en `ClassificationResult`. La normalización (`normalize_classification`,
definida en el propio nodo `data`: `normalize_entities` + coerción
point→range de `req_form`) corre recién en
[`data.py`](../graph/nodes/data.py), que llena
`series.entities.normalized`, publica `interpretation.entities_normalized` en
`predict_raw`, construye `ResolvedEntities` y aplica las reglas de negocio
(`apply_business_rules`). Las rutas rag/fallback trabajan con las señales
crudas.

### 3) Patrón recomendado de consumo en nodos

```python
classification = state.get("classification")

# Atajos tipados (preferir):
scores = classification.routing.scores          # ruteo (árbol): {head: P(clase 1)}
scope = classification.routing.scope            # BinaryHeadPrediction(p_true, label, confidence)
calc_mode = classification.series.calc_mode     # HeadPrediction(label, confidence)
raw_entities = classification.series.entities.raw
# Solo poblado después de que el nodo data invoque normalize_classification:
normalized = classification.series.entities.normalized

# Payload crudo (trazabilidad / instrucciones prevalidadas):
predict_raw = getattr(classification, "predict_raw", None) or {}
payload_root = predict_raw.get("interpretation") if isinstance(predict_raw.get("interpretation"), dict) else predict_raw
entities_normalized = payload_root.get("entities_normalized") or {}
routing_raw = getattr(getattr(classification, "routing", None), "raw", None) or {}
```

Regla operativa:
- Usa `classification.routing.scores` para decidir **ruteo** — el árbol vive
  en `graph/nodes/router.py`.
- Usa `classification.series` (heads tipados + `entities`/`normalized`) para
  parametrizar el nodo **data** (calc mode, req form, actividad, etc.).

## Buenas prácticas
- Cuando añadas campos a `ClassificationResult`, actualiza la dataclass en
  `models.py`, el parseo en `_classify_via_predict_api` y los tests que
  mockean `PREDICT_URL`.
- Usa el logging `[CLASSIFIER_API] ...` / `[PREDICT_API] ...` para auditar la
  respuesta del servicio.
- Ajusta el timeout con `PREDICT_TIMEOUT_SECONDS` (default 10s).

## Testing y validación
- `pytest tests/test_classifier_agent.py`
- `pytest tests/test_tree_router.py`

## Documentación relacionada
- [README del orquestador](../README.md)
- [README de reglas de negocio](../rules/README.md)
- [README del grafo](../graph/README.md)
- [README raíz del proyecto](../../README.md)
