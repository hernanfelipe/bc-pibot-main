# Despliegue Docker – PIBot

Guía para levantar los servicios de PIBot (backend FastAPI + frontend React) con Docker Compose.

## Arquitectura

```
┌──────────────┐       ┌──────────────────┐       ┌───────────────┐
│   Frontend   │──────▶│     Backend      │──────▶│  PostgreSQL   │
│  React/nginx │  API  │  FastAPI + SSE   │       │  + pgvector   │
│   :8513      │       │   :8512          │       │   :5432       │
└──────────────┘       └──────────────────┘       └───────────────┘
                              │                    ┌───────────────┐
                              └───────────────────▶│    Redis      │
                                                   │   :6379       │
                                                   └───────────────┘
```

- **Frontend**: React 19 + Vite, servido por nginx con proxy reverso al backend. Repo separado: [`bc-pibot-front`](https://github.com/BancoCentraldeChile/bc-pibot-front).
- **Backend**: FastAPI + LangGraph con streaming SSE token-a-token (este repo).
- **Infraestructura** (PostgreSQL/Redis): gestionada en el repo separado [`bc-pibot-db`](https://github.com/BancoCentraldeChile/bc-pibot-db).

Todos los contenedores se conectan a la red compartida `bc-pibot-db_default`.

---

## Estructura de repositorios

| Repo | Contenido | Contenedor |
|------|-----------|------------|
| `bc-pibot` (este) | Backend FastAPI + orchestrator | `pibot-backend` |
| `bc-pibot-front` | Frontend React + nginx | `pibot-frontend` |
| `bc-pibot-db` | PostgreSQL + Redis | `pibot-postgres2`, `redis-pibot2` |

Los tres repos deben estar clonados como hermanos en el mismo directorio:

```
00_repos/
├── bc-pibot/              ← este repo (contiene docker-compose.yml)
├── bc-pibot-front/        ← frontend React
└── bc-pibot-db/           ← PostgreSQL + Redis
```

---

## Pre-requisitos

1. Docker Desktop corriendo
2. Archivo `.env` configurado (copiar de `.env.example`)
3. Contenedores de PostgreSQL y Redis levantados (red `bc-pibot-db_default`)
4. Repo `bc-pibot-front` clonado en `../bc-pibot-front` (relativo a este repo)

```powershell
# Verificar que la red existe
docker network ls | Select-String "bc-pibot-db"
```

---

## 1. Levantar todo el stack

```powershell
docker compose up --build -d
```

Esto construye y levanta ambos servicios:

| Servicio | Imagen | Puerto | Descripción |
|----------|--------|--------|-------------|
| `backend` | `pibot-backend:latest` | `8512` | FastAPI + LangGraph orchestrator |
| `frontend` | `pibot-frontend:latest` | `8513` | React SPA + nginx reverse proxy |

La aplicación queda disponible en **http://localhost:8513**.

---

## 2. Verificar estado

```powershell
docker compose ps
```

Ambos contenedores deben mostrar estado `(healthy)`:

```
NAME             IMAGE                   STATUS                   PORTS
pibot-backend    pibot-backend:latest    Up X minutes (healthy)   0.0.0.0:8512->8512/tcp
pibot-frontend   pibot-frontend:latest   Up X minutes (healthy)   0.0.0.0:8513->8513/tcp
```

---

## 3. Ver logs

```powershell
# Ambos servicios
docker compose logs -f

# Solo backend
docker compose logs -f backend

# Solo frontend
docker compose logs -f frontend
```

---

## 4. Reconstruir un servicio (tras cambios de código)

```powershell
# Solo frontend (cambios en UI — build context es ../bc-pibot-front)
docker compose up --build -d frontend

# Solo backend (cambios en orchestrator)
docker compose up --build -d backend

# Forzar recreación (cambios en .env)
docker compose up -d --force-recreate backend
```

---

## 5. Detener y limpiar

```powershell
# Detener contenedores
docker compose down

# Detener y eliminar imágenes
docker compose down --rmi local

# Deploy limpio completo
docker compose down --rmi local
docker compose up --build -d
```

---

## 6. Puertos personalizados

Los puertos se configuran vía variables de entorno (en `.env` o shell):

```powershell
# Ejemplo: backend en 9000, frontend en 9001
$env:BACKEND_PORT = "9000"
$env:FRONTEND_PORT = "9001"
docker compose up --build -d
```

Valores por defecto: `BACKEND_PORT=8512`, `FRONTEND_PORT=8513`.

---

## Variables clave del `.env` para Docker

| Variable | Valor en Docker | Descripción |
|----------|-----------------|-------------|
| `PG_DSN` | `postgresql://postgres:postgres@pibot-postgres2:5432/pibot` | Usar nombre del contenedor, no `localhost` |
| `REDIS_URL` | `redis://default:<pass>@redis-pibot2:6379/0` | Usar nombre del contenedor, no `localhost` |
| `PG_FORCE_LOCALHOST` | `0` | Se setea automáticamente en docker-compose |
| `BACKEND_PORT` | `8512` | Puerto del backend FastAPI |
| `FRONTEND_PORT` | `8513` | Puerto del frontend nginx |
| `LOG_LEVEL` | `INFO` | Nivel de logs del backend |

> **Importante:** dentro de un contenedor Docker, `localhost` apunta al propio contenedor,
> no al host ni a otros contenedores. El `docker-compose.yml` conecta tanto el backend como
> el frontend a la red `bc-pibot-db_default` para que todos los servicios se alcancen por nombre.

---

## Troubleshooting

### Backend no conecta a PostgreSQL/Redis

```powershell
# Verificar que la red bc-pibot-db_default existe y tiene los contenedores de DB
docker network inspect bc-pibot-db_default | Select-String '"Name"'

# Verificar env vars dentro del backend
docker compose exec backend printenv PG_DSN
docker compose exec backend printenv REDIS_URL

# Test de conectividad desde el backend
docker compose exec backend python -c "import socket; s=socket.socket(); s.settimeout(3); s.connect(('pibot-postgres2',5432)); print('OK')"
```

### Frontend muestra error de conexión

```powershell
# Verificar que el backend responde
docker compose exec backend curl -s http://localhost:8512/api/health

# Revisar configuración nginx
docker compose exec frontend cat /etc/nginx/conf.d/default.conf
```

### Cambios en .env no surten efecto

```powershell
# Forzar recreación del contenedor
docker compose up -d --force-recreate backend
```
