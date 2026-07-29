# Batería de `AgentState` pre-nodo-DATA

Snapshots del estado del grafo **congelados justo antes de entrar al nodo `data`**.
Sirven para desarrollar sobre ese nodo sin levantar la cadena previa
(`ingest → classify → router`), que exige el microservicio **intent-api**, Postgres
y Redis.

```
qa/snapshots/
  codec.py               (de)serialización AgentState <-> JSON, sin pérdida
  capture.py             CLI: regenera la batería corriendo el corpus
  replay.py              CLI: corre el nodo data con un snapshot
  example_data_node.py   réplica comentada del nodo — plantilla para tu feature
  states/                la batería (40 archivos, versionados en el repo)
```

## Empezar acá

```bash
# ver qué hace el nodo data con un estado congelado — sin OpenAI
uv run python -m qa.snapshots.replay --dry-run qa/snapshots/states/0002-cual-es-el-valor-del-pib.json

# toda la batería
uv run python -m qa.snapshots.replay --all --dry-run
```

`--dry-run` reemplaza `stream_data_response` por un stub. El nodo corre **entero y
real** —`_extract_entities_from_state`, `apply_business_rules` (CAT01…CAT20),
`_build_search_kwargs`, `search_output_payloads`, `_filter_series_by_entities`— y en
vez de llamar al LLM imprime el payload que le habría mandado: las entidades
resueltas con su `applied_rules`, y el cuadro/serie elegidos.

Sin `--dry-run` corre también el LLM y muestra la respuesta final.

## Escribir tu feature: `example_data_node.py`

Réplica mínima y comentada del nodo, pensada para leerse y copiarse:

```bash
uv run python -m qa.snapshots.example_data_node                          # primer snapshot
uv run python -m qa.snapshots.example_data_node qa/snapshots/states/0021-*.json
```

Recorre las mismas 4 etapas que `data_node` e imprime los campos relevantes de
cada una:

| Etapa | Qué muestra |
|---|---|
| 0. Snapshot | procedencia + los 5 campos del `AgentState` + scores del router, heads y entidades |
| 1. Extracción | `ResolvedEntities` pre-reglas y de qué fuente salió `normalized` |
| 2. Reglas | cada `CATxx` que se activó con su traza, y qué campos cambió |
| 3. Búsqueda | los kwargs del filtro, el cuadro elegido y cuántas series sobrevivieron |
| 4. Payload | las 3 claves que recibiría el LLM + el `target_series` con su último dato |

Qué es réplica y qué es código real —importa para no confundirse:

- **La etapa 1 está reescrita** (mínima y explícita), porque es la que enseña a
  leer el estado. La original tiene además fallbacks conservadores que el ejemplo
  omite a propósito y documenta en su docstring.
- **Las etapas 2 y 3 llaman a las funciones reales** (`apply_business_rules`,
  `search_output_payloads`, `_filter_series_by_entities`): no hay nada didáctico
  en reimplementarlas y duplicarlas sería garantía de divergencia.
- **La etapa 4 imprime**; el nodo real hace streaming contra OpenAI. Ese es el
  punto natural donde enganchar un feature nuevo.

## Uso desde Python

```python
from qa.snapshots import load_agent_state
from orchestrator.graph.nodes.data import make_data_node

state = load_agent_state("qa/snapshots/states/0002-cual-es-el-valor-del-pib.json")
result = make_data_node(None)(state, writer=None)   # -> {"output": "..."}
```

`state` es un **`AgentState`**, el mismo que el nodo recibe del router.

> `AgentState` (`orchestrator/graph/state.py`) es un **`TypedDict`**: en runtime
> *es* un `dict`, no hay un `AgentState(...)` que instanciar. Por eso los nodos lo
> leen con `state["question"]` / `state.get("classification")` y no por atributo.
> `load_agent_state` está anotada `-> AgentState`, así que el IDE y mypy te
> autocompletan y validan las claves.

Lo que sí son objetos: `state["classification"]` es una `ClassificationResult`
con sus dataclasses anidadas, no un dict.

```python
state["question"]                                  # str
state["route_decision"]                            # "data"
state["classification"].routing.scores             # {'macro': 0.99, ...}  (@property derivada)
state["classification"].series.calc_mode.label     # 'original'
state["classification"].series.entities.normalized # {'indicator': ['pib'], ...}
```

La batería completa, ya rehidratada (útil para parametrizar un test):

```python
from qa.snapshots import load_states

for state in load_states():
    ...
```

## Requisitos

Distintos según lo que hagas:

