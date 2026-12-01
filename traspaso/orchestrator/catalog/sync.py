"""Manifest y validación del data_store (patrón bcch-data: manifest.json + check).

- ``build_manifest``: qué cuadros hay, de qué frecuencia, hasta qué período y
  cuándo se generaron.
- ``validate_data_store``: chequeos de integridad por serie y frecuencia.

CLI:
    python -m orchestrator.catalog.sync --data-store orchestrator/memory/data_store [--write] [--validate]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

MANIFEST_NAME = "manifest.json"
ADMIN_DIR = "_admin"


def _iter_store(data_store_dir: Path) -> Iterator[Tuple[Path, Dict[str, Any]]]:
    """Cada JSON del data_store (excluye _admin/). Los ilegibles se reportan con payload vacío."""
    for path in sorted(Path(data_store_dir).glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        yield path, payload if isinstance(payload, dict) else {}


def build_manifest(data_store_dir: Path) -> Dict[str, Any]:
    cuadros: List[Dict[str, Any]] = []
    for path, payload in _iter_store(data_store_dir):
        cuadros.append({
            "file": path.name,
            "cuadro_id": payload.get("cuadro_id"),
            "cuadro_name": payload.get("cuadro_name"),
            "frequency": payload.get("frequency"),
            "latest_available": payload.get("latest_available"),
            "generated_at_utc": (payload.get("dataset_meta") or {}).get("generated_at_utc"),
            "series": len(payload.get("series") or []),
            "bytes": path.stat().st_size,
        })
    cuadros.sort(key=lambda c: (str(c.get("cuadro_id") or ""), str(c.get("frequency") or ""), c["file"]))
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "archivos": len(cuadros),
        "cuadros": cuadros,
    }


def _bad_number(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return True
    return math.isnan(value) or math.isinf(value)


def validate_data_store(data_store_dir: Path) -> List[str]:
    """Lista de errores (vacía si todo está bien)."""
    errors: List[str] = []
    for path, payload in _iter_store(data_store_dir):
        name = path.name
        if not payload:
            errors.append(f"{name}: JSON ilegible o vacío")
            continue
        if not payload.get("cuadro_id"):
            errors.append(f"{name}: sin cuadro_id")
        series_list = payload.get("series") or []
        if not series_list:
            errors.append(f"{name}: sin series")
        for series in series_list:
            if not isinstance(series, dict):
                errors.append(f"{name}: serie con formato inválido")
                continue
            sid = series.get("series_id") or "<sin series_id>"
            data = series.get("data") or {}
            snapshot = series.get("latest_snapshot") or {}
            for freq, block in data.items():
                records = (block or {}).get("records") or []
                where = f"{name}:{sid}:{freq}"
                if not records:
                    errors.append(f"{where}: records vacío")
                    continue
                periods = [str(r.get("period") or "") for r in records]
                if any(not p for p in periods):
                    errors.append(f"{where}: registro sin period")
                if len(set(periods)) != len(periods):
                    errors.append(f"{where}: períodos duplicados")
                if periods != sorted(periods):
                    errors.append(f"{where}: períodos fuera de orden")
                bad = [r.get("period") for r in records if _bad_number(r.get("value"))]
                if bad:
                    errors.append(f"{where}: value no numérico/NaN/inf en {bad[:3]}")
                snap_period = (snapshot.get(freq) or {}).get("period") if isinstance(snapshot, dict) else None
                if snap_period and periods and snap_period != periods[-1]:
                    errors.append(f"{where}: latest_snapshot {snap_period} != último period {periods[-1]}")
    return errors


def write_manifest(data_store_dir: Path) -> Path:
    """Escribe ``_admin/manifest.json`` de forma atómica y retorna la ruta."""
    target = Path(data_store_dir) / ADMIN_DIR / MANIFEST_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(build_manifest(data_store_dir), ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, target)
    return target


def read_manifest(data_store_dir: Path) -> Dict[str, Any] | None:
    target = Path(data_store_dir) / ADMIN_DIR / MANIFEST_NAME
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manifest y validación del data_store")
    parser.add_argument("--data-store", default=str(Path(__file__).resolve().parent.parent / "memory" / "data_store"))
    parser.add_argument("--write", action="store_true", help="guarda _admin/manifest.json")
    parser.add_argument("--validate", action="store_true", help="sale con código 1 si hay errores")
    args = parser.parse_args(argv)
    store = Path(args.data_store)
    status = 0
    if args.validate:
        errors = validate_data_store(store)
        print(f"Validación: {len(errors)} errores")
        for err in errors[:50]:
            print(f"  - {err}")
        status = 1 if errors else 0
    if args.write:
        print(f"Manifest escrito en {write_manifest(store)}")
    if not args.validate and not args.write:
        manifest = build_manifest(store)
        print(json.dumps({k: manifest[k] for k in ("schema_version", "generated_at", "archivos")}, ensure_ascii=False))
    return status


if __name__ == "__main__":
    sys.exit(main())


# ====================================================================================================
# Antes: orchestrator/catalog/sync_groups.py
# ====================================================================================================
# """
# sync_groups.py
# ==============
# Agrupa los cuadros de ``catalog.json`` para la sincronización segmentada
# (panel /sync). Los grupos se derivan de ``classification`` del cuadro:
#
# - ``imacec``       : indicator empieza con "imacec".
# - ``pib``          : indicator empieza con "pib" y has_region != 1.
# - ``pib_regional`` : indicator empieza con "pib" y has_region == 1.
# - ``otros``        : todo lo demás (p. ej. ahorro externo).
#
# El filtro de frecuencia usa la frecuencia NATIVA de cada serie (sufijo
# ``.M/.T/.A`` del series_id): una serie mensual genera además los bloques
# T y A, así que refrescar "solo anual" de IMACEC igual requiere bajar la
# serie mensual. La unidad mínima de escritura es el cuadro completo, porque
# ``cuadro_summaries`` (rankings/extrema) abarca todas sus series.
# """


