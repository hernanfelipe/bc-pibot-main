# 06 · Nodos LLM: RAG y fallback unificado

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [05 · Pipeline de datos](05-pipeline-datos.md) · Siguiente: [07 · Memoria y persistencia](07-memoria-y-persistencia.md)

Dos de los tres nodos terminales del grafo generan texto con un LLM "conversacional" (a diferencia del nodo DATA, que usa function calling): **rag** (metodología con recuperación documental) y **fallback** (nodo unificado de 3 casos: saluda, bloquea temas económicos fuera de alcance con guardrail fijo, o pide clarificación — siempre **sin memoria**). Ambos comparten el `LLMAdapter` de LangChain.

| Archivos que cubre | Rol |
|---|---|
| `orchestrator/graph/nodes/rag.py` | El nodo rag + post-procesado de calendario + footer metodológico |
| `orchestrator/graph/nodes/fallback.py` | El nodo fallback unificado + sanitizador + guardrail/blocklist/textos seguros |
| `orchestrator/llm/llm_adapter.py` | `LLMAdapter`: mensajes, RAG, guardrail, calendario, streaming |
| `orchestrator/rag/rag_factory.py` | Factory del retriever (PGVector → FAISS → Chroma) |
| `orchestrator/llm/system_prompt.py` | **Fuente única** de los prompts del sistema (modos rag/fallback) |

---

## 1. `LLMAdapter` (`llm_adapter.py:243-502`)

