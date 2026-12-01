#!/usr/bin/env python3
"""Compara dos capturas de clasificación generadas por ``build_golden_dataset.py``.

Mide en los DOS niveles que importan:

  · **cabeceras crudas** — lo que decide el modelo (8 campos);
  · **estado post-reglas** — los 16 campos de ``ResolvedEntities`` tras
    ``apply_business_rules``, que es lo que realmente determina qué serie se
    consulta y cómo se redacta la respuesta.

La distinción no es académica: las reglas de negocio absorben bastante ruido del
clasificador, así que una discrepancia en una cabecera puede ser irrelevante
—una regla la corrige igual— y, al revés, un acierto en la cabecera puede
romperse aguas abajo. Un backend solo es reemplazable si empata o mejora en el
nivel post-reglas.

Uso:
    .venv/bin/python tools/score_classifier.py \
        --ref qa/golden/pauta_qa_golden.jsonl \
        --alt qa/golden/pauta_qa_llm.jsonl
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List

HEADS = ["macro", "intent", "context", "calc_mode", "req_form", "activity", "region", "investment"]
POST_FIELDS = [
    "indicator", "calc_mode", "req_form", "frequency", "seasonality", "price_ent", "price",
    "activity", "activity_cls", "region", "region_cls", "investment", "investment_cls",
    "period", "hist", "date_direction",
]


def load(path: Path) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rec = json.loads(line)
                out[rec["question"]] = rec
    return out


def _norm(v: Any) -> str:
    """Compara por valor, tolerando None/""/[] como equivalentes."""
    if v is None or v == [] or v == "":
        return ""
    if isinstance(v, list):
        return "|".join(str(x) for x in v)
    return str(v)


def compare(ref: Dict[str, Any], alt: Dict[str, Any], section: str, fields: List[str]):
    agree = Counter()
    total = Counter()
    examples = defaultdict(list)

    for q, r in ref.items():
        a = alt.get(q)
        if not a or "error" in r or "error" in a:
            continue
        rs = r.get(section) or {}
        as_ = a.get(section) or {}
        for f in fields:
            total[f] += 1
            if _norm(rs.get(f)) == _norm(as_.get(f)):
                agree[f] += 1
            elif len(examples[f]) < 3:
                examples[f].append((q, rs.get(f), as_.get(f)))
    return agree, total, examples


def render(title: str, agree: Counter, total: Counter, examples, show_examples: bool) -> None:
    print(f"\n{title}")
    print("-" * 74)
    n = max(total.values()) if total else 0
    overall_a = sum(agree.values())
    overall_t = sum(total.values())
    for f in sorted(total, key=lambda k: agree[k] / max(total[k], 1)):
        pct = 100 * agree[f] / max(total[f], 1)
        bar = "█" * int(pct / 5)
        print(f"  {f:<16} {agree[f]:>4}/{total[f]:<4} {pct:6.1f}%  {bar}")
    print("-" * 74)
    print(f"  {'COINCIDENCIA':<16} {overall_a:>4}/{overall_t:<4} {100*overall_a/max(overall_t,1):6.1f}%   ({n} preguntas)")

    if show_examples:
        for f in sorted(total):
            if agree[f] < total[f] and examples[f]:
                print(f"\n  · {f}")
                for q, x, y in examples[f]:
                    print(f"      {q[:58]}")
                    print(f"        ref={x!r}  alt={y!r}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ref", type=Path, required=True, help="captura de referencia (p.ej. jointbert)")
    ap.add_argument("--alt", type=Path, required=True, help="captura alternativa (p.ej. llm)")
    ap.add_argument("--examples", action="store_true", help="muestra ejemplos de discrepancia")
    args = ap.parse_args()

    ref, alt = load(args.ref), load(args.alt)
    common = set(ref) & set(alt)
    print(f"ref={args.ref.name} ({len(ref)})  alt={args.alt.name} ({len(alt)})  comunes={len(common)}")

    a1, t1, e1 = compare(ref, alt, "headers", HEADS)
    render("CABECERAS CRUDAS (lo que decide el modelo)", a1, t1, e1, args.examples)

    a2, t2, e2 = compare(ref, alt, "post_rules", POST_FIELDS)
    render("ESTADO POST-REGLAS (lo que determina la respuesta)", a2, t2, e2, args.examples)

    # Latencia
    def lat(d):
        v = sorted(r.get("elapsed_s", 0) for r in d.values() if "error" not in r)
        return (v[len(v) // 2], v[min(len(v) - 1, int(len(v) * 0.95))]) if v else (0, 0)

    r50, r95 = lat(ref)
    a50, a95 = lat(alt)
    print(f"\nLATENCIA   ref p50={r50:.2f}s p95={r95:.2f}s   ·   alt p50={a50:.2f}s p95={a95:.2f}s")

    # Preguntas donde el ruteo efectivo cambiaría
    changed = [
        q for q in common
        if _norm((ref[q].get("post_rules") or {}).get("indicator"))
        != _norm((alt[q].get("post_rules") or {}).get("indicator"))
    ]
    if changed:
        print(f"\nATENCIÓN: {len(changed)} preguntas cambian de INDICADOR tras las reglas:")
        for q in changed[:8]:
            print(f"  {q[:64]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