import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

GROUPS: Dict[str, str] = {
    "imacec": "IMACEC",
    "pib": "PIB",
    "pib_regional": "PIB Regional",
    "otros": "Otros",
}

FREQUENCIES = ("M", "T", "A")


def _indicator(classification: Dict[str, Any]) -> str:
    ind = classification.get("indicator")
    if isinstance(ind, list):
        ind = ind[0] if ind else ""
    return str(ind or "").strip().lower()


def cuadro_group(cuadro_data: Dict[str, Any]) -> str:
    """Retorna la clave de grupo de un cuadro del catálogo."""
    cls = cuadro_data.get("classification", {}) or {}
    indicator = _indicator(cls)
    if indicator.startswith("imacec"):
        return "imacec"
    if indicator.startswith("pib"):
        return "pib_regional" if cls.get("has_region") == 1 else "pib"
    return "otros"


def native_frequency(series_id: str) -> str:
    """Frecuencia nativa por sufijo del series_id (misma regla que ingest_series)."""
    last = series_id.rsplit(".", 1)[-1]
    return last if last in FREQUENCIES else "T"


def cuadro_native_frequencies(cuadro_data: Dict[str, Any]) -> List[str]:
    freqs = {native_frequency(s.get("id", "")) for s in cuadro_data.get("series", []) if s.get("id")}
    return sorted(freqs, key=FREQUENCIES.index)


