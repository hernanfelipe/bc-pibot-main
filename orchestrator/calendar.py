"""Calendario de publicaciones administrado (JSON en data_store/_admin, editable desde /sync)."""
from __future__ import annotations


# ====================================================================================================
# Antes: orchestrator/calendar/store.py
# ====================================================================================================
# """Calendario de publicaciones: archivo JSON administrado desde el panel /sync.
#
# Ubicación: ``orchestrator/memory/data_store/_admin/calendario_publicaciones.json`` (mismo volumen que
# las credenciales BDE; configurable con ``CALENDAR_PATH``). Cada guardado conserva la versión anterior en
# ``calendario_publicaciones.prev.json``. Si el archivo no existe se usa la lista fija histórica de
# ``llm_adapter`` como respaldo, de modo que nada se rompe sin carga previa.
#
# No usa la base vectorial: son fechas exactas que se consultan con filtros (próxima publicación de X),
# no por similitud.
#
# Formato:
# {"version": 3, "actualizado_en": "...", "actualizado_por": "...", "fuente": "...",
# "entradas": [{"fecha_publicacion": "2026-12-01", "publicacion": "imacec",
# "periodo_referencia": "2026-10", "titulo": "IMACEC octubre 2026", "url": ""}]}
# """

import csv
import io
import json
import logging
import os
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Catálogo de publicaciones (clave → nombre legible)
PUBLICACIONES: Dict[str, str] = {
    "imacec": "IMACEC",
    "pib_trimestral": "PIB trimestral (Cuentas Nacionales Trimestrales)",
    "cuentas_nacionales": "Cuentas Nacionales anuales",
    "pib_regional": "PIB Regional",
    "ipom": "Informe de Política Monetaria (IPoM)",
    "rpm": "Reunión de Política Monetaria (RPM)",
    "ief": "Informe de Estabilidad Financiera (IEF)",
    "otra": "Otra publicación",
}

CALENDAR_OFFICIAL_URL = "https://www.bcentral.cl/web/banco-central/calendario-estadistico"

_LOCK = threading.Lock()
_cache: Dict[str, Any] = {"mtime": None, "path": None, "data": None}


