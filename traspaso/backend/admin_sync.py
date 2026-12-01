"""Checklist de operación del panel /sync: ¿está todo lo mínimo para que PIBot responda?

Cada verificación devuelve ``{key, nombre, estado, detalle, ms, critico}`` con estado
``ok`` | ``warn`` | ``error`` | ``info``. Corren en paralelo, cada una con su propio límite de tiempo, y
ninguna escribe datos (las llamadas a OpenAI usan un prompt mínimo de pocos tokens).

``ok`` global = ninguna verificación crítica en ``error``.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

logger = logging.getLogger(__name__)

_TIMEOUT_S = float(os.getenv("HEALTH_CHECK_TIMEOUT_S", "12"))
_POOL = ThreadPoolExecutor(max_workers=10, thread_name_prefix="health")


def _mask(text: Any) -> str:
    """Nunca muestra claves: oculta lo que va entre '://' y '@' y recorta el detalle."""
    out = str(text or "")
    if "://" in out and "@" in out:
        head, rest = out.split("://", 1)
        if "@" in rest:
            out = f"{head}://***@{rest.split('@', 1)[1]}"
    return out[:240]


def _bool_env(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


# ── Verificaciones ─────────────────────────────────────────────────────

def check_openai_chat() -> Tuple[str, str]:
    from orchestrator.classifier.hybrid import _client

    model = os.getenv("OPENAI_MODEL") or "gpt-4.1"
    client = _client()
    kwargs: Dict[str, Any] = {"model": model, "messages": [{"role": "user", "content": "Responde OK"}]}
    try:
        client.chat.completions.create(**kwargs, max_completion_tokens=16, timeout=_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - modelos/despliegues con max_tokens
        if "max_completion_tokens" not in str(exc):
            raise
        client.chat.completions.create(**kwargs, max_tokens=16, timeout=_TIMEOUT_S)
    proveedor = "Azure OpenAI" if _bool_env("USE_AZURE") else "OpenAI"
    return "ok", f"{proveedor} responde (modelo {model})."


def check_openai_embeddings() -> Tuple[str, str]:
    from orchestrator.classifier.hybrid import _client

    model = os.getenv("OPENAI_EMBEDDINGS_MODEL", "text-embedding-3-large")
    resp = _client().embeddings.create(model=model, input="ping", timeout=_TIMEOUT_S)
    dims = len(resp.data[0].embedding) if getattr(resp, "data", None) else 0
    return "ok", f"Embeddings operativos ({model}, {dims} dimensiones)."


def check_bde_api() -> Tuple[str, str]:
    from backend.admin_sync import probe_bde_connection

    res = probe_bde_connection()
    if res.get("ok"):
        return "ok", f"API BDE acepta las credenciales ({res.get('latencia_ms')} ms)."
    detail = res.get("error") or f"Código {res.get('codigo')}: {res.get('descripcion', '')}"
    return "error", _mask(detail)


def check_redis() -> Tuple[str, str]:
    url = os.getenv("REDIS_URL", "").strip()
    if not url:
        return "warn", "REDIS_URL no definido: caché de series y ajustes del panel viven en memoria."
    import redis

    client = redis.Redis.from_url(url, socket_connect_timeout=3, socket_timeout=3)
    client.ping()
    return "ok", "Redis responde (caché de series y ajustes del panel persistentes)."


def _pg_connect(dsn: str):
    import psycopg

    return psycopg.connect(dsn, connect_timeout=5)


def check_postgres() -> Tuple[str, str]:
    dsn = os.getenv("PG_DSN") or os.getenv("DATABASE_URL")
    if not dsn:
        level = "error" if _bool_env("REQUIRE_PG_MEMORY") else "warn"
        return level, "PG_DSN no definido: la memoria conversacional queda en memoria del proceso."
    with _pg_connect(dsn) as conn:
        conn.execute("SELECT 1")
    return "ok", "Postgres responde (memoria de sesiones y checkpoints)."


def check_vector_db() -> Tuple[str, str]:
    if not _bool_env("RAG_ENABLED", "true"):
        return "info", "RAG desactivado (RAG_ENABLED=false): las preguntas de metodología no usan documentos."
    backend = os.getenv("RAG_BACKEND", "pgvector").lower()
    if backend != "pgvector":
        return "info", f"Backend RAG '{backend}': verificación no disponible en el panel."
    dsn = os.getenv("RAG_PGVECTOR_URL") or os.getenv("PG_DSN")
    if not dsn:
        return "error", "Sin RAG_PGVECTOR_URL ni PG_DSN: no hay base vectorial."
    collection = os.getenv("RAG_PGVECTOR_COLLECTION", "methodology")
    with _pg_connect(dsn.replace("postgresql+psycopg://", "postgresql://")) as conn:
        row = conn.execute(
            "SELECT count(*) FROM langchain_pg_embedding e JOIN langchain_pg_collection c "
            "ON e.collection_id = c.uuid WHERE c.name = %s", (collection,)
        ).fetchone()
    count = int(row[0]) if row else 0
    if count == 0:
        return "error", f"La colección '{collection}' no tiene documentos: cargar el RAG (bc-pibot-db-main)."
    extra = ""
    try:
        from orchestrator.rag.admin import pending_summary

        info = pending_summary()
        if info:
            extra = f"; {info['documentos']} documentos"
            if info.get("borradores"):
                extra += f", {info['borradores']} borrador(es) pendientes de publicar"
            if info.get("panel"):
                extra += f"; cargados desde el panel (exportar al repositorio): {', '.join(info['panel'][:5])}"
    except Exception:  # noqa: BLE001
        pass
    level = "warn" if "borrador" in extra else "ok"
    return level, (f"Base vectorial con {count:,} fragmentos en '{collection}'".replace(",", ".") + extra + ".")


def check_bert() -> Tuple[str, str]:
    url = os.getenv("PREDICT_URL", "").strip()
    if not url:
        return "warn", "PREDICT_URL no definido: la intención depende del clasificador híbrido."
    req = urllib.request.Request(url, data=json.dumps({"text": "cual fue el ultimo imacec"}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
        resp.read(200)
    return "ok", "Clasificador BERT (/predict) responde."


def check_data_store() -> Tuple[str, str]:
    from orchestrator.graph.nodes.data import _DATA_STORE_DIR

    path = Path(_DATA_STORE_DIR)
    files = [p for p in path.glob("*.json")] if path.exists() else []
    if not files:
        return "error", "El data_store no tiene cuadros: ejecutar una sincronización."
    newest = max(p.stat().st_mtime for p in files)
    days = (time.time() - newest) / 86400
    names = " ".join(p.name for p in files)
    missing = [k for k in ("imacec", "pib") if k not in names]
    when = datetime.fromtimestamp(newest).strftime("%d-%m-%Y %H:%M")
    if missing:
        return "error", f"Faltan cuadros de: {', '.join(missing).upper()}."
    level = "warn" if days > 45 else "ok"
    return level, f"{len(files)} cuadros; última sincronización {when}" + (" (hace más de 45 días)." if level == "warn" else ".")


def check_calendar() -> Tuple[str, str]:
    from orchestrator.calendar import status

    st = status()
    if st.get("alerta"):
        return "warn", st["alerta"]
    return "ok", f"{st.get('futuras')} publicaciones futuras cargadas."


def check_runtime() -> Tuple[str, str]:
    from backend.admin_sync import get_maintenance
    from orchestrator.runtime import get_settings

    settings = get_settings(force=True)
    maint = get_maintenance()
    parts = [
        f"clasificador híbrido {'activo' if settings.get('classifier_hybrid') else 'apagado'}",
        "sin límite de espera" if not settings.get("classifier_timeout_enabled")
        else f"límite {settings.get('classifier_timeout_s')} s",
    ]
    if maint.get("enabled"):
        return "warn", "Modo mantención ACTIVO: el chat público no responde. " + "; ".join(parts) + "."
    return "info", "Chat público habilitado; " + "; ".join(parts) + "."


# (key, nombre, función, crítico)
CHECKS: List[Tuple[str, str, Callable[[], Tuple[str, str]], bool]] = [
    ("openai_chat", "Modelo de lenguaje (OpenAI)", check_openai_chat, True),
    ("openai_embeddings", "Embeddings (búsqueda de documentos)", check_openai_embeddings, True),
    ("bde_api", "API de la Base de Datos Estadísticos (BDE)", check_bde_api, False),
    ("data_store", "Cuadros de datos (data_store)", check_data_store, True),
    ("vector_db", "Base de datos vectorial (RAG)", check_vector_db, True),
    ("postgres", "Postgres (memoria de sesiones)", check_postgres, False),
    ("redis", "Redis (caché y ajustes)", check_redis, False),
    ("bert", "Clasificador BERT (/predict)", check_bert, False),
    ("calendar", "Calendario de publicaciones", check_calendar, False),
    ("runtime", "Estado del servicio", check_runtime, False),
]


def _run_one(key: str, name: str, fn: Callable[[], Tuple[str, str]], critical: bool) -> Dict[str, Any]:
    t0 = time.perf_counter()
    try:
        estado, detalle = fn()
    except Exception as exc:  # noqa: BLE001 - se informa en el panel
        estado, detalle = "error", _mask(f"{type(exc).__name__}: {exc}")
    return {"key": key, "nombre": name, "estado": estado, "detalle": detalle, "critico": critical,
            "ms": round((time.perf_counter() - t0) * 1000)}


def run_checks() -> Dict[str, Any]:
    t0 = time.perf_counter()
    futures = [(c, _POOL.submit(_run_one, *c)) for c in CHECKS]
    results: List[Dict[str, Any]] = []
    for (key, name, _fn, critical), fut in futures:
        try:
            results.append(fut.result(timeout=_TIMEOUT_S + 3))
        except FutureTimeout:
            results.append({"key": key, "nombre": name, "estado": "error", "critico": critical,
                            "detalle": f"Sin respuesta en {_TIMEOUT_S + 3:.0f} s.", "ms": round((_TIMEOUT_S + 3) * 1000)})
    errors = [r for r in results if r["estado"] == "error"]
    blocking = [r for r in errors if r["critico"]]
    return {
        "ok": not blocking,
        "resumen": ("Todo listo para operar." if not errors else
                    f"{len(blocking)} problema(s) bloqueante(s) y {len(errors) - len(blocking)} a revisar." if blocking else
                    f"Operativo, con {len(errors)} componente(s) a revisar."),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total_ms": round((time.perf_counter() - t0) * 1000),
        "checks": results,
    }


# ====================================================================================================
# Antes: backend/debug_report.py
# ====================================================================================================
# """Reporte .xlsx de una sesión del chat de debug (panel /sync).
#
# Recibe lo mismo que muestra el panel lateral de cada respuesta (el
# ``debug_summary`` del stream + la pregunta y la respuesta) y lo vuelca en
# cuatro hojas: Resumen, Tiempos, Respuestas y Detalle técnico. No consulta el
# grafo: el reporte refleja exactamente lo que el admin vio en pantalla.
# """