def select_cuadros(
    catalog: Dict[str, Any],
    groups: Optional[Iterable[str]] = None,
    freqs: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Filtra el catálogo por grupo y frecuencia nativa.

    ``groups``/``freqs`` vacíos o None significan "todos". Un cuadro entra si
    pertenece a uno de los grupos y tiene al menos una serie con frecuencia
    nativa en ``freqs``; se procesa completo (ver docstring del módulo).
    """
    wanted_groups = {g.strip().lower() for g in (groups or []) if g and g.strip()}
    unknown = wanted_groups - set(GROUPS)
    if unknown:
        raise ValueError(f"Grupos desconocidos: {sorted(unknown)}. Válidos: {list(GROUPS)}")

    wanted_freqs = {f.strip().upper() for f in (freqs or []) if f and f.strip()}
    unknown_f = wanted_freqs - set(FREQUENCIES)
    if unknown_f:
        raise ValueError(f"Frecuencias desconocidas: {sorted(unknown_f)}. Válidas: {list(FREQUENCIES)}")

    selected: Dict[str, Any] = {}
    for name, data in catalog.items():
        if wanted_groups and cuadro_group(data) not in wanted_groups:
            continue
        if wanted_freqs and not wanted_freqs.intersection(cuadro_native_frequencies(data)):
            continue
        selected[name] = data
    return selected


def group_summary(catalog: Dict[str, Any], data_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    """Conteos por grupo y frescura de los archivos del data_store.

    Para cada grupo: cuadros, series (total y únicas), frecuencias nativas y,
    si se entrega ``data_dir``, cantidad de archivos y el ``generated_at_utc``
    más antiguo/más reciente entre ellos.
    """
    # Import diferido: ingest_series configura logging al importarse.
    from orchestrator.catalog.ingest_series import slugify

    by_group: Dict[str, Dict[str, Any]] = {
        key: {"key": key, "label": label, "cuadros": 0, "series": 0,
              "_ids": set(), "_slugs": set(), "_freqs": set()}
        for key, label in GROUPS.items()
    }
    for name, data in catalog.items():
        g = by_group[cuadro_group(data)]
        g["cuadros"] += 1
        g["_slugs"].add(slugify(name))
        for s in data.get("series", []):
            sid = s.get("id")
            if not sid:
                continue
            g["series"] += 1
            g["_ids"].add(sid)
            g["_freqs"].add(native_frequency(sid))

    files_by_slug: Dict[str, List[Path]] = {}
    if data_dir and Path(data_dir).is_dir():
        for fp in Path(data_dir).glob("*.json"):
            slug = fp.stem.rsplit("_", 1)[0]
            files_by_slug.setdefault(slug, []).append(fp)

    out: List[Dict[str, Any]] = []
    for g in by_group.values():
        generated: List[str] = []
        n_files = 0
        for slug in g["_slugs"]:
            for fp in files_by_slug.get(slug, []):
                n_files += 1
                ts = _read_generated_at(fp)
                if ts:
                    generated.append(ts)
        out.append({
            "key": g["key"],
            "label": g["label"],
            "cuadros": g["cuadros"],
            "series": g["series"],
            "series_unicas": len(g["_ids"]),
            "frecuencias_nativas": sorted(g["_freqs"], key=FREQUENCIES.index),
            "archivos": n_files,
            "generated_at_min": min(generated) if generated else None,
            "generated_at_max": max(generated) if generated else None,
        })
    return out


def _read_generated_at(fp: Path) -> Optional[str]:
    """Lee ``dataset_meta.generated_at_utc`` sin parsear el archivo completo."""
    try:
        with fp.open("r", encoding="utf-8") as f:
            head = f.read(4096)
        marker = '"generated_at_utc": "'
        i = head.find(marker)
        if i >= 0:
            j = head.find('"', i + len(marker))
            return head[i + len(marker):j]
        return json.loads(fp.read_text(encoding="utf-8")).get("dataset_meta", {}).get("generated_at_utc")
    except Exception:
        return None


# ====================================================================================================
# Antes: orchestrator/catalog/sync_diff.py
# ====================================================================================================
# """
# sync_diff.py
# ============
# Compara el contenido actual del data_store con el que genera una carga
# (panel /sync): responde "¿ya está cargado el último dato?", "¿qué trajo de
# nuevo esta carga?" o "¿no trajo nada nuevo?".
#
# La unidad de comparación es un archivo ``{slug}_{freq}.json``. Solo se
# compara ``value`` por ``(series_id, period)``: los campos derivados (pct,
# yoy_pct, …) se recalculan a partir de él, y ``generated_at_utc`` se ignora.
#
# Estados de un archivo (de mayor a menor prioridad):
#
# - ``nuevo_archivo`` : no había archivo previo.
# - ``retroceso``     : la carga trae menos (períodos o series que se pierden, o
# ``latest_available`` que retrocede). Solo alerta.
# - ``datos_nuevos``  : aparecen períodos nuevos.
# - ``revisado``      : mismos períodos, algún valor cambió.
# - ``sin_cambios``   : mismos períodos y valores.
# """


from typing import Any, Dict, Iterable, List, Optional, Tuple


ESTADOS = ("nuevo_archivo", "retroceso", "datos_nuevos", "revisado", "sin_cambios")

_TOLERANCIA = 1e-6
_MAX_EJEMPLOS = 12


def _records_index(payload: Optional[Dict[str, Any]], freq: str) -> Dict[str, Dict[str, Any]]:
    """{series_id: {period: value}} de un payload de frecuencia."""
    out: Dict[str, Dict[str, Any]] = {}
    for s in (payload or {}).get("series", []) or []:
        sid = s.get("series_id")
        if not sid:
            continue
        block = (s.get("data") or {}).get(freq) or {}
        out[sid] = {r["period"]: r.get("value") for r in block.get("records", []) or [] if r.get("period")}
    return out


def _latest(payload: Optional[Dict[str, Any]], freq: str) -> Optional[str]:
    return ((payload or {}).get("latest_available") or {}).get(freq)


def _distinto(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return (a is None) != (b is None)
    try:
        return abs(float(a) - float(b)) > _TOLERANCIA
    except (TypeError, ValueError):
        return a != b


def diff_freq_payload(old: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]], freq: str) -> Dict[str, Any]:
    """Diferencias entre el archivo actual (``old``) y el nuevo (``new``) de una frecuencia.

    ``old`` None = no había archivo; ``new`` None = la carga ya no genera esa frecuencia.
    """
    old_idx = _records_index(old, freq)
    new_idx = _records_index(new, freq)

    nuevos: List[str] = []
    perdidos: List[str] = []
    revisados: List[Dict[str, Any]] = []
    for sid in sorted(set(old_idx) | set(new_idx)):
        o, n = old_idx.get(sid, {}), new_idx.get(sid, {})
        if sid in new_idx:
            nuevos.extend(f"{sid}@{p}" for p in sorted(set(n) - set(o)))
        if sid in old_idx:
            perdidos.extend(f"{sid}@{p}" for p in sorted(set(o) - set(n)))
        for p in sorted(set(o) & set(n)):
            if _distinto(o[p], n[p]):
                revisados.append({"serie": sid, "periodo": p, "antes": o[p], "despues": n[p]})

    latest_antes, latest_despues = _latest(old, freq), _latest(new, freq)
    series_agregadas = sorted(set(new_idx) - set(old_idx)) if old is not None else []
    series_quitadas = sorted(set(old_idx) - set(new_idx))

    if old is None:
        estado = "nuevo_archivo"
    elif (new is None or perdidos or series_quitadas
          or (latest_antes and latest_despues and latest_despues < latest_antes)):
        estado = "retroceso"
    elif nuevos:
        estado = "datos_nuevos"
    elif revisados:
        estado = "revisado"
    else:
        estado = "sin_cambios"

    return {
        "estado": estado,
        "latest_antes": latest_antes,
        "latest_despues": latest_despues,
        "periodos_nuevos": len(nuevos) if old is not None else 0,
        "periodos_nuevos_ej": nuevos[:_MAX_EJEMPLOS] if old is not None else [],
        "periodos_perdidos": len(perdidos),
        "periodos_perdidos_ej": perdidos[:_MAX_EJEMPLOS],
        "valores_revisados": len(revisados),
        "valores_revisados_ej": revisados[:_MAX_EJEMPLOS],
        "series_agregadas": series_agregadas,
        "series_quitadas": series_quitadas,
    }