Adaptador sobre `langchain_openai.ChatOpenAI` (modelo `OPENAI_MODEL`, default `gpt-4.1`; `temperature=0.0`; streaming; `http_client` de `config.get_httpx_client()` para soportar Azure/SSL corporativo — ver [09 §1](09-configuracion-despliegue.md#1-configpy)). Dos modos (`GuardrailMode`):

- **`rag`**: prompt base + "MODO RAG: usa el contexto de documentos recuperados…" con prohibiciones explícitas de frases de ofrecimiento ("¿quieres que profundice?"…).
- **`fallback`**: prompt de guardrail de dos comportamientos ("MODO FALLBACK"): si es saludo/cortesía → saluda breve e invita a consultar PIB/IMACEC; para **cualquier otra cosa** (incluidas preguntas económicas como IPC, inflación, TPM, dólar) → NO responde el tema, ni parcialmente, ni con conocimiento general — solo redirige. Prohíbe explícitamente usar datos de la conversación previa.

Ambos prompts viven en `build_system_message` (`orchestrator/llm/system_prompt.py`) — **fuente única**; el builder duplicado que existía dentro del adapter fue eliminado. El prompt base rag fija: siempre español, no inventar datos numéricos, declarar incertidumbre si no hay evidencia.

`_build_messages` (`llm_adapter.py`) arma la lista de mensajes por invocación:

1. System prompt del modo + resumen del intent detectado (parámetros explícitos `intent_label` y `entities`, derivados del estado por el nodo rag).
2. **Calendario** (§4) si el parámetro `calendar_intent` es True — el nodo rag lo deriva de `route_decision == "calendar"` (cabeza `calendario` del router de árbol; ya no regex, y ya no es un campo del estado).
3. **Contexto RAG** (§2) si hay retriever.
4. Historial reciente (últimas 8 vueltas) incrustado en el system + replicado como mensajes `Human/AI` — **solo en modo rag**: en modo `fallback` la historia se ignora aunque venga (cinturón de seguridad; el nodo además invoca con `history=[]`).
5. La pregunta del usuario.

`stream()` (`llm_adapter.py:425-493`) emite chunks vía `chat.stream(msgs)`; ante cualquier excepción degrada a `"(Error generando) …"`. `generate()`/`invoke()` son la versión no-streaming (join del stream).

---

## 2. Recuperación documental (RAG)

### 2.1 Factory del retriever (`rag_factory.py:118-154`)

`create_retriever()` respeta `RAG_ENABLED` (default true) y construye embeddings `OpenAIEmbeddings` (`OPENAI_EMBEDDINGS_MODEL`, default `text-embedding-3-large`). Luego intenta backends en el orden que fije `RAG_BACKEND`:

```mermaid
flowchart LR
    E[OpenAIEmbeddings] --> P{PGVector\nlangchain_postgres}
    P -- "RAG_PGVECTOR_URL/PG_DSN\ncolección 'methodology'" --> R[retriever k=RAG_TOP_K=20]
    P -- falla --> F{FAISS\nRAG_FAISS_PATH}
    F -- falla --> C{Chroma\nRAG_CHROMA_PATH}
    C -- falla --> N["None (RAG degradado)"]
```

El retriever PGVector se cachea a nivel de módulo con lock (una sola conexión al vector store por proceso). Los documentos metodológicos se indexan desde el repo hermano [`bc-pibot-db`](https://github.com/BancoCentraldeChile/bc-pibot-db) (script `load_txt_rag.py` de ese repo), con metadata `topic`/`sector`/`seasonality`/`docname`/`link`.

### 2.2 Recuperación con filtro de metadata (`llm_adapter.py:314-394`)

Antes de recuperar, el adapter arma un `meta_filter` combinando texto y entidades del clasificador: `topic=pib|imacec|seasonality` según la pregunta, refinado por `indicator` normalizado; `sector` si el topic es imacec; `seasonality` si viene. Recupera con `retriever.invoke({"query", "filter"})` (con fallback a la firma simple), concatena `page_content` hasta `RAG_CONTEXT_MAX_CHARS=8000` y guarda las **fuentes** (`docname` + `link` de la metadata, máx. 3) para el footer.

### 2.3 Guardrail de evidencia

Tras recuperar, el adapter marca suficiencia: `docs ≥ RAG_MIN_DOCS` (default 1) **y** `contexto ≥ RAG_MIN_CONTEXT_CHARS` (default 250). Si el modo es `rag` y la evidencia es insuficiente, `stream()` **no llama al LLM**: responde el texto seguro "No cuento con evidencia documental suficiente…" (`_safe_no_evidence_reply`, `llm_adapter.py:55-59`). Es la defensa principal contra alucinación metodológica.

```mermaid
sequenceDiagram
    participant N as rag_node
    participant A as LLMAdapter(rag)
    participant V as PGVector
    participant O as ChatOpenAI

    N->>A: stream(question, history, intent_label, entities, calendar_intent)
    A->>V: invoke({query, filter: {topic, sector, seasonality}})
    V-->>A: docs (k≤20) + metadata (docname, link)
    alt evidencia insuficiente (docs<1 o ctx<250 chars)
        A-->>N: respuesta segura (sin LLM)
    else
        A->>O: system(+contexto RAG +calendario si aplica) + historial + pregunta
        O-->>A: chunks
        A-->>N: chunks (streaming)
    end
    N->>N: saneo calendario + footer metodológico (máx 2 fuentes)
```

---

## 3. Nodo `rag` (`orchestrator/graph/nodes/rag.py`)

Envuelve `_run_llm` (streaming chunk a chunk hacia el writer) y aplica post-procesado determinista sobre el texto completo:

1. `_fix_calendar_url` — reemplaza la URL antigua alucinada del calendario y convierte URLs crudas en link markdown canónico.
2. `_strip_calendar_from_body` — elimina del cuerpo cualquier oración/viñeta con link al calendario (la referencia va solo en el footer).
3. `_dedup_calendar_refs` — si aun así quedó en cuerpo y footer, la quita del footer.
4. **Footer metodológico** (`_build_methodology_footer`, `orchestrator/graph/nodes/rag.py`): "Para mayor información, puedes consultar los documentos disponibles en la web oficial del Banco Central de Chile:" + hasta **2** fuentes `- [docname](link)` desde `adapter.get_last_rag_sources()`. Si la ruta fue `calendar`, la referencia canónica al calendario se fuerza como primera fuente. No se agrega si la respuesta fue un error de generación ni si ya existe un footer equivalente.

## 4. Calendario de publicaciones

Cuando la cabeza `calendario` del clasificador gana el nivel de tipo del árbol ("¿cuándo se publica el próximo IMACEC?"), el router marca `calendar_intent=True` y el adapter inyecta al system prompt un **calendario estructurado 2026** (`_CALENDAR_2026_ENTRIES`: fechas IMACEC, Cuentas Nacionales Trimestrales y PIB Regional) filtrado a **solo fechas futuras** (`_build_calendar_text`), con instrucciones de usar exclusivamente esas fechas y de no escribir URLs en el cuerpo. La URL canónica (`CALENDAR_URL`) apunta al calendario estadístico del BCCh filtrado por Cuentas Nacionales. La detección por regex (`_CALENDAR_KEYWORDS`/`_is_calendar_question`) fue eliminada: la señal viene del modelo.

Nota de mantenimiento: las entradas del calendario están **hardcodeadas para 2026** — requieren actualización anual (los tests `tests/test_calendar_injection.py` congelan la fecha para validar el filtrado dinámico).

## 5. Nodo `fallback` unificado — 3 casos (`orchestrator/graph/nodes/fallback.py`)

Atiende **todas** las rutas fuera de flujo del árbol; el comportamiento y el prompt los selecciona `state["route_decision"]` (lo escribe el router, [02 §3.1](02-clasificacion-y-ruteo.md#31-la-tabla-del-árbol)):

| Caso | Trigger | Respuesta |
|---|---|---|
| `chitchat` | `macro < τ` (saludos, cortesía, off-topic) | Saludo cordial + invitación a consultar PIB/IMACEC, sin línea dura |
| `econ_out_of_scope` | `scope < τ` (IPC, TPM, dólar, UF, autoridades) | **Guardrail fijo** `OUT_OF_SCOPE_GUARDRAIL` emitido primero y de forma determinista + sugerencia generada |
| `ambiguous` | piso de tipo, scores ausentes/inválidos, o caso desconocido (default) | Clarificación: ofrece dato / metodología / fechas de publicación |

Estructura de salida del caso `econ_out_of_scope` (idéntica al antiguo nodo scope_block, contrato preservado):

```
Esta IA responde solamente consultas del PIB e IMACEC.

<sugerencia de una o dos oraciones invitando a consultar PIB/IMACEC>
```

Garantías compartidas por los tres casos:

1. **Sin memoria (estructural)**: la generación es UNA invocación directa `_chat.invoke([system(caso), human(pregunta)])` (`_generate_fallback_reply`) — no pasa por `_build_messages`, no existe parámetro de historia: es imposible que se filtre conversación previa, facts o contexto RAG.
2. **Sanitización defensiva** (`_sanitize_scope_suggestion`): elimina ecos del guardrail, colapsa saltos de línea, **rechaza** la respuesta si menciona tokens prohibidos (`_OUT_OF_SCOPE_BLOCKLIST_RE`: dólar, euro, tipo de cambio, TPM, IPC, inflación, UF, bitcoin, autoridades…), si no menciona PIB/IMACEC, o si parece markdown; trunca a 320 caracteres. Se buferea la respuesta completa antes de emitir (ningún chunk sin sanear llega al stream).
3. **Respaldo determinístico por caso**: `FALLBACK_SAFE_TEXT` (chitchat), `OUT_OF_SCOPE_FALLBACK_SUGGESTION` (econ) o `AMBIGUOUS_SAFE_TEXT` (ambiguo) si el LLM falla o la salida no sobrevive el saneo.

Los prompts por caso viven en `orchestrator/llm/system_prompt.py` (`build_fallback_message(case)`; sus claves son exactamente los tres nombres de ruta). Diseño intencional: el mensaje de bloqueo del caso económico **nunca** depende del LLM (siempre sale), y toda parte generada pasa por la lista de bloqueo — doble barrera contra fuga de temas. Las tres rutas convergen en este nodo vía el mapa de aristas condicionales.

## 6. Piezas legacy en esta capa

- `LLMAdapter.FOLLOW_UP_SUFFIX` y `LangChainLLMAdapter` — compatibilidad hacia atrás.

## Documentos relacionados

- [02 · Clasificación y ruteo](02-clasificacion-y-ruteo.md) — cómo se llega a estas ramas.
- [09 · Configuración y despliegue](09-configuracion-despliegue.md) — variables RAG_* y modo Azure.
- READMEs existentes: [`orchestrator/llm/README.md`](../../orchestrator/llm/README.md), [`orchestrator/rag/README.md`](../../orchestrator/rag/README.md).
