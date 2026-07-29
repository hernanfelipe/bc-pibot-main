# 08 · Backend, API y streaming SSE

> Parte de la [documentación detallada de PIBot](README.md).
> Anterior: [07 · Memoria y persistencia](07-memoria-y-persistencia.md) · Siguiente: [09 · Configuración y despliegue](09-configuracion-despliegue.md)

El backend es una app FastAPI mínima (`backend/main.py`, ~220 líneas) cuyo único trabajo es exponer el grafo por HTTP con streaming **Server-Sent Events** y montar el router de feedback. Este documento cubre los endpoints, el puente síncrono→asíncrono y el contrato de marcadores que el frontend interpreta dentro del texto.

| Archivos que cubre | Rol |
|---|---|
| `backend/main.py` | App FastAPI, endpoints, SSE |
| `usrfb/router.py`, `models.py`, `store.py` | Endpoint de feedback |
| `backend/Dockerfile`, `backend/requirements.txt` | Imagen (ver [09](09-configuracion-despliegue.md)) |

---

## 1. Endpoints

| Método y ruta | Descripción |
|---|---|
| `GET /api/health` | `{"status": "ok", "service": "pibot-backend"}` — usado por healthchecks de Docker/K8s |
| `POST /api/chat` | **Chat streaming (SSE)** — el endpoint principal |
| `POST /api/chat/invoke` | Chat síncrono: `graph.invoke(...)` y devuelve `{response, session_id}` de una vez (debug/integraciones) |
| `POST /api/feedback` | 👍/👎 sobre una respuesta (router `usrfb`, ver [07 §5](07-memoria-y-persistencia.md#5-feedback-de-usuario-usrfb)) |
| `GET /docs` | OpenAPI/Swagger de FastAPI |

Request de chat (`ChatRequest`, `backend/main.py:72-81`):

```json
{
  "message": "¿Cuánto creció el IMACEC en enero?",
  "session_id": "uuid-opcional",
  "conversation_history": [ {"role": "user|assistant", "content": "..."} ]
}
```

- `session_id` ausente ⇒ el backend genera un UUID (y lo devuelve en el evento `done`; el frontend debe reutilizarlo para conservar memoria).
- `conversation_history` es opcional y **subordinado**: si la sesión existe en memoria persistente, el nodo ingest la reemplaza por la ventana de `session_turns` ([07 §2](07-memoria-y-persistencia.md#2-memoryadapter-orchestratormemorymemory_adapterpy)).

Configuración transversal: CORS con `CORS_ORIGINS` (default `http://localhost:8513,http://localhost:3000`), `load_dotenv` del `.env` del proyecto, y el grafo se construye **una sola vez** de forma perezosa (`_get_graph()`, `backend/main.py:59-66`).

---

## 2. El puente grafo→SSE

El grafo LangGraph es síncrono; FastAPI es asíncrono. `chat_stream` (`backend/main.py:91-187`) los une con un hilo y una cola:

```mermaid
sequenceDiagram
    participant F as Frontend (fetch/EventSource)
    participant E as event_generator (async)
    participant Q as queue.Queue
    participant T as hilo _run_graph
    participant G as graph.stream()

    F->>E: POST /api/chat {message, session_id}
    E->>T: thread.start() (daemon)
    T->>G: graph.stream(input, {thread_id: session_id},\nstream_mode=["custom","updates"])
    loop por cada evento del grafo
        G-->>T: (mode, event)
        T->>Q: put((mode, event))
        E->>Q: get_nowait() (polling con asyncio.sleep 10ms)
        alt mode == "custom"
            E-->>F: data: {"type":"chunk","content":"<fragmento>"}
        else mode == "updates" y aún sin chunks
            E-->>F: data: {"type":"chunk","content":"<output completo>"} (red de seguridad)
        end
    end
    T->>Q: put(SENTINEL)
    E-->>F: data: {"type":"done","content":"<respuesta completa>","session_id":"..."}
    Note over E,F: ante excepción: data: {"type":"error","content":"..."}
```

Detalles:

- **Cabeceras anti-buffering**: `Cache-Control: no-cache`, `Connection: keep-alive`, `X-Accel-Buffering: no` (crítico detrás de nginx para que los chunks fluyan).
- El hilo captura cualquier excepción y la envía por la cola como `("error", exc)`; el generador la re-lanza y emite el evento `error`.
- `full_response` acumula los chunks para el evento final `done` — el frontend puede usarlo para reconciliar el texto (el efecto *typewriter* de ~240 chars/s se implementa en el cliente).
- El `session_id` viaja como `thread_id` del checkpointer ([01 §4](01-grafo-langgraph.md#4-construcción-del-grafo-y-factories-de-nodos)).

## 3. Formato de eventos SSE

```
data: {"type": "chunk", "content": "El IMACEC"}\n\n
data: {"type": "chunk", "content": " de enero de 2026..."}\n\n
data: {"type": "done", "content": "<texto completo>", "session_id": "uuid"}\n\n
data: {"type": "error", "content": "<mensaje>"}\n\n
```

Tres tipos, siempre JSON en el campo `data`. El stream termina tras `done` (o `error`).

---

## 4. Contrato de marcadores en el texto

La respuesta es Markdown enriquecido con **bloques de control** que el frontend (repo `bc-pibot-front`) parsea y transforma en UI. Son parte del contrato de integración:

| Marcador | Emitido por | Semántica |
|---|---|---|
| `##FOLLOWUP_START\nsuggestion_1=…\nsuggestion_2=…\nsuggestion_3=…\n##FOLLOWUP_END` | nodo memory ([07 §4](07-memoria-y-persistencia.md#4-sugerencias-de-seguimiento-followup)) | Hasta 3 chips de preguntas sugeridas; al clicarlas el frontend envía ese texto como nuevo mensaje |
| `##CSV_DOWNLOAD_START\npath=…\nfilename=…\ntitle=…\nlabel=Descargar Excel\nmimetype=…\n##CSV_DOWNLOAD_END` | nodo data ([04 §6](04-nodo-data.md#6-salida-y-contrato-con-el-frontend)) | Botón de descarga del XLSX generado en el servidor (`path` es la ruta temporal en el backend) |
| `##CHART_START … domain=X … ##CHART_END` | (legacy) | Bloque de gráfico; hoy ningún nodo lo emite, pero `memory` aún extrae su metadata si aparece |
| `**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)](url)` | nodo data | Footer de fuente con URL parametrizada al cuadro BDE |
| `Para mayor información, puedes consultar los documentos…\n- [doc](link)` | nodo rag ([06 §3](06-nodos-llm.md#3-nodo-rag-nodesllmpy211-247)) | Footer metodológico con hasta 2 fuentes RAG |

Los marcadores llegan **dentro del stream** como texto normal (generalmente en los últimos chunks); el frontend los extrae del texto acumulado antes de renderizar.

## 5. Consideraciones operativas

- **Un request = un hilo**: cada `POST /api/chat` lanza un hilo daemon que vive lo que dura el grafo. El polling de 10 ms sobre la cola es el costo del puente sync→async (uvicorn multi-worker escala horizontalmente el patrón).
- **Timeouts aguas arriba**: el ingress de K8s fija `proxy-read-timeout: 120` (`k8s/ingress.yaml`) — techo efectivo de un turno completo con tool-calling.
- Herramientas de desarrollo equivalentes al endpoint: `tools/debug_graph_stream.py` (streaming), `tools/debug_graph_invoke.py` (síncrono), `qa/qa_interactive.py`.

## Documentos relacionados

- [01 · Grafo LangGraph](01-grafo-langgraph.md) — origen de los eventos `custom`/`updates`.
- [09 · Configuración y despliegue](09-configuracion-despliegue.md) — puertos, CORS, ingress.
- README existente: [`backend/README.md`](../../backend/README.md).