def _max_period(a: Optional[str], b: Optional[str]) -> Optional[str]:
    return max(a, b) if a and b else (a or b)


def summarize_diffs(cuadros_report: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Agrega los ``diff`` por cuadro del reporte de ``run_sync``.

    Retorna totales por estado y, por grupo y frecuencia, el último período
    antes/después (el máximo entre los archivos) y los conteos por estado.
    """
    totales = {e: 0 for e in ESTADOS}
    por_grupo: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for c in cuadros_report:
        for freq, d in (c.get("diff") or {}).items():
            estado = d.get("estado")
            if estado not in totales:
                continue
            totales[estado] += 1
            key = (c.get("group") or "otros", freq)
            g = por_grupo.setdefault(key, {
                "group": key[0],
                "label": GROUPS.get(key[0], key[0]),
                "freq": freq,
                "archivos": 0,
                "latest_antes": None,
                "latest_despues": None,
                "estados": {e: 0 for e in ESTADOS},
            })
            g["archivos"] += 1
            g["estados"][estado] += 1
            g["latest_antes"] = _max_period(g["latest_antes"], d.get("latest_antes"))
            g["latest_despues"] = _max_period(g["latest_despues"], d.get("latest_despues"))

    group_order = list(GROUPS)
    grupos = sorted(
        por_grupo.values(),
        key=lambda g: (group_order.index(g["group"]) if g["group"] in group_order else len(group_order),
                       FREQUENCIES.index(g["freq"]) if g["freq"] in FREQUENCIES else len(FREQUENCIES)),
    )
    n_archivos = sum(totales.values())
    return {
        "archivos": n_archivos,
        "estados": totales,
        "sin_datos_nuevos": n_archivos > 0 and totales["sin_cambios"] == n_archivos,
        "grupos": grupos,
    }


# ====================================================================================================
# Antes: orchestrator/catalog/analyses.py
# ====================================================================================================
# """Catálogo de análisis curado + scoring léxico (patrón eStudio resolve_analyses).
#
# El conocimiento de dominio por análisis (notes, series sugeridas, spec de
# gráfico) vive en ``analyses.json`` como datos versionables. ``response.py`` sólo
# inyecta las notes cuando el análisis coincide con el cuadro que ya eligió el
# pipeline (ANALYSES_ENABLED): no cambia el ruteo.
# """

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List

_PATH = Path(__file__).with_name("analyses.json")


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]+", " ", text)


