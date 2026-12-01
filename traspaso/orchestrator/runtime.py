"""Settings modificables en tiempo de ejecución desde el panel /sync.

Mismo patrón que el modo mantención (``backend/admin_sync.py``): valor en memoria, copia en
Redis (``REDIS_URL``) para que sobreviva a reinicios del pod y caché de pocos segundos para no
consultar Redis en cada pregunta. Sin Redis, el valor vive en memoria hasta el reinicio.

Settings disponibles:
- ``classifier_hybrid`` (bool): clasificador de intención híbrido (BERT + LLM con tool call).
  Default: env ``CLASSIFIER_HYBRID_ENABLED`` (``0``).
- ``classifier_timeout_enabled`` (bool): limitar la espera del clasificador híbrido. Default ``False``
  (espera sin límite de negocio; sólo rige el tope técnico del SDK). Env ``HYBRID_CLASSIFIER_TIMEOUT_ENABLED``.
- ``classifier_timeout_s`` (float, 2–60): segundos de espera cuando el límite está activo. Default
  env ``HYBRID_CLASSIFIER_TIMEOUT_S`` (``8``). Si vence, se responde con BERT + reglas.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_KEY = "pibot:settings"
_CACHE_S = 5.0
_REDIS_RETRY_S = 30.0
_TRUE = {"1", "true", "yes", "on"}

_LOCK = threading.Lock()
_checked_at = 0.0
_redis_client: Any = None
_redis_failed_at = 0.0


def _defaults() -> Dict[str, Any]:
    return {
        "classifier_hybrid": os.getenv("CLASSIFIER_HYBRID_ENABLED", "0").strip().lower() in _TRUE,
        "classifier_timeout_enabled": os.getenv("HYBRID_CLASSIFIER_TIMEOUT_ENABLED", "0").strip().lower() in _TRUE,
        "classifier_timeout_s": _clamp_timeout(os.getenv("HYBRID_CLASSIFIER_TIMEOUT_S", "8")),
        "since": None,
        "by": None,
    }


_FIELDS = ("classifier_hybrid", "classifier_timeout_enabled", "classifier_timeout_s", "since", "by")
_TIMEOUT_MIN, _TIMEOUT_MAX = 2.0, 60.0


def _clamp_timeout(value: Any) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = 8.0
    return max(_TIMEOUT_MIN, min(_TIMEOUT_MAX, v))


_settings: Dict[str, Any] = _defaults()


def _redis() -> Any:
    global _redis_client, _redis_failed_at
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
        logger.warning("[RUNTIME_SETTINGS] Redis no disponible; los settings viven en memoria", exc_info=True)
        return None


def get_settings(force: bool = False) -> Dict[str, Any]:
    """Settings actuales (lee Redis como máximo cada ``_CACHE_S`` segundos)."""
    global _checked_at
    with _LOCK:
        if not force and time.monotonic() - _checked_at < _CACHE_S:
            return dict(_settings)
        client = _redis()
    stored: Optional[Dict[str, Any]] = None
    if client is not None:
        try:
            raw = client.get(_KEY)
            stored = json.loads(raw) if raw else None
        except Exception:  # noqa: BLE001
            logger.warning("[RUNTIME_SETTINGS] No se pudo leer %s", _KEY, exc_info=True)
    with _LOCK:
        if isinstance(stored, dict):
            for key in _FIELDS:
                if key in stored:
                    _settings[key] = stored[key]
            _settings["classifier_hybrid"] = bool(_settings.get("classifier_hybrid"))
            _settings["classifier_timeout_enabled"] = bool(_settings.get("classifier_timeout_enabled"))
            _settings["classifier_timeout_s"] = _clamp_timeout(_settings.get("classifier_timeout_s"))
        _checked_at = time.monotonic()
        return dict(_settings)


def set_settings(
    *,
    classifier_hybrid: Optional[bool] = None,
    classifier_timeout_enabled: Optional[bool] = None,
    classifier_timeout_s: Optional[float] = None,
    user: Optional[str] = None,
) -> Dict[str, Any]:
    """Actualiza sólo los campos entregados (los demás se conservan)."""
    global _checked_at
    get_settings(force=True)   # parte del valor vigente (Redis) para no pisar campos de otro pod
    with _LOCK:
        if classifier_hybrid is not None:
            _settings["classifier_hybrid"] = bool(classifier_hybrid)
        if classifier_timeout_enabled is not None:
            _settings["classifier_timeout_enabled"] = bool(classifier_timeout_enabled)
        if classifier_timeout_s is not None:
            _settings["classifier_timeout_s"] = _clamp_timeout(classifier_timeout_s)
        _settings["since"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _settings["by"] = user
        _checked_at = time.monotonic()
        state = dict(_settings)
        client = _redis()
    state["persistido"] = False
    if client is not None:
        try:
            client.set(_KEY, json.dumps({k: state.get(k) for k in _FIELDS}))
            state["persistido"] = True
        except Exception:  # noqa: BLE001
            logger.warning("[RUNTIME_SETTINGS] No se pudo guardar %s", _KEY, exc_info=True)
    logger.info("[RUNTIME_SETTINGS] hybrid=%s timeout_enabled=%s timeout_s=%s por %s (persistido=%s)",
                state.get("classifier_hybrid"), state.get("classifier_timeout_enabled"),
                state.get("classifier_timeout_s"), user, state["persistido"])
    return state


def classifier_timeout() -> Optional[float]:
    """Segundos de espera del clasificador híbrido, o ``None`` si no hay límite (default). Nunca lanza."""
    try:
        settings = get_settings()
        if settings.get("classifier_timeout_enabled"):
            return _clamp_timeout(settings.get("classifier_timeout_s"))
    except Exception:  # noqa: BLE001
        pass
    return None


def hybrid_classifier_enabled() -> bool:
    """True si el clasificador híbrido está activo. Nunca lanza excepción."""
    try:
        return bool(get_settings().get("classifier_hybrid"))
    except Exception:  # noqa: BLE001
        return False


def _reset_for_tests() -> None:
    """Vuelve a los defaults de entorno (sólo tests)."""
    global _checked_at, _redis_client, _redis_failed_at
    with _LOCK:
        _settings.clear()
        _settings.update(_defaults())
        _checked_at = time.monotonic()
        _redis_client = None
        _redis_failed_at = time.monotonic()


# ====================================================================================================
# Antes: orchestrator/debug_timing.py
# ====================================================================================================
# """
# debug_timing.py
# ===============
# Colector de tiempos por fase para el modo debug del panel /sync.
#
# Uso:
# collector = debug_timing.start()        # activa el colector en este contexto
# with debug_timing.phase("data.business_rules"):
# ...
# debug_timing.record("data.openai_tool_calls", 123.4)
# debug_timing.note("data.cuadro", {...})  # detalle para el panel lateral
# collector.snapshot()                    # [{"name", "ms", "start_ms"}, ...]
# collector.notes_snapshot()              # {"data.cuadro": {...}, ...}
#
# Si no hay colector activo, ``phase``/``record``/``note`` no hacen nada: en consultas
# normales el costo es despreciable. El colector vive en una ``ContextVar``,
# que LangGraph propaga a los nodos al ejecutarlos (copy_context).
# """