import io
import json
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet

_MAX_CELL = 32_000  # Excel admite 32 767 caracteres por celda

_INTENT_FIELDS = [
    ("Macro", "macro"),
    ("Intención", "intent"),
    ("Contexto", "context"),
    ("Confianza", "score"),
    ("Indicador", "indicator"),
    ("Modo de cálculo", "calc_mode"),
    ("Forma", "req_form"),
    ("Región", "region"),
    ("Actividad", "activity"),
]

_SUMMARY_HEADERS = [
    "#", "Pregunta", "Ruta", "Tiempo total (ms)", "Primer texto (ms)",
    "Cuadro", "Archivo", "Frecuencia", "Serie usada", "Fuente BDE", "Otros cuadros que calzaron",
    *[label for label, _ in _INTENT_FIELDS],
    "Preguntas recomendadas", "Error",
]


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _cell(value: Any) -> Any:
    """Valor apto para una celda: números tal cual, el resto como texto acotado."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text[:_MAX_CELL]


def _append(ws: Worksheet, values: Iterable[Any]) -> None:
    ws.append([_cell(v) for v in values])
    # openpyxl trata como fórmula cualquier texto que empiece con "=": una
    # pregunta del usuario no debe ejecutarse al abrir el archivo.
    for cell in ws[ws.max_row]:
        if cell.data_type == "f":
            cell.data_type = "s"


def _header(ws: Worksheet, headers: List[str]) -> None:
    _append(ws, headers)
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    # Coordenada como texto: ws.cell() crearía la celda y desplazaría la fila siguiente.
    ws.freeze_panes = f"A{ws.max_row + 1}"


def _widths(ws: Worksheet, widths: Dict[str, int]) -> None:
    for col, width in widths.items():
        ws.column_dimensions[col].width = width


def _summary_row(n: int, item: Dict[str, Any]) -> List[Any]:
    s = _as_dict(item.get("summary"))
    notes = _as_dict(s.get("notes"))
    cuadro = _as_dict(notes.get("data.cuadro"))
    used = _as_dict(notes.get("data.series_usadas"))
    info = _as_dict(s.get("intent_info"))
    total_matches = cuadro.get("total_matches")
    others = max(int(total_matches) - 1, 0) if isinstance(total_matches, (int, float)) else None
    return [
        n,
        item.get("question") or s.get("question"),
        s.get("route"),
        s.get("total_ms"),
        s.get("first_chunk_ms"),
        cuadro.get("cuadro_name"),
        cuadro.get("file"),
        cuadro.get("frequency"),
        used.get("series_id"),
        notes.get("data.source_url"),
        others,
        *[info.get(key) for _, key in _INTENT_FIELDS],
        "\n".join(str(q) for q in (s.get("suggestions") or [])),
        item.get("error"),
    ]


def _timing_rows(n: int, item: Dict[str, Any]) -> List[List[Any]]:
    s = _as_dict(item.get("summary"))
    question = item.get("question") or s.get("question")
    rows: List[List[Any]] = []
    for kind, entries in (("Nodo", s.get("nodes")), ("Sub-fase", s.get("phases"))):
        for entry in entries or []:
            e = _as_dict(entry)
            rows.append([n, question, kind, e.get("name"), e.get("start_ms"), e.get("ms")])
    return rows


def _technical_row(n: int, item: Dict[str, Any]) -> List[Any]:
    s = _as_dict(item.get("summary"))
    notes = _as_dict(s.get("notes"))
    candidates = [c for c in (notes.get("data.series_candidatas") or []) if c]
    return [
        n,
        item.get("question") or s.get("question"),
        s.get("entities"),
        notes.get("data.search_kwargs"),
        s.get("intent"),
        s.get("intent_info"),
        ", ".join(str(c) for c in candidates),
    ]


def build_debug_report_xlsx(
    session_id: str,
    items: List[Dict[str, Any]],
    generated_at: Optional[datetime] = None,
) -> bytes:
    """Arma el .xlsx de la sesión. ``items`` va en el orden de las consultas."""
    generated_at = generated_at or datetime.now()
    wb = Workbook()

    ws = wb.active
    ws.title = "Resumen"
    _append(ws, ["Sesión", session_id or "—"])
    _append(ws, ["Generado", generated_at.strftime("%Y-%m-%d %H:%M:%S")])
    _append(ws, ["Consultas", len(items)])
    _append(ws, [])
    _header(ws, _SUMMARY_HEADERS)
    for n, item in enumerate(items, start=1):
        _append(ws, _summary_row(n, item))
    _widths(ws, {"A": 12, "B": 50, "C": 10, "D": 16, "E": 16, "F": 45, "G": 40, "H": 11, "I": 34, "J": 60})

    ws_t = wb.create_sheet("Tiempos")
    _header(ws_t, ["#", "Pregunta", "Tipo", "Nombre", "Inicio (ms)", "Duración (ms)"])
    for n, item in enumerate(items, start=1):
        for row in _timing_rows(n, item):
            _append(ws_t, row)
    _widths(ws_t, {"A": 6, "B": 50, "C": 10, "D": 30, "E": 12, "F": 14})

    ws_r = wb.create_sheet("Respuestas")
    _header(ws_r, ["#", "Pregunta", "Respuesta"])
    for n, item in enumerate(items, start=1):
        s = _as_dict(item.get("summary"))
        _append(ws_r, [n, item.get("question") or s.get("question"), item.get("answer")])
    _widths(ws_r, {"A": 6, "B": 50, "C": 120})

    ws_d = wb.create_sheet("Detalle técnico")
    _header(ws_d, ["#", "Pregunta", "Entidades", "Búsqueda en data_store", "Intent", "intent_info",
                   "Series candidatas"])
    for n, item in enumerate(items, start=1):
        _append(ws_d, _technical_row(n, item))
    _widths(ws_d, {"A": 6, "B": 50, "C": 60, "D": 60, "E": 60, "F": 60, "G": 60})

    wb.active = 0
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


# ====================================================================================================
# Antes: backend/admin_sync.py
# ====================================================================================================
# """
# backend/admin_sync.py
# ---------------------
# Endpoints de administración del panel /sync:
#
# - Sincronización on-demand del data_store (carga full o segmentada por grupo
# y frecuencia) sin reconstruir la imagen ni reiniciar el contenedor: el data
# node lee los JSON de ``orchestrator/memory/data_store`` en cada consulta, sin
# caché, así que los archivos reescritos se usan desde la consulta siguiente.
# Cada carga reporta las diferencias de datos contra el data_store actual; con
# ``dry_run`` (botón "Validar") solo compara y no escribe.
# - Modo debug: chat en streaming (mismo grafo que /api/chat) que además emite el
# tiempo por nodo y sub-fase, el cuadro consultado, la URL BDE y las preguntas
# recomendadas, para el panel lateral del chat de debug.
# - Modo mantención: bloquea el chat público (/api/chat) con un mensaje; el chat
# de debug sigue funcionando para el admin. El estado se guarda en Redis para
# sobrevivir a un reinicio del pod (con respaldo en memoria si no hay Redis).
#
# - Credenciales de la API BDE: el admin puede ver (enmascarado), cambiar, restablecer
# y probar el usuario/clave de SieteRestWS. Se guardan en
# ``data_store/_admin/bde_credentials.json`` (permisos 600, fuera de git) y se aplican
# al entorno del proceso; sin volumen persistente, un reinicio vuelve al entorno.
#
# Protegido con HTTP Basic contra ``ADMIN_SYNC_USER`` / ``ADMIN_SYNC_PASS``; si
# alguna no está definida, los endpoints responden 503.
#
# Los jobs viven en memoria del proceso (1 réplica, 1 worker uvicorn). El
# almacenamiento no cambia: en AKS el data_store es el de la imagen, así que un
# reinicio del pod vuelve a esos datos. Con ``INGEST_ON_START=1`` el backend
# lanza una carga full en segundo plano al arrancar.
# """


