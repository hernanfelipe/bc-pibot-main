#!/usr/bin/env python3
"""Construye el dataset dorado de clasificación a partir de la pauta de QA.

Para cada pregunta de ``qa/PAUTA_QA.xlsx`` captura tres niveles:

  1. **Cabeceras crudas** del clasificador (las 8 que decide el modelo:
     macro, intent, context, calc_mode, req_form, activity, region, investment)
     más las entidades NER y los slot_tags.
  2. **Estado post-reglas**: los 16 campos de ``ResolvedEntities`` después de
     ``apply_business_rules``. Se mide en los DOS niveles a propósito: las reglas
     absorben ruido del clasificador, así que una discrepancia en una cabecera
     puede ser irrelevante si una regla la corrige — y al revés, un acierto en la
     cabecera puede romperse aguas abajo.
  3. **Respaldo declarado en la pauta**: la respuesta esperada y el tipo de
     pregunta, que son la verdad contra la que se compara.

Este script es de SOLO LECTURA sobre el xlsx. A diferencia de
``tools/qa_post_classifier_diff.py`` —que reescribe el libro in-place, borra
columnas y elimina hojas— aquí la pauta nunca se toca: la salida es un JSONL
aparte.

El backend de clasificación es intercambiable (``--backend``), que es lo que
permite generar el dorado con JointBERT y luego comparar contra el clasificador
LLM sobre exactamente el mismo conjunto.

Uso:
    .venv/bin/python tools/build_golden_dataset.py                      # jointbert
    .venv/bin/python tools/build_golden_dataset.py --backend llm --out qa/golden/llm.jsonl
    .venv/bin/python tools/build_golden_dataset.py --limit 5 --dry-run  # prueba rápida
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_XLSX = ROOT / "qa" / "PAUTA_QA.xlsx"
DEFAULT_SHEET = "S1"
DEFAULT_OUT = ROOT / "qa" / "golden" / "pauta_qa_golden.jsonl"

# Columnas de la hoja S1 (1-indexadas), verificadas contra el archivo real.
COL_NUM, COL_QUESTION, COL_EXPECTED, COL_TYPE = 1, 2, 4, 6

# Los 16 campos post-reglas. Mismo conjunto que `_MATRIX_FIELDS` de
# tools/qa_post_classifier_diff.py, replicado aquí para no acoplarse a un script
# cuyo modo por defecto es destructivo.
MATRIX_FIELDS: List[Tuple[str, str]] = [
    ("indicator", "indicator_ent"),
    ("calc_mode", "calc_mode_cls"),
    ("req_form", "req_form_cls"),
    ("frequency", "frequency_ent"),
    ("seasonality", "seasonality_ent"),
    ("price_ent", "price_ent"),
    ("price", "price"),
    ("activity", "activity_ent"),
    ("activity_cls", "activity_cls_resolved"),
    ("region", "region_ent"),
    ("region_cls", "region_cls"),
    ("investment", "investment_ent"),
    ("investment_cls", "investment_cls"),
    ("period", "period_ent"),
    ("hist", "hist"),
    ("date_direction", "date_direction"),
]


# ---------------------------------------------------------------------------
# Lectura de la pauta (solo lectura)
# ---------------------------------------------------------------------------

def read_pauta(xlsx: Path, sheet: str) -> Iterator[Dict[str, Any]]:
    import openpyxl

    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    ws = wb[sheet]
    for row in ws.iter_rows(min_row=2, values_only=True):
        question = str(row[COL_QUESTION - 1] or "").strip()
        if not question:
            continue
        yield {
            "n": row[COL_NUM - 1],
            "question": question,
            "expected_answer": str(row[COL_EXPECTED - 1] or "").strip(),
            "question_type": str(row[COL_TYPE - 1] or "").strip(),
        }
    wb.close()


# ---------------------------------------------------------------------------
# Captura por pregunta
# ---------------------------------------------------------------------------

def _headers_from_classification(cls: Any) -> Dict[str, Any]:
    """Las 8 cabeceras + NER, en la forma en que las decide el clasificador.

    Mismo conjunto que extrae `qa/qa.py::_extract_classification_payload`.
    """
    def _label(value: Any) -> Any:
        if isinstance(value, dict):
            return value.get("label")
        return value

    return {
        "macro": getattr(cls, "macro", None),
        "intent": getattr(cls, "intent", None),
        "context": getattr(cls, "context", None),
        "calc_mode": _label(getattr(cls, "calc_mode", None)),
        "req_form": _label(getattr(cls, "req_form", None)),
        "activity": _label(getattr(cls, "activity", None)),
        "region": _label(getattr(cls, "region", None)),
        "investment": _label(getattr(cls, "investment", None)),
        "confidence": getattr(cls, "confidence", None),
        "entities": getattr(cls, "entities", None),
        "entities_normalized": getattr(cls, "normalized", None),
        "slot_tags": getattr(cls, "slot_tags", None),
        "words": getattr(cls, "words", None),
    }


def _post_rules_state(question: str, cls: Any) -> Dict[str, Any]:
    """Estado de ResolvedEntities tras aplicar las reglas de negocio.

    Reproduce la cadena real del nodo DATA: `_extract_entities_from_state`
    (pre-reglas) seguido de `apply_business_rules`. Se importa el código de
    producción, no una copia, para que no haya divergencia.
    """
    from orchestrator.graph.nodes.data import _extract_entities_from_state
    from rules.post_classifier import apply_business_rules

    state = {"question": question, "classification": cls, "entities": []}
    _question, _entities, ent = _extract_entities_from_state(state)
    pre = {name: getattr(ent, attr, None) for name, attr in MATRIX_FIELDS}
    apply_business_rules(ent)
    post = {name: getattr(ent, attr, None) for name, attr in MATRIX_FIELDS}
    return {
        "pre_rules": pre,
        "post_rules": post,
        "applied_rules": [r.get("category") for r in (ent.applied_rules or [])],
        "answer_note": bool(getattr(ent, "answer_note", None)),
    }


def _routing_predicates(question: str) -> Dict[str, bool]:
    """Predicados deterministas que deciden la ruta al margen del modelo.

    Son tilde-invariantes por construcción, así que sirven de control: si el
    ruteo cambia entre backends, la causa está en las cabeceras, no aquí.
    """
    from rules.post_classifier import (
        Rule06_Calendario,
        _is_history_method_intent,
        _is_projection_intent,
    )

    return {
        "historia": _is_history_method_intent(question),
        "calendario": Rule06_Calendario.is_calendar_intent(question),
        "proyeccion": _is_projection_intent(question),
    }


def capture(question: str, classify_fn, retries: int = 2) -> Dict[str, Any]:
    started = time.perf_counter()
    last_exc: Optional[Exception] = None
    cls = None
    for _ in range(retries + 1):
        try:
            cls = classify_fn(question)
            last_exc = None
            break
        except Exception as exc:  # cold-start o timeout transitorio
            last_exc = exc
            time.sleep(1.0)

    elapsed = round(time.perf_counter() - started, 3)
    if last_exc is not None:
        return {"error": f"{type(last_exc).__name__}: {last_exc}", "elapsed_s": elapsed}

    out: Dict[str, Any] = {"elapsed_s": elapsed, "headers": _headers_from_classification(cls)}
    try:
        out.update(_post_rules_state(question, cls))
    except Exception as exc:
        out["post_rules_error"] = f"{type(exc).__name__}: {exc}"
    out["predicates"] = _routing_predicates(question)
    return out


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------

def get_classify_fn(backend: str):
    if backend == "jointbert":
        from orchestrator.classifier.classifier_agent import _classify_with_jointbert
        return _classify_with_jointbert
    if backend == "llm":
        os.environ["CLASSIFIER_BACKEND"] = "llm"
        from orchestrator.classifier.classifier_agent import _classify_with_jointbert
        return _classify_with_jointbert
    raise SystemExit(f"backend desconocido: {backend!r} (usa jointbert|llm)")


# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--xlsx", type=Path, default=DEFAULT_XLSX)
    ap.add_argument("--sheet", default=DEFAULT_SHEET)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--backend", default="jointbert", choices=["jointbert", "llm"])
    ap.add_argument("--limit", type=int, default=0, help="solo las primeras N preguntas")
    ap.add_argument("--dry-run", action="store_true", help="no escribe el JSONL")
    args = ap.parse_args()

    if not args.xlsx.exists():
        raise SystemExit(f"no existe la pauta: {args.xlsx}")

    rows = list(read_pauta(args.xlsx, args.sheet))
    if args.limit:
        rows = rows[: args.limit]
    print(f"pauta: {args.xlsx.name} · hoja {args.sheet} · {len(rows)} preguntas · backend={args.backend}")

    classify_fn = get_classify_fn(args.backend)

    records: List[Dict[str, Any]] = []
    errors = 0
    for i, row in enumerate(rows, 1):
        result = capture(row["question"], classify_fn)
        if "error" in result:
            errors += 1
        records.append({**row, "backend": args.backend, **result})
        marca = "ERR" if "error" in result else " ok"
        print(f"  [{i:3}/{len(rows)}] {marca} {result.get('elapsed_s', 0):5.2f}s  {row['question'][:62]}")

    if args.dry_run:
        print(f"\n[DRY-RUN] no se escribe nada. {len(records)} registros, {errors} con error.")
        return 0

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    tiempos = [r.get("elapsed_s", 0) for r in records if "error" not in r]
    print(f"\nescrito: {args.out}  ({len(records)} registros, {errors} con error)")
    if tiempos:
        tiempos.sort()
        p50 = tiempos[len(tiempos) // 2]
        p95 = tiempos[min(len(tiempos) - 1, int(len(tiempos) * 0.95))]
        print(f"latencia del clasificador: p50={p50:.2f}s  p95={p95:.2f}s  max={tiempos[-1]:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