import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, List, Optional


class TimingCollector:
    def __init__(self) -> None:
        self._t0 = time.perf_counter()
        self._lock = threading.Lock()
        self._entries: List[Dict[str, Any]] = []
        self._notes: Dict[str, Any] = {}

    def add(self, name: str, ms: float, start: Optional[float] = None) -> None:
        start_ms = None if start is None else round((start - self._t0) * 1000.0, 1)
        with self._lock:
            self._entries.append({"name": name, "ms": round(ms, 1), "start_ms": start_ms})

    def note(self, key: str, value: Any) -> None:
        with self._lock:
            self._notes[key] = value

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._entries)

    def notes_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._notes)


_COLLECTOR: ContextVar[Optional[TimingCollector]] = ContextVar("pibot_debug_timing", default=None)


def start() -> TimingCollector:
    """Crea y activa un colector en el contexto actual."""
    collector = TimingCollector()
    _COLLECTOR.set(collector)
    return collector


def active() -> Optional[TimingCollector]:
    return _COLLECTOR.get()


@contextmanager
def phase(name: str) -> Iterator[None]:
    collector = _COLLECTOR.get()
    if collector is None:
        yield
        return
    t0 = time.perf_counter()
    try:
        yield
    finally:
        collector.add(name, (time.perf_counter() - t0) * 1000.0, start=t0)


def record(name: str, ms: float) -> None:
    collector = _COLLECTOR.get()
    if collector is not None:
        collector.add(name, ms)


def note(key: str, value: Any) -> None:
    """Guarda un detalle (cuadro, URL, series…) para el panel de debug."""
    collector = _COLLECTOR.get()
    if collector is not None:
        collector.note(key, value)


# ====================================================================================================
# Antes: orchestrator/graph/stages.py
# ====================================================================================================
# """Etapas visibles del grafo (progreso en vivo en el chat).
#
# Un solo catálogo traduce nodo / sub-ruta → título + ícono. ``with_stage`` envuelve cada nodo en
# ``build_graph()`` y emite por el canal ``custom`` (el mismo de los eventos ``tool``):
#
# {"type": "stage", "key": "classify", "title": "Entendiendo la pregunta", "icon": "classify",
# "status": "start" | "end", "ok": bool, "ms": float}
#
# Ningún nodo cambia su lógica: para mostrar un nodo o sub-ruta nueva basta una línea en ``STAGES``.
# Los nodos sin entrada (ingest, router, memory…) no se muestran. ``emit_substage`` permite pasos
# internos (p. ej. "Cargando cuadro anual") con el mismo formato.
# """

