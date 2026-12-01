from __future__ import annotations
import json
import os
import re
import logging
import random
import threading
import time
from typing import List, Dict
from urllib.parse import urlencode
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

# Una Session por thread: reutiliza conexiones TCP/TLS entre llamadas y es
# segura para el fetch paralelo de ingest_series.run_sync.
_THREAD_LOCAL = threading.local()


def _get_session() -> requests.Session:
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        retries = Retry(
            total=int(os.getenv("BDE_MAX_RETRIES", "3")),
            backoff_factor=1.0,
            # 403/429 (bloqueo del WAF) se manejan en _fetch_raw_bde_payload con espera y freno adaptativo.
            status_forcelist=(500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
        )
        session = requests.Session()
        session.verify = _ssl_verify()
        session.mount("https://", HTTPAdapter(max_retries=retries))
        session.mount("http://", HTTPAdapter(max_retries=retries))
        _THREAD_LOCAL.session = session
    return session


def _ssl_verify() -> bool | str:
    """Respeta ``SSL_VERIFY`` (false / ruta a CA bundle) como el resto de la app (config.py)."""
    raw = os.getenv("SSL_VERIFY", "true").strip()
    if raw.lower() in {"0", "false", "no", "off"}:
        return False
    if raw.lower() in {"", "1", "true", "yes", "on"}:
        return True
    return raw


def _mask_credentials(url: str) -> str:
    """Oculta usuario y clave BDE (``user=``/``pass=``) en URLs y mensajes."""
    from orchestrator.api.bde_client import mask

    return mask(url)


class BDEClient:
    """Cliente para obtener series del BDE directamente desde la API."""

    def fetch_series(self, series_id: str, kind: str = "descarga", use_cache: bool = True) -> List[Dict]:
        """Obtiene serie directamente desde la API del BDE (con ritmo, presupuesto y caché controlados).

        Args:
            series_id: ID de la serie (e.g., "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M")
            kind: tipo de solicitud para el conteo (sonda, descarga, reintento).
            use_cache: reutiliza una descarga de los últimos ``BDE_CACHE_TTL_S`` segundos (validar → ejecutar).
        """
        from orchestrator.api import bde_client as bde_control

        if use_cache:
            cached = bde_control.cache_get(series_id)
            if cached is not None:
                bde_control.current().stats.add("cache_hits")
                return list(cached)
        bde_url = self._build_bde_url(series_id)
        logger.info(f"Fetching series from BDE API: {_mask_credentials(bde_url)}")
        bde_payload = self._fetch_raw_bde_payload(bde_url, kind=kind)
        obs = self._extract_obs(bde_payload)
        bde_control.cache_put(series_id, obs)
        return obs

    def preload_from_catalog(self, catalog_path: str) -> None:
        """Recorre el catálogo y consulta cada serie contra la API."""
        try:
            with open(catalog_path, "r", encoding="utf-8") as f:
                catalog = json.load(f)
        except Exception as e:
            logger.error(f"Could not read catalog {catalog_path}: {e}")
            return

        for entry in catalog:
            sid = entry.get("id")
            if not sid:
                continue
            try:
                self.fetch_series(sid)
            except Exception as e:
                logger.warning(f"Failed to preload series {sid}: {e}")
    
    def _build_bde_url(self, timeseries_id: str) -> str:
        """Construye URL hacia API del BDE.
        
        Args:
            timeseries_id: ID de la serie (e.g., "F032.IMC.IND.Z.Z.EP18.Z.Z.0.M")
        
        Returns:
            URL completa con parámetros
        """
        bde_user = os.getenv("BDE_USER", "")
        bde_pass = os.getenv("BDE_PASS", "")
        bde_base_url = os.getenv("BDE_BASE_URL", "https://si3.bcentral.cl/SieteRestWS/SieteRestWS.ashx")
        
        if not bde_user or not bde_pass:
            logger.warning("BDE credentials not configured. Set BDE_USER and BDE_PASS in .env")
        
        params = {
            "user": bde_user,
            "pass": bde_pass,
            "function": "GetSeries",
            "timeseries": timeseries_id
        }
        
        url = f"{bde_base_url}?{urlencode(params)}"
        return url

    def _fetch_raw_bde_payload(self, url: str, kind: str = "descarga") -> Dict:
        """Request a la API del BDE con ritmo global, presupuesto y reintento ante bloqueo (403/429).

        Las excepciones se relanzan con usuario y clave enmascarados (requests incluye la URL en el mensaje).
        """
        from orchestrator.api import bde_client as bde_control

        run = bde_control.current()
        retries = int(os.getenv("BDE_THROTTLE_RETRIES", "3"))
        bde_timeout = int(os.getenv("BDE_TIMEOUT_SEC", "15"))
        r = None
        if run.auth_failed:                           # ya rechazó las credenciales: no gastar otra solicitud
            raise bde_control.InvalidCredentials(bde_control.INVALID_CREDENTIALS_MSG)
        for attempt in range(retries + 1):
            run.budget.consume()                    # BudgetExceeded si se acabó el presupuesto
            run.limiter.acquire()
            run.stats.add("requests", kind if attempt == 0 else "reintento")
            if attempt:
                run.stats.add("retries")
            try:
                r = _get_session().get(url, timeout=bde_timeout)
            except Exception as e:  # noqa: BLE001 - red / timeout
                msg = _mask_credentials(f"{type(e).__name__}: {e}")
                logger.error(f"Failed to fetch series from BDE: {msg}")
                raise RuntimeError(msg) from None
            if r.status_code in (403, 429):
                run.stats.add("blocked")
                run.limiter.blocked()
                if attempt >= retries:
                    raise bde_control.Throttled(
                        f"Bloqueo temporal de la API BDE (HTTP {r.status_code}) tras {retries} reintentos")
                retry_after = r.headers.get("Retry-After")
                try:
                    wait = float(retry_after) if retry_after else 2.0 ** (attempt + 1)
                except ValueError:
                    wait = 2.0 ** (attempt + 1)
                time.sleep(min(wait, 60.0) * random.uniform(0.9, 1.3))
                continue
            break
        try:
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            msg = _mask_credentials(f"HTTP {r.status_code}: {e}")
            logger.error(f"Failed to fetch series from BDE: {msg}")
            raise RuntimeError(msg) from None
        run.limiter.ok()
        if not r.text.strip():
            logger.warning("BDE API returned empty response. Check credentials (BDE_USER, BDE_PASS)")
            return {}
        try:
            payload = r.json()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(_mask_credentials(f"Respuesta no JSON de la API BDE: {e}")) from None

        # La API responde HTTP 200 con Codigo != 0 ante credenciales inválidas o
        # series inexistentes: se levanta error para que no pase como serie vacía.
        if isinstance(payload, dict) and payload.get("Codigo") == bde_control.BDE_CODE_INVALID_CREDENTIALS:
            run.auth_failed = True
            raise bde_control.InvalidCredentials(bde_control.INVALID_CREDENTIALS_MSG)
        if isinstance(payload, dict) and payload.get("Codigo") not in (None, 0):
            raise RuntimeError(
                f"BDE API error {payload.get('Codigo')}: {payload.get('Descripcion', '')}"
            )
        return payload

    def _extract_obs(self, payload) -> List[Dict]:
        """Extract observations from different payload formats.
        
        Supports:
        - Local format: {"obs": [{"date": "31-12-2025", "value": 112.5}]}
        - Simple store: [{"date": "31-12-2025", "value": 112.5}]
        - BDE format: {"Series": {"Obs": [{"indexDateString": "01-01-1996", "value": "42.48"}]}}
        """
        if isinstance(payload, list):
            # Already a list of observations
            return payload
        if isinstance(payload, dict):
            # Local format: payload["obs"]
            if "obs" in payload and isinstance(payload["obs"], list):
                return payload["obs"]
            if "data" in payload and isinstance(payload["data"], list):
                return payload["data"]
            
            # BDE format: payload["Series"]["Obs"]
            if "Series" in payload and isinstance(payload["Series"], dict):
                series = payload["Series"]
                if "Obs" in series and isinstance(series["Obs"], list):
                    # Normalize BDE format to local format
                    normalized = []
                    for obs in series["Obs"]:
                        if obs.get("statusCode") == "OK":
                            # Convert "01-01-1996" to "01-01-1996" (keep as is)
                            # Convert value string to float
                            normalized.append({
                                "date": obs["indexDateString"],
                                "value": float(obs["value"])
                            })
                    return normalized
        
        logger.warning("Unexpected payload shape; returning empty list.")
        return []


# ====================================================================================================
# Antes: orchestrator/api/bde_control.py
# ====================================================================================================
# """Control de solicitudes a la API BDE (PLAN_SYNC_BDE).
#
# La API (si3.bcentral.cl, detrás de un WAF) bloquea con HTTP 403 las ráfagas: con 8 descargas en paralelo
# (~38 solicitudes/s) respondía ~170 y luego 403 al resto. Este módulo controla CUÁNTAS y A QUÉ RITMO se piden:
#
# - ``RateLimiter``: token bucket global entre threads (``BDE_MAX_RPS``, default 3/s) con freno adaptativo:
# tras ``BDE_BLOCK_STREAK`` bloqueos seguidos hace una pausa (``BDE_COOLDOWN_S``) y baja el ritmo a la mitad
# (mínimo 1/s); lo recupera de a poco tras respuestas correctas.
# - ``RequestBudget``: tope por ejecución (``BDE_MAX_REQUESTS_RUN``) y por día (``BDE_MAX_REQUESTS_DAY``), con
# contador diario en Redis o, sin Redis, en ``data_store/_admin/bde_requests.json``.
# - ``RunStats``: solicitudes, reintentos, pausas, caché y ritmo medido, para el reporte del panel.
# - ``mask``: oculta usuario y clave en cualquier texto (las excepciones de requests traen la URL completa).
# """

import json
import logging
import os
import random
import re
import sys
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def mask(text: Any) -> str:
    """Oculta ``user=`` y ``pass=`` (y el correo de la cuenta) en URLs y mensajes de error."""
    out = re.sub(r"(pass=)[^&\s]*", r"\1***", str(text or ""))
    out = re.sub(r"(user=)[^&\s]*", r"\1***", out)
    for env in ("BDE_USER", "BCCH_USER"):
        val = os.getenv(env, "").strip()
        if val:
            out = out.replace(val, "***").replace(val.replace("@", "%40"), "***")
    return out


class BudgetExceeded(RuntimeError):
    """Se alcanzó el tope de solicitudes (por ejecución o por día)."""


class Throttled(RuntimeError):
    """La API bloqueó la solicitud (403/429) y se agotaron los reintentos."""


class InvalidCredentials(RuntimeError):
    """La API rechazó usuario/clave (Codigo -5). Corta la ejecución: las demás solicitudes no se envían."""


# Codigo que devuelve la API BDE (HTTP 200) ante usuario o clave inválidos.
BDE_CODE_INVALID_CREDENTIALS = -5
INVALID_CREDENTIALS_MSG = "Credenciales BDE inválidas (Codigo -5): revisar BDE_USER/BDE_PASS"


class RateLimiter:
    def __init__(self, rps: float):
        self.base_rps = max(0.0, rps)
        self.rps = self.base_rps
        self._next = 0.0
        self._lock = threading.Lock()
        self._block_streak = 0
        self._ok_streak = 0
        self._cooldown_until = 0.0
        self.cooldowns = 0

    def acquire(self) -> None:
        if self.rps <= 0:      # 0 = sin límite (marcha atrás)
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next, self._cooldown_until)
            interval = 1.0 / self.rps
            self._next = start + interval * random.uniform(0.9, 1.15)
            wait = start - now
        if wait > 0:
            time.sleep(wait)

    def blocked(self) -> None:
        with self._lock:
            self._ok_streak = 0
            self._block_streak += 1
            if self._block_streak >= int(_f("BDE_BLOCK_STREAK", 5)) and self.rps > 0:
                self.rps = max(1.0, self.rps / 2.0)
                self._cooldown_until = time.monotonic() + _f("BDE_COOLDOWN_S", 30.0)
                self._block_streak = 0
                self.cooldowns += 1
                logger.warning("[BDE] bloqueos seguidos: pausa de %.0fs y ritmo %.2f/s",
                               _f("BDE_COOLDOWN_S", 30.0), self.rps)

    def ok(self) -> None:
        with self._lock:
            self._block_streak = 0
            self._ok_streak += 1
            if self._ok_streak >= 50 and self.rps < self.base_rps:
                self.rps = min(self.base_rps, self.rps * 1.25)
                self._ok_streak = 0