| Acción | Necesita |
|---|---|
| Cargar/inspeccionar snapshots | nada |
| `replay --dry-run` | `orchestrator/memory/data_store/` poblado |
| `replay` completo | lo anterior + credenciales de OpenAI (`OPENAI_API_KEY` o el bloque `AZURE_OPENAI_*`) |
| `capture` (regenerar) | la intent-api arriba (`PREDICT_URL`) |

> ⚠️ **`orchestrator/memory/data_store/` está gitignored** (`.gitignore:29-30`): no
> viene con el repo. Genéralo una vez con
> ```bash
> python -m orchestrator.catalog.ingest_series \
>   --catalog orchestrator/catalog/catalog.json \
>   --output orchestrator/memory/data_store
> ```
> Sin él, el nodo no encuentra ninguna serie y todo cae en `handle_no_series`
> (`replay` avisa por stderr). Es el mismo motivo por el que `tests/_env.py`
> skipea los tests que lo tocan.

Nada de esto necesita Postgres ni Redis: el nodo `data` no los usa.

## Formato

```json
{
  "schema_version": 1,
  "meta": {
    "captured_at": "2026-07-29T13:44:56Z",
    "git_sha": "1e26ecf",
    "predict_url": "http://localhost:8000/predict",
    "router_scores": { "macro": 0.9997, "scope": 0.9956, "data": 0.9999, ... }
  },
  "state": {
    "question": "cual es el valor del PIB",
    "session_id": "snapshot-0002",
    "conversation_history": [],
    "classification": { "routing": {...}, "series": {...}, "predict_raw": {...} },
    "route_decision": "data"
  }
}
```

- **`state` es el `AgentState` completo**, tal cual lo recibiría el nodo `data`:
  las 5 claves vivas de `orchestrator/graph/state.py`. `output` no está porque
  todavía no existe — es lo que produce el nodo.
- **`meta` es procedencia**, va afuera para no contaminar el contrato del grafo.
  `router_scores` está solo para lectura humana: es la `@property` derivada de
  `RoutingSignals`, se recalcula sola al cargar.
- `session_id` es determinístico y `conversation_history` va vacío: el nodo `data`
  lee únicamente `question` y `classification`, así que normalizarlos hace los
  fixtures diffeables y sin datos personales. Ambos campos se conservan igual
  porque el entregable es un `AgentState` completo y un feature futuro (followups)
  sí podría leerlos.
- `classification` es el árbol de dataclasses de
  `orchestrator/classifier/models.py` serializado con `dataclasses.asdict`. La
  vuelta (`codec.classification_from_dict`) es explícita campo por campo, así que
  agregar un campo a `models.py` no rompe la carga — lo delata el test.

## Regenerar la batería

```bash
uv run python -m qa.snapshots.capture --no-memory
```

- Corre el grafo real y **corta el stream apenas responde el nodo `router`**: el
  generador se cierra y `data` nunca llega a ejecutarse. Por eso la captura no
  gasta tokens de OpenAI ni necesita el `data_store`.
- Lee `qa/questions.txt` (una pregunta por línea, sin duplicados exactos) y escribe
  solo las que rutean a `data`; las descartadas se listan con su `route_decision`.
  `--all` conserva las 6 rutas.
- `--no-memory` fuerza `REQUIRE_PG_MEMORY=0` para no depender de Postgres. No
  cambia el fixture: la historia se normaliza a `[]` de todos modos.
- Borra los `.json` previos de `states/` antes de escribir (usa `--no-clean` para
  evitarlo). Otras opciones: `--questions`, `--out`, `--limit`.

## Cuándo regenerar

Los snapshots son una foto y envejecen. Regenera cuando:

- **Cambie el modelo de la intent-api** — `classification` es su salida literal.
- **Pase el tiempo, si te importan los períodos relativos.** El normalizador
  resuelve "último"/"actual" contra la fecha de captura: en la batería actual
  `period_ent` quedó fijo en `["2026-04-01", "2026-06-30"]`. Eso es *bueno* para
  reproducibilidad, pero significa que un snapshot viejo pregunta por un trimestre
  viejo.
- **Cambie `orchestrator/classifier/models.py` o `orchestrator/rules/entity_rules.py`**
  (esta última llena `entities.normalized` dentro del nodo `classify`).

`tests/test_state_snapshots.py` vigila que la batería siga cargando y respetando
el contrato; **no** puede detectar que envejeció semánticamente.

## Notas

- El corpus está sesgado: 16 de las 40 preguntas son la variante regional de la
  misma consulta. Es `qa/questions.txt` tal cual; si buscas cubrir ramas distintas
  del nodo (contribución, per cápita, ahorro externo, rango histórico, `earliest`),
  arma tu propio archivo y pásalo con `--questions`.
- `predict_raw` va crudo tal cual lo devuelve la intent-api. Revisa antes de
  compartir la batería fuera del equipo.