def calendar_path() -> Path:
    env = os.getenv("CALENDAR_PATH", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "memory" / "data_store" / "_admin" / "calendario_publicaciones.json"


def _prev_path(path: Path) -> Path:
    return path.with_name(path.stem + ".prev.json")


# ---------------------------------------------------------------------------
# Validación
# ---------------------------------------------------------------------------

def _parse_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def normalize_entries(raw: Iterable[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Valida y normaliza entradas. Devuelve (entradas válidas ordenadas, errores legibles)."""
    out: List[Dict[str, Any]] = []
    errors: List[str] = []
    seen = set()
    for idx, item in enumerate(raw or [], start=1):
        if not isinstance(item, dict):
            errors.append(f"fila {idx}: formato inválido")
            continue
        d = _parse_date(item.get("fecha_publicacion"))
        pub = str(item.get("publicacion") or "").strip().lower()
        if d is None:
            errors.append(f"fila {idx}: fecha_publicacion inválida ({item.get('fecha_publicacion')!r})")
            continue
        if pub not in PUBLICACIONES:
            errors.append(f"fila {idx}: publicacion desconocida ({pub!r}); use {', '.join(PUBLICACIONES)}")
            continue
        entry = {
            "fecha_publicacion": d.isoformat(),
            "publicacion": pub,
            "periodo_referencia": str(item.get("periodo_referencia") or "").strip(),
            "titulo": str(item.get("titulo") or "").strip() or f"{PUBLICACIONES[pub]}",
            "url": str(item.get("url") or "").strip(),
        }
        key = (entry["fecha_publicacion"], pub, entry["periodo_referencia"])
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    out.sort(key=lambda e: (e["fecha_publicacion"], e["publicacion"]))
    return out, errors


# ---------------------------------------------------------------------------
# Respaldo: lista fija histórica (llm_adapter._CALENDAR_2026_ENTRIES)
# ---------------------------------------------------------------------------

_LEGACY_SECTION_KEYS = {"IMACEC": "imacec", "PIB (Cuentas Nacionales Trimestrales)": "pib_trimestral",
                        "PIB REGIONAL": "pib_regional"}


def legacy_entries() -> List[Dict[str, Any]]:
    try:
        from orchestrator.llm.llm_adapter import _CALENDAR_2026_ENTRIES
    except Exception:  # noqa: BLE001
        return []
    raw = []
    for section, items in _CALENDAR_2026_ENTRIES.items():
        pub = _LEGACY_SECTION_KEYS.get(section, "otra")
        for d, label in items:
            raw.append({"fecha_publicacion": d, "publicacion": pub, "titulo": label})
    return normalize_entries(raw)[0]


# ---------------------------------------------------------------------------
# Lectura / escritura
# ---------------------------------------------------------------------------

def load(force: bool = False) -> Dict[str, Any]:
    """Calendario vigente (archivo o respaldo). Caché por fecha de modificación."""
    path = calendar_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    with _LOCK:
        if not force and _cache["data"] is not None and _cache["mtime"] == mtime and _cache["path"] == str(path):
            return _cache["data"]
    data: Dict[str, Any]
    if mtime is not None:
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))
            entries, errors = normalize_entries(stored.get("entradas") or [])
            if errors:
                logger.warning("[CALENDAR] %d filas inválidas ignoradas en %s", len(errors), path)
            data = {**{k: stored.get(k) for k in ("version", "actualizado_en", "actualizado_por", "fuente")},
                    "entradas": entries, "origen": "archivo"}
        except Exception:  # noqa: BLE001
            logger.exception("[CALENDAR] no se pudo leer %s; se usa el respaldo", path)
            data = {"version": 0, "actualizado_en": None, "actualizado_por": None, "fuente": "respaldo",
                    "entradas": legacy_entries(), "origen": "respaldo"}
    else:
        data = {"version": 0, "actualizado_en": None, "actualizado_por": None, "fuente": "respaldo",
                "entradas": legacy_entries(), "origen": "respaldo"}
    with _LOCK:
        _cache.update({"mtime": mtime, "path": str(path), "data": data})
    return data


def save(entries: Iterable[Dict[str, Any]], *, user: Optional[str] = None, fuente: str = "panel /sync") -> Dict[str, Any]:
    """Valida y guarda; conserva la versión anterior. Lanza ValueError si hay errores o queda vacío."""
    normalized, errors = normalize_entries(entries)
    if errors:
        raise ValueError("; ".join(errors[:20]))
    if not normalized:
        raise ValueError("El calendario no puede quedar vacío.")
    path = calendar_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    current = load(force=True)
    payload = {
        "version": int(current.get("version") or 0) + 1,
        "actualizado_en": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "actualizado_por": user,
        "fuente": fuente,
        "entradas": normalized,
    }
    with _LOCK:
        if path.exists():
            _prev_path(path).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
        _cache["data"] = None
    logger.info("[CALENDAR] guardado v%s (%d entradas) por %s", payload["version"], len(normalized), user)
    return load(force=True)


def restore_previous(*, user: Optional[str] = None) -> Dict[str, Any]:
    path = calendar_path()
    prev = _prev_path(path)
    if not prev.exists():
        raise ValueError("No hay una versión anterior guardada.")
    stored = json.loads(prev.read_text(encoding="utf-8"))
    return save(stored.get("entradas") or [], user=user, fuente=f"restaurado (v{stored.get('version')})")


# ---------------------------------------------------------------------------
# Importación
# ---------------------------------------------------------------------------

CSV_COLUMNS = ["fecha_publicacion", "publicacion", "periodo_referencia", "titulo", "url"]


def parse_upload(filename: str, content: bytes) -> List[Dict[str, Any]]:
    """JSON (lista o {entradas}), CSV (coma o punto y coma) o Excel (.xlsx, primera hoja)."""
    name = (filename or "").lower()
    if name.endswith(".json"):
        data = json.loads(content.decode("utf-8-sig"))
        return list(data.get("entradas") or []) if isinstance(data, dict) else list(data)
    if name.endswith(".xlsx"):
        from openpyxl import load_workbook

        ws = load_workbook(io.BytesIO(content), read_only=True, data_only=True).active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        header = [str(h or "").strip().lower() for h in rows[0]]
        out = []
        for row in rows[1:]:
            item = {header[i]: (v.isoformat()[:10] if hasattr(v, "isoformat") else v)
                    for i, v in enumerate(row) if i < len(header) and header[i]}
            if any(item.values()):
                out.append(item)
        return out
    text = content.decode("utf-8-sig")
    dialect = ";" if text.count(";") > text.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=dialect)
    return [{(k or "").strip().lower(): v for k, v in row.items()} for row in reader]


def template_csv() -> str:
    lines = [";".join(CSV_COLUMNS),
             "2026-12-01;imacec;2026-10;IMACEC octubre 2026;",
             "2026-12-17;ipom;;Informe de Política Monetaria diciembre 2026;"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Consultas
# ---------------------------------------------------------------------------

def upcoming(publicaciones: Optional[Iterable[str]] = None, *, today: Optional[date] = None,
             limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """Publicaciones con fecha estrictamente futura (orden cronológico)."""
    today = today or date.today()
    pubs = {p for p in (publicaciones or []) if p}
    rows = [e for e in load()["entradas"]
            if (not pubs or e["publicacion"] in pubs) and _parse_date(e["fecha_publicacion"]) > today]
    return rows[:limit] if limit else rows


def next_by_publication(publicaciones: Iterable[str], *, today: Optional[date] = None) -> Dict[str, Optional[Dict[str, Any]]]:
    out: Dict[str, Optional[Dict[str, Any]]] = {}
    for pub in publicaciones:
        rows = upcoming([pub], today=today, limit=1)
        out[pub] = rows[0] if rows else None
    return out


def status(*, today: Optional[date] = None, warn_below: int = 3) -> Dict[str, Any]:
    data = load()
    today = today or date.today()
    future = [e for e in data["entradas"] if _parse_date(e["fecha_publicacion"]) > today]
    by_pub = {p: sum(1 for e in future if e["publicacion"] == p) for p in PUBLICACIONES}
    return {
        "origen": data.get("origen"),
        "version": data.get("version"),
        "actualizado_en": data.get("actualizado_en"),
        "actualizado_por": data.get("actualizado_por"),
        "fuente": data.get("fuente"),
        "total": len(data["entradas"]),
        "futuras": len(future),
        "futuras_por_publicacion": by_pub,
        "alerta": (
            "El calendario no tiene fechas futuras: cárguelo desde el panel." if not future
            else (f"Quedan solo {len(future)} fechas futuras." if len(future) < warn_below else None)
        ),
        "hay_version_anterior": _prev_path(calendar_path()).exists(),
        "path": str(calendar_path()),
    }


def _fmt(d: str) -> str:
    parsed = _parse_date(d)
    return parsed.strftime("%d-%m-%Y") if parsed else d


def answer_calendar(publicaciones: List[str], consulta: str = "proxima", periodo: Optional[str] = None,
                    *, today: Optional[date] = None) -> str:
    """Respuesta determinista (sin LLM) para preguntas de calendario."""
    today = today or date.today()
    pubs = [p for p in publicaciones if p in PUBLICACIONES and p != "otra"]
    link = f"\n\n**Fuente:** 🔗 [Calendario de publicaciones]({CALENDAR_OFFICIAL_URL}) del Banco Central de Chile."
    if not pubs:
        rows = upcoming(today=today, limit=8)
        if not rows:
            return "No tengo fechas futuras registradas en el calendario de publicaciones." + link
        lines = [f"- {_fmt(r['fecha_publicacion'])}: {r['titulo']}" for r in rows]
        return "Las próximas publicaciones registradas son:\n\n" + "\n".join(lines) + link

    parts: List[str] = []
    for pub in pubs:
        name = PUBLICACIONES[pub]
        rows = upcoming([pub], today=today)
        if periodo and consulta == "por_periodo_referencia":
            key = periodo.strip().lower()
            rows = [r for r in load()["entradas"] if r["publicacion"] == pub
                    and (key in r["periodo_referencia"].lower() or key in r["titulo"].lower())] or rows
        if not rows:
            parts.append(f"No tengo registrada una próxima fecha de publicación para el {name}.")
            continue
        if consulta in ("proximas", "por_mes_publicacion") and len(rows) > 1:
            items = rows[:6]
            if consulta == "por_mes_publicacion" and periodo:
                key = periodo.strip().lower()
                items = [r for r in rows if key in r["titulo"].lower()] or items
            lines = [f"- {_fmt(r['fecha_publicacion'])}: {r['titulo']}" for r in items]
            parts.append(f"Próximas publicaciones del {name}:\n\n" + "\n".join(lines))
        else:
            r = rows[0]
            ref = f" ({r['titulo']})" if r.get("titulo") and r["titulo"] != name else ""
            fecha_r = _parse_date(r["fecha_publicacion"])
            if fecha_r and fecha_r <= today:
                # Por período de referencia puede calzar una entrada ya pasada: no es "la próxima".
                parts.append(f"El {name}{ref} se publicó el **{_fmt(r['fecha_publicacion'])}**.")
            else:
                parts.append(f"La próxima publicación del {name} es el **{_fmt(r['fecha_publicacion'])}**{ref}.")
    return "\n\n".join(parts) + link