class _DayCounter:
    """Solicitudes del día: Redis (``pibot:bde:requests:<fecha>``) o archivo en data_store/_admin."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._redis: Any = None
        url = os.getenv("REDIS_URL", "").strip()
        if url:
            try:
                import redis

                client = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=1, socket_timeout=2)
                client.ping()
                self._redis = client
            except Exception:  # noqa: BLE001
                self._redis = None

    @staticmethod
    def _key() -> str:
        return f"pibot:bde:requests:{date.today().isoformat()}"

    @staticmethod
    def _path() -> Path:
        # Misma carpeta que _DATA_STORE_DIR (orchestrator/graph/nodes/data.py). No se importa el grafo: arrastra
        # rules/, que no existe en la etapa "ingest" del Dockerfile (rompía el build). Si el grafo ya está cargado
        # (backend, tests) se respeta su valor.
        data_mod = sys.modules.get("orchestrator.graph.nodes.data")
        store = getattr(data_mod, "_DATA_STORE_DIR", None) or (
            Path(__file__).resolve().parent.parent / "memory" / "data_store")
        return Path(store) / "_admin" / "bde_requests.json"

    def get(self) -> int:
        if self._redis is not None:
            try:
                return int(self._redis.get(self._key()) or 0)
            except Exception:  # noqa: BLE001
                pass
        try:
            data = json.loads(self._path().read_text(encoding="utf-8"))
            return int(data.get(date.today().isoformat(), 0))
        except Exception:  # noqa: BLE001
            return 0

    def add(self, n: int) -> None:
        if n <= 0:
            return
        if self._redis is not None:
            try:
                key = self._key()
                self._redis.incrby(key, n)
                self._redis.expire(key, 3 * 86400)
                return
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            try:
                path = self._path()
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    data = {}
                today = date.today().isoformat()
                data = {today: int(data.get(today, 0)) + n}
                path.write_text(json.dumps(data), encoding="utf-8")
            except OSError:
                logger.debug("[BDE] no se pudo guardar el contador diario", exc_info=True)


class RequestBudget:
    def __init__(self, run_max: Optional[int] = None, day_max: Optional[int] = None):
        self.run_max = int(run_max if run_max is not None else _f("BDE_MAX_REQUESTS_RUN", 1200))
        self.day_max = int(day_max if day_max is not None else _f("BDE_MAX_REQUESTS_DAY", 3000))
        self.used = 0
        self._lock = threading.Lock()
        self._day = _DayCounter()
        self._day_at_start = self._day.get()
        self._pending_day = 0

    def remaining_day(self) -> int:
        return max(0, self.day_max - self._day_at_start - self.used)

    def remaining_run(self) -> int:
        return max(0, self.run_max - self.used)

    def consume(self) -> None:
        with self._lock:
            if self.run_max > 0 and self.used >= self.run_max:
                raise BudgetExceeded(f"tope de {self.run_max} solicitudes por ejecución alcanzado")
            if self.day_max > 0 and self._day_at_start + self.used >= self.day_max:
                raise BudgetExceeded(f"tope diario de {self.day_max} solicitudes alcanzado")
            self.used += 1
            self._pending_day += 1
            flush = self._pending_day >= 20
        if flush:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            n, self._pending_day = self._pending_day, 0
        self._day.add(n)


class RunStats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests = 0
        self.retries = 0
        self.blocked = 0
        self.cache_hits = 0
        self.t0 = time.monotonic()
        self.by_kind: Dict[str, int] = {}

    def add(self, field: str, kind: Optional[str] = None) -> None:
        with self.lock:
            setattr(self, field, getattr(self, field) + 1)
            if kind:
                self.by_kind[kind] = self.by_kind.get(kind, 0) + 1


class _Run:
    """Estado de la ejecución en curso (una a la vez: el panel no permite dos sync simultáneas)."""

    def __init__(self, rps: Optional[float] = None, run_max: Optional[int] = None, day_max: Optional[int] = None):
        self.limiter = RateLimiter(rps if rps is not None else _f("BDE_MAX_RPS", 3.0))
        self.budget = RequestBudget(run_max, day_max)
        self.stats = RunStats()
        self.auth_failed = False   # la API rechazó las credenciales: no se envían más solicitudes

    def summary(self) -> Dict[str, Any]:
        elapsed = max(time.monotonic() - self.stats.t0, 1e-6)
        self.budget.flush()
        return {
            "solicitudes": self.stats.requests,
            "por_tipo": dict(self.stats.by_kind),
            "reintentos": self.stats.retries,
            "bloqueos_403": self.stats.blocked,
            "pausas_por_bloqueo": self.limiter.cooldowns,
            "desde_cache": self.stats.cache_hits,
            "ritmo_configurado": self.limiter.base_rps,
            "ritmo_final": round(self.limiter.rps, 2),
            "ritmo_medido": round(self.stats.requests / elapsed, 2),
            "presupuesto_ejecucion": self.budget.run_max,
            "presupuesto_dia": self.budget.day_max,
            "restante_dia": self.budget.remaining_day(),
            "credenciales_invalidas": self.auth_failed,
        }


_CURRENT: Optional[_Run] = None
_DEFAULT: Optional[_Run] = None
_CACHE: Dict[str, tuple] = {}
_CACHE_LOCK = threading.Lock()


def start_run(rps: Optional[float] = None, run_max: Optional[int] = None, day_max: Optional[int] = None) -> _Run:
    global _CURRENT
    _CURRENT = _Run(rps, run_max, day_max)
    return _CURRENT


def end_run() -> Optional[Dict[str, Any]]:
    global _CURRENT
    run, _CURRENT = _CURRENT, None
    return run.summary() if run else None


def current() -> _Run:
    """Ejecución en curso o, fuera de una sync (consultas sueltas), un control por defecto."""
    global _DEFAULT
    if _CURRENT is not None:
        return _CURRENT
    if _DEFAULT is None:
        _DEFAULT = _Run()
    return _DEFAULT


def day_status() -> Dict[str, Any]:
    used = _DayCounter().get()
    day_max = int(_f("BDE_MAX_REQUESTS_DAY", 3000))
    return {"usadas_hoy": used, "tope_dia": day_max, "restantes_hoy": max(0, day_max - used),
            "tope_ejecucion": int(_f("BDE_MAX_REQUESTS_RUN", 1200)), "ritmo_default": _f("BDE_MAX_RPS", 3.0)}


def cache_get(series_id: str) -> Optional[Any]:
    ttl = _f("BDE_CACHE_TTL_S", 600.0)
    with _CACHE_LOCK:
        item = _CACHE.get(series_id)
    if item and time.monotonic() - item[0] < ttl:
        return item[1]
    return None


def cache_put(series_id: str, obs: Any) -> None:
    with _CACHE_LOCK:
        if len(_CACHE) > 5000:
            _CACHE.clear()
        _CACHE[series_id] = (time.monotonic(), obs)


def classify_error(message: str) -> str:
    text = str(message or "").lower()
    if INVALID_CREDENTIALS_MSG.lower() in text:
        return "credenciales"
    if "presupuesto" in text or "tope" in text:
        return "presupuesto"
    if "403" in text or "429" in text or "bloqueo" in text or "forbidden" in text:
        return "bloqueo"
    if "bde api error" in text or "codigo" in text:
        return "serie_inexistente"
    if "timed out" in text or "timeout" in text:
        return "timeout"
    return "red"


ERROR_LABELS = {
    "credenciales": ("Credenciales BDE inválidas",
                     "Actualiza BDE_USER/BDE_PASS (secrets de GitHub o /sync → Credenciales); no se reintenta."),
    "bloqueo": ("Bloqueo temporal de la API (403/429)", "Baja el ritmo de solicitudes o reintenta más tarde."),
    "serie_inexistente": ("Serie inexistente o no disponible (Codigo API)", "Revisa la serie en el catálogo; no se reintenta."),
    "timeout": ("Tiempo agotado", "Reintenta; si persiste, revisa la red o sube BDE_TIMEOUT_SEC."),
    "presupuesto": ("Pendiente por presupuesto de solicitudes", "Ajusta el tope o ejecuta mañana; no se tocaron sus archivos."),
    "red": ("Error de red", "Revisa la conectividad con si3.bcentral.cl."),
}
