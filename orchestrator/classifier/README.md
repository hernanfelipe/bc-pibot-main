# Clasificación de intents (`orchestrator/classifier/`)

Esta capa convierte cada pregunta del usuario en un `ClassificationResult`
tipado + un `intent_info` serializable que alimentan al nodo `classify` del
grafo (y, aguas abajo, al `router` de árbol). La clasificación se realiza
**vía API remota** (microservicio intent-api expuesto en `PREDICT_URL`), no
con un modelo local.

## Archivos
- `classifier_agent.py`: punto de entrada. Llama a `PREDICT_URL`, recompone las
  entidades normalizadas con `orchestrator/normalizer/normalizer.py` y construye
  `ClassificationResult` + `intent_info`.
- `intent_store.py`: persistencia de decisiones de intent por sesión
  (`intent_raw` / `predict_raw` por turno), consultada en follow-ups.
- `intent_memory.py`: caché ligero en memoria de las últimas decisiones por
  sesión.
- `__init__.py`: reexporta la API pública de la capa.

## Flujo resumido
1. `classify_question_with_history(question, history)` arma `history_text` y
   delega en `_classify_via_predict_api(question)`.
2. `_classify_via_predict_api` hace `POST PREDICT_URL {"text": question}` y parsea
   la respuesta (`routing` + `interpretation`).
3. Se recomputan las entidades con `normalize_entities(...)` y se ajustan
   `req_form` y las clases `specific` (`coerce_req_form_from_period_and_frequency`,
   `coerce_specific_class_labels`).
4. Se devuelve `ClassificationResult` (tipado) + `history_text`.
5. `build_intent_info(result)` empaqueta el dict que consumen el nodo `intent`
   y los prompts de datos/RAG.

## Contrato AgentState

El nodo `classify` deja dos superficies de consumo para el resto del grafo:

- `state["classification"]`: objeto `ClassificationResult` tipado.
- `state["intent_info"]`: dict serializable para nodos y prompts.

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
`_extract_router_scores` las convierte a **P(clase 1)** — la confianza es del
label predicho, así que `score = confidence si label==1, si no 1-confidence` —
y las materializa en `classification.router_scores`. También se acepta el
bloque alternativo `routing_tree` (`{head: float}` con P(clase 1) directo),
con preferencia si viene; entradas legacy de `routing` que no son cabezas
(`intent`/`context` con labels string) se ignoran.

El nodo `router` ([`router.py`](../graph/nodes/router.py)) lee esos scores con
`resolve_tree_route` (árbol jerárquico con umbrales `ROUTER_TAU_*`) y decide
`route_decision` (`data` / `rag` / `fallback` / `out_of_scope`) + `fallback_case`.
Scores ausentes o inválidos ⇒ fallback seguro con log de error.

### 2) `interpretation` — señales para el nodo DATA
Se guarda completo en `classification.predict_raw` / `intent_info["predict_raw"]`
y se exponen atajos:
- `classification.calc_mode`, `.activity`, `.region`, `.investment`, `.req_form`
- `classification.normalized` / `intent_info["normalized"]` (incluye `entities_normalized`)

El nodo `data` ([`data.py`](../graph/nodes/data.py)) construye `ResolvedEntities`
desde `interpretation.entities_normalized` y aplica las reglas de negocio
(`apply_business_rules`).

### 3) Patrón recomendado de consumo en nodos

```python
classification = state.get("classification")
intent_info = state.get("intent_info") or {}

predict_raw = getattr(classification, "predict_raw", None) or intent_info.get("predict_raw") or {}
payload_root = predict_raw.get("interpretation") if isinstance(predict_raw.get("interpretation"), dict) else predict_raw

predict_intents = payload_root.get("intents") or {}
entities_normalized = payload_root.get("entities_normalized") or {}

intent_raw = getattr(classification, "intent_raw", None) or intent_info.get("intent_raw") or {}
routing = intent_raw.get("routing") or {}
```

Regla operativa:
- Usa `classification.router_scores` (derivado de `routing`) para decidir
  **ruteo** — el árbol vive en `graph/nodes/router.py`.
- Usa `interpretation.intents` + `entities_normalized` para parametrizar el
  nodo **data** (calc mode, req form, actividad, etc.).

## Buenas prácticas
- Cuando añadas campos a `ClassificationResult`, actualiza la dataclass, el
  parseo en `_classify_via_predict_api` y los tests que mockean `PREDICT_URL`.
- Usa el logging `[CLASSIFIER_API] ...` / `[PREDICT_API] ...` para auditar la
  respuesta del servicio.
- Ajusta el timeout con `PREDICT_TIMEOUT_SECONDS` (default 10s).

## Testing y validación
- `pytest tests/test_classifier_agent.py`
- `pytest tests/test_tree_router.py`
- `pytest tests/test_intent_store_pg.py`

## Documentación relacionada
- [README del orquestador](../README.md)
- [README de reglas de negocio](../rules/README.md)
- [README del grafo](../graph/README.md)
- [README raíz del proyecto](../../README.md)
