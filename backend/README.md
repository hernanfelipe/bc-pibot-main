# Backend – PIBot API

FastAPI server that wraps the LangGraph orchestrator and exposes SSE streaming.

## Run

```bash
# From project root
pip install fastapi uvicorn[standard]
uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
```

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/health` | Health check |
| POST | `/api/chat` | SSE streaming chat |
| POST | `/api/chat/invoke` | Non-streaming chat |

## SSE Protocol (`/api/chat`)

Request body:
```json
{
  "message": "¿Cuál fue el PIB de 2024?",
  "session_id": "optional-uuid",
  "conversation_history": [{"role": "user", "content": "..."}]
}
```

Response is `text/event-stream` with events:
```
data: {"type": "chunk", "content": "El PIB"}
data: {"type": "chunk", "content": " de 2024 fue..."}
data: {"type": "done", "content": "El PIB de 2024 fue...", "session_id": "uuid"}
```

On error:
```
data: {"type": "error", "content": "error description"}
```
