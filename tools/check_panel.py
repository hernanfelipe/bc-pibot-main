"""Valida el panel lateral (gráfico y metadata) contra el data_store (QA dic-2 C5). Herramienta de desarrollo.

Corre conversaciones de gráfico contra el chat de debug y, por cada evento ``chart``, comprueba:
- cada punto graficado = el valor de esa serie, período y métrica en el data_store;
- Rango del panel (spec.period_start/end) = primer y último período graficado (lo que muestra Metadata);
- series idénticas marcadas ``estilo=punteada`` (si no, una línea tapa a la otra);
- el texto menciona el último valor graficado de al menos una serie.

Uso:
    python tools/check_panel.py [--base http://localhost:8599] [--store orchestrator/memory/data_store]
Sale con código 1 si alguna comprobación falla.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
import uuid
from pathlib import Path

CONVERSACIONES = [
    ["Grafica el PIB desde 2020", "lo puedes graficar con variacion anual", "Agrégale el IMACEC al gráfico"],
    ["Grafica el PIB desde 2020", "agrega el imacec al grafico"],
    ["grafica el imacec minero y no minero"],
    ["grafica el pib de la region de antofagasta desde 2020"],
    ["grafica las contribuciones de las actividades al imacec en 2026"],
]


def _post(base: str, body: dict):
    req = urllib.request.Request(base.rstrip("/") + "/api/admin/debug/chat", data=json.dumps(body).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=300)


def _turn(base: str, sid: str, question: str, history: list) -> tuple:
    text, charts = "", []
    for raw in _post(base, {"message": question, "session_id": sid, "conversation_history": history}):
        line = raw.decode("utf-8", "ignore").strip()
        if not line.startswith("data:"):
            continue
        try:
            ev = json.loads(line[5:])
        except ValueError:
            continue
        if ev.get("type") == "chunk":
            text += ev.get("content", "")
        elif ev.get("type") == "chart":
            charts.append(ev)
    return text, charts


def _index_store(store: Path) -> dict:
    """series_id → {freq: {period: record}} (todas las frecuencias de todos los cuadros)."""
    index: dict = {}
    for fp in sorted(store.glob("*.json")):
        try:
            payload = json.loads(fp.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for s in payload.get("series") or []:
            for freq, block in (s.get("data") or {}).items():
                recs = {str(r.get("period")): r for r in (block or {}).get("records") or [] if r.get("period")}
                index.setdefault(str(s.get("series_id")), {}).setdefault(freq, {}).update(recs)
    return index


def _fmt(v: float) -> str:
    return f"{v:.1f}".replace(".", ",")


def check_chart(ev: dict, text: str, index: dict) -> list:
    errors = []
    spec, data = ev.get("spec") or {}, ev.get("data") or {}
    freq, metric = spec.get("frequency"), spec.get("metric") or "value"
    periods = sorted({str(p[0]) for pts in data.values() for p in pts})
    if periods and (spec.get("period_start"), spec.get("period_end")) != (periods[0], periods[-1]):
        errors.append(f"Rango del panel {spec.get('period_start')}–{spec.get('period_end')} ≠ datos "
                      f"{periods[0]}–{periods[-1]}")
    series_vals = {}
    for s in spec.get("series") or []:
        sid = s.get("series_id")
        recs = (index.get(sid) or {}).get(freq) or {}
        pts = data.get(sid) or []
        series_vals[sid] = {str(p): v for p, v in pts}
        bad = [p for p, v in pts if recs.get(str(p), {}).get(metric) is None
               or abs(float(recs[str(p)][metric]) - float(v)) > 1e-4]
        if not recs:
            errors.append(f"{sid}: no está en el data_store con frecuencia {freq}")
        elif bad:
            errors.append(f"{sid}: {len(bad)} puntos distintos al data_store ({metric}), p. ej. {bad[:3]}")
    ids = list(series_vals)
    for i, a in enumerate(ids):
        for b in ids[:i]:
            common = set(series_vals[a]) & set(series_vals[b])
            same = len(common) >= 2 and all(abs(series_vals[a][p] - series_vals[b][p]) <= 1e-4 for p in common)
            estilo = next((s.get("estilo") for s in spec.get("series") or [] if s.get("series_id") == a), None)
            if same and estilo != "punteada":
                errors.append(f"{a} coincide con {b} y no va punteada")
    lasts = [_fmt(float(pts[-1][1])) for pts in data.values() if pts]
    if metric in ("yoy_pct", "pct") and lasts and not any(x in text for x in lasts):
        errors.append(f"el texto no menciona el último valor graficado ({', '.join(lasts)})")
    return errors


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8599")
    ap.add_argument("--store", default=str(Path(__file__).resolve().parents[1] / "orchestrator/memory/data_store"))
    args = ap.parse_args()
    index = _index_store(Path(args.store))
    total_fail = 0
    for conv in CONVERSACIONES:
        sid, history = f"panel-{uuid.uuid4().hex[:6]}", []
        for q in conv:
            text, charts = _turn(args.base, sid, q, history)
            history += [{"role": "user", "content": q}, {"role": "assistant", "content": text[:2000]}]
            for ev in charts:
                spec = ev.get("spec") or {}
                errors = check_chart(ev, text, index)
                total_fail += bool(errors)
                estado = "OK " if not errors else "MAL"
                print(f"[{estado}] {q!r} → {spec.get('frequency')} {spec.get('metric')} "
                      f"{spec.get('period_start')}–{spec.get('period_end')} "
                      f"{[s.get('name') + (' (punteada)' if s.get('estilo') else '') for s in spec.get('series') or []]}")
                for e in errors:
                    print("      -", e)
            if not charts:
                print(f"[---] {q!r} → sin gráfico")
    print(f"\n{'Todo OK' if not total_fail else f'{total_fail} gráficos con diferencias'}")
    return 1 if total_fail else 0


if __name__ == "__main__":
    sys.exit(main())