def _tokens(text: str) -> set:
    return {t for t in _norm(text).split() if len(t) > 2}


@lru_cache(maxsize=1)
def load_analyses() -> List[Dict[str, Any]]:
    if not _PATH.exists():
        return []
    data = json.loads(_PATH.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else []


def resolve_analyses(query: str, top_k: int = 3) -> List[Dict[str, Any]]:
    """Candidatos con score en [0, 1] y los campos que hicieron match."""
    q = _tokens(query)
    qn = f" {_norm(query)} "
    if not q:
        return []
    out: List[Dict[str, Any]] = []
    for analysis in load_analyses():
        matched: List[str] = []
        score = 0.0
        for alias in analysis.get("aliases", []):
            alias_n = _norm(alias).strip()
            if alias_n and f" {alias_n} " in re.sub(r"\s+", " ", qn):
                score = 1.0
                matched.append("aliases")
                break
        title_tokens = _tokens(analysis.get("titulo", ""))
        if title_tokens:
            overlap = len(q & title_tokens) / len(title_tokens)
            if overlap:
                score = max(score, round(0.8 * overlap, 3))
                matched.append("titulo")
        if score > 0:
            out.append({"score": round(score, 3), "matched_fields": matched, "analysis": analysis})
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:top_k]


def matching_analysis(query: str, cuadro_id: str, min_score: float) -> Dict[str, Any] | None:
    """Análisis con score suficiente cuyo cuadro es el que ya eligió el pipeline."""
    for cand in resolve_analyses(query):
        if cand["score"] >= min_score and cand["analysis"].get("cuadro_id") == cuadro_id:
            return cand["analysis"]
    return None