import asyncio
import contextvars
import json
import queue
import logging
import os
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from orchestrator import runtime as debug_timing
from orchestrator.catalog.ingest_series import load_catalog, run_sync
from orchestrator.catalog.sync import FREQUENCIES, GROUPS, group_summary, select_cuadros
from orchestrator.graph.nodes.data import _DATA_STORE_DIR

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CATALOG_PATH = _PROJECT_ROOT / "orchestrator" / "catalog" / "catalog.json"
_MAX_JOBS = 20
_HISTORY_MAX_DEFAULT = 200

_security = HTTPBasic(auto_error=False)

_JOBS: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_JOBS_LOCK = threading.Lock()
_running_job_id: Optional[str] = None


# ── Auth ───────────────────────────────────────────────────────────────


def admin_auth_enabled() -> bool:
    """Login del panel /sync. Default: apagado (acceso directo, como en producción; la protección va en la red
    o el ingress). ``ADMIN_AUTH_ENABLED=1`` vuelve a exigir ADMIN_SYNC_USER / ADMIN_SYNC_PASS."""
    return os.getenv("ADMIN_AUTH_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def require_admin(credentials: Optional[HTTPBasicCredentials] = Depends(_security)) -> str:
    if not admin_auth_enabled():
        # Acceso directo: si el navegador envía credenciales (sesión antigua) se registra ese usuario.
        return credentials.username if credentials is not None and credentials.username else "sync"
    user = os.getenv("ADMIN_SYNC_USER", "")
    password = os.getenv("ADMIN_SYNC_PASS", "")
    if not user or not password:
        raise HTTPException(
            status_code=503,
            detail="Panel de sincronización deshabilitado: definir ADMIN_SYNC_USER y ADMIN_SYNC_PASS.",
        )
    # Sin header WWW-Authenticate para que el navegador no abra su diálogo nativo:
    # el login lo maneja la página /sync.
    if credentials is None:
        raise HTTPException(status_code=401, detail="Credenciales requeridas.")
    user_ok = secrets.compare_digest(credentials.username.encode("utf-8"), user.encode("utf-8"))
    pass_ok = secrets.compare_digest(credentials.password.encode("utf-8"), password.encode("utf-8"))
    if not (user_ok and pass_ok):
        raise HTTPException(status_code=401, detail="Credenciales inválidas.")
    return credentials.username


# ── Modelos ────────────────────────────────────────────────────────────


class SyncRequest(BaseModel):
    mode: Literal["full", "segmentada"]
    groups: List[str] = Field(default_factory=list)
    freqs: List[str] = Field(default_factory=list)
    workers: Optional[int] = Field(default=None, ge=1, le=16)
    dry_run: bool = False
    # PLAN_SYNC_BDE: ritmo (solicitudes/s), descarga completa sin sonda y tope de solicitudes de esta ejecución.
    rps: Optional[float] = Field(default=None, ge=0.5, le=10)
    force_full: bool = False
    max_requests: Optional[int] = Field(default=None, ge=10, le=5000)


class DebugQueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class DebugChatMessage(BaseModel):
    role: str
    content: str


class DebugChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: Optional[str] = None
    conversation_history: List[DebugChatMessage] = Field(default_factory=list)


class MaintenanceRequest(BaseModel):
    enabled: bool
    message: Optional[str] = Field(default=None, max_length=500)


class CalendarSaveRequest(BaseModel):
    entradas: List[Dict[str, Any]] = Field(default_factory=list)


class CalendarUploadRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    content_b64: str = Field(min_length=1, max_length=8_000_000)
    reemplazar: bool = True


class RagUploadRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    content_b64: str = Field(min_length=1, max_length=15_000_000)
    doc_id: Optional[str] = Field(default=None, max_length=64)
    docname: str = Field(min_length=1, max_length=200)
    link: str = Field(default="", max_length=500)
    topic: str = Field(default="metodologia", max_length=40)
    version: Optional[str] = Field(default=None, max_length=40)
    tags: List[str] = Field(default_factory=list)


class RagTestRequest(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    scope: Literal["prod", "staging", "combined"] = "combined"


class RagValidateRequest(BaseModel):
    extra_questions: List[str] = Field(default_factory=list, max_length=10)


class RagPublishRequest(BaseModel):
    force: bool = False


class RagRestoreRequest(BaseModel):
    batch: Optional[str] = None


class ClassifierSettingsRequest(BaseModel):
    # Campos parciales: sólo se actualiza lo que viene.
    hybrid: Optional[bool] = None
    timeout_enabled: Optional[bool] = None
    timeout_s: Optional[float] = Field(default=None, ge=2, le=60)


class ClassifierTestRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class DebugReportItem(BaseModel):
    question: str = ""
    answer: str = ""
    error: Optional[str] = None
    summary: Optional[Dict[str, Any]] = None


class DebugReportRequest(BaseModel):
    session_id: str = Field(default="", max_length=200)
    items: List[DebugReportItem] = Field(default_factory=list, max_length=200)


class BdeCredentialsRequest(BaseModel):
    user: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=1, max_length=128)


class BdeTestRequest(BaseModel):
    user: Optional[str] = Field(default=None, max_length=120)
    password: Optional[str] = Field(default=None, max_length=128)
    series: Optional[str] = Field(default=None, max_length=80)
    firstdate: Optional[str] = Field(default=None, max_length=10)
    lastdate: Optional[str] = Field(default=None, max_length=10)


# ── Jobs de sync ───────────────────────────────────────────────────────


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _data_store_writable() -> bool:
    return _DATA_STORE_DIR.is_dir() and os.access(_DATA_STORE_DIR, os.W_OK)


def _public_job(job: Dict[str, Any], *, detail: bool = True) -> Dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    if job["status"] == "corriendo":
        out["elapsed_s"] = round(time.perf_counter() - job["_t0"], 1)
    if not detail and out.get("report"):
        out["report"] = {k: v for k, v in out["report"].items() if k not in ("cuadros", "errores")}
    return out


def _on_progress(job: Dict[str, Any], event: Dict[str, Any]) -> None:
    with _JOBS_LOCK:
        progress = dict(event)
        elapsed = time.perf_counter() - job["_t0"]
        done, total = progress.get("done") or 0, progress.get("total") or 0
        if progress.get("phase") == "fetch":
            # ETA solo con la fase de descarga, que domina el tiempo total.
            phase_t0 = job.setdefault("_fetch_t0", time.perf_counter())
            rate = done / max(time.perf_counter() - phase_t0, 1e-6)
            progress["eta_s"] = round((total - done) / rate, 1) if done and rate > 0 else None
        progress["elapsed_s"] = round(elapsed, 1)
        job["progress"] = progress


# ── Historial persistente ──────────────────────────────────────────────
#
# Cada job terminado se agrega como una línea JSON. Vive en un subdirectorio
# del data_store (mismo volumen, sobrevive reinicios) para que el glob
# ``*.json`` del data node no lo lea. Si no se puede escribir (data_store de
# solo lectura en AKS), el historial queda solo en memoria (_JOBS).


def _history_path() -> Path:
    custom = os.getenv("SYNC_HISTORY_PATH", "").strip()
    return Path(custom) if custom else _DATA_STORE_DIR / "_admin" / "sync_history.jsonl"


def _history_max() -> int:
    try:
        return max(1, int(os.getenv("SYNC_HISTORY_MAX", str(_HISTORY_MAX_DEFAULT))))
    except ValueError:
        return _HISTORY_MAX_DEFAULT


def _read_history_lines(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    records: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # línea corrupta (p. ej. escritura cortada): se ignora
            if isinstance(record, dict) and record.get("id"):
                records.append(record)
    return records


def _bde_day_status() -> Dict[str, Any]:
    try:
        from orchestrator.api.bde_client import day_status

        return day_status()
    except Exception:  # noqa: BLE001
        return {}


def scrub_history_credentials() -> int:
    """Enmascara usuario/clave BDE ya guardados en el historial (errores de requests traían la URL completa).

    Pasada única e idempotente al arrancar. Devuelve cuántas líneas se corrigieron.
    """
    from orchestrator.api.bde_client import mask

    path = _history_path()
    if not path.is_file():
        return 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        fixed = [mask(line) for line in lines]
        changed = sum(1 for a, b in zip(lines, fixed) if a != b)
        if changed:
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text("\n".join(fixed) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            logger.warning("[ADMIN_SYNC] historial: credenciales enmascaradas en %d líneas", changed)
        return changed
    except OSError:
        logger.warning("[ADMIN_SYNC] no se pudo limpiar el historial %s", path, exc_info=True)
        return 0


def _append_history(public_job: Dict[str, Any]) -> None:
    """Agrega el job al historial en disco y lo recorta. Llamar con _JOBS_LOCK tomado."""
    path = _history_path()
    if not os.getenv("SYNC_HISTORY_PATH", "").strip() and not _DATA_STORE_DIR.is_dir():
        return  # sin data_store no se crea uno solo para el historial
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        records = _read_history_lines(path)
        records.append(public_job)
        records = records[-_history_max():]
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for record in records:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except OSError:
        logger.warning("[ADMIN_SYNC] No se pudo guardar el historial en %s; queda solo en memoria", path,
                       exc_info=True)


def _summary_job(job: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(job)
    if out.get("report"):
        out["report"] = {k: v for k, v in out["report"].items() if k not in ("cuadros", "errores")}
    return out


def read_history(limit: int = 50) -> List[Dict[str, Any]]:
    """Jobs del más reciente al más antiguo: disco + los de memoria que aún no están en disco."""
    try:
        on_disk = _read_history_lines(_history_path())
    except OSError:
        logger.warning("[ADMIN_SYNC] No se pudo leer el historial", exc_info=True)
        on_disk = []
    by_id: "OrderedDict[str, Dict[str, Any]]" = OrderedDict((r["id"], r) for r in on_disk)
    with _JOBS_LOCK:
        for job in _JOBS.values():
            by_id[job["id"]] = _public_job(job)  # memoria manda (incluye el job en curso)
    jobs = sorted(by_id.values(), key=lambda j: j.get("started_at") or "", reverse=True)
    return [_summary_job(j) for j in jobs[:limit]]


def find_history_job(job_id: str) -> Optional[Dict[str, Any]]:
    try:
        for record in reversed(_read_history_lines(_history_path())):
            if record.get("id") == job_id:
                return record
    except OSError:
        logger.warning("[ADMIN_SYNC] No se pudo leer el historial", exc_info=True)
    return None


def _post_sync_checks() -> Dict[str, Any]:
    """Tras un sync real: valida el data_store y, si está sano, reescribe el manifest."""
    from orchestrator.catalog.sync import validate_data_store, write_manifest

    try:
        errors = validate_data_store(_DATA_STORE_DIR)
    except Exception:  # noqa: BLE001 — la validación nunca hace fallar el job
        logger.warning("[ADMIN_SYNC] No se pudo validar el data_store", exc_info=True)
        return {"validation_errors": None, "manifest_written": False}
    written = False
    if not errors:
        try:
            write_manifest(_DATA_STORE_DIR)
            written = True
        except OSError:
            logger.warning("[ADMIN_SYNC] No se pudo escribir el manifest", exc_info=True)
    else:
        logger.warning("[ADMIN_SYNC] data_store con %d errores de validación; manifest no actualizado. Ej: %s",
                       len(errors), errors[:3])
    return {"validation_errors": len(errors), "validation_examples": errors[:10], "manifest_written": written}


def _run_job(job: Dict[str, Any]) -> None:
    global _running_job_id
    try:
        report = run_sync(
            str(_CATALOG_PATH),
            str(_DATA_STORE_DIR),
            groups=job["groups"] or None,
            freqs=job["freqs"] or None,
            workers=job["workers"],
            on_progress=lambda ev: _on_progress(job, ev),
            dry_run=job["dry_run"],
            rps=job.get("rps"),
            force_full=bool(job.get("force_full")),
            max_requests=job.get("max_requests"),
        )
        if not job["dry_run"]:
            report.update(_post_sync_checks())
        with _JOBS_LOCK:
            job["report"] = report
            failed = report["series_error"] > 0
            job["status"] = "con_errores" if failed else "ok"
    except Exception as exc:  # noqa: BLE001 — se reporta al panel
        logger.exception("[ADMIN_SYNC] job %s falló", job["id"])
        with _JOBS_LOCK:
            job["status"] = "error"
            from orchestrator.api.bde_client import mask

            job["error"] = mask(str(exc))[:500]
    finally:
        with _JOBS_LOCK:
            job["finished_at"] = _utc_now()
            job["elapsed_s"] = round(time.perf_counter() - job["_t0"], 1)
            _running_job_id = None
            _append_history(_public_job(job))
        logger.info("[ADMIN_SYNC] job %s terminó: %s en %.1fs", job["id"], job["status"], job["elapsed_s"])


def start_sync_job(
    mode: str,
    groups: Optional[List[str]] = None,
    freqs: Optional[List[str]] = None,
    workers: Optional[int] = None,
    trigger: str = "panel",
    user: Optional[str] = None,
    dry_run: bool = False,
    rps: Optional[float] = None,
    force_full: bool = False,
    max_requests: Optional[int] = None,
) -> Dict[str, Any]:
    """Crea y lanza un job de sync en un thread. Lanza RuntimeError si ya hay uno corriendo."""
    global _running_job_id
    groups = [] if mode == "full" else [g.strip().lower() for g in (groups or []) if g.strip()]
    freqs = [] if mode == "full" else [f.strip().upper() for f in (freqs or []) if f.strip()]
    workers = workers or int(os.getenv("SYNC_WORKERS", "3"))

    with _JOBS_LOCK:
        if _running_job_id is not None:
            raise RuntimeError(f"Ya hay una sincronización en curso ({_running_job_id}).")
        job: Dict[str, Any] = {
            "id": uuid.uuid4().hex[:12],
            "mode": mode,
            "groups": groups,
            "freqs": freqs,
            "workers": workers,
            "dry_run": bool(dry_run),
            "rps": rps,
            "force_full": bool(force_full),
            "max_requests": max_requests,
            "trigger": trigger,
            "user": user,
            "status": "corriendo",
            "started_at": _utc_now(),
            "finished_at": None,
            "elapsed_s": 0.0,
            "progress": {"phase": "inicio", "done": 0, "total": 0},
            "report": None,
            "error": None,
            "_t0": time.perf_counter(),
        }
        _JOBS[job["id"]] = job
        while len(_JOBS) > _MAX_JOBS:
            _JOBS.popitem(last=False)
        _running_job_id = job["id"]

    threading.Thread(target=_run_job, args=(job,), name=f"sync-{job['id']}", daemon=True).start()
    logger.info("[ADMIN_SYNC] job %s iniciado: mode=%s groups=%s freqs=%s workers=%s dry_run=%s trigger=%s",
                job["id"], mode, groups, freqs, workers, dry_run, trigger)
    return job


def maybe_start_ingest_on_start() -> None:
    """Si ``INGEST_ON_START`` está activo, lanza una carga full en segundo plano."""
    from config import INGEST_ON_START

    if not INGEST_ON_START:
        return
    if not _data_store_writable():
        logger.warning("[ADMIN_SYNC] INGEST_ON_START activo pero data_store no es escribible: %s", _DATA_STORE_DIR)
        return
    try:
        start_sync_job("full", trigger="inicio")
    except RuntimeError as exc:
        logger.info("[ADMIN_SYNC] INGEST_ON_START omitido: %s", exc)


# ── Credenciales de la API BDE (SieteRestWS) ───────────────────────────
#
# El panel permite cambiar el usuario (correo) y la clave de la API BDE sin
# editar .env ni secrets. Se guardan en un archivo local del subdirectorio
# _admin del data_store (ignorado por git y por .dockerignore) y se aplican al
# entorno del proceso: BDEClient lee BDE_USER/BDE_PASS en cada llamada, así que
# el sync siguiente ya usa las nuevas sin reiniciar. Si el archivo no existe
# (o el pod se reinicia sin volumen) rigen las variables de entorno.

_BDE_ENV_KEYS = ("BDE_USER", "BDE_PASS", "BCCH_USER", "BCCH_PASS")
# Snapshot al importar (después de load_dotenv en backend/main.py): valores por defecto para "Restablecer".
_ENV_DEFAULTS: Dict[str, str] = {k: os.getenv(k, "") for k in _BDE_ENV_KEYS}
_BDE_LOCK = threading.Lock()
_BDE_BASE_URL_DEFAULT = "https://si3.bcentral.cl/SieteRestWS/SieteRestWS.ashx"
# Consulta de prueba por defecto: IMACEC empalmado, dic-2025 a feb-2026 (devuelve 3 observaciones).
_BDE_TEST_SERIES_DEFAULT = "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M"
_BDE_TEST_FIRSTDATE_DEFAULT = "2025-12-01"
_BDE_TEST_LASTDATE_DEFAULT = "2026-02-01"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SERIES_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")


def _bde_credentials_path() -> Path:
    custom = os.getenv("BDE_CREDENTIALS_PATH", "").strip()
    return Path(custom) if custom else _DATA_STORE_DIR / "_admin" / "bde_credentials.json"


def _mask_user(user: str) -> str:
    """Enmascara el correo para mostrarlo: 'us***@dominio.cl'."""
    user = user or ""
    if not user:
        return ""
    local, at, domain = user.partition("@")
    return f"{local[:2]}***{at}{domain}" if at else f"{user[:2]}***"


def _bde_storage_writable() -> bool:
    """True si el archivo de credenciales se puede escribir (directorio existente o creable)."""
    parent = _bde_credentials_path().parent
    target = parent if parent.exists() else parent.parent
    return target.is_dir() and os.access(target, os.W_OK)


def _read_bde_file() -> Optional[Dict[str, Any]]:
    path = _bde_credentials_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("[ADMIN_SYNC] %s ilegible; se usan las credenciales BDE del entorno", path.name)
        return None
    if isinstance(data, dict) and data.get("user") and data.get("pass"):
        return data
    return None


def _write_bde_file(data: Dict[str, Any]) -> bool:
    """Escritura atómica con permisos 600. Retorna False si no se pudo (queda sólo en memoria)."""
    path = _bde_credentials_path()
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
        return True
    except OSError:
        logger.warning("[ADMIN_SYNC] No se pudo guardar %s; las credenciales BDE quedan sólo en memoria", path.name)
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def _apply_bde_credentials(user: str, password: str) -> None:
    """Aplica las credenciales al entorno del proceso (y a las constantes de config, por consistencia)."""
    for key in ("BDE_USER", "BCCH_USER"):
        os.environ[key] = user
    for key in ("BDE_PASS", "BCCH_PASS"):
        os.environ[key] = password
    try:
        import config

        for key in _BDE_ENV_KEYS:
            if hasattr(config, key):
                setattr(config, key, os.environ[key])
    except Exception:  # noqa: BLE001 — config es opcional para el sync
        pass


def _restore_env_defaults() -> None:
    for key, value in _ENV_DEFAULTS.items():
        if value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)
    try:
        import config

        for key in _BDE_ENV_KEYS:
            if hasattr(config, key):
                setattr(config, key, os.environ.get(key, ""))
    except Exception:  # noqa: BLE001
        pass


def load_bde_credentials_on_start() -> None:
    """Si el panel guardó credenciales BDE, se aplican al arrancar."""
    stored = _read_bde_file()
    if stored:
        with _BDE_LOCK:
            _apply_bde_credentials(stored["user"], stored["pass"])
        logger.info("[ADMIN_SYNC] Credenciales BDE cargadas desde el panel (usuario %s)", _mask_user(stored["user"]))


def _current_bde_user() -> str:
    return os.getenv("BDE_USER", "") or os.getenv("BCCH_USER", "")


def _current_bde_pass() -> str:
    return os.getenv("BDE_PASS", "") or os.getenv("BCCH_PASS", "")


def bde_credentials_info() -> Dict[str, Any]:
    stored = _read_bde_file()
    user = _current_bde_user()
    from_panel = bool(stored and stored.get("user") == user)
    return {
        "usuario": _mask_user(user),
        "origen": "panel" if from_panel else "entorno",
        "clave_configurada": bool(_current_bde_pass()),
        "updated_at": stored.get("updated_at") if from_panel and stored else None,
        "updated_by": stored.get("updated_by") if from_panel and stored else None,
        "persistente": _bde_storage_writable(),
        "consulta_prueba": {
            "series": os.getenv("BDE_TEST_SERIES", _BDE_TEST_SERIES_DEFAULT),
            "firstdate": os.getenv("BDE_TEST_FIRSTDATE", _BDE_TEST_FIRSTDATE_DEFAULT),
            "lastdate": os.getenv("BDE_TEST_LASTDATE", _BDE_TEST_LASTDATE_DEFAULT),
        },
    }


def probe_bde_connection(
    user: Optional[str] = None,
    password: Optional[str] = None,
    series: Optional[str] = None,
    firstdate: Optional[str] = None,
    lastdate: Optional[str] = None,
) -> Dict[str, Any]:
    """Ejecuta GetSeries contra la API BDE. Nunca devuelve ni loguea la clave.

    ``ok`` es True sólo si la API acepta las credenciales (Codigo 0) y la consulta
    devuelve observaciones.
    """
    from urllib.parse import urlencode

    from orchestrator.api.bde_client import _get_session, _mask_credentials

    origin = "formulario" if (user or password) else ("panel" if bde_credentials_info()["origen"] == "panel" else "entorno")
    u = (user or "").strip() or _current_bde_user()
    p = password or _current_bde_pass()
    series = (series or "").strip() or os.getenv("BDE_TEST_SERIES", _BDE_TEST_SERIES_DEFAULT)
    firstdate = (firstdate or "").strip() or os.getenv("BDE_TEST_FIRSTDATE", _BDE_TEST_FIRSTDATE_DEFAULT)
    lastdate = (lastdate or "").strip() or os.getenv("BDE_TEST_LASTDATE", _BDE_TEST_LASTDATE_DEFAULT)
    base_url = os.getenv("BDE_BASE_URL", _BDE_BASE_URL_DEFAULT)
    params = {"user": u, "pass": p, "firstdate": firstdate, "lastdate": lastdate,
              "timeseries": series, "function": "GetSeries"}
    result: Dict[str, Any] = {
        "ok": False,
        "codigo": None,
        "descripcion": "",
        "sin_datos": False,
        "serie": None,
        "obs": [],
        "latencia_ms": None,
        "usuario": _mask_user(u),
        "origen": origin,
        "consulta": {"series": series, "firstdate": firstdate, "lastdate": lastdate},
        "url": _mask_credentials(f"{base_url}?{urlencode(params)}"),
        "error": None,
    }
    if not u or not p:
        result["error"] = "No hay usuario o clave BDE configurados."
        return result
    t0 = time.perf_counter()
    try:
        resp = _get_session().get(base_url, params=params, timeout=int(os.getenv("BDE_TIMEOUT_SEC", "15")))
        result["latencia_ms"] = round((time.perf_counter() - t0) * 1000)
        resp.raise_for_status()
        data = resp.json() if resp.text.strip() else {}
    except Exception as exc:  # noqa: BLE001 — se informa al panel
        result["latencia_ms"] = result["latencia_ms"] or round((time.perf_counter() - t0) * 1000)
        result["error"] = _mask_credentials(f"No se pudo consultar la API BDE: {exc}")[:300]
        return result
    if not isinstance(data, dict):
        result["error"] = "Respuesta inesperada de la API BDE."
        return result
    series_payload = data.get("Series") if isinstance(data.get("Series"), dict) else {}
    obs = series_payload.get("Obs") or []
    result["codigo"] = data.get("Codigo")
    result["descripcion"] = str(data.get("Descripcion") or "")
    if series_payload.get("seriesId") or series_payload.get("descripEsp"):
        result["serie"] = {"id": series_payload.get("seriesId"), "nombre": series_payload.get("descripEsp")}
    result["obs"] = [
        {"periodo": o.get("indexDateString"), "valor": o.get("value"), "estado": o.get("statusCode")}
        for o in obs[-24:] if isinstance(o, dict)
    ]
    result["ok"] = result["codigo"] == 0 and bool(result["obs"])
    result["sin_datos"] = result["codigo"] == 0 and not result["obs"]
    return result


def _bde_preflight() -> Optional[str]:
    """Antes de un sync real: si la API rechaza las credenciales, retorna el motivo.

    Sólo bloquea cuando la API respondió con Codigo != 0 (p. ej. -5, usuario o
    clave inválidos). Un error de red no bloquea: el sync lo reporta por serie.
    """
    res = probe_bde_connection()
    if res.get("codigo") not in (None, 0):
        return (f"Credenciales de la API BDE rechazadas (Codigo {res['codigo']}: {res.get('descripcion', '')}). "
                "Corrígelas en la pestaña 'Credenciales API BDE' antes de sincronizar.")
    if res.get("codigo") is None and res.get("error", "").startswith("No hay usuario"):
        return "No hay credenciales de la API BDE configuradas. Defínelas en la pestaña 'Credenciales API BDE'."
    return None


# ── Modo mantención ────────────────────────────────────────────────────

_MAINTENANCE_KEY = "pibot:maintenance"
_MAINTENANCE_DEFAULT_MSG = "PIBot está en mantención. Vuelve a intentarlo en unos minutos."
_MAINTENANCE_CACHE_S = 5.0

_MAINTENANCE_LOCK = threading.Lock()
_maintenance: Dict[str, Any] = {
    "enabled": os.getenv("MAINTENANCE_MODE", "0").strip().lower() in ("1", "true", "yes", "on"),
    "message": _MAINTENANCE_DEFAULT_MSG,
    "since": None,
    "by": None,
}
_maintenance_checked_at: float = 0.0


_REDIS_LOCK = threading.Lock()
_REDIS_RETRY_S = 30.0
_redis_client: Any = None
_redis_failed_at: float = 0.0


def _redis() -> Any:
    """Cliente Redis para el modo mantención; None si no hay Redis.

    Usa ``REDIS_URL`` directo (no depende de ``USE_REDIS_CACHE``, que solo
    controla la caché de series). Si falla, reintenta cada 30 s.
    """
    global _redis_client, _redis_failed_at
    with _REDIS_LOCK:
        if _redis_client is not None:
            return _redis_client
        if time.monotonic() - _redis_failed_at < _REDIS_RETRY_S:
            return None
        url = os.getenv("REDIS_URL", "").strip()
        if not url:
            _redis_failed_at = time.monotonic()
            return None
        try:
            import redis

            client = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=1, socket_timeout=2)
            client.ping()
            _redis_client = client
            return client
        except Exception:  # noqa: BLE001
            _redis_failed_at = time.monotonic()
            logger.warning("[ADMIN_SYNC] Redis no disponible para el modo mantención; se usa memoria", exc_info=True)
            return None


def get_maintenance(force: bool = False) -> Dict[str, Any]:
    """Estado de mantención. Lee Redis como máximo cada pocos segundos."""
    global _maintenance_checked_at
    with _MAINTENANCE_LOCK:
        if not force and time.monotonic() - _maintenance_checked_at < _MAINTENANCE_CACHE_S:
            return dict(_maintenance)
    client = _redis()
    stored: Optional[Dict[str, Any]] = None
    if client is not None:
        try:
            raw = client.get(_MAINTENANCE_KEY)
            stored = json.loads(raw) if raw else None
        except Exception:  # noqa: BLE001
            logger.warning("[ADMIN_SYNC] No se pudo leer el modo mantención desde Redis", exc_info=True)
    with _MAINTENANCE_LOCK:
        if isinstance(stored, dict):
            _maintenance.update({k: stored.get(k) for k in ("enabled", "message", "since", "by")})
            _maintenance["enabled"] = bool(_maintenance["enabled"])
            _maintenance["message"] = _maintenance["message"] or _MAINTENANCE_DEFAULT_MSG
        _maintenance_checked_at = time.monotonic()
        return dict(_maintenance)


def set_maintenance(enabled: bool, message: Optional[str] = None, user: Optional[str] = None) -> Dict[str, Any]:
    global _maintenance_checked_at
    with _MAINTENANCE_LOCK:
        _maintenance.update({
            "enabled": bool(enabled),
            "message": (message or "").strip() or _MAINTENANCE_DEFAULT_MSG,
            "since": _utc_now(),
            "by": user,
        })
        _maintenance_checked_at = time.monotonic()
        state = dict(_maintenance)
    client = _redis()
    state["persistido"] = False
    if client is not None:
        try:
            client.set(_MAINTENANCE_KEY, json.dumps({k: state[k] for k in ("enabled", "message", "since", "by")}))
            state["persistido"] = True
        except Exception:  # noqa: BLE001
            logger.warning("[ADMIN_SYNC] No se pudo guardar el modo mantención en Redis", exc_info=True)
    logger.info("[ADMIN_SYNC] modo mantención=%s por %s (persistido=%s)", enabled, user, state["persistido"])
    return state


# ── Debug ──────────────────────────────────────────────────────────────


def _jsonable(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, default=str, ensure_ascii=False))
    except Exception:
        return str(value)


_FOLLOWUP_START = "##FOLLOWUP_START"
_FOLLOWUP_END = "##FOLLOWUP_END"


def _split_followups(text: str) -> "tuple[str, List[str]]":
    """Separa el bloque ##FOLLOWUP que agrega el nodo memory del resto del texto."""
    if not text or _FOLLOWUP_START not in text:
        return text or "", []
    head, _, rest = text.partition(_FOLLOWUP_START)
    block = rest.split(_FOLLOWUP_END, 1)[0]
    suggestions = []
    for line in block.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().startswith("suggestion_") and value.strip():
            suggestions.append(value.strip())
    return head.rstrip(), suggestions


class _DebugRun:
    """Acumula los eventos de ``graph.stream`` para el modo debug.

    Los nodos corren en secuencia: el delta entre dos updates es la duración del
    nodo que acaba de terminar.
    """

    def __init__(self, session_id: str, question: str, collector: debug_timing.TimingCollector) -> None:
        self.session_id = session_id
        self.question = question
        self.collector = collector
        self.t0 = time.perf_counter()
        self.prev = self.t0
        self.first_chunk_ms: Optional[float] = None
        self.nodes: List[Dict[str, Any]] = []
        self.chunks: List[str] = []
        self.route: Optional[str] = None
        self.intent_info: Any = None
        self.intent: Any = None
        self.entities: Any = None
        self.node_output: Optional[str] = None
        self.suggestions: List[str] = []
        self.hybrid: Optional[Dict[str, Any]] = None
        self.stages: List[Dict[str, Any]] = []
        self.rag_trace: Optional[Dict[str, Any]] = None

    def on_event(self, mode: str, event: Any) -> List[Dict[str, Any]]:
        """Procesa un evento y retorna los mensajes SSE a emitir."""
        now = time.perf_counter()
        out: List[Dict[str, Any]] = []
        if mode == "custom":
            if isinstance(event, dict) and isinstance(event.get("ui_event"), dict):
                # Pasos de tools / gráficos (UI_EVENTS_ENABLED): se reenvían tal cual.
                ui = dict(event["ui_event"])
                ui["type"] = ui.get("type") or "ui"
                if ui["type"] == "sources":
                    self.rag_trace = {k: v for k, v in ui.items() if k != "type"}
                if ui["type"] == "stage" and ui.get("status") == "end":
                    self.stages.append({k: ui.get(k) for k in ("key", "title", "ok", "ms")})
                out.append(ui)
                return out
            chunk = event.get("stream_chunks", "") if isinstance(event, dict) else str(event or "")
            if chunk:
                if self.first_chunk_ms is None:
                    self.first_chunk_ms = round((now - self.t0) * 1000.0, 1)
                self.chunks.append(chunk)
                out.append({"type": "chunk", "content": chunk})
        elif mode == "updates" and isinstance(event, dict):
            for node_name, update in event.items():
                node = {
                    "name": node_name,
                    "ms": round((now - self.prev) * 1000.0, 1),
                    "start_ms": round((self.prev - self.t0) * 1000.0, 1),
                }
                self.nodes.append(node)
                self.prev = now
                out.append({"type": "debug_node", **node})
                if not isinstance(update, dict):
                    continue
                self.route = update.get("route_decision") or self.route
                if isinstance(update.get("hybrid"), dict):
                    self.hybrid = _jsonable(update.get("hybrid"))
                if update.get("intent_info") is not None:
                    self.intent_info = _jsonable(update.get("intent_info"))
                if update.get("intent") is not None:
                    self.intent = _jsonable(update.get("intent"))
                if update.get("entities") is not None:
                    self.entities = _jsonable(update.get("entities"))
                output = update.get("output")
                if not output:
                    continue
                text, suggestions = _split_followups(output)
                if suggestions:
                    self.suggestions = suggestions
                # Igual que /api/chat: si el nodo no hizo streaming, su output es la respuesta.
                if not self.chunks and self.node_output is None and text:
                    self.node_output = text
                    out.append({"type": "chunk", "content": text})
        return out

    @property
    def answer(self) -> str:
        return "".join(self.chunks) or self.node_output or ""

    def summary(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "question": self.question,
            "route": self.route,
            "intent_info": self.intent_info,
            "intent": self.intent,
            "entities": self.entities,
            "total_ms": round((time.perf_counter() - self.t0) * 1000.0, 1),
            "first_chunk_ms": self.first_chunk_ms,
            "nodes": self.nodes,
            "phases": self.collector.snapshot(),
            "notes": _jsonable(self.collector.notes_snapshot()),
            "suggestions": self.suggestions,
            "hybrid": self.hybrid,
            "stages": self.stages,
            "rag_trace": self.rag_trace,
        }


def _run_debug_query(graph: Any, question: str) -> Dict[str, Any]:
    session_id = f"debug-{uuid.uuid4().hex[:12]}"
    input_state = {"question": question, "session_id": session_id, "conversation_history": [], "context": {}}
    config = {"configurable": {"thread_id": session_id}}

    run = _DebugRun(session_id, question, debug_timing.start())
    for mode, event in graph.stream(input_state, config=config, stream_mode=["custom", "updates"]):
        run.on_event(mode, event)
    return {**run.summary(), "answer": run.answer}


def _sse(payload: Dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


def _debug_chat_stream(get_graph: Callable[[], Any], req: DebugChatRequest):
    """Generador SSE del chat de debug: mismos eventos que /api/chat + ``debug_*``."""
    session_id = req.session_id or f"debug-{uuid.uuid4().hex[:12]}"
    input_state = {
        "question": req.message,
        "session_id": session_id,
        "conversation_history": [{"role": m.role, "content": m.content} for m in req.conversation_history],
        "context": {},
    }
    config = {"configurable": {"thread_id": session_id}}

    # El grafo corre en un thread que no hereda ContextVars: el colector se crea
    # en un contexto propio y el thread ejecuta dentro de ese mismo contexto.
    ctx = contextvars.copy_context()
    collector = ctx.run(debug_timing.start)
    q: "queue.Queue[Any]" = queue.Queue()
    sentinel = object()

    def _run_graph() -> None:
        try:
            for item in get_graph().stream(input_state, config=config, stream_mode=["custom", "updates"]):
                q.put(item)
        except Exception as exc:  # noqa: BLE001 — se reporta al cliente
            q.put(("error", exc))
        finally:
            q.put(sentinel)

    async def generator():
        run = _DebugRun(session_id, req.message, collector)
        threading.Thread(target=ctx.run, args=(_run_graph,), name=f"debug-{session_id}", daemon=True).start()
        try:
            while True:
                while q.empty():
                    await asyncio.sleep(0.01)
                item = q.get_nowait()
                if item is sentinel:
                    break
                mode, event = item
                if mode == "error":
                    raise event
                for payload in run.on_event(mode, event):
                    yield _sse(payload)
            yield _sse({"type": "debug_summary", **run.summary()})
            yield _sse({"type": "done", "content": run.answer, "session_id": session_id})
        except Exception as exc:  # noqa: BLE001
            logger.exception("[ADMIN_SYNC] error en el chat de debug")
            yield _sse({"type": "debug_summary", **run.summary()})
            yield _sse({"type": "error", "content": str(exc)})

    return generator()


# ── Router ─────────────────────────────────────────────────────────────


def build_admin_router(get_graph: Callable[[], Any]) -> APIRouter:
    router = APIRouter(prefix="/api/admin", tags=["admin"])
    scrub_history_credentials()

    @router.get("/auth-mode")
    def auth_mode() -> Dict[str, Any]:
        """Sin autenticación: el front decide si muestra el login de /sync."""
        return {"auth": admin_auth_enabled()}

    # ── Documentos RAG (PLAN_RAG_SYNC): ver, cargar, validar y publicar en la base vectorial ──
    def _rag_call(fn: Callable[[], Any]) -> Any:
        from orchestrator.rag.admin import RagAdminError

        try:
            return fn()
        except RagAdminError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("[RAG_ADMIN] error")
            raise HTTPException(status_code=500, detail=f"Error en la base vectorial: {type(exc).__name__}: {exc}"[:300]) from exc

    def _rag_upload(req: RagUploadRequest):
        import base64

        meta = {"doc_id": req.doc_id or req.docname, "docname": req.docname, "link": req.link, "topic": req.topic,
                "version": req.version, "tags": req.tags}
        return req.filename, base64.b64decode(req.content_b64), meta

    @router.get("/rag/documents")
    def rag_documents(scope: str = Query("prod"), user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(lambda: {"scope": scope, "colecciones": doc_admin.collection_names(),
                                  "documentos": doc_admin.list_documents(scope)})

    @router.get("/rag/documents/{doc_id}/chunks")
    def rag_chunks(doc_id: str, scope: str = Query("prod"), limit: int = Query(20), offset: int = Query(0),
                   user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(lambda: doc_admin.document_chunks(doc_id, scope, limit, offset))

    @router.post("/rag/preview")
    def rag_preview(req: RagUploadRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        def run():
            filename, data, meta = _rag_upload(req)
            out = doc_admin.preview(filename, data, meta, actor=user)
            doc_admin.log_action(user, "vista_previa", out["meta"]["doc_id"], version=out["meta"]["version"],
                                 fragmentos=out["aceptados"], detalle={"rechazados": out["total_rechazados"],
                                                                     "advertencias": out["advertencias"]})
            return out
        return _rag_call(run)

    @router.post("/rag/stage")
    def rag_stage(req: RagUploadRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        def run():
            filename, data, meta = _rag_upload(req)
            return doc_admin.stage(filename, data, meta, actor=user)
        return _rag_call(run)

    @router.post("/rag/documents/{doc_id}/validate")
    def rag_validate(doc_id: str, req: Optional[RagValidateRequest] = None, scope: str = Query("staging"),
                     user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        def run():
            report = doc_admin.validate(doc_id, extra_questions=(req.extra_questions if req else []), scope=scope)
            doc_admin.log_action(user, "validar", doc_id, resultado=report["veredicto"],
                                 detalle={"resumen": report["resumen_consultas"], "scope": scope})
            return report
        return _rag_call(run)

    @router.post("/rag/test")
    def rag_test(req: RagTestRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        scopes = ("prod", "staging") if req.scope == "combined" else (req.scope,)
        return _rag_call(lambda: {"pregunta": req.question, "resultados": doc_admin.search(req.question, scopes, 8)})

    @router.post("/rag/documents/{doc_id}/publish")
    def rag_publish(doc_id: str, req: Optional[RagPublishRequest] = None, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(lambda: doc_admin.publish(doc_id, actor=user, force=bool(req and req.force)))

    @router.post("/rag/documents/{doc_id}/discard")
    def rag_discard(doc_id: str, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(lambda: doc_admin.discard(doc_id, actor=user))

    @router.post("/rag/documents/{doc_id}/retire")
    def rag_retire(doc_id: str, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(lambda: doc_admin.retire(doc_id, actor=user))

    @router.post("/rag/documents/{doc_id}/restore")
    def rag_restore(doc_id: str, req: Optional[RagRestoreRequest] = None, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(lambda: doc_admin.restore(doc_id, batch=(req.batch if req else None), actor=user))

    @router.get("/rag/documents/{doc_id}/export")
    def rag_export(doc_id: str, scope: str = Query("prod"), user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(lambda: doc_admin.export_document(doc_id, scope))

    @router.get("/rag/documents/{doc_id}/detail")
    def rag_detail(doc_id: str, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(lambda: doc_admin.document_detail(doc_id))

    @router.get("/rag/ranking")
    def rag_ranking(days: int = Query(30), user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin
        from orchestrator.rag import admin as retrieval_trace

        def run():
            names = {d["doc_id"]: d for d in doc_admin.list_documents("prod")}
            rows = retrieval_trace.ranking(max(1, min(days, 365)))
            for r in rows:
                d = names.get(r["doc_id"]) or {}
                r.update({"docname": d.get("docname") or r["doc_id"], "tipo_texto": d.get("tipo_texto"),
                          "citable": d.get("citable")})
            sin_uso = [{"doc_id": k, "docname": v.get("docname")} for k, v in names.items()
                       if k not in {r["doc_id"] for r in rows}]
            return {"dias": days, "ranking": rows, "sin_uso": sin_uso}
        return _rag_call(run)

    @router.get("/rag/log")
    def rag_log(doc_id: Optional[str] = Query(None), limit: int = Query(100), user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(lambda: {"eventos": doc_admin.read_log(max(1, min(limit, 500)), doc_id)})

    @router.get("/rag/vector-space")
    def rag_vector_space(user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.rag import admin as doc_admin

        return _rag_call(doc_admin.check_vector_space)

    @router.get("/health")
    def health(user: str = Depends(require_admin)) -> Dict[str, Any]:
        """Checklist de operación: OpenAI, embeddings, API BDE, data_store, base vectorial, Postgres, Redis,
        BERT, calendario y estado del servicio (PLAN_AJUSTES_4 §2.4)."""
        from backend.admin_sync import run_checks

        return run_checks()
    # Se llama una vez al montar el router (arranque del backend), antes de INGEST_ON_START.
    load_bde_credentials_on_start()

    @router.get("/sync/groups")
    def sync_groups(user: str = Depends(require_admin)) -> Dict[str, Any]:
        catalog = load_catalog(str(_CATALOG_PATH))
        n_files = len(list(_DATA_STORE_DIR.glob("*.json"))) if _DATA_STORE_DIR.is_dir() else 0
        with _JOBS_LOCK:
            running = _running_job_id
        return {
            "user": user,
            "groups": group_summary(catalog, str(_DATA_STORE_DIR)),
            "frequencies": list(FREQUENCIES),
            "data_store": {
                "archivos": n_files,
                "escribible": _data_store_writable(),
                "workers_default": int(os.getenv("SYNC_WORKERS", "3")),
            },
            "solicitudes_bde": _bde_day_status(),
            "running_job_id": running,
        }

    @router.post("/sync", status_code=202)
    def sync_start(req: SyncRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        if req.mode == "segmentada" and not req.groups and not req.freqs:
            raise HTTPException(status_code=422, detail="La carga segmentada requiere al menos un grupo o frecuencia.")
        if req.mode == "segmentada":
            try:
                selected = select_cuadros(load_catalog(str(_CATALOG_PATH)), req.groups, req.freqs)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if not selected:
                raise HTTPException(status_code=422, detail="La selección no incluye ningún cuadro.")
        # La validación (dry_run) solo lee el data_store.
        if not req.dry_run and not _data_store_writable():
            raise HTTPException(
                status_code=409,
                detail=f"El data_store no es escribible ({_DATA_STORE_DIR}). "
                       "En docker-compose el volumen no debe montarse con :ro.",
            )
        # Preflight: con credenciales BDE rechazadas cada serie fallaría con -5.
        if not req.dry_run:
            problem = _bde_preflight()
            if problem:
                raise HTTPException(status_code=409, detail=problem)
        try:
            job = start_sync_job(req.mode, req.groups, req.freqs, req.workers, trigger="panel", user=user,
                                 dry_run=req.dry_run, rps=req.rps, force_full=req.force_full,
                                 max_requests=req.max_requests)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        with _JOBS_LOCK:
            return _public_job(job)

    @router.get("/sync/jobs")
    def sync_jobs(user: str = Depends(require_admin)) -> Dict[str, Any]:
        with _JOBS_LOCK:
            jobs = [_public_job(j, detail=False) for j in reversed(_JOBS.values())]
        return {"jobs": jobs}

    @router.get("/sync/jobs/{job_id}")
    def sync_job(job_id: str, user: str = Depends(require_admin)) -> Dict[str, Any]:
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job is not None:
                return _public_job(job)
        # Job de antes del último reinicio: se busca en el historial en disco.
        record = find_history_job(job_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Job no encontrado.")
        return record

    @router.get("/sync/history")
    def sync_history(limit: int = Query(default=50, ge=1, le=500),
                     user: str = Depends(require_admin)) -> Dict[str, Any]:
        return {"jobs": read_history(limit)}

    @router.get("/manifest")
    def manifest_get(user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.catalog.sync import read_manifest

        manifest = read_manifest(_DATA_STORE_DIR)
        if manifest is None:
            raise HTTPException(status_code=404, detail="Manifest no generado aún (se crea tras un sync exitoso).")
        return manifest

    @router.get("/bde/credentials")
    def bde_credentials_get(user: str = Depends(require_admin)) -> Dict[str, Any]:
        return bde_credentials_info()

    @router.put("/bde/credentials")
    def bde_credentials_put(req: BdeCredentialsRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        new_user = req.user.strip()
        # Sólo se guardan credenciales que la API acepta y que devuelven datos.
        result = probe_bde_connection(new_user, req.password)
        if not result["ok"]:
            raise HTTPException(status_code=422, detail={
                "mensaje": "La API BDE no aceptó estas credenciales o la consulta de prueba no devolvió datos; no se guardaron.",
                "prueba": result,
            })
        with _BDE_LOCK:
            persisted = _write_bde_file({
                "user": new_user,
                "pass": req.password,
                "updated_at": _utc_now(),
                "updated_by": user,
            })
            _apply_bde_credentials(new_user, req.password)
        logger.info("[ADMIN_SYNC] Credenciales BDE actualizadas por %s (usuario %s, persistido=%s)",
                    user, _mask_user(new_user), persisted)
        return {"persistido": persisted, "prueba": result, "info": bde_credentials_info()}

    @router.delete("/bde/credentials")
    def bde_credentials_delete(user: str = Depends(require_admin)) -> Dict[str, Any]:
        with _BDE_LOCK:
            try:
                _bde_credentials_path().unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise HTTPException(status_code=500, detail="No se pudo borrar el archivo de credenciales.") from exc
            _restore_env_defaults()
        logger.info("[ADMIN_SYNC] Credenciales BDE restablecidas a las del entorno por %s", user)
        return bde_credentials_info()

    @router.post("/bde/test")
    def bde_test(req: Optional[BdeTestRequest] = None, user: str = Depends(require_admin)) -> Dict[str, Any]:
        req = req or BdeTestRequest()
        for value, label in ((req.firstdate, "firstdate"), (req.lastdate, "lastdate")):
            if value and not _DATE_RE.match(value.strip()):
                raise HTTPException(status_code=422, detail=f"{label} debe tener formato AAAA-MM-DD.")
        if req.series and not _SERIES_RE.match(req.series.strip()):
            raise HTTPException(status_code=422, detail="Código de serie inválido.")
        return probe_bde_connection(req.user, req.password, req.series, req.firstdate, req.lastdate)

    @router.get("/maintenance")
    def maintenance_get(user: str = Depends(require_admin)) -> Dict[str, Any]:
        return get_maintenance(force=True)

    @router.put("/maintenance")
    def maintenance_put(req: MaintenanceRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        return set_maintenance(req.enabled, req.message, user)

    @router.post("/debug/chat")
    def debug_chat(req: DebugChatRequest, user: str = Depends(require_admin)) -> StreamingResponse:
        # No pasa por el bloqueo de mantención: es el chat del admin.
        return StreamingResponse(
            _debug_chat_stream(get_graph, req),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    @router.post("/debug/query")
    def debug_query(req: DebugQueryRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        graph = get_graph()
        # Contexto propio: el colector de tiempos no se filtra a otras requests
        # que reutilicen el mismo thread del threadpool.
        return contextvars.copy_context().run(_run_debug_query, graph, req.question)

    # ── Clasificador de intención híbrido (interruptor en tiempo de ejecución) ──
    def _classifier_state(settings: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "hybrid": bool(settings.get("classifier_hybrid")),
            "since": settings.get("since"),
            "by": settings.get("by"),
            "persistido": settings.get("persistido"),
            "model": os.getenv("HYBRID_CLASSIFIER_MODEL") or os.getenv("OPENAI_MODEL") or "gpt-4.1",
            "timeout_enabled": bool(settings.get("classifier_timeout_enabled")),
            "timeout_s": settings.get("classifier_timeout_s"),
        }

    @router.get("/classifier")
    def classifier_get(user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.runtime import get_settings

        return _classifier_state(get_settings(force=True))

    @router.put("/classifier")
    def classifier_put(req: ClassifierSettingsRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.runtime import set_settings

        return _classifier_state(set_settings(
            classifier_hybrid=req.hybrid,
            classifier_timeout_enabled=req.timeout_enabled,
            classifier_timeout_s=req.timeout_s,
            user=user,
        ))

    @router.post("/classifier/test")
    def classifier_test(req: ClassifierTestRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        """Clasifica una pregunta con el LLM híbrido y muestra la ruta que tomaría (sin historial)."""
        from orchestrator.classifier.hybrid import classify_hybrid
        from orchestrator.classifier.hybrid import resolve_hybrid_route

        result = classify_hybrid(req.question)
        if result is None:
            raise HTTPException(status_code=502, detail="El clasificador LLM no respondió.")
        route = resolve_hybrid_route(result, has_workspace=False)
        return {
            "result": result.to_dict(),
            "route": route.to_dict() if route else None,
            "nota": "Sin historial ni workspace. Sin ruta híbrida se mantiene la decisión de BERT + reglas.",
        }

    # ── Calendario de publicaciones (JSON administrado) ──
    def _calendar_payload() -> Dict[str, Any]:
        from orchestrator.calendar import PUBLICACIONES, load, status

        return {"estado": status(), "publicaciones": PUBLICACIONES, "entradas": load(force=True)["entradas"]}

    @router.get("/calendar")
    def calendar_get(user: str = Depends(require_admin)) -> Dict[str, Any]:
        return _calendar_payload()

    @router.put("/calendar")
    def calendar_put(req: CalendarSaveRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.calendar import save

        try:
            save(req.entradas, user=user, fuente="edición en /sync")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _calendar_payload()

    @router.post("/calendar/upload")
    def calendar_upload(req: CalendarUploadRequest, user: str = Depends(require_admin)) -> Dict[str, Any]:
        import base64

        from orchestrator.calendar import load, parse_upload, save

        try:
            rows = parse_upload(req.filename, base64.b64decode(req.content_b64))
            if not req.reemplazar:
                rows = list(load(force=True)["entradas"]) + list(rows)
            save(rows, user=user, fuente=f"archivo {req.filename}")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=422, detail=f"No se pudo leer el archivo: {exc}") from exc
        return _calendar_payload()

    @router.post("/calendar/restore")
    def calendar_restore(user: str = Depends(require_admin)) -> Dict[str, Any]:
        from orchestrator.calendar import restore_previous

        try:
            restore_previous(user=user)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _calendar_payload()

    @router.get("/calendar/template")
    def calendar_template(user: str = Depends(require_admin)) -> Response:
        from orchestrator.calendar import template_csv

        return Response(content=template_csv().encode("utf-8-sig"), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="plantilla_calendario.csv"'})

    @router.post("/debug/report")
    def debug_report(req: DebugReportRequest, user: str = Depends(require_admin)) -> Response:
        if not req.items:
            raise HTTPException(status_code=422, detail="La sesión no tiene consultas para reportar.")
        content = build_debug_report_xlsx(req.session_id, [item.model_dump() for item in req.items])
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        safe_session = re.sub(r"[^A-Za-z0-9_-]", "", req.session_id)[:40] or "sesion"
        return Response(
            content=content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="pibot_debug_{safe_session}_{stamp}.xlsx"'},
        )

    return router