import inspect
import logging
import time
from typing import Any, Callable, Dict, Optional

from langgraph.types import StreamWriter

from orchestrator.graph.state import _emit_ui_event

logger = logging.getLogger(__name__)

# key → (título, ícono). Íconos: classify, context, search, data, docs, calendar, chart, analysis,
# layers, freq, write, help (el front los traduce a SVG en StageIcon.tsx).
STAGES: Dict[str, tuple] = {
    "classify": ("Entendiendo la pregunta", "classify"),
    "data": ("Buscando el cuadro de datos", "search"),
    "rag": ("Buscando en documentos metodológicos", "docs"),
    "general": ("Preparando la respuesta", "write"),
    "fallback": ("Preparando la respuesta", "write"),
    "scope_block": ("Revisando el alcance de la pregunta", "help"),
    # Sub-rutas del nodo híbrido
    "hybrid/data_multi": ("Preparando varias series", "layers"),
    "hybrid/data_rag": ("Buscando datos y metodología", "docs"),
    "hybrid/analysis": ("Analizando la serie", "analysis"),
    "hybrid/calendar": ("Consultando el calendario", "calendar"),
    "hybrid/history": ("Consultando la historia de la publicación", "docs"),
    "hybrid/projection": ("Consultando las proyecciones", "analysis"),
    "hybrid/clarify": ("Revisando qué falta en la pregunta", "help"),
    "hybrid/freq_unsupported": ("Validando la frecuencia", "freq"),
    "hybrid/general": ("Preparando la respuesta", "write"),
    "hybrid/identity": ("Preparando la respuesta", "help"),
    "hybrid/not_published": ("Revisando qué publica la BDE", "help"),
    "hybrid/location": ("Buscando el cuadro en la BDE", "search"),
}


def stage_key(node: str, state: Optional[Dict[str, Any]] = None) -> str:
    """Clave del catálogo para un nodo (el híbrido se resuelve por su sub-ruta)."""
    if node == "hybrid" and isinstance(state, dict):
        route = ((state.get("hybrid") or {}).get("route") or {})
        sub = route.get("sub")
        if sub:
            return f"hybrid/{sub}"
    return node


def stage_event(key: str, status: str, *, ok: Optional[bool] = None, ms: Optional[float] = None,
                title: Optional[str] = None) -> Optional[Dict[str, Any]]:
    entry = STAGES.get(key)
    if entry is None and title is None:
        return None
    event: Dict[str, Any] = {
        "type": "stage",
        "key": key,
        "title": title or entry[0],
        "icon": (entry[1] if entry else "data"),
        "status": status,
    }
    if ok is not None:
        event["ok"] = ok
    if ms is not None:
        event["ms"] = round(ms, 1)
    return event


def emit_substage(key: str, title: str, status: str, writer: Optional[StreamWriter] = None, *,
                  icon: str = "data", ok: Optional[bool] = None, ms: Optional[float] = None) -> None:
    """Paso interno de un nodo ("Cargando cuadro anual"). Nunca lanza excepción."""
    try:
        event: Dict[str, Any] = {"type": "stage", "key": key, "title": title, "icon": icon, "status": status}
        if ok is not None:
            event["ok"] = ok
        if ms is not None:
            event["ms"] = round(ms, 1)
        _emit_ui_event(event, writer)
    except Exception:  # pragma: no cover - defensivo
        pass


def _accepts_writer(fn: Callable[..., Any]) -> bool:
    try:
        return "writer" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def with_stage(node: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Envuelve un nodo: emite stage start/end (también si el nodo falla) sin tocar su lógica."""
    pass_writer = _accepts_writer(fn)

    def wrapped(state: Dict[str, Any], *, writer: Optional[StreamWriter] = None):
        key = stage_key(node, state)
        start = stage_event(key, "start")
        if start is not None:
            _emit_ui_event(start, writer)
        t0 = time.perf_counter()
        ok = True
        try:
            return fn(state, writer=writer) if pass_writer else fn(state)
        except Exception:
            ok = False
            raise
        finally:
            end = stage_event(key, "end", ok=ok, ms=(time.perf_counter() - t0) * 1000.0)
            if end is not None:
                _emit_ui_event(end, writer)

    wrapped.__name__ = getattr(fn, "__name__", node)
    wrapped.__doc__ = getattr(fn, "__doc__", None)
    return wrapped
